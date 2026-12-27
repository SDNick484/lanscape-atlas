# Changelog

All notable changes to lanscape-atlas are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the version follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Nothing is tagged yet.

## [Unreleased]

Everything on `main` so far, by build phase.

### Phase 1: inventory, discovery and installer

- Five discovery collectors: the ASUS router client list, `arp-scan`, mDNS, SSDP and a
  nightly light `nmap` scan. A deep `nmap -sV` scan runs on demand for one device.
- Stable device identity: names, types, icons, places, owners, notes and trust, each with
  provenance (user, Claude or collector) and precedence user > Claude > collector.
- Inbox for never-seen devices and unclaimed random-MAC interfaces.
- Topology view with discovered and manual links, and History with per-batch undo.
- Vendor lookup from a local IEEE OUI file, with no network call at lookup time.
- HTTP API under `/api/v1`, its OpenAPI description, and an MCP server at `/mcp` in the
  same process.
- Status page with collector health.
- Idempotent Alpine Linux installer that sets up an OpenRC service.

### Phase 2: floor plan

- Upload a plan, or start a blank one with real dimensions and a scale.
- Draw rooms, walls and doors; add furniture, labels and room areas; place devices on the
  plan; search devices and rooms.
- Undo and redo for pending Draw edits. Unsaved work is kept when a save is refused.

### Phase 3: Bluetooth Find

- Find where a remote or phone was last heard, by room, from ESP32 Bluetooth proxies
  through Home Assistant.
- Candidates strongest first, with weaker ones behind a link.
- "Not mine" hides a candidate, with undo, and the Status page lists hidden devices.
- Scanners can be linked to a device on the Status page.
- Reconnect backoff with jitter, and rate-limited failure logging.

### Since phase 3

- Release mode for [ha-deploy](https://github.com/SDNick484/ha-deploy): `deploy/app.toml`,
  `deploy/build.sh` (a relocatable `venv --copies`), an init script that runs
  `python -m lanscape_atlas serve` from `/opt/lanscape-atlas/current`, `commit` in `/healthz`,
  an installer that steps aside for the code once ha-deploy has adopted the app, and the CI
  `release` job (`deploy/rehearse.sh`).
- Notifications to a webhook or an ntfy topic for new devices, and per-device
  online and offline alerts (opt-in).
- The installer renders `[notify]` from `NOTIFY_*` keys in `setup.env`, so a scripted
  install can turn notifications on without a hand edit to `config.toml`. The README shows
  a Home Assistant webhook automation that receives them.
- Live updates over server-sent events, so open pages refresh when something changes.
- Installable home screen app, and a light, dark or system theme switch.
- Keyboard access to placing devices on the plan and linking topology nodes.
- Forget a device from the page, the API or MCP.
- Pagination for devices and history, with the list cut point stated.
- Typed response models for every `/api/v1` route, with snapshot tests of the wire format.
- Vendored Swagger UI for the API docs, so no CDN is used.
- Security headers, a Host allowlist that stays on in token mode, and an Origin check on
  every unsafe route.
- Bounded and normalised user text, and JSON body size limits.
- Config validation for ranges, unknown keys and collector schedules.
- Backup and restore commands, and an installer that backs up, restores and rolls back a
  failed upgrade without stopping the service.
- Deep scans capped at two at a time across the process.
- Constraints file pinning the tested dependency versions.
- Expiry of never-curated devices, closed leases and stale services; change history pruned
  by `history_retention_days`; observations kept three days by default.
- Ingest run counts (created, updated, unattached, dropped) on the Status page.
- MCP and API parity: topology, links, rooms, Bluetooth and collector status tools; room
  rename, inbox and search routes.
- Presence grace follows the slowest presence collector, and no device is marked offline
  at startup before every collector has run once.
- A smaller observation table: the dedup index is over a 16-byte payload digest.
- `/healthz` for liveness and readiness, and Prometheus text metrics at `/metrics`
  (behind the token when one is set). The init script restarts an unhealthy service, and
  the installer's smoke test waits for `/healthz`.
- Inbox bulk actions: tick several devices (or select all) and mark them known or unwanted
  in one step, with one History entry and one Undo.
- Export of the filtered Devices list as CSV or JSON, with spreadsheet formulas in names
  defused in the CSV.
- Documentation: the Floor plan, Bluetooth and deployment manuals moved to `docs/`; new
  Upgrade and rollback, Security model and Troubleshooting sections in the README; stale
  claims fixed (`flush_s` in `config.example.toml`, the full list of secret environment
  variables, the router interval the installer writes).
- The device page shows the latest deep scan: running, finished with its open port count,
  or failed with the error. Before, a failed scan was only in the log. It is kept in
  memory, so a restart clears it.
- Internal: the service, the web pages and the floor plan scripts are split into modules,
  with one copy of the shared web helpers, geometry and search code.

### Fixed since phase 3

- Reconnect backoff no longer overflows, and scheduler misfire grace covers every job.
- A returning interface reopens its lease instead of adding a row.
- MAC-based device naming follows the live record set rather than the last resolve.
- The OUI vendor table reloads when `oui.csv` changes.
- Installer: a failed upgrade no longer leaves the service stopped, and it never follows
  links in the service user's data directory.
- Installer: the smoke test reads the paged `/api/v1/devices` response.
- Installer: installs `nmap-nselibs` and `nmap-scripts`. Without them every deep scan
  failed with "NSE: failed to initialize the script engine", and only the log said so.
- Internal errors are logged and answered with a generic 500 instead of a 404 or 422 that
  echoed an internal key.

### Phase 5: Z-Wave through Hubitat

- Z-Wave devices and their mesh routes, read from a Hubitat hub's local web server (read-only,
  no login): `[hubitat]` in `config.toml`, and `HUBITAT_URL` in `setup.env` for the installer.
  Hub login security must be off, and the hub's IP address (not a host name) lets the mesh link
  the hub node to the device that holds that lease.
- Each Z-Wave device is a device with a `hubitat:<id>` interface, with name and type from
  Hubitat (yours win), signal and route history kept `retention_days` (30), and ghost nodes
  listed on Status. Z-Wave devices never expire on their own.
- Inbox shows new Z-Wave devices with a Z-Wave tag and the Hubitat room, and a
  **Replaces <old name>** button swaps a new device onto the one that left the mesh, keeping its
  name, place, notes, and alert setting, with one Undo.
- Status maps each Hubitat room to a place; mapped rooms place their devices until you
  place them yourself.
- Topology gets a Network | Z-Wave tab pair, the device page a Z-Wave panel (route, signal,
  relays, 30-day sparkline, route changes), and the floor plan a Z-Wave layer toggle.
- `GET /api/v1/zwave/mesh`, `GET /api/v1/devices/{id}/zwave`, `GET /api/v1/hubitat/rooms`,
  `PUT /api/v1/hubitat/rooms/{id}/place`, and the MCP tool `get_zwave_mesh`.
- A failed or rejected poll (an empty or partial node list, or `enabled` or `healthy` false)
  writes nothing and freezes presence for Z-Wave-only devices, so a hub reboot sends no
  offline alerts. A device leaves the mesh after two successful polls without it.
- New Z-Wave devices send the usual `new_device` notice; the first poll is a baseline and
  announces nothing.
- `scripts/anonymize.py --hubitat DETAILS ROOMS --out-dir DIR` turns a real Hubitat capture
  into fixtures: device names to `Light N`, room names to `Room A`, ids renumbered from 101.
- Documentation: a Z-Wave (Hubitat) section in the README, a release-mode note for changing
  settings, and the `[hubitat]` configuration table.

### Maintenance and fixes after phase 5

- Floor plan uploads are read by the one Pillow decoder for their claimed format (PNG or JPEG),
  so a file of another format is refused without running any other decoder. The `pip-audit` job
  ignores CVE-2026-137940 (Pillow `ImageMath`, not used by the app) until a test sees the Pillow
  pin move.
- A Hubitat poll with an empty rooms list no longer unplaces Z-Wave devices: their places and
  room hints are kept, and one warning is logged until rooms return.
- Installer: an upgrade run from the installed checkout
  (`/opt/lanscape-atlas/src/deploy/setup-alpine.sh`) now continues with the setup script of the
  version it checked out, as a run from a copy always did. Before, the older script installed the
  newer code. The first upgrade to this version from the checkout still runs the older script.
- A scripted install, also under release mode, can change every documented setting. Those without
  a `setup.env` key go in the optional `/etc/lanscape-atlas/overrides.toml`, in the format of
  `config.toml` (`deploy/overrides.example.toml`). The installer has the new code load the
  settings before it stops the service, so a value the app refuses no longer causes downtime.
- The ASUS router collector runs on asusrouter 2.0 (it was held on 1.21). A client now counts as
  online when the router says so, even with no IP address or AiMesh node, so expect a few more
  online devices, mostly wired ones. A router that returns no client list at all is now a failed
  run on the Status page, not an empty network.
- The router's certificate can be pinned: `[router] tls_sha256` (`ROUTER_TLS_SHA256` in
  `setup.env`), read with the new `lanscape-atlas router-fingerprint`. With it set, the admin
  password is sent only to the router that presents that certificate. Without it nothing
  changes, except one warning at startup that the certificate is not checked.
