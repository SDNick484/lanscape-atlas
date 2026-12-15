# lanscape-atlas — Phase 5 Design: Z-Wave through Hubitat

> **Status line added 2026-12-14:** Shipped in PRs #136 to #147 and #149, with the anonymizer support, fake-house test, and documentation in the PR that adds this line. The status below is the one written at the time.

**Status:** Approved by the owner (2026-12-14).
**Scope:** Phase 5 of §11 of the Phase 1 design. Phases 1 to 4 are complete, including
Phase 4's installer keys (`NOTIFY_*`, PR #120, merged 2026-12-15).
**Supersedes:** the Phase 1 roadmap row's `address=homeid:node` (§5.1) and "Hubitat or Home
Assistant" (Hubitat only, §2).

Calls marked **(builder's call, made in design)** were not discussed with the owner. They
are the designer's defaults and can be changed in review.

## 1. Goal

Show which Z-Wave devices exist and how the mesh routes between them. The owner uses this
to **track down, add, or replace a device**:

- *Track down:* which device is misbehaving, where it is, what it relays for, and whether
  its route or signal changed recently.
- *Add:* where a new device or a repeater would help, judged against the current routes
  and the floor plan.
- *Replace:* swap a dead switch for a new one without losing its place, name, notes, or
  history in Atlas.

The owner's Z-Wave network is bridged by a Hubitat hub (C-7, firmware 2.5.3). Atlas reads
from it and never writes to it.

## 2. Non-goals

- **Any write to the hub or the mesh.** No inclusion, exclusion, repair, or switching.
  Those stay in Hubitat's own UI.
- Home Assistant as a Z-Wave source. Hubitat only.
- More than one hub. One `[hubitat]` section, one hub.
- Zigbee, Matter, or Hubitat's virtual and cloud devices. Only nodes in the Z-Wave
  details (§4.1).
- The full neighbour graph. Hubitat gives a neighbour **count** per node, not the list.
  The mesh is drawn from each node's **current route** only (§6).
- A time slider on the mesh views. They show the current state. History is per device
  (§6.3).
- "Not heard from in N hours" alerts. A switch nobody touches can be silent for days.
  Offline means Hubitat says the node failed, or it left the mesh (§5.4).
- Merging a replacement automatically, even when the names match exactly (§5.5).

## 3. Decisions the owner made

| Topic | Decision |
|---|---|
| Views | Both: a Z-Wave layer on the floor plan and a Z-Wave tab in the Topology view. Plus a Z-Wave panel on each device page. |
| Placement | Start each device in the room it belongs to (from Hubitat's room), then the owner drags it to the exact spot. |
| Replacing | The owner excludes the old device, includes the new one, and gives it the same name in Hubitat. |
| History | Recent history of route and signal. "Does not have to be too long." |
| Alerts | Yes, through the existing Phase 4 webhook. |

## 4. Source

### 4.1 Hubitat endpoints

Two **undocumented** JSON endpoints on the hub's local web server, read with plain HTTP
GETs. Both work without a login when hub security is off, which is the owner's setup.

- `GET /hub/zwaveDetails/json`. Top level: `enabled`, `healthy`, `region`,
  `zwaveJS`, and others; `nodes` (a list); and `zwDevices` (a map from node id, as a
  decimal string, to the Hubitat device record).
  - Per node: `nodeId` (int), `deviceId` (Hubitat device id, or null), `deviceName`,
    `route` (for example `"01 -> 18 -> 16 -> 14 100kbps"`: hex node ids, hub first, then
    the speed), `lwrRssi` (for example `"-20dB"`), `per` (packet error count), `neighbors`
    (a count), `routeChanges`, `msgCount`, `lastTime` (for example
    `"2026-12-05T05:53:48+0000"`, or null), `nodeState` (`"OK"` seen; other values to be
    confirmed, §12), `listening`, `security`, `zwaveType`. Empty strings stand in for
    unknown values.
  - Per `zwDevices` entry: `id`, `name`, `label`, `displayName`, `deviceNetworkId` (the
    node id in hex).
- `GET /hub2/roomsList`. `roomNodes`: one per room (`data.id`, `data.name`) with
  `children` (`data.id` = Hubitat device id, `data.type` = driver name such as
  `"Zooz Zen76 S2 Switch"`).

There is no Z-Wave home id in either payload.

Accepted costs:

- Undocumented endpoints can change with a firmware update. The parser takes only the
  fields above, treats unknown or missing fields as "unknown", and fails the collector
  run with a clear error (status page, §6.5) when the payload cannot be trusted (§4.3).
  The fixtures are pinned to firmware 2.5.3 (§10).
- If hub security is turned on later, the endpoints need a login. Not supported in this
  phase. The collector reports the HTTP status and the status page says to turn hub
  security off or wait for a later phase.

### 4.2 The collector

- **`collectors/hubitat.py`**: an interval collector, like `asusrouter`. Each run GETs
  both endpoints (aiohttp, a timeout, no redirects) and returns parsed values. No DB
  access.
- **Default interval 120 s, timeout 15 s (builder's call, made in design).** It must stay
  well under the presence grace (§5.4). Two small GETs every two minutes are light for a
  C-7.
- Health is recorded in `collector_status` under `hubitat`, like every collector.
- The scheduler today hands every collector's result to `Ingestor.ingest` as
  observations, and `ingest` drops an observation with no MAC or IPv4 and turns non-string
  hints into None. The Hubitat result therefore needs its own path from the scheduler to
  the database (§11).

### 4.3 Which polls count

A hub that is rebooting, updating, or restarting its Z-Wave stack can answer with an
empty or partial node list. Treating that as "every device left" would send an offline
alert for every opted-in device and offer "Replaces" buttons as the nodes come back. So
**(builder's call, made in design)**:

- **A poll fails** (collector error, nothing written, presence frozen per §5.4) when
  either endpoint fails or is not JSON, `nodes` is missing or not a list, `enabled` or
  `healthy` is false, `nodes` is empty while Atlas has Z-Wave devices in the mesh, or
  at least two and more than half of the devices in the mesh are missing at once. (The
  "at least two" keeps a one-device exclusion in a very small mesh from being refused;
  added in the plan.)
- **Leaving the mesh takes two polls.** A device id missing from one successful poll is
  marked `in_mesh = 0` only if it is still missing from the next successful poll. A real
  exclusion is then visible within about four minutes at the default interval.

## 5. Data model

Schema version 11, migration `store/migrations/0011_zwave.sql`. Earlier migrations are not
edited.

### 5.1 Z-Wave devices are `interface` rows

Phase 1 planned this (`interface.kind = 'zwave'`), and here it fits, unlike Bluetooth in
Phase 3:

- **Replace is a claim.** Moving the new node's interface onto the old device is
  `Service.claim_interface`, which already merges the emptied source device, logs the
  batch, and supports undo (§5.5).
- **Presence comes for free.** `device.online` is already "newest interface `last_seen`
  within the grace", and online and offline already drive Phase 4 notifications (§5.4).

The interface's fields:

- `address` = `hubitat:<deviceId>`, the Hubitat device id. **(builder's call, made in
  design)** The Phase 1 plan was `homeid:node`, but there is no home id (§4.1). A node
  id can be reassigned after an exclusion. A Hubitat device id is never reused, and a
  re-included device always gets a new one, which is the "new node" the replace flow
  expects.
- `vendor` = the driver name from the rooms list (for example "Zooz Zen76 S2 Switch").
- `hints` (JSON) = `{"hubitat_name", "hubitat_room_id"}` from the last poll, both as
  strings (the hint loader keeps only strings). Node data lives in `zwave_state`.
- `is_random` = 0. No `ip_lease` rows.

A node with no `deviceId` is a **ghost** (a node id the controller still holds with no
Hubitat device behind it). Ghosts are not stored as interfaces or devices. Each
successful poll replaces the `zwave_ghost` rows (§5.2), and the mesh views and the status
page show them (§6).

The hub itself is the Atlas device whose current IPv4 lease matches the host in
`[hubitat] url`, resolved at query time. It is already an Atlas device by its MAC. If no
device matches, the views draw an unlinked "Hubitat hub" node. **(builder's call, made in
design)**

### 5.2 New tables

- **`zwave_state`**: the latest poll, one row per Z-Wave interface.
  - `interface_id` INTEGER PRIMARY KEY REFERENCES interface(id) ON DELETE CASCADE
  - `node_id` INTEGER NOT NULL, `route` TEXT (the hop list as decimal node ids, JSON),
    `speed` TEXT, `rssi_db` INTEGER, `per` INTEGER, `neighbors` INTEGER,
    `route_changes` INTEGER, `msg_count` INTEGER, `node_state` TEXT, `last_heard` TEXT
    (Hubitat's `lastTime`, UTC), `zwave_type` TEXT, `security` TEXT, `polled_at` TEXT NOT
    NULL
  - `missing_polls` INTEGER NOT NULL DEFAULT 0: successful polls in a row that lacked the
    device id
  - `in_mesh` INTEGER NOT NULL DEFAULT 1: 0 once `missing_polls` reaches 2 (excluded,
    §4.3, §5.5); back to 1 if the device id ever returns
- **`zwave_sample`**: recent history.
  - `interface_id` INTEGER NOT NULL REFERENCES interface(id) ON DELETE CASCADE
  - `at` TEXT NOT NULL, plus the same value columns as `zwave_state`
  - PRIMARY KEY (interface_id, at), WITHOUT ROWID; index on (at) for pruning.
  - A row is written when the route, `node_state`, or `in_mesh` changes, and otherwise at
    most once an hour per interface. **(builder's call, made in design)** About 24 rows a
    day per device: 30 devices for 30 days is about 22k rows.
  - Keyed by interface, not device, so after a replace each node's history stays its
    own and the device page shows both (§6.3).
- **`zwave_ghost`**: ghost nodes from the last successful poll.
  - `node_id` INTEGER PRIMARY KEY, `first_seen` TEXT NOT NULL, `last_seen` TEXT NOT NULL
- **`hubitat_room`**: the room mapping (§5.3).
  - `id` INTEGER PRIMARY KEY (Hubitat's room id), `name` TEXT NOT NULL (from Hubitat),
    `place_id` INTEGER REFERENCES place(id) ON DELETE SET NULL, `last_seen` TEXT NOT NULL

Collector writes to `zwave_state`, `zwave_sample`, `hubitat_room.name` and `last_seen`,
and interface `last_seen` and `hints` are not change-logged, like observations. Setting
a room mapping is change-logged and undoable. Device fields the collector sets (name,
type, place) are change-logged like any collector-set name (§7).

### 5.3 Rooms and placement

- Hubitat room names and Atlas place names will not always match (a typo, a possessive,
  a room Atlas does not have). Each Hubitat room is mapped once to an Atlas place by the
  owner, on the status page (§6.5). The UI suggests the Atlas place with the closest name
  (case-insensitive, then a small edit distance). Suggestions are never applied
  automatically.
- **The collector owns a device's placement until a person touches it.** A person owns it
  once any of `place_id`, `pos_x`, `pos_y`, or `roaming` was last set by someone other
  than a collector. Checking `place_id` alone is not enough: a drag inside the room the
  collector chose writes only `pos_x` and `pos_y`.
- While the collector owns it, each poll sets `place_id` from the mapped room, with no
  point (`pos_x`/`pos_y` null, `roaming` 0), actor `collector:hubitat`. This includes a
  room change in Hubitat and a changed, cleared, or undone mapping: the devices follow
  the current mapping, and a device whose room has no mapping is unplaced.
  **(builder's call, made in design)** `record_collector_field` today accepts only
  `name`, `type`, and `icon`, and is widened to `place_id` for this collector.
- Once a person owns it, a room change in Hubitat or in the mapping never moves it.
- A device with no Hubitat room, or a room not yet mapped, is unplaced, like any new
  device.
- Z-Wave never writes `pos_x`, `pos_y`, or `roaming`. The exact spot is always the
  owner's drag.

### 5.4 Presence and alerts

- On each successful poll, a node that is in the mesh with `node_state` OK gets its
  interface `last_seen` set to the poll time. A failed node does not. A node missing from
  the poll gets `in_mesh = 0` and no update.
- `device.online` then follows the existing rule: newest interface `last_seen` within the
  grace. Hubitat's `lastTime` is shown and kept in history but does **not** drive
  presence (§2).
- The grace must cover at least two Hubitat intervals. Today it is derived only from
  `asusrouter` and `arp` (`presence.PRESENCE_COLLECTORS`), so `hubitat` joins that
  calculation. A slow `[collectors.hubitat] interval_s` then lengthens the grace instead
  of making Z-Wave devices flap.
- **A failed hub poll freezes Z-Wave presence.** While the `hubitat` collector's last run
  failed, devices whose only interfaces are Z-Wave are skipped by the offline sweep.
  Otherwise a hub reboot or an unplugged network cable would send an offline alert for
  every opted-in Z-Wave device. **(builder's call, made in design)** This is new code in
  `Ingestor._update_presence`, whose only gate today is `offline_sweep_ready`. It applies
  to both `ingest()` and `refresh_presence()`. The existing startup hold covers `hubitat`
  once it is scheduled as an interval collector. The status page shows the collector
  failing, as for the router.
- **New device.** A Z-Wave interface created by a poll publishes `device.first_seen`
  (`is_random` false), which the Phase 4 notifier sends as `new_device`. The webhook
  payload is unchanged. `ipv4` and `macs` are empty, so the message's detail is
  "Z-Wave" plus the Hubitat room name if any (a small change to `build_notice`).
  - **The first successful poll is the Z-Wave baseline.** When no `zwave` interface
    exists yet, the run creates every device but publishes no `first_seen`, so turning on
    Phase 5 does not announce ten "new devices". **(builder's call, made in design)**
- **Offline and online** reach the webhook only for devices with `notify_presence` on and
  only when `online`/`offline` are in `[notify] events`, exactly as for network devices.
  Both are off by default. The owner opts in per device.

### 5.5 Replacing a device

1. The owner excludes the old switch in Hubitat. Two polls later it has `in_mesh = 0`
   (§4.3). The device stays in Atlas, goes offline after the grace, and shows "Left the
   mesh" (§6.3).
   - **Devices with a Z-Wave interface are exempt from the uncurated-device prune.**
     **(builder's call, made in design)** Otherwise an unplaced dead switch would be
     forgotten after `uncurated_device_retention_days` (default 30), and its history would
     go with it by cascade, which undoing the forget would not restore. A dead switch is
     exactly the track-down and replace case. Such a device leaves Atlas only when the
     owner forgets it.
2. The owner includes the new switch and names it the same. The next poll creates a new
   device with a new `hubitat:<id>` interface. It lands in the Inbox as any new device
   does, and the `new_device` webhook fires.
3. In the Inbox, a new Z-Wave device whose Hubitat name matches (trimmed,
   case-insensitive) the Hubitat name of a device that has left the mesh gets a
   **"Replaces <old name>"** button. The existing claim search also finds any device by
   hand, for a renamed or misspelled replacement.
4. The button is `claim_interface(new interface → old device)`. The old device keeps its
   id, name, notes, place, point, `notify_presence`, and topology position. The emptied
   new device is merged away in the same batch. Undo restores both.
   - `claim_interface` refuses to merge when the source has a curated field that differs
     from the target's. `_plan_merge` already ignores collector-set `name`, `type`, and
     `icon`. The one collector-set field that blocks is `place_id`, which it treats as
     curated whatever its provenance. For this flow, a source `place_id` set by
     `collector:hubitat` yields to the target's. **(builder's call, made in design)** How
     that is expressed (a flag on `claim_interface` or a separate service method) is left
     to the builder.
5. The old device now has two Z-Wave interfaces: the departed one (`in_mesh = 0`) and the
   live one. Views use the live one. The device page lists both, so the history before
   and after the swap stays visible.

## 6. Interfaces

The visual direction was agreed from mockups during brainstorming: line thickness shows
how many routes use a hop, a weak hop is amber and dashed, and a ghost node is red.

### 6.1 Floor plan: Z-Wave layer

- A toggle on the floor plan (off by default) draws the current routes between placed
  devices: hub to repeater to device, using the point if set, else the room's centroid.
- Line thickness: the number of devices whose route uses that hop.
- A hop is **weak** (amber, dashed) when the device at its far end has `rssi_db` at or
  below a threshold, or `per` above zero, or its route has three or more hops.
  **(builder's call, made in design)** Threshold to be tuned with the owner's data;
  start at -15 dB, since the owner's routes span -6 to -25 dB.
- Devices that are not on the plan are listed in the layer's legend ("3 Z-Wave devices
  not on the plan"), not drawn.
- Selecting a device highlights its route and everything that routes through it.

### 6.2 Topology: Z-Wave tab

- A tab beside the network graph. It shows the hub, then repeaters (any node that appears
  mid-route), then end devices. It uses the same cytoscape setup with an automatic
  layered layout and no saved positions: `topology_layout` holds one position per device
  for the network graph, and the Z-Wave tab does not write it. **(builder's call, made in
  design)** It does not use the `link` table.
- Same thickness, weak-hop, and selection rules as §6.1. Ghost nodes are shown red, with
  their node id and "no Hubitat device".
- Each repeater's label shows "relays N".
- Node ids are shown in decimal, with Hubitat's hex in the tooltip.

### 6.3 Device page: Z-Wave panel

For any device with a `zwave` interface:

- Route (by device name, for example "Hub → Scene Controller → Bathroom Light → this"),
  speed, signal, packet errors, neighbour count, route changes, last heard, node id,
  security, and driver.
- "Relays for": the devices whose current route passes through this one. The replace
  flow needs this most: these devices lose their path while it is out.
- State: "In the mesh", "Failed (Hubitat)", or "Left the mesh on <date>".
- **History, last 30 days:** a signal sparkline and a list of route changes
  ("Dec 3: Hub → 24 → 20 became Hub → 24 → 22 → 20"). With a replaced device, both
  interfaces' histories are shown, labelled by node id.

### 6.4 Inbox

- New Z-Wave devices are listed like any new device, with "Z-Wave" and the Hubitat room
  where the MAC and IP would be.
- The "Replaces <old name>" button from §5.5.

### 6.5 Status page

- The `hubitat` collector row, as for other collectors, with `healthy`/`enabled` from
  the details payload when they are false.
- A **Hubitat rooms** table: Hubitat name, mapped Atlas place (with the suggestion), and
  a "Map" control (§5.3).
- A **Z-Wave ghosts** table when any exist: node id and "remove it in Hubitat's Z-Wave
  details page".

### 6.6 HTTP API (bearer-protected, under `/api/v1`)

- `GET /zwave/mesh`: nodes (device id or ghost, node id, name, state, signal, `per`, place)
  and hops (from, to, count, weak). Feeds both views.
- `GET /devices/{id}/zwave?days=30`: the panel's data and history.
- `GET /hubitat/rooms`, `PUT /hubitat/rooms/{id}/place`: the room mapping.
- The replace action reuses the existing interface claim route.
- Errors follow the existing mapping.

### 6.7 MCP

- `get_zwave_mesh()`: read-only, the same data as `GET /zwave/mesh`, plus ghosts and the
  devices that have left the mesh.
- `INSTRUCTIONS` gains one line: Z-Wave is read from Hubitat, and Atlas cannot change the
  mesh.
- No write tools for Z-Wave. The room mapping is set on the page or the API.
  **(builder's call, made in design)**

## 7. Undo and change log

- Room mapping and the replace claim are batches with an actor, undoable through the
  existing machinery.
- Collector-set device fields (`name`, `type`, `place_id`) go through
  `record_collector_field` in a `collector:hubitat` batch, as `Ingestor._fill_name` does
  for names today. So History shows "collector:hubitat placed Light 1 in Room A", the owner
  can undo a wrong automatic placement, and a floor plan left open sees the write
  (`StaleWrite`) instead of overwriting it.

## 8. Configuration and installer

```toml
[hubitat]
url = "http://192.0.2.20"   # the hub's LAN address; http, since the hub's local web server is http
retention_days = 30

[collectors.hubitat]
interval_s = 120
timeout_s = 15
```

- `[hubitat]` enables the collector when present, the same pattern as `[router]`. It has
  no secret.
- The nightly prune deletes `zwave_sample` rows older than `retention_days`.
- **Installer:** `deploy/setup-alpine.sh` gains `HUBITAT_URL` in `setup.env` (validated
  as http(s), host only, no userinfo, path, or query) and renders `[hubitat]`, following
  the `NOTIFY_*` pattern from Phase 4. A hand-added `[hubitat]` section stops the
  installer and is listed, as for other keys. `setup.env.example` documents it with an
  RFC 5737 address.

## 9. Privacy

- Hubitat device names, room names, and the hub address are personal data. They live
  only in the database and in `config.toml` on the server.
- Fixtures come from a real capture passed through `scripts/anonymize.py`, which gains
  the Hubitat payloads: device and room names become generic ("Light 1", "Room A"),
  device ids are renumbered, and the hub address becomes 192.0.2.20. Node ids, routes,
  and signal values are kept, because they are the point of the fixture and are not
  identifying.
- `check_leaks` passes. The example config has no real values.

## 10. Testing

- **Parsing:** route strings (direct, multi-hop, empty, malformed), `lwrRssi` with and
  without the unit, empty-string fields, the `lastTime` format, ghosts, missing
  `zwDevices` entries, and a payload with `nodes` missing (collector error).
- **Collector:** an aiohttp fake hub serving the anonymized 2.5.3 capture, plus timeouts,
  non-200 responses, and redirects.
- **Service:** first poll as baseline (no events), a later new node (one event), a node
  leaving the mesh (one miss, then two), each failed-poll rule in §4.3, a failed node,
  frozen presence while the collector fails, sample writes on change and hourly,
  pruning, the prune exemption, room placement (collector-owned, then owned after a
  person sets the room, and after a drag alone), a changed and an undone mapping, and the
  replace claim with undo and redo.
- **Notify:** the Z-Wave `new_device` message and payload.
- **Web/API/MCP:** each route and tool, including 404 and 422.
- **Fake house:** add Z-Wave devices to the fixture so the floor-plan layer, the
  Topology tab, and the device panel render in the existing Playwright pass.

## 11. What is left to the builder

- How the poll's writes reach the database. The scheduler and `Ingestor.ingest` both need
  a change (§4.2). Options include a dedicated `Service.record_zwave_poll` beside the BLE
  flush, called from a scheduler branch for `hubitat`. Whatever the path, the writes
  happen under `Service.lock` in one transaction, `device.first_seen` is published after
  commit, and presence is updated through `Ingestor._update_presence` (§5.4).
- The mapping from `zwave_type` to Atlas `device.type` (for example
  `POWER_SWITCH_BINARY` → switch), set as a collector value a person can override.
- Whether the mesh endpoints compute hop counts in SQL or Python.
- The exact cytoscape layout for the Topology tab.

## 12. Open items to confirm during the build

- The `nodeState` values Hubitat 2.5.3 uses for a failed or unreachable node. Only `"OK"`
  was seen. Confirm against a capture, or with the owner by unplugging a mains switch.
- The weak-hop threshold (§6.1), against the owner's real routes.
- Whether `/hub2/roomsList` lists Z-Wave devices with no room under a separate node, or
  leaves them out. Either way they are unplaced.
- Whether a node's `route` is empty or absent while Hubitat is still building it after an
  inclusion. Treat both as "no route yet", not as an error.
