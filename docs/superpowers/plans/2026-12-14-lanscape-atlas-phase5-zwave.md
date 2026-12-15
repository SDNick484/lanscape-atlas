# lanscape-atlas Phase 5 (Z-Wave through Hubitat) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In this repo each task is also a `Prompt:` issue worked by the issue-queue skill: one branch and one PR per task, CI green.

**Goal:** Show which Z-Wave devices exist and how the mesh routes between them, read from the owner's Hubitat hub, so the owner can track down, add, or replace a device.

**Architecture:** An interval collector GETs two undocumented Hubitat JSON endpoints and returns a parsed `HubitatPoll`. The scheduler hands it to a new `Ingestor.ingest_zwave`, which writes Z-Wave devices as `interface` rows (`kind='zwave'`, `address='hubitat:<deviceId>'`) plus `zwave_state`, `zwave_sample`, `zwave_ghost`, and `hubitat_room`. Presence, first-seen events, the Inbox claim, and Phase 4 notifications are reused. New queries feed a Topology tab, a floor-plan layer, a device panel, the Inbox replace button, the status page, the API, and one MCP tool.

**Tech Stack:** Python ≥3.12 (CI 3.12, 3.13, 3.14 and Alpine), SQLite, aiohttp (client and test server), FastAPI + Jinja2 + HTMX, cytoscape (vendored), mcp 2.x, APScheduler 3.x, Playwright for browser tests. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-14-lanscape-atlas-phase5-zwave-design.md`

## Global Constraints

- Read-only against the hub: only `GET /hub/zwaveDetails/json` and `GET /hub2/roomsList`. No other hub URL, no POST, no login.
- No personal data in the repo. Fixtures use generic names ("Light 1", "Room A"), hub address `192.0.2.20`, and renumbered Hubitat device ids. `python scripts/check_leaks.py` passes.
- Every commit passes `ruff check .`, `ruff format --check .`, `mypy src`, `pytest`, and `python scripts/check_leaks.py`; installer changes also pass `shellcheck deploy/setup-alpine.sh`.
- Commit identity `Nick Andrade <SDNick484@users.noreply.github.com>`; messages end with the `Co-Authored-By` and `Claude-Session` trailers. Never push to main, force-push, or merge.
- Migrations 0001 to 0010 are never edited. Phase 5 is `store/migrations/0011_zwave.sql`, `SCHEMA_VERSION = 11`.
- Collectors never touch the DB. Z-Wave never writes `pos_x`, `pos_y`, or `roaming`.
- Interface address is `hubitat:<deviceId>` (decimal). Ghost nodes are never interfaces or devices.
- Defaults pinned by the spec: `[collectors.hubitat] interval_s = 120`, `timeout_s = 15`; `[hubitat] retention_days = 30`; weak hop at `rssi_db <= -15`, or `per > 0`, or a route of 3 or more hops; leaving the mesh after 2 successful polls without the device id; at most one hourly `zwave_sample` row per interface when nothing changed.
- Write actors stay `user`, `claude`, `system`, and `collector:<name>`. Error mapping stays NotFound/KeyError → 404, Invalid/ValueError → 422, UndoConflict → 409.
- Copy in pages and messages: Oxford comma, no en or em dashes.

## Review Focus

1. **Hub reboot or Z-Wave stack restart** returns an empty, partial, `enabled: false`, or `healthy: false` payload. Nothing changes in Atlas, no device leaves the mesh, and no offline alert is sent (Task 5 `test_unhealthy_payloads_rejected`, Task 7 `test_failed_poll_freezes_zwave_presence`).
2. **An unknown `nodeState` value** (for example `"INITIALIZING"`). The node is treated as not OK, its raw state is shown, and nothing crashes (Task 3 `test_node_state_kept_raw`, Task 5 `test_unknown_node_state_is_not_ok`, Task 10 `test_panel_shows_raw_node_state`).
3. **A rename in Hubitat after the owner renamed the device in Atlas.** The Atlas name is kept (Task 5 `test_hubitat_rename_respects_user_name`).
4. **A mapped Atlas place is deleted.** `hubitat_room.place_id` becomes NULL, and collector-placed devices become unplaced on the next poll without an error (Task 6 `test_deleted_place_unplaces_collector_devices`).
5. **Replacing when the new device got a different collector room than the old device's room.** The claim succeeds, and the old device keeps its own room, point, name, and notes (Task 6 `test_replace_with_differing_collector_room`).

---

### Task 1: Schema v11

**Files:**
- Create: `src/lanscape_atlas/store/migrations/0011_zwave.sql`
- Modify: `src/lanscape_atlas/store/db.py` (`SCHEMA_VERSION = 11`)
- Test: `tests/test_migrations.py`, `tests/test_packaging.py`

**Interfaces:**
- Produces tables, exactly as spec §5.2:
  - `zwave_state(interface_id INTEGER PRIMARY KEY REFERENCES interface(id) ON DELETE CASCADE, node_id INTEGER NOT NULL, route TEXT, speed TEXT, rssi_db INTEGER, per INTEGER, neighbors INTEGER, route_changes INTEGER, msg_count INTEGER, node_state TEXT, last_heard TEXT, zwave_type TEXT, security TEXT, polled_at TEXT NOT NULL, missing_polls INTEGER NOT NULL DEFAULT 0, in_mesh INTEGER NOT NULL DEFAULT 1 CHECK (in_mesh IN (0,1)))`
  - `zwave_sample(interface_id INTEGER NOT NULL REFERENCES interface(id) ON DELETE CASCADE, at TEXT NOT NULL, node_id INTEGER NOT NULL, route TEXT, speed TEXT, rssi_db INTEGER, per INTEGER, neighbors INTEGER, route_changes INTEGER, msg_count INTEGER, node_state TEXT, last_heard TEXT, in_mesh INTEGER NOT NULL, PRIMARY KEY (interface_id, at)) WITHOUT ROWID`, index `idx_zwave_sample_at(at)`
  - `zwave_ghost(node_id INTEGER PRIMARY KEY, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)`
  - `hubitat_room(id INTEGER PRIMARY KEY, name TEXT NOT NULL, place_id INTEGER REFERENCES place(id) ON DELETE SET NULL, last_seen TEXT NOT NULL)`

- [ ] **Step 1: Write failing tests** in `tests/test_migrations.py`: `test_v10_to_v11_keeps_data` (v10 DB with a device and an interface; migrate; `user_version == 11`; rows intact; four new tables exist); `test_fresh_equals_upgraded_v11` (compare `sqlite_master` SQL for the four tables); `test_zwave_rows_cascade_with_interface`; `test_hubitat_room_place_set_null_on_place_delete`. In `tests/test_packaging.py`, assert `0011_zwave.sql` ships.
- [ ] **Step 2: Run** `pytest tests/test_migrations.py tests/test_packaging.py -v`. Expected: FAIL (`user_version` 10).
- [ ] **Step 3: Implement** the migration and bump `SCHEMA_VERSION`.
- [ ] **Step 4: Run** the full gate. Expected: clean.
- [ ] **Step 5: Commit** `feat(store): schema v11 for Z-Wave state, history, ghosts and Hubitat rooms`.

### Task 2: Configuration and presence grace

**Files:**
- Modify: `src/lanscape_atlas/config.py`, `config.example.toml`, `src/lanscape_atlas/presence.py`
- Test: `tests/test_config.py`, `tests/test_ingest_presence.py` (or the existing presence-timing test file)

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class HubitatSettings: url: str; retention_days: int = 30`
  - `Settings.hubitat: HubitatSettings | None = None` (None when `[hubitat]` is absent or `url` is empty)
  - `default_collectors()["hubitat"] = CollectorSettings(False, 120, None, 15)`; enabled automatically when `[hubitat]` is present and `[collectors.hubitat]` does not set `enabled`, disabled when `[hubitat]` is absent (the `asusrouter` pattern at `config.py` "asusrouter has nothing to talk to").
  - `presence.PRESENCE_COLLECTORS = ("asusrouter", "arp", "hubitat")`

- [ ] **Step 1: Write failing tests:** `test_hubitat_absent_is_none_and_collector_disabled`; `test_hubitat_loaded` (url `http://192.0.2.20`, trailing `/` stripped, retention 30, collector enabled with 120/15); `test_hubitat_url_must_be_http_or_https`; `test_hubitat_url_rejects_userinfo_path_query` (`http://u:p@192.0.2.20`, `http://192.0.2.20/x`, `http://192.0.2.20?a=1` each ValueError naming `hubitat.url`); `test_hubitat_retention_must_be_positive`; `test_collectors_hubitat_enabled_false_wins`; `test_grace_follows_slow_hubitat_interval` (`interval_s = 900` gives a grace of 30 min).
- [ ] **Step 2: Run** `pytest tests/test_config.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** with the existing `_get`/`_table` helpers. Add both tables to `config.example.toml` as in spec §8, commented as optional.
- [ ] **Step 4: Run** the full gate. Expected: clean.
- [ ] **Step 5: Commit** `feat(config): [hubitat] settings and the hubitat collector defaults`.

### Task 3: Hubitat payload parsing and fixtures (pure)

**Files:**
- Create: `src/lanscape_atlas/zwave/__init__.py`, `src/lanscape_atlas/zwave/parse.py`, `tests/fixtures/hubitat_zwave_details.json`, `tests/fixtures/hubitat_rooms.json`
- Test: `tests/test_zwave_parse.py`

**Interfaces:**
- Produces, in `lanscape_atlas.zwave.parse`:
  - `class PayloadError(CollectorError)`: the message names the problem, never the payload.
  - `@dataclass(frozen=True) class ZwaveNode: node_id: int; device_id: int | None; name: str | None; route: tuple[int, ...]; speed: str | None; rssi_db: int | None; per: int | None; neighbors: int | None; route_changes: int | None; msg_count: int | None; node_state: str | None; last_heard: datetime | None; zwave_type: str | None; security: str | None`
  - `@dataclass(frozen=True) class HubitatRoom: room_id: int; name: str`
  - `@dataclass(frozen=True) class HubitatPoll: polled_at: datetime; nodes: tuple[ZwaveNode, ...]; rooms: tuple[HubitatRoom, ...]; room_of: Mapping[int, int]; driver_of: Mapping[int, str]` (`room_of` and `driver_of` are keyed by Hubitat device id)
  - `parse_route(text: str | None) -> tuple[tuple[int, ...], str | None]`: hex ids to ints, plus the speed. `"01 -> 18 -> 16 -> 14 100kbps"` gives `((1, 24, 22, 20), "100kbps")`. Empty, None, or malformed gives `((), None)`.
  - `parse_rssi(text: str | None) -> int | None`: `"-20dB"` and `"-20"` give `-20`.
  - `parse_last_time(text: str | None) -> datetime | None`: `"2026-12-05T05:53:48+0000"` to an aware UTC datetime.
  - `parse_details(raw: Any) -> tuple[ZwaveNode, ...]`: raises `PayloadError` when `raw` is not a dict, `nodes` is missing or not a list, or `enabled` or `healthy` is false. `""` counts as None for every field. `name` is the node's `deviceName`, else `zwDevices[str(nodeId)]["displayName"]`. A node entry that is not a dict, or has no integer `nodeId`, is skipped.
  - `parse_rooms(raw: Any) -> tuple[tuple[HubitatRoom, ...], dict[int, int], dict[int, str]]`: from `roomNodes[].data.{id,name}` and `children[].data.{id,type}` (child keys start `DEV-`). Raises `PayloadError` when `roomNodes` is missing or not a list.
- Fixture shape: the 2.5.3 payload (spec §4.1) with 10 devices named "Light 1" to "Light 10", Hubitat device ids 101 to 110, one ghost (node 9, `deviceId` null, route `""`), one repeater (node 24) relaying 7 devices, one 3-hop route at `-20dB`, and rooms "Room A" to "Room D" with one device in no room.

- [ ] **Step 1: Write failing tests:** `test_parse_route_direct_multihop_empty_malformed`; `test_parse_rssi_with_and_without_unit`; `test_parse_last_time_utc`; `test_parse_details_fixture` (11 nodes; node 9 has `device_id` None; node 20 has route `(1, 24, 22, 20)`, `rssi_db -20`); `test_empty_strings_are_none`; `test_name_falls_back_to_zwdevices`; `test_node_state_kept_raw` (`"INITIALIZING"` stays as is); `test_parse_details_rejects` (parametrized: not a dict, no `nodes`, `nodes` a dict, `enabled` false, `healthy` false; each `PayloadError`); `test_bad_node_entries_skipped`; `test_parse_rooms_fixture`; `test_parse_rooms_rejects_missing_roomnodes`.
- [ ] **Step 2: Run** `pytest tests/test_zwave_parse.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `parse.py` and write the two fixtures.
- [ ] **Step 4: Run** the full gate. Expected: clean.
- [ ] **Step 5: Commit** `feat(zwave): parse Hubitat Z-Wave details and rooms`.

### Task 4: Hubitat collector

**Files:**
- Create: `src/lanscape_atlas/collectors/hubitat.py`, `tests/helpers/fake_hubitat.py`
- Modify: `src/lanscape_atlas/collectors/__init__.py` (`REGISTRY["hubitat"]`), `src/lanscape_atlas/collectors/base.py`
- Test: `tests/test_collector_hubitat.py`

**Interfaces:**
- Consumes: `HubitatPoll`, `parse_details`, `parse_rooms`, `PayloadError` (Task 3); `HubitatSettings` (Task 2).
- Produces:
  - `base.CollectResult = list[Observation] | HubitatPoll`; `Collector.collect` returns `CollectResult`.
  - `class HubitatCollector: name = "hubitat"; def __init__(self, settings: HubitatSettings, *, timeout_s: float, clock: Clock = utc_now) -> None; async def collect(self) -> HubitatPoll`. Two GETs with an aiohttp session per run, `allow_redirects=False`, total timeout `timeout_s`. A non-200 status raises `CollectorError("hubitat: HTTP <status> from <path>")`. A 401 or 403 adds "hub security is on; turn it off to let Atlas read the Z-Wave details" (spec §4.1). Non-JSON raises `CollectorError`. `polled_at` is the clock time after both responses.
  - `tests/helpers/fake_hubitat.py`: an aiohttp test-server factory serving the Task 3 fixtures, with switches for status, delay, redirect, and body overrides.

- [ ] **Step 1: Write failing tests:** `test_collect_returns_poll` (fixture counts, `polled_at` from the clock); `test_non_200_is_error` (500); `test_auth_status_mentions_hub_security` (401); `test_redirect_not_followed` (302 is an error); `test_timeout_is_error`; `test_non_json_is_error`; `test_payload_error_propagates` (`healthy: false`); `test_build_collectors_includes_hubitat_only_with_settings`.
- [ ] **Step 2: Run** `pytest tests/test_collector_hubitat.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full gate. Expected: clean (mypy accepts the widened `Collector` protocol).
- [ ] **Step 5: Commit** `feat(collectors): read-only Hubitat collector`.

### Task 5: Z-Wave ingest

**Files:**
- Create: `src/lanscape_atlas/ingest/zwave.py`
- Modify: `src/lanscape_atlas/ingest/ingestor.py` (`ingest_zwave`), `src/lanscape_atlas/service/core.py` (`record_collector_field` accepts `place_id`)
- Test: `tests/test_ingest_zwave.py`

**Interfaces:**
- Consumes: Task 1 tables; `HubitatPoll`, `PayloadError` (Task 3).
- Produces:
  - `Ingestor.ingest_zwave(poll: HubitatPoll) -> IngestResult` runs in one `write_transaction` under `Service.lock` and publishes events after commit, like `ingest`. It calls `lanscape_atlas.ingest.zwave.apply_poll(conn: sqlite3.Connection, service: Service, poll: HubitatPoll) -> ZwaveApplied` and then `self._update_presence(None)`.
  - `@dataclass class ZwaveApplied: created: set[int]; updated: set[int]; events: list[Event]`
  - `class PollRejected(CollectorError)`: raised by `apply_poll` before any write when (spec §4.3) `nodes` holds no device while some `zwave_state` row has `in_mesh = 1`, or when M ≥ 2 and 2M > N, where N is the number of `in_mesh = 1` rows and M is how many of those are missing from the poll.
  - `zwave.address(device_id: int) -> str` returns `f"hubitat:{device_id}"`.
  - `zwave.OK_STATE = "OK"`: a node is healthy only when `node_state == "OK"`.
  - `record_collector_field` accepts `PROVENANCE_FIELDS | {"place_id"}`.
- Behaviour of `apply_poll`, for each node with a `device_id`:
  - A new address creates a device (`trust 'new'`) and an interface (`kind 'zwave'`, `is_random 0`, `vendor = driver_of[device_id]`, `hints = {"hubitat_name": name, "hubitat_room_id": str(room)}`), and appends `Event(EVENT_FIRST_SEEN, {"device_id": id, "mac": None, "is_random": False})`. **No event when no `zwave` interface existed before this poll** (the baseline, spec §5.4).
  - Upserts `zwave_state` and resets `missing_polls = 0, in_mesh = 1`. Appends a `zwave_sample` row when `route`, `node_state`, or `in_mesh` differs from the previous state, or when the newest sample for that interface is at least 1 h old.
  - A healthy node bumps interface and device `last_seen` to `polled_at`. A node that is not healthy does not.
  - Name: `record_collector_field(batch, device, "name", name, "hubitat")` in one `collector:hubitat` batch per poll, deleted if empty (the `ingest` pattern). Type: from `zwave_type`, using a small map (`POWER_SWITCH_BINARY` → `"switch"`, `POWER_SWITCH_MULTILEVEL` → `"dimmer"`, anything else no type), the same way.
  - For each `zwave_state` row whose address is not in the poll: `missing_polls += 1`; at 2, `in_mesh = 0` and a sample row.
  - Replaces `zwave_ghost` with this poll's nodes that have no `device_id` (keeping `first_seen` for nodes already there). Upserts `hubitat_room` names and `last_seen`.
  - Placement is Task 6. Leave a call site `apply_placement(conn, service, batch_id, poll)` stubbed to a no-op here.

- [ ] **Step 1: Write failing tests** (use `svc`, `clock`, the Task 3 fixtures): `test_first_poll_is_baseline_no_events`; `test_later_new_node_one_first_seen_event`; `test_interface_shape` (`kind`, `address 'hubitat:101'`, vendor, string hints); `test_names_and_types_from_hubitat`; `test_hubitat_rename_respects_user_name`; `test_unknown_node_state_is_not_ok` (no `last_seen` bump); `test_missing_once_then_twice_leaves_mesh`; `test_returning_device_rejoins_mesh`; `test_unhealthy_payloads_rejected` (empty nodes with in-mesh rows, and 3 of 5 missing: `PollRejected`, and nothing written); `test_single_exclusion_in_small_mesh_allowed` (1 of 2 missing); `test_samples_on_change_and_hourly`; `test_ghosts_replaced_each_poll`; `test_rooms_upserted`; `test_ingest_zwave_publishes_after_commit`.
- [ ] **Step 2: Run** `pytest tests/test_ingest_zwave.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the file, `tests/test_ingest_basic.py`, and `tests/test_ingest_presence.py`, then the full gate. Expected: PASS / clean.
- [ ] **Step 5: Commit** `feat(ingest): Z-Wave devices, state, history and ghosts from Hubitat polls`.

### Task 6: Rooms, placement, replace, and prune rules

**Files:**
- Create: `src/lanscape_atlas/service/zwave.py` (`ZwaveMixin`, mixed into `Service`)
- Modify: `src/lanscape_atlas/ingest/zwave.py` (`apply_placement`), `src/lanscape_atlas/service/core.py` (`_plan_merge`, `_UNCURATED_SQL`), `src/lanscape_atlas/service/undo.py` (entity maps)
- Test: `tests/test_zwave_service.py`, `tests/test_claim.py`, `tests/test_expiry.py`

**Interfaces:**
- Consumes: Task 5 `apply_poll`, Task 1 `hubitat_room`.
- Produces:
  - `Service.map_hubitat_room(actor: str, room_id: int, place_id: int | None) -> int`: a change on entity `hubitat_room`, field `place_id`. Returns the batch id, or 0 when unchanged. NotFound for an unknown room or place. `_ENTITY_COLUMNS["hubitat_room"] = frozenset({"place_id"})`.
  - `Service.collector_owns_placement(device_id: int) -> bool`: False when any of `place_id`, `pos_x`, `pos_y`, or `roaming` has a `field_source` actor not starting with `collector:`.
  - `apply_placement(conn, service, batch_id: int, poll: HubitatPoll) -> None`: for each in-mesh Z-Wave device the collector owns, the target is `hubitat_room.place_id` for `room_of[device_id]`, or None. When that differs from `device.place_id`, it writes through `record_collector_field(..., "place_id", target, "hubitat")`.
  - `_plan_merge`: a source `place_id` whose provenance actor starts with `collector:` is copied when the target's is NULL and never conflicts. Every other rule is unchanged.
  - `_UNCURATED_SQL` adds `AND NOT EXISTS (SELECT 1 FROM interface z WHERE z.device_id = d.id AND z.kind = 'zwave')`.
  - `Service.prune_zwave(older_than_days: int) -> int` deletes `zwave_sample` rows older than the cutoff.

- [ ] **Step 1: Write failing tests:** `test_map_room_and_undo`; `test_map_unchanged_returns_0`; `test_map_unknown_room_or_place_404`; `test_collector_places_in_mapped_room_without_point`; `test_unmapped_room_stays_unplaced`; `test_device_follows_changed_and_undone_mapping`; `test_person_room_stops_collector`; `test_drag_alone_stops_collector` (set only `pos_x`/`pos_y` as `user`, change the Hubitat room, poll: `place_id` unchanged); `test_deleted_place_unplaces_collector_devices`; `test_collector_placement_in_history_and_undoable`; `test_replace_claim_moves_interface_and_merges` (the old device keeps its id, name, notes, place, point, and `notify_presence`; the new device is gone; undo restores both); `test_replace_with_differing_collector_room`; in `tests/test_expiry.py`, `test_zwave_devices_never_expire`; `test_prune_zwave_respects_cutoff`.
- [ ] **Step 2: Run** `pytest tests/test_zwave_service.py tests/test_claim.py tests/test_expiry.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Publish `change.applied` after `map_hubitat_room`, as other public writes do.
- [ ] **Step 4: Run** the files, `tests/test_service_undo.py`, then the full gate. Expected: PASS / clean.
- [ ] **Step 5: Commit** `feat(service): Hubitat room mapping, collector placement and the Z-Wave replace claim`.

### Task 7: Runtime wiring, presence freeze, prune, and notices

**Files:**
- Modify: `src/lanscape_atlas/scheduler.py`, `src/lanscape_atlas/ingest/ingestor.py` (`_update_presence`), `src/lanscape_atlas/notify.py` (`build_notice`)
- Test: `tests/test_scheduler.py`, `tests/test_ingest_presence.py`, `tests/test_notify.py`

**Interfaces:**
- Consumes: `HubitatCollector` (Task 4), `Ingestor.ingest_zwave`, `PollRejected` (Task 5), `Service.prune_zwave` (Task 6), `zwave_queries.notice_detail` (Task 8).
- Produces:
  - `CollectorRunner._run_once`: a `HubitatPoll` result goes to `ingestor.ingest_zwave`, anything else to `ingestor.ingest`. On a failed `hubitat` run (collect or ingest), `ingestor.set_zwave_frozen(True)`; on success, `set_zwave_frozen(False)`.
  - `Ingestor.set_zwave_frozen(frozen: bool) -> None` and `Ingestor.zwave_frozen -> bool` (thread-safe, like the sweep hold). While frozen, `_update_presence` makes no online-to-offline change for devices whose interfaces are all `kind = 'zwave'`. Online changes still happen.
  - `_prune_job(..., zwave_days: int = 0)` calls `service.prune_zwave(zwave_days)` when non-zero; `start_scheduler` passes `settings.hubitat.retention_days` when `settings.hubitat` is set.
  - `build_notice` uses `zwave_queries.notice_detail` as the detail when `ipv4` and `macs` are empty (the notifier passes it in from `_lookup`).

- [ ] **Step 1: Write failing tests:** `test_runner_routes_poll_to_ingest_zwave`; `test_failed_poll_freezes_zwave_presence` (zwave-only device stays online past the grace while frozen; a device with a MAC still goes offline); `test_success_unfreezes`; `test_poll_rejected_is_collector_failure` (status row shows the error, and it freezes); `test_startup_hold_waits_for_hubitat`; `test_prune_job_prunes_zwave`; in `tests/test_notify.py`, `test_zwave_new_device_notice` (message `"Light 1 (Z-Wave, Room A)"`, payload `ipv4` None and `macs` []) and `test_zwave_first_seen_not_treated_as_random`.
- [ ] **Step 2: Run** `pytest tests/test_scheduler.py tests/test_ingest_presence.py tests/test_notify.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full gate. Expected: clean.
- [ ] **Step 5: Commit** `feat: wire the Hubitat collector, freeze Z-Wave presence on a failed poll, Z-Wave notices`.

### Task 8: Read queries

**Files:**
- Create: `src/lanscape_atlas/service/zwave_queries.py`
- Test: `tests/test_zwave_queries.py`

**Interfaces:**
- Consumes: Tasks 1, 5, and 6 data.
- Produces, in `lanscape_atlas.service.zwave_queries`:
  - `WEAK_RSSI_DB = -15`; `def is_weak(rssi_db: int | None, per: int | None, hops: int) -> bool`.
  - `@dataclass(frozen=True) class MeshNode: key: str; node_id: int; device_id: int | None; name: str; state: Literal["hub", "ok", "failed", "ghost"]; raw_state: str | None; rssi_db: int | None; per: int | None; place_id: int | None; pos_x: float | None; pos_y: float | None; relays: int`. `key` is `"hub"`, `f"dev:{device_id}"`, or `f"ghost:{node_id}"`.
  - `@dataclass(frozen=True) class MeshHop: a: str; b: str; count: int; weak: bool`
  - `@dataclass(frozen=True) class ZwaveMesh: nodes: list[MeshNode]; hops: list[MeshHop]; hub_device_id: int | None; left: list[tuple[int, str]]` (`left` holds the devices whose only Z-Wave interfaces have left the mesh, as id and name)
  - `def zwave_mesh(conn, *, hub_host: str | None, window_min: int) -> ZwaveMesh`: in-mesh interfaces only. The hub is node 1, linked to the device whose current lease (`queries.current_lease_sql`) has IPv4 `hub_host`, else `hub_device_id` None and name "Hubitat hub". A hop's `count` is the number of routes containing that consecutive pair. A hop's `weak` is `is_weak` of the far-end node's device, with that device's hop count. `relays` counts routes where the node is an intermediate.
  - `@dataclass(frozen=True) class ZwaveInterfaceView: interface_id: int; node_id: int; in_mesh: bool; left_at: str | None; state: dict[str, Any]; route_names: list[str]; relays_for: list[tuple[int, str]]; samples: list[dict[str, Any]]; route_changes: list[tuple[str, str, str]]` (`route_changes` holds the time, the old route, and the new route, as names)
  - `def device_zwave(conn, device_id: int, *, now: datetime, days: int = 30) -> list[ZwaveInterfaceView]`: live interface first, empty list when none.
  - `@dataclass(frozen=True) class RoomRow: id: int; name: str; place_id: int | None; place_name: str | None; suggested_place_id: int | None`
  - `def hubitat_rooms(conn) -> list[RoomRow]`; `def suggest_place(name: str, places: Sequence[tuple[int, str]]) -> int | None`: case-insensitive exact match, then the same after dropping a possessive `'s` word, then a unique Levenshtein distance ≤ 2, else None.
  - `def replacement_candidates(conn, device_id: int) -> list[tuple[int, str]]`: for a device with a `zwave` interface, the devices whose Z-Wave interface has `in_mesh = 0` and whose `hubitat_name` hint matches this one's (trimmed, case-insensitive).
  - `def ghosts(conn) -> list[tuple[int, str]]` (node id, `first_seen`).
  - `def notice_detail(conn, device_id: int) -> str | None`: `"Z-Wave, <place name>"`, `"Z-Wave"`, or None when the device has no `zwave` interface.

- [ ] **Step 1: Write failing tests** (seed by ingesting the Task 3 fixture): `test_mesh_counts_relays_and_hops` (repeater node 24 relays 7; its hop to the hub has count 8); `test_weak_hop_rules` (`-15` is weak, `-14` is not; `per` 1 is weak; 3 hops is weak); `test_hub_linked_by_lease`; `test_hub_unlinked_for_hostname`; `test_ghost_in_mesh_nodes`; `test_left_devices_listed_not_drawn`; `test_device_zwave_history_and_route_changes`; `test_device_zwave_after_replace_lists_both_interfaces`; `test_suggest_place` (parametrized: `"Kitchen"` exact, `"Bedoom"` to `"Bedroom"`, `"Alex's Office"` to `"Office"`, two equally close places give None); `test_replacement_candidates_by_hubitat_name`; `test_device_without_zwave_returns_empty`; `test_notice_detail` (with a place, without one, and a device with no Z-Wave).
- [ ] **Step 2: Run** `pytest tests/test_zwave_queries.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Hop counting in Python over the in-mesh `zwave_state` rows.
- [ ] **Step 4: Run** the full gate. Expected: clean.
- [ ] **Step 5: Commit** `feat(queries): Z-Wave mesh, device history, room suggestions and replacements`.

### Task 9: HTTP API and MCP

**Files:**
- Create: `src/lanscape_atlas/web/zwave_api.py`
- Modify: `src/lanscape_atlas/web/app.py` (include router), `src/lanscape_atlas/mcp_server.py`
- Test: `tests/test_zwave_api.py`, `tests/test_mcp.py`

**Interfaces:**
- Consumes: Task 8 queries, `Service.map_hubitat_room` (Task 6).
- Produces (bearer-protected, `APIRouter(prefix="/api/v1")`, as `ble_api.py`):
  - `GET /zwave/mesh` returns `ZwaveMesh` as JSON, plus `ghosts`.
  - `GET /devices/{device_id}/zwave?days=30` (1 to 30): 404 for an unknown device, `[]` for a device without Z-Wave.
  - `GET /hubitat/rooms`; `PUT /hubitat/rooms/{room_id}/place` with body `{"place_id": int | null}`, returning `{"batch_id": int}`.
  - MCP `get_zwave_mesh() -> dict[str, Any]`, read-only (`read_only_hint=True`): the mesh, ghosts, and left devices. One line in `INSTRUCTIONS`: Z-Wave is read from Hubitat, and Atlas cannot change the mesh.

- [ ] **Step 1: Write failing tests:** each route's 200 shape against the ingested fixture; `test_zwave_api_requires_bearer`; `test_device_zwave_404`; `test_days_out_of_range_422`; `test_map_room_put_and_undo`; `test_map_room_unknown_404`; in `tests/test_mcp.py`, `test_get_zwave_mesh` and `test_instructions_mention_zwave`. Update the API snapshot in `tests/fixtures/api_snapshots` if the suite has one for the OpenAPI document.
- [ ] **Step 2: Run** `pytest tests/test_zwave_api.py tests/test_mcp.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full gate. Expected: clean.
- [ ] **Step 5: Commit** `feat(api): Z-Wave mesh, device history and Hubitat room mapping; MCP get_zwave_mesh`.

### Task 10: Device panel, Inbox, and status page

**Files:**
- Modify: `src/lanscape_atlas/web/devices.py`, `src/lanscape_atlas/web/templates/device.html`, `src/lanscape_atlas/web/inbox.py`, `src/lanscape_atlas/web/templates/inbox.html`, `src/lanscape_atlas/web/status.py`, `src/lanscape_atlas/web/templates/status.html`, `src/lanscape_atlas/web/static/app.css`
- Test: `tests/test_pages.py`, `tests/test_zwave_pages.py`

**Interfaces:**
- Consumes: `device_zwave`, `replacement_candidates`, `hubitat_rooms`, `suggest_place`, `ghosts` (Task 8); `map_hubitat_room` (Task 6); the existing `POST /interfaces/{interface_id}/claim`.
- Produces:
  - Device page **Z-Wave** panel (spec §6.3): route by name, speed, signal, packet errors, neighbours, route changes, last heard, node id, security, driver, "Relays for", state ("In the mesh", "Failed (Hubitat: <raw state>)", or "Left the mesh on <date>"), a 30-day signal sparkline as a server-rendered inline SVG (no inline script; must pass the existing CSP test), and the route-change list. Both interfaces are shown after a replace, labelled by node id.
  - Inbox: a Z-Wave device shows "Z-Wave" and its Hubitat room where the MAC and IP would be. For each `replacement_candidates` entry, a **Replaces <name>** button that POSTs `device_id=<old>` to the existing claim route for the new device's Z-Wave interface.
  - Status page: the `hubitat` collector row as for other collectors; a **Hubitat rooms** table (Hubitat name, mapped place, a place select preselected with the suggestion, **Map**) posting to `POST /status/hubitat-rooms/{room_id}/map` (CSRF, redirect back with a flash); and a **Z-Wave ghosts** table, shown only when ghosts exist, with the text "remove it in Hubitat's Z-Wave details page".

- [ ] **Step 1: Write failing tests:** `test_device_page_zwave_panel` (route names, "Relays for", sparkline SVG present); `test_panel_shows_raw_node_state`; `test_panel_left_the_mesh_date`; `test_device_page_without_zwave_has_no_panel`; `test_inbox_zwave_row_and_replaces_button` (button target is the old device); `test_inbox_replaces_button_absent_without_match`; `test_status_hubitat_rooms_and_map_post`; `test_status_ghosts_table_only_when_present`.
- [ ] **Step 2: Run** `pytest tests/test_zwave_pages.py tests/test_pages.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full gate, including `pytest tests/browser/test_csp_browser.py` and `tests/browser/test_inbox_browser.py`. Expected: clean.
- [ ] **Step 5: Commit** `feat(web): Z-Wave device panel, Inbox replace button, Hubitat rooms and ghosts on Status`.

### Task 11: Topology Z-Wave tab

**Files:**
- Modify: `src/lanscape_atlas/web/topology_page.py`, `src/lanscape_atlas/web/templates/topology.html`, `src/lanscape_atlas/web/static/topology.js`, `src/lanscape_atlas/web/static/app.css`
- Test: `tests/test_topology.py`, `tests/browser/test_topology_browser.py`

**Interfaces:**
- Consumes: `zwave_mesh`, `ghosts` (Task 8).
- Produces:
  - `GET /topology/zwave/data`, a page route with the same auth as `/topology/data`, returning the mesh JSON (nodes, hops, ghosts). The floor-plan layer (Task 12) uses it too.
  - A **Network | Z-Wave** tab switch on the Topology page. The Z-Wave graph has its own cytoscape instance with a layered `breadthfirst` layout rooted at `hub`. It never posts to `/topology/layout`. Edge width scales with `count`; weak hops are amber and dashed; ghosts are red with "no Hubitat device"; repeater labels read "relays N"; node ids are decimal, with the hex in the tooltip. Selecting a node highlights its route and every node routing through it. The tab is hidden when `[hubitat]` is not configured.

- [ ] **Step 1: Write failing tests:** in `tests/test_topology.py`, `test_zwave_data_route_shape` and `test_zwave_tab_hidden_without_hubitat`; in the browser test, `test_zwave_tab_renders_mesh` (node and edge counts match the fixture, the weak edge has the dashed class, the ghost has the ghost class), `test_zwave_select_highlights_dependents`, and `test_zwave_tab_never_saves_layout` (no request to `/topology/layout` after dragging).
- [ ] **Step 2: Run** `pytest tests/test_topology.py tests/browser/test_topology_browser.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full gate and the browser suite. Expected: clean.
- [ ] **Step 5: Commit** `feat(topology): Z-Wave mesh tab`.

### Task 12: Floor-plan Z-Wave layer

**Files:**
- Modify: `src/lanscape_atlas/web/templates/floorplan.html`, `src/lanscape_atlas/web/static/floorplan-view.js` (or a new `floorplan-zwave.js` loaded beside it), `src/lanscape_atlas/web/static/app.css`
- Test: `tests/browser/test_floorplan_browser.py`, `tests/test_floorplan_pages.py`

**Interfaces:**
- Consumes: `GET /topology/zwave/data` (Task 11), the room polygons the floor plan already loads.
- Produces: a **Z-Wave** toggle beside the existing toggles, off by default and hidden without `[hubitat]`. When on, route lines are drawn between placed devices, using the device's point, else its room's centroid. Width follows `count`, and weak hops are amber and dashed. The legend reads "N Z-Wave devices not on the plan" for in-mesh devices with no room. Selecting a device highlights its route and its dependents, as in Task 11. Nothing is written to the plan.

- [ ] **Step 1: Write failing tests:** `test_zwave_toggle_hidden_without_hubitat`; browser `test_zwave_layer_draws_routes` (line count equals the hops between placed devices); `test_zwave_layer_uses_room_centroid_without_point`; `test_zwave_layer_counts_unplaced`; `test_zwave_layer_off_by_default`.
- [ ] **Step 2: Run** `pytest tests/test_floorplan_pages.py tests/browser/test_floorplan_browser.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Reuse the centroid helper in `atlas-geometry.js` if one exists; otherwise add one there with a geometry-vector test.
- [ ] **Step 4: Run** the full gate and the browser suite. Expected: clean.
- [ ] **Step 5: Commit** `feat(floorplan): Z-Wave route layer`.

### Task 13: Installer key `HUBITAT_URL`

**Files:**
- Modify: `deploy/setup-alpine.sh`, `deploy/setup.env.example`
- Test: `tests/test_setup_alpine.py`

**Interfaces:**
- Consumes: Task 2 config shape.
- Produces: `HUBITAT_URL` in `setup.env`, validated in `validate_env` (http or https; host with an optional port; no userinfo, path other than `/`, query, fragment, or whitespace). When set, the installer renders `[hubitat]` with `url`. `SETUP_ENV_KEYS` maps `hubitat.url` to `HUBITAT_URL`, so a hand-added `[hubitat]` stops the installer and is listed, following the `NOTIFY_*` pattern. `setup.env.example` documents it with `http://192.0.2.20` and says hub security must stay off.

- [ ] **Step 1: Write failing tests:** `test_render_with_hubitat` (all shells; loads through `load_settings`; the collector is enabled); `test_render_without_hubitat_leaves_it_off`; rejection cases added to `test_env_validation_rejects` (`ftp://`, userinfo, a path, a query, whitespace); `test_legacy_config_with_hand_added_hubitat_stops`; `test_setup_env_example_documents_hubitat`.
- [ ] **Step 2: Run** `pytest tests/test_setup_alpine.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full gate and `shellcheck deploy/setup-alpine.sh`. Expected: clean.
- [ ] **Step 5: Commit** `installer: render [hubitat] from HUBITAT_URL in setup.env`.

### Task 14: Anonymizer, fake house, and docs

**Files:**
- Modify: `scripts/anonymize.py`, `tests/fixtures/fake_house.json` (if the browser fake house is seeded from it; otherwise the browser seeding helper), `README.md`, `CHANGELOG.md`, `docs/superpowers/specs/2026-12-14-lanscape-atlas-phase5-zwave-design.md` (status line)
- Test: `tests/test_anonymize.py`, `tests/test_fake_house.py`, `tests/test_docs_links.py`

**Interfaces:**
- Produces:
  - `Anonymizer.transform_hubitat(details: dict[str, Any], rooms: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]`: device names become "Light N", room names "Room A" and so on, and Hubitat device ids are renumbered from 101, consistently across both payloads (`deviceId`, `zwDevices[*].id`, `DEV-<id>` keys, `children[].data.id`). Node ids, routes, and signal values are kept. A CLI switch takes the two captured files.
  - README: a **Z-Wave (Hubitat)** section (what it shows, `[hubitat]` and `HUBITAT_URL`, hub security off, read-only, room mapping on Status, the replace flow, alerts through `[notify]`, with `online`/`offline` opt-in per device). The roadmap row becomes `| 5 (done) | Z-Wave devices and mesh routes from a Hubitat hub (read-only). |`.
  - CHANGELOG bullet. Spec status line: "Shipped in PR #…".

- [ ] **Step 1: Write failing tests:** `test_transform_hubitat_renames_and_renumbers_consistently`; `test_transform_hubitat_keeps_routes_and_signal`; `test_transform_hubitat_output_passes_check_leaks`; a fake-house test that the Z-Wave fixture devices appear in the seeded house.
- [ ] **Step 2: Run** `pytest tests/test_anonymize.py tests/test_fake_house.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** and write the docs.
- [ ] **Step 4: Run** the full gate. Expected: clean.
- [ ] **Step 5: Commit** `docs: Z-Wave through Hubitat; anonymizer support for Hubitat captures`.

## Order and parallelism

- Tasks 1, 2, and 3 have no dependencies on each other.
- Task 4 needs 2 and 3. Task 5 needs 1 and 3. Task 6 needs 5. Task 8 needs 6. Task 7 needs 4 and 8. Task 13 needs 2.
- Tasks 9 and 10 need 8. Task 11 needs 9. Task 12 needs 11. Task 14 goes last.

## After merge (the owner)

On CT 210: add `HUBITAT_URL=http://<hub address>` to `/etc/lanscape-atlas/setup.env` with `vim`, re-run the installer, map the Hubitat rooms on the Status page, and confirm what Hubitat reports for a failed node (spec §12).
