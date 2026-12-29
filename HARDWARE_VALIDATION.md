# Hardware validation

Much of lanscape-atlas was built against fakes. This checklist collects what has not been seen on
real equipment. Each claim has an ID, and each numbered step says how to check some of them in a
few minutes. Some steps then wait for a night, a week, or an event.

## What you need

- A running install, and a browser that reaches its pages.
- A root shell on the app host, for the steps that read its log or run its commands.
- The router's web page and Hubitat's pages, to compare with. A phone for the phone step.

Commands assume the scripted install. Under [release mode](README.md#release-mode) the program is
under `/opt/lanscape-atlas/current/venv`.

## Rules

- **No step changes a hub, router, or Home Assistant setting.** On their pages, only read. No step
  asks you to craft a request to the hub or the router. Some steps change Atlas's own data or
  settings, switch a device off, or restart something, and say so.
- **Results use placeholders only.** This repository is public. Write `device A`,
  `192.0.2.10`, `00:00:5e:00:53:01`, or `Room A`, never a real name, address, or fingerprint,
  and paste no screenshots or log lines that hold them. See the
  [privacy rules](README.md#privacy-rules-for-contributors).
- A contradicted claim gets its own issue. Do not fix it while running the checklist.

## Assumptions

Status is `fixture-only` (not seen on real equipment), `confirmed` (the repository or a pull
request records a real observation), or `contradicted` (a real observation says otherwise).
After a step, update the status here and fill in its Result line.

Step numbers are permanent. A new step takes the next number, and none is reused or reordered.

| ID | Claim | Where the code relies on it | Status | Step |
|---|---|---|---|---|
| H-RTR-LIST | The router's firmware answers the `get_clientlist` hook, so a successful run is never an empty network | `src/lanscape_atlas/collectors/asusrouter.py` `AsusRouterCollector.collect` | fixture-only | 1 |
| H-RTR-ONLINE | The router's `isOnline` flag alone gives the clients that are really online, so the count matches the router's | `src/lanscape_atlas/collectors/asusrouter.py` `AsusRouterCollector.collect` | fixture-only | 1 |
| H-RTR-FIELDS | Each client's name and address are read correctly from the firmware's values | `src/lanscape_atlas/collectors/asusrouter.py` `client_to_observation` | fixture-only | 2 |
| H-RTR-BAND | Each wireless client's band is read correctly, including a client with several links | `src/lanscape_atlas/collectors/asusrouter.py` `client_to_observation` `_best_link` | fixture-only | 2 |
| H-RTR-NODE | Each client is put on the AiMesh node it is attached to, or on the main router | `src/lanscape_atlas/collectors/asusrouter.py` `client_to_observation`; `src/lanscape_atlas/ingest/ingestor.py` `Ingestor._apply_attrs` | fixture-only | 2 |
| H-RTR-SESSION | The collector logs out after each poll, so it does not keep the router's one admin session | `src/lanscape_atlas/collectors/asusrouter.py` `AsusRouterCollector.collect` | fixture-only | 3 |
| H-TLS-PRINT | `router-fingerprint` prints the SHA-256 fingerprint of the certificate a browser shows for the router | `src/lanscape_atlas/collectors/asusrouter.py` `async_fetch_fingerprint`; `src/lanscape_atlas/cli.py` `router_fingerprint` | fixture-only | 4 |
| H-HUB-ACCESS | With hub security off, both pages the collector reads answer 200 with JSON and no redirect | `src/lanscape_atlas/collectors/hubitat.py` `HubitatCollector._get_json` | fixture-only | 5 |
| H-HUB-TIME | Both reads finish well inside the 15 s timeout, and a 120 s interval suits the hub | `src/lanscape_atlas/collectors/hubitat.py` `HubitatCollector.collect` | fixture-only | 5 |
| H-ZW-SHAPE | The hub's fields (route, signal, errors, neighbors, last heard) have the shape the parser expects on firmware 2.5.3 | `src/lanscape_atlas/zwave/parse.py` `parse_details` `parse_route` `parse_rssi` `parse_last_time` | fixture-only | 6 |
| H-ZW-OK | A working node reports `nodeState` exactly `OK` | `src/lanscape_atlas/ingest/zwave.py` `OK_STATE` | confirmed | 6 |
| H-ZW-CTRL | The hub's own controller (node 1) is not listed as a node without a device, which Atlas would store as a ghost | `src/lanscape_atlas/ingest/zwave.py` `_replace_ghosts` | fixture-only | 6 |
| H-ZW-ROOMKEY | Every device in a room's children has a key that starts `DEV-` (or has no key) | `src/lanscape_atlas/zwave/parse.py` `parse_rooms` | fixture-only | 7 |
| H-ZW-NOROOM | A device with no Hubitat room is left out of the rooms list, or listed where it stays unplaced | `src/lanscape_atlas/zwave/parse.py` `parse_rooms`; `src/lanscape_atlas/ingest/zwave.py` `apply_placement` | fixture-only | 7 |
| H-MESH-LAYOUT | The layered layout of the Z-Wave tab stays readable with a large mesh (tens of nodes, several repeater layers) | `src/lanscape_atlas/web/static/topology.js` `zwLayout` | fixture-only | 8 |
| H-MESH-WEAK | A weak mark of -15 dB (or any packet error, or 3 hops) picks out the hops that are really weak | `src/lanscape_atlas/service/zwave_queries.py` `is_weak` `WEAK_RSSI_DB` `WEAK_HOPS` | fixture-only | 8 |
| H-MESH-PLAN | Routes drawn on a real floor plan stay readable, including long meshes and overlapping weak hops | `src/lanscape_atlas/web/static/floorplan-zwave.js` `draw` | fixture-only | 8 |
| H-MESH-HUB | The hub node is linked to the hub's Atlas device by the IPv4 address in `[hubitat] url` | `src/lanscape_atlas/service/zwave_queries.py` `zwave_mesh` `_hub_device` | fixture-only | 8 |
| H-ZW-HISTORY | The 30-day signal line and route change list stay readable with a long real history | `src/lanscape_atlas/web/devices.py` `_sparkline`; `src/lanscape_atlas/service/zwave_queries.py` `device_zwave` | fixture-only | 9 |
| H-UI-PHONE | The mesh views, the floor plan's touch gestures, the Inbox bulk toolbar, and the Home Screen icon work on a phone | `src/lanscape_atlas/web/static/floorplan-view.js` `zoomTo` `onTouchMove`; `src/lanscape_atlas/web/templates/base.html` | fixture-only | 10 |
| H-UI-BROWSERS | The pages work in browsers other than Chromium, on a Mac keyboard, and with a screen reader | `src/lanscape_atlas/web/static/atlas-live.js` `connect`; `src/lanscape_atlas/web/static/floorplan-draw.js` | fixture-only | 11 |
| H-NET-ARP | `arp-scan` and `nmap` work as the service user with ambient capabilities in the unprivileged container | `deploy/openrc/lanscape-atlas` `capabilities`; `src/lanscape_atlas/collectors/arp.py` `ArpCollector.collect`; `src/lanscape_atlas/collectors/nmap.py` `NmapLightCollector.collect` | fixture-only | 12 |
| H-NET-DISCOVERY | mDNS and SSDP find real devices on the LAN | `src/lanscape_atlas/collectors/mdns.py` `MdnsCollector.collect`; `src/lanscape_atlas/collectors/ssdp.py` `SsdpCollector.collect` | fixture-only | 12 |
| H-NET-GRACE | Devices that are always on do not flap offline between real scans | `src/lanscape_atlas/presence.py` `presence_timing` | fixture-only | 13 |
| H-NET-LEASE | Range extenders and proxy ARP do not pile up IP leases or pin an address on the wrong device | `src/lanscape_atlas/ingest/ingestor.py` `Ingestor._touch_lease` `Ingestor._match_ip` | fixture-only | 13 |
| H-DATA-PERF | Pages, `/metrics`, and database writes stay quick on the real database | `src/lanscape_atlas/web/health.py` `build_metrics`; `src/lanscape_atlas/scheduler.py` `run_blocking` | fixture-only | 14 |
| H-DATA-PRUNE | The nightly prune finishes on real data, and forgets only devices nobody curated | `src/lanscape_atlas/scheduler.py` `_prune_job`; `src/lanscape_atlas/service/core.py` `expire_uncurated_devices` `prune_observations` | fixture-only | 14 |
| H-HC-QUIET | The health check runs as root on the real host and does not restart a healthy service | `deploy/openrc/lanscape-atlas` `healthcheck` | fixture-only | 15 |
| H-HOST-JOBS | The weekly `update-oui` job and daily log rotation work against the real download and the running service | `deploy/setup-alpine.sh` `install_oui_job` `install_service_files`; `deploy/logrotate/lanscape-atlas` | fixture-only | 15 |
| H-HOST-INSTALL | The installer reads the real `setup.env`, `overrides.toml`, and `config.toml` without finding a surprise | `deploy/setup-alpine.sh` `render_config` `render_candidate` | fixture-only | 16 |
| H-HOST-BACKUP | Backups work on the real data and are owned by the service user, and the installer can name one to roll back to | `src/lanscape_atlas/backup.py` `create_backup`; `deploy/setup-alpine.sh` `backup_db` `restore_data` | fixture-only | 16 |
| H-NOTIFY-RENDER | `NOTIFY_*` keys in `setup.env` render `[notify]` on the real install | `deploy/setup-alpine.sh` `render_config`; `src/lanscape_atlas/notify.py` `Notifier` | fixture-only | 17 |
| H-LIVE-PROXY | `/events` passes a real reverse proxy unbuffered and survives idle time, and the pages work behind it | `src/lanscape_atlas/web/events_stream.py` `events` `HEARTBEAT_S`; `src/lanscape_atlas/web/app.py` `SecurityHeadersMiddleware` `HostAllowlistMiddleware` | fixture-only | 18 |
| H-BLE-LIVE | Find places a real remote or phone in the right room from real Home Assistant adverts | `src/lanscape_atlas/collectors/bluetooth_ha.py` `_connect_once`; `src/lanscape_atlas/bluetooth/runtime.py` `BluetoothRuntime.flush` | fixture-only | 19 |
| H-MCP-CLIENT | A real MCP client accepts Atlas's tool schemas and can call them | `src/lanscape_atlas/mcp_server.py` `build_mcp` | fixture-only | 20 |
| H-NOTIFY-DELIVER | A notification reaches its real target and arrives on your phone | `src/lanscape_atlas/notify.py` `Notifier._deliver` `build_notice` | fixture-only | 21 |
| H-RTR-WIRED | A wired client is labelled wired even when the firmware sends `isWL` as the number `0` and has no database entry for it | `src/lanscape_atlas/collectors/asusrouter.py` `client_to_observation`; `src/lanscape_atlas/ingest/ingestor.py` `Ingestor._upsert_interface` | fixture-only | 21 |
| H-ZW-FAILED | A node that has really failed reports a state other than `OK`, is shown as Hubitat reports it, and goes offline | `src/lanscape_atlas/ingest/zwave.py` `OK_STATE` `_upsert_interface`; `src/lanscape_atlas/web/devices.py` `_state_label` | fixture-only | 22 |
| H-TLS-PIN | With the fingerprint pinned, the collector's TLS session works with the router's TLS stack | `src/lanscape_atlas/collectors/asusrouter.py` `_new_session` `AsusRouterCollector.collect` | fixture-only | 23 |
| H-LIVE-STOP | Stopping the service with a page open takes about three seconds | `src/lanscape_atlas/cli.py` `GRACEFUL_SHUTDOWN_S`; `src/lanscape_atlas/web/events_stream.py` `_EventStream` | fixture-only | 24 |
| H-LIVE-RECONNECT | An open page reconnects after the stream drops and refreshes itself | `src/lanscape_atlas/web/static/atlas-live.js` `connect` | fixture-only | 24 |
| H-HC-RESTART | `supervise-daemon` restarts the service after `unhealthy()` returns 1 | `deploy/openrc/lanscape-atlas` `healthcheck` `unhealthy` | fixture-only | 25 |
| H-HC-RESPAWN | A crashed service is started again, and `zap` plus `start` recovers it after `crashed` | `deploy/openrc/lanscape-atlas` `respawn_delay` `respawn_max` `respawn_period` | fixture-only | 26 |
| H-HOST-BOOT | After a reboot of the app container the service starts with its capabilities | `deploy/openrc/lanscape-atlas` `depend` `start_pre` `capabilities` | fixture-only | 27 |
| H-ZW-RESTART | Whatever the two pages return while the hub starts, the poll fails or is ignored: nothing goes offline, leaves the mesh, or is unplaced | `src/lanscape_atlas/zwave/parse.py` `parse_details` `parse_rooms`; `src/lanscape_atlas/ingest/zwave.py` `_check_trusted` `_rooms_missing`; `src/lanscape_atlas/ingest/ingestor.py` `Ingestor.set_zwave_frozen` | fixture-only | 28 |
| H-ZW-BACKOFF | The backoff after failed polls (doubling, up to an hour) delays recovery by only a few minutes after a normal hub restart | `src/lanscape_atlas/scheduler.py` `next_delay` `BACKOFF_CAP_S` `CollectorRunner.run_if_due` | fixture-only | 28 |
| H-ZW-ROUTE | While Hubitat builds a route after an inclusion, `route` is empty or absent, not some other text | `src/lanscape_atlas/zwave/parse.py` `parse_route` | fixture-only | 29 |
| H-ZW-FIRSTPOLL | A freshly included node is `OK` on its first poll | `src/lanscape_atlas/ingest/zwave.py` `_upsert_interface` | fixture-only | 29 |
| H-NOTIFY-ZWAVE | The room and device names in a real Z-Wave notice read well | `src/lanscape_atlas/service/zwave_queries.py` `notice_detail`; `src/lanscape_atlas/notify.py` `build_notice` | fixture-only | 29 |
| H-ZW-ID | A re-included device gets a new Hubitat device id, so the Inbox can offer "Replaces" for a device of the same name | `src/lanscape_atlas/ingest/zwave.py` `address`; `src/lanscape_atlas/service/zwave_queries.py` `replacement_candidates` | fixture-only | 30 |
| H-HUB-AUTH | With hub security on, the hub answers 401, 403, or a redirect, and the collector fails with that status and nothing is lost | `src/lanscape_atlas/collectors/hubitat.py` `HubitatCollector._get_json` `_AUTH_HINT` | fixture-only | 31 |
| H-TLS-FIRMWARE | A router firmware update can change the certificate, and Atlas then says so and sends nothing | `src/lanscape_atlas/collectors/asusrouter.py` `PIN_MISMATCH` `_is_pin_mismatch` | fixture-only | 32 |
| H-BLE-RESTART | After a real Home Assistant restart Atlas reconnects, and replayed adverts do not count as fresh sightings | `src/lanscape_atlas/collectors/bluetooth_ha.py` `_run` `_reconnect_delay`; `src/lanscape_atlas/bluetooth/runtime.py` `BluetoothRuntime._seed_flushed` | fixture-only | 33 |
| H-NOTIFY-QUIET | Quiet hours follow the host's local time on Alpine | `src/lanscape_atlas/notify.py` `in_quiet_hours` `Notifier._local` | fixture-only | 34 |
| H-METRICS-SCRAPE | A real Prometheus server can scrape `/metrics`, with the token when one is set | `src/lanscape_atlas/web/health.py` `build_metrics`; `src/lanscape_atlas/web/app.py` `BearerAuthMiddleware` | fixture-only | 35 |
| H-HOST-RESTORE | A rollback restores the real data and the matching code | `deploy/setup-alpine.sh` `restore_data` | fixture-only | 36 |

## Steps

Do them in order. Steps of kind `run now` come first and only need the running install.
`needs a physical action` steps follow, the ones that restart something after the others.
`deferred` steps wait for an event you would not cause just for this list.

### Step 1: Router client list and count

- **Checks:** H-RTR-LIST, H-RTR-ONLINE
- **Kind:** run now
- **Do:** On the Status page, check that the running commit has the asusrouter 2.x port (pull request #167). Find the `asusrouter` row under Collectors and under Last ingest run, and add Created and Updated. At the same time, read the client count on the router's own Network Map page. Atlas counts devices, so two interfaces claimed onto one device count once.
- **Confirms:** The row is `ok`, the sum is above zero, and it is within a few clients of the router's count. Any difference is explained by claimed interfaces or by the router's own nodes.
- **Contradicts:** The run fails with "no client list"; or it is `ok` with a sum of zero (the database hook alone was answered); or Atlas has clearly fewer clients than the router. Unattached or Dropped above zero is also worth writing down.
- **Result:**

### Step 2: Router fields for four devices

- **Checks:** H-RTR-FIELDS, H-RTR-BAND, H-RTR-NODE
- **Kind:** run now
- **Do:** Pick one wired device, one on 2.4 GHz, one on 5 GHz, and one attached to an AiMesh node (add one on 6 GHz if you have it). For each, open its device page and compare the hints, the IPv4 lease, and the AP / band column under Interfaces with the router's own client list. Atlas keeps the last band it saw, so use devices that have not moved between bands just now.
- **Confirms:** Name, address, band, and node match the router for all of them.
- **Contradicts:** Any of the four differs. Write down which field, with placeholders.
- **Result:**

### Step 3: Router admin session

- **Checks:** H-RTR-SESSION
- **Kind:** run now
- **Do:** Just after a poll (see Last OK), sign in to the router's web page as you normally do. A later poll may sign you out: sign in again. Then sign out, and look at the Status page after two more polls (ten minutes at the scripted install's 300 s interval).
- **Confirms:** You can sign in right after a poll and stay signed in until the next one at least, and `asusrouter` is `ok` after you sign out.
- **Contradicts:** The router says someone else is signed in although no poll is running, or `asusrouter` keeps failing after you have signed out.
- **Result:**

### Step 4: Router certificate fingerprint

- **Checks:** H-TLS-PRINT
- **Kind:** run now
- **Do:** On the app host run `su -s /bin/sh lanscape -c '/opt/lanscape-atlas/venv/bin/python -m lanscape_atlas router-fingerprint'` (release mode: `/opt/lanscape-atlas/current/venv/bin/python`). It makes a TLS handshake only. Open the router's page in a browser and read the certificate's SHA-256 fingerprint. Do not record either value here.
- **Confirms:** The two are the same.
- **Contradicts:** The command fails, or the values differ. If they differ, do not pin, and find out what answers at the router's address.
- **Result:**

### Step 5: Hubitat polls succeed, and how long they take

- **Checks:** H-HUB-ACCESS, H-HUB-TIME
- **Kind:** run now
- **Do:** On the Status page read the `hubitat` row. For the duration, read `lanscape_atlas_collector_last_duration_seconds{collector="hubitat"}` from Atlas's `/metrics` (with your `api_token` if one is set) a few times over a day. It covers the reads and the database write together.
- **Confirms:** The row is `ok` with no recent failures, and every duration is a few seconds at most.
- **Contradicts:** The last error names an HTTP status, "is not JSON", or "timed out", or a duration comes near 15 s.
- **Result:**

### Step 6: Z-Wave values against the hub's own page

- **Checks:** H-ZW-SHAPE, H-ZW-OK, H-ZW-CTRL
- **Kind:** run now
- **Do:** Open Hubitat's Z-Wave details page and only read it. Pick a node wired straight to the hub and one that routes through a repeater, and compare each with the Z-Wave panel on its Atlas device page. Then look for a Z-Wave ghosts table on Atlas's Status page.
- **Confirms:** Route, speed, signal, packet errors, neighbor count, route changes, and last heard match. Working nodes show "In the mesh". Node 1 is not among the ghosts, and every ghost listed is also a ghost in Hubitat.
- **Contradicts:** A value Hubitat shows is "unknown" or different in Atlas, a working node shows "Failed (Hubitat: ...)", or node 1 appears as a ghost.
- **Result:**

### Step 7: Hubitat rooms

- **Checks:** H-ZW-ROOMKEY, H-ZW-NOROOM
- **Kind:** run now
- **Do:** Compare the Hubitat rooms table on the Status page with Hubitat's Rooms page. For each room, open one device's Atlas page: its Z-Wave panel names a driver, and its Z-Wave interface has a `hubitat_room_id` hint. If a Z-Wave device already has no room in Hubitat, open its page too. Do not move a device out of a room for this.
- **Confirms:** Atlas lists the same rooms (none invented), each sampled device has a driver and a room, and a device with no room has no room hint and no place set by Atlas. Write "no such device" if every device has a room.
- **Contradicts:** A room is missing or extra, a device that is in a room has no driver or room hint, or a device with no room is put somewhere.
- **Result:**

### Step 8: Mesh views

- **Checks:** H-MESH-LAYOUT, H-MESH-WEAK, H-MESH-PLAN, H-MESH-HUB
- **Kind:** run now
- **Do:** Open Topology, Z-Wave tab, and then Floor plan with the Z-Wave layer on. Write down the number of nodes and of layers. Compare the amber hops with the devices you know to be slow or unreliable. Select the hub node.
- **Confirms:** You can follow each route on both views, the weak hops are the ones you would expect, and the hub node carries the name of the hub's device and leads to it (give that device a name in Atlas first, or it still reads "Hubitat hub").
- **Contradicts:** Nodes or labels overlap too much to follow, many good hops are amber or bad ones are not, or the hub node is unlinked although the hub is on the Devices page. A mesh of fewer than about twenty nodes does not settle the large-mesh claim: say so in the result.
- **Result:**

### Step 9: Z-Wave history

- **Checks:** H-ZW-HISTORY
- **Kind:** run now
- **Do:** After at least a week of polls, open the device page of a node that routes through a repeater, and of one with a weak signal.
- **Confirms:** The sparkline reads as a line with a sensible range, and the route changes are a short, plausible list.
- **Contradicts:** The line is unreadable, or the list is so long or noisy that it says nothing.
- **Result:**

### Step 10: On a phone

- **Checks:** H-UI-PHONE
- **Kind:** run now
- **Do:** On your phone, open Topology (both tabs), pinch and pan the floor plan without entering an edit mode, open the Inbox and look at the bulk toolbar, and add Atlas to the Home Screen (over plain HTTP, Android may offer only a shortcut).
- **Confirms:** Everything is usable by touch, the page still scrolls at zoom 1, and the icon appears.
- **Contradicts:** A view cannot be read or operated, gestures fight each other, or there is no icon. Name the phone's browser.
- **Result:**

### Step 11: Other browsers

- **Checks:** H-UI-BROWSERS
- **Kind:** run now
- **Do:** Open Devices, Topology, Floor plan, and Status in Firefox and in Safari, with the console open. On a Mac, make one edit in Draw mode, press Cmd+Z, and leave without saving. If you use a screen reader, pick a device type in the Inbox.
- **Confirms:** No console errors, the pages update as in Chromium, Cmd+Z undoes, and changes are announced. Write down what you could not try.
- **Contradicts:** An error, a page that does not update, Cmd+Z doing something else, or silence from the screen reader.
- **Result:**

### Step 12: LAN collectors

- **Checks:** H-NET-ARP, H-NET-DISCOVERY
- **Kind:** run now
- **Do:** On the Status page read the `arp`, `nmap_light` (after one night), `mdns`, and `ssdp` rows and their last ingest runs. Look at the Services list of a media player or printer. Optionally run a deep scan from the device page of an ordinary device, not the router or the hub.
- **Confirms:** All four are `ok`, their runs create or update devices, and names or services appear that only mDNS or SSDP would know.
- **Contradicts:** A row fails (a permission or capability error names `arp-scan` or `nmap`), or mDNS or SSDP never finds anything on a network that has such devices.
- **Result:**

### Step 13: Presence and IP history

- **Checks:** H-NET-GRACE, H-NET-LEASE
- **Kind:** run now
- **Do:** Over a day, filter Devices by Online: offline a few times. Open the device pages of two things behind a range extender (if you have one) and read IP history.
- **Confirms:** Nothing that was on the whole time shows as offline, and each IP history is short and belongs to that device.
- **Contradicts:** An always-on device appears offline now and then, IP history reads "newest 50 of" a large number, or a name lands on the wrong device.
- **Result:**

### Step 14: The real database

- **Checks:** H-DATA-PERF, H-DATA-PRUNE
- **Kind:** run now
- **Do:** Open Devices (sort by a few columns), History, and one device page, and time them roughly. Run `grep -E 'pruned|forgot|locked' /var/log/lanscape-atlas.log` on the app host. If devices were forgotten, find them in History.
- **Confirms:** Each page is there within a couple of seconds, there are "pruned" lines from the last nights and no "database is locked", and nothing you cared about was forgotten.
- **Contradicts:** A slow page, a "prune failed" or "locked" line, or a forgotten device you had named or placed.
- **Result:**

### Step 15: Health check and host jobs

- **Checks:** H-HC-QUIET, H-HOST-JOBS
- **Kind:** run now
- **Do:** On an install that has run for over a week: `rc-service lanscape-atlas status`, `grep 'Started server process' /var/log/lanscape-atlas.log`, `ls -l /var/lib/lanscape-atlas/oui.csv /var/log/lanscape-atlas.log*`.
- **Confirms:** The service is started, the log shows no starts you did not cause (upgrades, restarts, reboots), `oui.csv` is less than about a week old, a rotated log exists, and the current log is still being written.
- **Contradicts:** Starts for no reason, an old `oui.csv` or "update-oui failed" in the log, or no rotation, or a current log that has stopped growing.
- **Result:**

### Step 16: Installer dry run and backup

- **Checks:** H-HOST-INSTALL, H-HOST-BACKUP
- **Kind:** run now
- **Do:** As root, with the setup script (`/opt/lanscape-atlas/src/deploy/setup-alpine.sh`, or your copy of it): `sh setup-alpine.sh --dry-run`, then the same with `--restore --dry-run` (release mode refuses `--restore`: note that). Make one backup: `su -s /bin/sh lanscape -c '/opt/lanscape-atlas/venv/bin/python -m lanscape_atlas backup --keep 0'` (release mode: the `current` venv), and `ls -l /var/lib/lanscape-atlas/backups`.
- **Confirms:** Both dry runs finish, the first says `config.toml` renders and validates and names no hand edit that would be lost, the rollback names a backup and a commit (if an upgrade has made one), and the new archive is owned by `lanscape` with mode 0600.
- **Contradicts:** A dry run stops or names settings you did not expect, or the backup fails or has the wrong owner.
- **Result:**

### Step 17: Notifications are configured

- **Checks:** H-NOTIFY-RENDER
- **Kind:** run now
- **Do:** If you set `NOTIFY_URL`, open the Status page and find the Notifications table. If you have not, leave the result empty.
- **Confirms:** The table is there and its target is the scheme and host of your URL.
- **Contradicts:** No table although `setup.env` has `NOTIFY_URL` and the installer has run since.
- **Result:**

### Step 18: Live updates through the reverse proxy

- **Checks:** H-LIVE-PROXY
- **Kind:** run now
- **Do:** Skip if you reach Atlas directly. Through the proxy, open Devices in two tabs with the browser's developer tools on one. Rename a device in the other (this changes Atlas's own data; rename it back), wait ten minutes, and do it again.
- **Confirms:** The first tab updates within a few seconds both times, `/events` stays open, and the console shows no policy (CSP), 403, or 421 errors.
- **Contradicts:** The update arrives only with the 60 second reload, the stream keeps reconnecting, or a request is refused.
- **Result:**

### Step 19: Bluetooth Find

- **Checks:** H-BLE-LIVE
- **Kind:** run now
- **Do:** Skip if `[home_assistant]` is not configured. Check the `bluetooth` row and the scanners table on the Status page, then use Find for a remote or phone whose room you know.
- **Confirms:** The row is `ok`, your proxies are listed, and the strongest candidate's room is right.
- **Contradicts:** The row fails, scanners are missing, or the room is regularly wrong.
- **Result:**

### Step 20: MCP client

- **Checks:** H-MCP-CLIENT
- **Kind:** run now
- **Do:** From Claude Code connected to Atlas's `/mcp`, ask it to list the devices, describe the Z-Wave mesh, and say where a remote was last heard. These are read-only questions.
- **Confirms:** The tools load without schema warnings and the answers match the pages.
- **Contradicts:** A tool is missing or refused by the client, or a call errors.
- **Result:**

### Step 21: A new wired device joins

- **Checks:** H-RTR-WIRED, H-NOTIFY-DELIVER
- **Kind:** needs a physical action
- **Do:** Plug in a wired device that Atlas has never seen (an old computer or adapter is ideal). It must be new: Atlas does not change the kind of an interface it already labelled. Wait for two polls. Then open its device page and the Status page. If notifications are not configured, record only the first half.
- **Confirms:** Its interface kind is `ethernet`, and one new-device notification arrives, counted under Sent.
- **Contradicts:** The kind is `wifi` (or it has a band), or nothing arrives, or Failed goes up. A new interface that stays `unknown` means the router did not report it: write that down.
- **Result:**

### Step 22: A failed Z-Wave node

- **Checks:** H-ZW-FAILED
- **Kind:** needs a physical action
- **Do:** Cut mains power to one non-essential switch or plug (never anything safety related) and leave it off for an hour. Use it from a dashboard once if you like, so the hub notices. Watch its Atlas device page, then restore power and watch it recover.
- **Confirms:** Atlas shows "Failed (Hubitat: <state>)" and the device goes offline, then returns. Write down the state's exact word.
- **Contradicts:** Hubitat marks it failed and Atlas still shows "In the mesh", or Hubitat never changes its state (record that too: Atlas then keeps it online).
- **Result:**

### Step 23: Pin the router's certificate

- **Checks:** H-TLS-PIN
- **Kind:** needs a physical action
- **Do:** This changes Atlas's own setting only. Nothing on the router changes. After step 4 matched, put the value in `/etc/lanscape-atlas/setup.env` as `ROUTER_TLS_SHA256=...` and run the installer as root, which restarts Atlas. Check the Status page after the next poll. To undo, remove the line and run it again.
- **Confirms:** `asusrouter` succeeds with the same counts as before, and the startup warning about an unchecked certificate is gone.
- **Contradicts:** The run fails, with "does not match the pinned one" or a TLS error.
- **Result:**

### Step 24: Restart with a page open

- **Checks:** H-LIVE-STOP, H-LIVE-RECONNECT
- **Kind:** needs a physical action
- **Do:** With the Devices page open, run `time rc-service lanscape-atlas stop`, wait half a minute, and `rc-service lanscape-atlas start`. Do not reload the page.
- **Confirms:** The stop takes a few seconds, the log has one "Cancel 1 running task(s)" line per open page and no traceback for it, and the page refreshes by itself soon after the start.
- **Contradicts:** The stop hangs or has to be forced, or the page stays stale until you reload it.
- **Result:**

### Step 25: A hung service is restarted

- **Checks:** H-HC-RESTART
- **Kind:** needs a physical action
- **Do:** Note the PID from `pgrep -f '^/opt/lanscape-atlas.*lanscape_atlas serve'`, then `kill -STOP` it and wait five minutes. A rehearsal in a container (pull request #114) saw no restart and could not tell why. Afterwards, if that PID is still there, `kill -CONT` it and watch what happens.
- **Confirms:** Within a few minutes a new PID answers, without your help, and the log has a new "Started server process" line.
- **Contradicts:** The stopped process is still there after five minutes. Record whether it was replaced after `kill -CONT`.
- **Result:**

### Step 26: A crashed service comes back

- **Checks:** H-HC-RESPAWN
- **Kind:** needs a physical action
- **Do:** `kill -9` the PID found as in the step above and wait a minute. Optionally repeat until `rc-service lanscape-atlas status` says `crashed` (six times within five minutes), then `rc-service lanscape-atlas zap` and `start`.
- **Confirms:** A new process serves after about 5 s each time, and `zap` plus `start` brings back a crashed service.
- **Contradicts:** It stays down after one kill, restarts forever, or cannot be started after `zap`.
- **Result:**

### Step 27: Reboot the app container

- **Checks:** H-HOST-BOOT
- **Kind:** needs a physical action
- **Do:** Reboot the container that runs Atlas. Then look at the Status page.
- **Confirms:** Atlas answers without help, and the `arp` collector succeeds.
- **Contradicts:** The service is down, or `arp` fails for lack of permission.
- **Result:**

### Step 28: Hub restart

- **Checks:** H-ZW-RESTART, H-ZW-BACKOFF
- **Kind:** needs a physical action
- **Do:** Restart the hub from its own menu, or use a restart that happens anyway (a firmware update). Note when it went down and when it answered again. Every few minutes, copy the `hubitat` row's last error and next run from the Status page, and afterwards read the `hubitat` lines in the log.
- **Confirms:** Only failed polls (or one "lists no Hubitat rooms" warning) while it starts, no Z-Wave device goes offline or moves, no offline notices, and the first success comes within about ten minutes of the hub being back.
- **Contradicts:** Devices go offline, become ghosts, show "Left the mesh", or lose their place, or recovery takes much longer. Write down the errors seen, in order.
- **Result:**

### Step 29: The next device you add

- **Checks:** H-ZW-ROUTE, H-ZW-FIRSTPOLL, H-NOTIFY-ZWAVE
- **Kind:** deferred
- **Do:** Wait until you add a Z-Wave device for your own reasons. Within its first minutes, open its Atlas page and the Status page, and read the notification.
- **Confirms:** The route is "unknown" or a sensible path (never garbled), the state is "In the mesh", and the notice names the device and its room.
- **Contradicts:** A nonsense route, a failed state at first, or a notice that shows something odd such as a driver's internal name.
- **Result:**

### Step 30: The next device you replace

- **Checks:** H-ZW-ID
- **Kind:** deferred
- **Do:** When a switch really needs replacing, follow the README's replace steps and give the new one the same name in Hubitat.
- **Confirms:** The old device leaves the mesh after two polls, the new one appears in the Inbox with "Replaces", and the button keeps the old place and history.
- **Contradicts:** No button, the old device silently takes the new node, or the merge is refused.
- **Result:**

### Step 31: Hub security, if you ever turn it on

- **Checks:** H-HUB-AUTH
- **Kind:** deferred
- **Do:** Do not turn hub security on for this. If you do it for your own reasons, read the `hubitat` row on the Status page.
- **Confirms:** The error reads `HTTP 401`, `403`, or `302`, and Z-Wave devices keep their state.
- **Contradicts:** Some other error, or a success.
- **Result:**

### Step 32: The next router firmware update

- **Checks:** H-TLS-FIRMWARE
- **Kind:** deferred
- **Do:** Only if pinned. After a firmware update that happens anyway, read the `asusrouter` row.
- **Confirms:** Either it still succeeds (the certificate was kept), or it says the certificate does not match. Record which.
- **Contradicts:** A different, unhelpful error for a changed certificate.
- **Result:**

### Step 33: The next Home Assistant restart

- **Checks:** H-BLE-RESTART
- **Kind:** deferred
- **Do:** Before an update or restart you were going to do anyway, note the last-heard time of a Bluetooth device that is switched off or away. Afterwards, check it, the Status page, and the log.
- **Confirms:** The `bluetooth` row recovers within a few minutes, the log has no flood of warnings, and the absent device's last-heard time has not moved.
- **Contradicts:** It stays failed, floods the log, or the absent device shows as just heard.
- **Result:**

### Step 34: A notice during quiet hours

- **Checks:** H-NOTIFY-QUIET
- **Kind:** deferred
- **Do:** Only if `quiet_hours` is set. The next time something that would notify happens inside the window, read the Notifications table.
- **Confirms:** Quiet hours goes up by one and nothing reaches your phone.
- **Contradicts:** A notice arrives inside the window, or one outside it is counted as quiet.
- **Result:**

### Step 35: Prometheus, if you add it

- **Checks:** H-METRICS-SCRAPE
- **Kind:** deferred
- **Do:** Only if you run Prometheus and add Atlas to it.
- **Confirms:** The target is up and the `lanscape_atlas_` series appear.
- **Contradicts:** A scrape error (unauthorized, 421, or a parse error).
- **Result:**

### Step 36: The next rollback or move

- **Checks:** H-HOST-RESTORE
- **Kind:** deferred
- **Do:** Only when you have to roll back anyway: `setup-alpine.sh --restore` (release mode rolls back through ha-deploy instead).
- **Confirms:** The old version serves with the data of the backup, and the replaced data is kept aside.
- **Contradicts:** It stops half way, the service stays down, or data is missing.
- **Result:**
