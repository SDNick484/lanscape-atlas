# lanscape-atlas

A self-hosted home network inventory and mapping tool. It discovers the devices on
your LAN, ties MAC, IPv4 and hostname together, records which services each device
runs, and lets you (or Claude, over MCP) give every device a durable identity: a
name, type, icon and place that survives DHCP churn and routers that forget
hostnames.

![Devices list](docs/screenshots/devices.png)
![Topology view](docs/screenshots/topology.png)
![Floor plan with walls, furniture and areas](docs/screenshots/floorplan.png)

The screenshots show a generated "fake house" dataset in documentation address
ranges, not a real network.

## Features

- **Discovery** with five collectors: ASUS router client list (`asusrouter`),
  `arp-scan`, mDNS, SSDP, and a nightly light `nmap` scan. A deep `nmap -sV` scan
  runs on demand for a single device. Devices with `scan_policy=never` are skipped.
  At most two deep scans run at once across all devices; a request over that is
  refused (not queued) until one finishes.
- **Stable identity**: names, types, icons, places, owners, notes and trust level,
  each with provenance ("set by user / claude / collector") and precedence
  user > claude > collector.
- **Inbox** for never-seen devices and unclaimed random-MAC interfaces, with quick
  actions to name, type, claim, mark known/unwanted, or forget a device (see
  [Forgetting a device](#forgetting-a-device)). Tick several devices (or *Select all*) and
  use *Mark known* or *Mark unwanted* to act on them at once: up to 500 per click, one
  History entry, one Undo. A claim finds its target device with a search field (name,
  IPv4 or MAC, ranked as in the Topology search) instead of a long list. Both work without
  JavaScript: *Select all* is then a link, and the search shows the matches as buttons.
  `GET /api/v1/inbox` lists the same devices.
- **Export** of the Devices list: the links under the filters download the current filter
  and sort as CSV or JSON (`/devices/export.csv`, `/devices/export.json`). Every match is
  included, not just the visible page. Spreadsheet formulas in names are defused with a leading
  apostrophe in the CSV.
- **Topology** view: router, mesh nodes, switches, devices. Discovered links are
  dashed, manual links solid; drag to arrange, add placeholders for unmanaged switches.
  See [Topology](#topology) below.
- **History** of every change, grouped by batch, with per-batch **Undo**. It shows 50
  batches a page (a batch is never split across pages) and says how many there are.
  Batches older than `history_retention_days` (a year by default) are deleted nightly;
  see [History retention](#history-retention).
- **Status** page with collector health and counts, and each collector's ingest counts (created, updated, unattached, dropped) from its last successful run. It also shows the version and, when the installer recorded it, the deployed commit (see [Version](#version)).
- **HTTP API** under `/api/v1` (OpenAPI via FastAPI) and an **MCP server** at `/mcp`
  in the same process. The API description is at `/docs` (Swagger UI, served from the
  app, no CDN). The spec itself is `/api/openapi.json`, which needs the bearer token
  when `api_token` is set; `/docs` then asks for the token and keeps it in the page only.
  `/healthz` (liveness and readiness) and `/metrics` (Prometheus text) are for monitoring; see
  [HTTP API: health and metrics](#http-api-health-and-metrics).
  Every `/api/v1` response is typed in that spec, so a client can be generated from it. The
  only free-form fields are the ones that hold JSON of any shape: a change's `old_value` and
  `new_value`, an interface's `hints`, and a drawn shape's `geometry`.
- **Vendor lookup** from a local IEEE OUI file; no network call at lookup time.
- **Home Screen app and theme**: installable on a phone, and a light, dark or system
  theme switch in the header. See [Home Screen app and theme](#home-screen-app-and-theme).
- **Floor plan** (Phase 2): upload a plan or start a blank one with real dimensions,
  set its scale, draw rooms, place devices. See below.
- **Bluetooth Find** (Phase 3): where was my remote or phone last heard, by room, from
  ESP32 Bluetooth proxies through Home Assistant. See below.
- **Notifications** to a webhook or an ntfy topic when a never-seen device joins, and
  optionally when chosen devices go offline or come back. See
  [Notifications](#notifications).
- **Live updates**: open pages refresh when something changes instead of waiting for a
  poll. See [Live updates](#live-updates).

## Live updates

The Devices, Find, Topology and Floor plan pages open one server-sent-events stream to
`GET /events` and fetch again what they already show when the server says something
changed. The stream carries only a name (`devices`, `topology`, `floorplan` or `find`)
and a number, never a device, address or room, so it exposes nothing a page does not
already show.

- **Devices and Find** reload their table (the Devices page keeps its filter, sort and
  page). A burst of changes, such as a scan finding a dozen devices, causes one reload. They also poll
  every 60 seconds, which keeps relative times ("last seen") moving and covers a stream
  that is down.
- **Topology** updates each device's online state, name, type and room, adds devices that
  appeared (laid out below the existing ones), removes forgotten ones and redraws links.
  Positions, the selection, the zoom and the open panel are left alone.
- **Floor plan** redraws markers and the device tray, but never over your work: nothing
  happens while you have unsaved edits, are dragging or placing a device from the keyboard,
  or are in Layout, Scale or Draw mode; the page catches up within two seconds of you
  finishing. The drawing's walls and doors and the plan image itself are not refreshed.
- A new device, an online or offline change and every committed change (a rename, a
  placement, a link, an undo, a Bluetooth claim) publish an event. Observation timestamps
  and other bookkeeping do not.
- After the stream drops and reconnects, every page refreshes once, since an event may
  have been missed. If the browser cannot connect at all (a proxy that blocks
  `text/event-stream`, say) the pages still work and fall back to the 60 second poll.

`/events` is subject to the same `allowed_hosts` check as every page, needs no token, and
answers `503` with `Retry-After` beyond 64 open streams. A comment is sent every 15 seconds
so idle connections are not dropped. The response carries `X-Accel-Buffering: no` and
`Cache-Control: no-cache, no-transform`; behind nginx that is enough, behind another proxy
turn response buffering off for `/events`. Stopping the service while a page is open
takes about three seconds, and logs one uvicorn line, "Cancel 1 running task(s), timeout
graceful shutdown exceeded", for each open page; that is the stream ending, not a fault.

## Forgetting a device

*Forget device* (on the device page, and in the Inbox quick actions) deletes a device
together with its interfaces, IP history and services, so a stale random-MAC device does
not sit in the Inbox for ever. A confirmation page comes first (no JavaScript dialog).
The same action is `DELETE /api/v1/devices/{id}` and the MCP tool `forget_device`; each
returns the `batch_id`.

- It is one History batch: **Undo** restores the device with its original id, values,
  provenance, room and saved topology position. Raw observations are detached rather than
  restored, and Bluetooth sightings are not restored.
- It is refused while the device has manual links, Bluetooth identities or a linked
  Bluetooth scanner: remove or unclaim those first.
- A device that is seen on the network again comes back as a **new** device in the Inbox,
  not as the one you forgot. Once that has happened Undo is refused (the interface now
  belongs to the new device); merge the new device with *claim* instead.
- Devices nobody ever curated are forgotten automatically after a while; see
  [Expiry of old inventory](#expiry-of-old-inventory).

## Topology

The Topology page draws the network as a graph. A "How to use this map" box at the top
explains the controls (open the first time, then it remembers whether you closed it).

- **Navigate:** scroll or pinch to zoom, drag empty space to pan, `+` / `-` buttons
  (or the `+`, `=` and `-` keys while the graph has focus) zoom by 25% about the centre of
  the view. Fit shows everything.
- **Search:** the "Find a device" box matches name, hostname, vendor, IP and MAC. Use the
  arrow keys and Enter (or click) to pick a result: the device is selected, centred at a
  zoom of at least 1.5, and pulses once. An exact IP or full MAC ranks first, then names
  that start with what you typed.
  A plain pick makes that device the only selection; **Shift+Enter** (or Shift-click on a
  result) adds it to the selection instead, and so does the *Add to selection* button
  next to the box, which acts on the highlighted result. A status line says how many
  devices are selected.
- **Colours:** a device's fill is its room's colour (ten colours, repeated beyond ten
  rooms; the toolbar legend lists the rooms that have devices). The border still shows
  online / offline and selection.
- **Connections:** discovered links come from the router's client list and are dashed;
  links you draw are solid. Shift-click two devices (or drag a box round them) and use
  "Connect selected". For an unmanaged switch or hub, "Add placeholder", connect it to its
  uplink, then connect each device behind it: once a device is wired by hand to a switch
  or hub, its dashed router line is hidden (routers, mesh nodes and access points keep
  theirs). Deleting the manual link brings the dashed line back.
- **Connecting from the keyboard:** search for the first device and press Enter, search
  for the second and press Shift+Enter, then Tab to *Connect selected* (the search box,
  *Add to selection* and *Connect selected* are next to each other in the tab order) and
  press Enter. No pointer is needed.

HTTP: `GET /api/v1/topology` returns `{nodes, edges, places}` (the Topology page's graph),
`PUT /api/v1/topology/layout` saves node positions, `POST /api/v1/devices/placeholder`
adds a placeholder, and `POST /api/v1/links` and `DELETE /api/v1/links/{id}` add and remove
a manual link. MCP: `get_topology`, `add_placeholder`, `add_link` and `remove_link`, with
the same limits and the same undo. Only the manual links (integer ids) can be removed;
the dashed ones are derived from the router. Saved node positions are a page preference
and have no MCP tool.

`GET /api/v1/search?q=` is the ranked search the pages use: devices (`kind: "device"`,
`device_id`, `name`, `type`) in the Topology order, then rooms whose name contains the text
(`kind: "room"`, `place_id`, `name`). `q` is at most 100 characters; blank gives `[]`.

## Floor plan

The **Floor plan** page (`/floorplan`) puts devices on a map of your home.

- **Start a plan.** With no plan yet, the page offers two choices:
  - *Upload an image*: a PNG, JPG or SVG up to 10 MiB. Replacing the image later
    requires the same aspect ratio, so room outlines and device points stay valid.
  - *Start a blank plan*: type the floor's width and depth in feet or metres (each 1 m
    to 300 m). The plan is drawn as a grid of 1 ft squares with a heavier line every
    10 ft (or 0.5 m squares, heavier every 5 m); zoomed out so far that a square is
    under 6 px on screen, only the heavier lines show. The page opens in *Draw room*
    mode, ready for the first room.
- **Add an image to a blank plan** with *Add an image*. The blank plan's real width
  carries over as the image's scale. With no rooms or walls drawn, an image of any
  aspect ratio is accepted (the plan's depth then follows the image). **Once rooms or
  walls exist, an image whose aspect ratio differs from the plan is refused: crop it
  to the plan's proportions first.** There is no way back from image to blank, other than undo.
- **Set scale** (image plans). Press *Set scale*, click the two ends of something whose
  length you know (a wall, a door), type that length and press *Save scale* or Enter.
  Lengths can be written `14'6"`, `14' 6"`, `14 ft`, `174 in`, `4.4 m` or `440 cm`; a
  bare number, zero, a negative length, `5'13"` or text is refused with a message and
  nothing is saved. Setting the scale again replaces it; rooms and devices keep their
  positions. Once a scale is set, the line you draw also shows its current length.
- **Units.** When the plan has a scale (a blank plan always does), the toolbar shows
  the plan's real size and an *ft* / *m* toggle. Imperial lengths show to the nearest
  inch (`14' 6"`), metric to the nearest centimetre (`4.42 m`). Units are for display
  only; sizes are stored in millimetres.
- **Draw rooms.** Press *Draw room*, click the corners, close the shape (click the
  first corner or *Close room*), name it ("Room A") and save. Saving an existing name
  redraws that room. Rename rooms from the Rooms list. A device point must lie
  inside its room; a point on an edge counts as inside.
- **Place devices.** Drag a device from the list onto a room, drag a placed device to
  move it within its room, or select it and use the arrow keys. To place a device
  without a pointer, Tab to it in the *Not on the plan* list and press Enter (or
  Space) to pick it up: a preview point appears in the device's room, or in the first
  room with an outline. The arrow keys move the point (hold Shift for bigger steps; it
  stays inside the room), Page Up and Page Down or the *Room* list in the "Placing"
  card choose another room, Enter (or *Drop here*) drops it and Escape (or *Cancel*)
  puts it back. The status line, which screen readers announce, says what happened,
  and focus moves to the placed device so the arrow keys can nudge it further. Picking
  up a device needs a room with an outline. Nothing is written
  until you press *Save changes*; *Discard* drops the pending edits. If another tab
  or Claude moved the same device in the meantime, the save is refused (409) and the
  page stays as it is with a message and two choices: *Keep editing* (your placements
  are kept, and saving again replaces the other change to those devices) or *Reload and
  discard*. Nothing is overwritten until you choose.
- **Roaming devices** (phones, laptops) belong to a room's list but have no point on
  the plan. Tick *roaming* next to the device in the list, or press *Mark roaming* (and *Mark fixed* to undo it) on its device page.
  Turning roaming off leaves the device in that room's list, ready to be dropped.
- **Draw walls and doors.** Press *Draw* and pick a tool. Drawing is a picture only:
  rooms stay the outlines made with *Draw room*, and placement and Bluetooth use those.
  - *Wall*: click the start, then the end. *Polyline*: each click adds a corner;
    double-click or Enter ends it, a click on the first corner closes it, Escape cancels.
    A second click on the same spot (a double-click) never makes a zero-length wall.
  - *Typed length* (plans with a scale): after the first point, type a length (`10'`,
    `3.5 m`, the same formats as *Set scale*) and press Enter; the next point goes
    exactly that far toward the pointer. A length that would run off the plan is refused.
  - *Shift* locks a wall to 0°, 45° or 90°, measured on the real plan, so 45° looks
    square on a plan that is not.
  - *Snap* (toolbar, on by default; hold Alt to stop it for a moment): a point within
    8 px of a wall corner or a room corner takes it exactly, otherwise it goes to the
    1 ft (or 0.5 m) grid on a blank plan or an image plan with a scale. *Draw room*
    corners snap to wall corners too, so rooms line up with the walls.
  - *Door*: point at a wall to see the door (80 cm or 32 in wide, 4% of the plan's
    width on an image without a scale), click to place it. It sits on the wall's line
    at the wall's angle and is drawn as a gap in the wall with its swing.
  - *Select*: click a wall or door, drag it to move it, drag a wall corner to reshape
    it or a door's end to change its width; *Flip door* cycles which side it swings to
    and which end the hinge is on; Delete (or *Delete*) removes it; the arrow keys
    nudge it.
  - With a scale, each wall segment shows its length (*Show lengths* in the toolbar)
    and a wall being drawn shows its length as you go.
  - *Undo* and *Redo* (Ctrl+Z, Ctrl+Shift+Z or Ctrl+Y; Cmd on a Mac) step through the
    pending edits: a finished drag, click, key press or typed name is one step, up to 100
    steps. They are off while you type in a field, and the history clears on *Save changes*,
    *Discard*, and after a refused save (409) is re-based onto the current drawing.
  - Nothing is written until *Save changes*; *Discard* drops the pending drawing, and
    leaving the page asks first. While a drawing edit is pending the page stays in
    Draw mode, and while a placement is pending *Draw* is disabled, so one save never
    mixes the two. If another tab (or an undo) changed the drawing since the page
    loaded, the save is refused (409) and nothing is written, but the page keeps your
    work: new shapes are re-based onto the current drawing, and you save again. Pending
    edits to a shape that changed or was removed meanwhile are listed, and dropped only
    if you choose *Drop those edits, keep the rest*; *Reload and discard* throws it all
    away and *Keep editing* leaves things as they are. A label's text is kept when you
    click away from its box (an empty box just closes). Shapes never take clicks outside Draw mode. Up to 5,000 shapes per plan.
  - Drawing is page-only: there is no API or MCP write for it. `GET /api/v1/floorplan`
    lists the shapes (`shapes`); `get_floor_plan` gives only a summary (see MCP below).
- **Draw furniture, fixtures and labels.** Also under *Draw*, and also a picture only.
  Furniture sits at the bottom of the drawing, under the walls, with a light fill; labels
  sit above the rooms and under the device markers.
  - *Furniture rectangle*: drag from one corner to the opposite corner. In *Select* a
    rectangle has four corner handles (the opposite corner stays put) and a round handle
    above its top edge that turns it (hold Shift for 15° steps). Rotation is measured on
    the real plan, so a square stays square on a plan that is not.
  - A rectangle never leaves the plan. Moving, resizing or turning it stops where a
    corner would cross the edge, and the server refuses (422) a rectangle whose rotated
    corner is outside the plan rather than clamping it.
  - *Furniture outline*: click the corners like a polyline (3 to 500); double-click or
    Enter finishes it, a click on the first corner closes it, Escape cancels. Drag a
    corner in *Select* to reshape it.
  - *Label*: click where the text goes, type it and press Enter (Escape cancels). Text
    stays the same size on screen at any zoom.
  - **Name or text** (the box in the Draw panel) names the selected furniture, which is
    optional, or edits the selected label's text, which cannot be empty. Text is trimmed
    and at most 80 characters, and is always shown as plain text.
  - With a scale, each rectangle shows its width × depth (*Show lengths*), and each
    room shows its approximate area under its name: `≈ 180 sq ft` (whole square feet) or
    `≈ 16.7 m²` (0.1 m²). It is the room outline's area, not what the walls enclose. A
    room outline that crosses itself shows no area.
- **Undo.** Every plan, room, placement and drawing change (including creating a blank
  plan, adding an image, the scale and the units) is a batch in History and can be
  undone like any other change. Undoing the plan's creation is refused while rooms or
  walls and doors drawn after it still exist: undo or delete those first.
- **Zoom and pan** work in every mode. Zoom from 1x (*Fit*, the whole plan) to 8x with
  the mouse wheel or a trackpad pinch (about the pointer), a two-finger pinch on a touch
  screen, the *+* / *−* buttons, or the `+`, `-` and `0` (fit) keys while the plan has
  focus. Pan by dragging empty plan space, or hold Space and drag anywhere on the plan;
  a press that moves less than 4 px is still a click, so *Draw room* corners work as
  before. Device markers and labels keep their size on screen. The view is not saved.
- **Search.** Type a device name, IP or MAC, or a room name, in the search box and pick
  a result (arrow keys and Enter work too). A placed device is zoomed to, centred,
  selected and pulsed; a roaming device, or one waiting in a room's list, shows its room
  and its list entry; an unassigned device shows its list entry; a room is zoomed to fit
  and highlighted. Devices are ranked as on Topology (`GET /floorplan/search?q=`).

HTTP: `GET /api/v1/floorplan` returns the plan, rooms and device placements (the plan
has no `file_name`, as in MCP),
`PUT /api/v1/floorplan/rooms` saves a room, `PUT /api/v1/floorplan/rooms/{id}/name` with
`{"name": ...}` renames one (404 unknown room, 422 a blank or taken name), and
`POST /api/v1/floorplan/placements` saves placements (with `based_on` batch ids for
stale-write detection). MCP: `save_room` and `rename_room` do the same, with actor `claude`.

MCP: `get_floor_plan` and `place_devices` are **text only**. They return room names,
polygons and device positions; image bytes and file paths are never served, so the
plan image reaches a browser only through the web UI. Writes use actor `claude`. The
plan carries `blank`, `width_mm` (its real width, or null for an image without a
scale) and `units`; a blank plan's `width` and `height` are millimetres, an image's
are pixels. Creating a blank plan, the scale and the units are set on the page only.
`drawing` summarizes what was drawn, with no geometry:
`{"counts": {"wall": 3, "door": 1, "furniture": 2, "label": 1}, "furniture": ["Couch"],
"labels": ["Patio"]}` (the names of named furniture, and every label's text). The drawing is
visual and page-only; rooms remain the polygons.

The image is stored in `$DATA_DIR/floorplan` (mode 0750, created by
`deploy/setup-alpine.sh`; create it yourself on a manual install) and is never in
git. A floor plan is personal data: keep room names and images out of the repository.
Put real room names in a denylist file and point `LANSCAPE_LEAK_DENYLIST` (or
`LANSCAPE_DENYLIST`) at it; `scripts/check_leaks.py` also rejects tracked image files.

**Upgrading from Phase 1.** The database migrates from schema v1 to v2 on start. The
scripted install backs up `atlas.db` first. On a manual install, copy `atlas.db`
before upgrading. The floor plan images live in `$DATA_DIR/floorplan`; back that
directory up together with `atlas.db` (`lanscape-atlas backup`, below, does both; the
installer's own pre-upgrade copy covers `atlas.db` only).
Schema v5 (blank plans and scale) rebuilds the `floor_plan` table on start; an existing
plan keeps its image, has no scale and shows imperial units until you change them. Schema v6 adds the
`plan_shape` table for drawn walls, doors, furniture and labels; nothing existing changes.
Schema v8 rebuilds the `observation` table on start so that duplicate detection uses a 16-byte
digest of each payload instead of an index holding a second copy of it. Existing observations
are kept. The rebuild takes a moment on a large table, and the file only shrinks after a
`VACUUM` (for example `sqlite3 atlas.db VACUUM` with the service stopped); until then, new
observations reuse the freed pages.

## Backup and restore

```sh
lanscape-atlas backup [--out PATH] [--keep N]
lanscape-atlas restore PATH
```

`backup` writes one `.tar.gz` holding a consistent copy of the database (made with SQLite's
online-backup API, so it is safe while the server runs), the floor plan images, and a small
manifest. The file is mode 0600 because the database is your network inventory. Without
`--out` it goes to `$DATA_DIR/backups/atlas-backup-YYYYmmdd-HHMMSS.tar.gz`; `--out FILE` names
the archive, and `--out DIR` (an existing directory) puts a timestamped file there. After
writing, only the newest `--keep` (default 7; 0 keeps all) `atlas-backup-*.tar.gz` files in
that directory are kept. Run it as the service user (`doas -u lanscape lanscape-atlas backup`
on the Alpine install) so the data directory stays readable by the service. Copy the archive
off the host: a backup on the same disk does not survive the disk.

`restore` replaces the live data with an archive. It exits with status 1 and changes nothing
if the service is still answering on its `bind_host`/`bind_port` (stop it first,
`rc-service lanscape-atlas stop`), if the file is not a valid backup (member names and
types are checked, nothing is extracted by path), if the database fails its integrity check, or
if the backup's schema is newer than the installed code. The replaced `atlas.db` and
`floorplan/` are moved, not deleted, into `$DATA_DIR/replaced-YYYYmmdd-HHMMSS/`; remove that
directory when you are satisfied. An older schema is migrated when the service next starts.
On the Alpine install, `deploy/setup-alpine.sh --restore` does this together with going back
to the matching code: see [Upgrade and rollback](#upgrade-and-rollback).

## Bluetooth (Find)

The **Find** page (`/find`) answers "where did I last hear this?" for Bluetooth devices
you have claimed: the room, how long ago, how strong, and a findability badge. The same
answer is on the device page, on the floor plan (the room a selected device was last heard
in is highlighted, and the device appears as a "heard" entry in that room's list) and over
MCP (`where_is`). Bluetooth never moves a device on the plan; it only reports where it was
heard.

Sightings come from Home Assistant's Bluetooth integration, which already merges the
adverts of every ESP32 Bluetooth proxy and local adapter. lanscape-atlas subscribes to
that stream over HA's WebSocket API; it does not talk to the proxies itself.

Home Assistant only pushes an advert when its content changes (a steady beacon is pushed
about once), but it replays its latest advert per device whenever a subscription starts.
So lanscape-atlas re-subscribes every `snapshot_s` seconds (default 30) and reads that
replay as a snapshot. Each advert is placed at the time Home Assistant heard it, corrected
for any clock difference between the two hosts, and a replayed advert is never counted
twice. "Last heard" is therefore accurate to about one snapshot interval.

### Prerequisites

- Home Assistant with the **Bluetooth** integration and at least one proxy (ESPHome
  Bluetooth proxy, or a local adapter).
- A **long-lived access token** from an **administrator** account (profile page, *Security*,
  *Long-lived access tokens*). Home Assistant only allows the `bluetooth/subscribe_advertisements`
  command for administrators, so a token from a non-admin user is refused. The token is a
  secret: it can control your whole Home Assistant. Keep it out of the repository and out of
  logs; lanscape-atlas redacts it from its own output.

### Connecting to Home Assistant

`config.example.toml` ships the `[home_assistant]` table commented out, because a URL
without a token is a configuration error. How you turn it on depends on how you installed.

**Scripted install (`deploy/setup-alpine.sh`).** The script re-renders `config.toml` from
`setup.env` on every run, and stops if `config.toml` was edited by hand (see *Scripted
install and upgrade*). Add the Home
Assistant keys to `/etc/lanscape-atlas/setup.env` (mode 0600) with `vim` and re-run the
script:

```sh
HA_URL=http://192.0.2.10:8123
HA_TOKEN=paste-the-token-here
# HA_VERIFY_TLS=true
```

The script writes an active `[home_assistant]` table (URL, token, `verify_tls`) into
`config.toml` (mode 0600, readable only by the service user), checks that it parses back
to the same values, and never prints the token, not even with `--dry-run`. Leave `HA_URL`
empty to turn Bluetooth off again.

To change the weak-signal cut-off of the candidate list (see *Claiming a device*), add
`BLE_CANDIDATE_MIN_RSSI` (a whole number of dBm from -127 to 0) to `setup.env`; the script
validates it and writes it as `candidate_min_rssi` in the `[bluetooth]` table. Unset keeps
the default, -80.

**Manual install.** Edit `config.toml` with `vim`, uncomment the table and fill it in,
then restart the service:

```toml
[home_assistant]
url = "http://192.0.2.10:8123"
token = "paste-the-token-here"
verify_tls = true

[bluetooth]
retention_days = 14   # nightly prune of per-minute sightings
flush_s = 60          # how often closed minutes are written to the database
snapshot_s = 30       # how often Home Assistant's latest adverts are re-read (see above)
candidate_min_rssi = -80  # weaker candidates are hidden behind "Show N weak" (dBm, -127..0)
```

Keep `snapshot_s` at 30 or below: the *steady* badge needs a sighting in 48 of the last 60
minutes, and at 60 the snapshots drift against the minute boundaries, so a device that
advertises every 20–30 s can miss whole minutes and look intermittent.

The `LANSCAPE_HA_TOKEN` environment variable overrides `token`, but only in the
environment the service actually runs in: exporting it in your shell does not reach the
OpenRC service. Use it only where you control the service environment (for example when
running `lanscape-atlas serve` by hand); otherwise put the token in `config.toml` or
`setup.env`.

**Changing the Home Assistant URL later.** The URL is read from `config.toml` when the
service starts. If you added `[home_assistant]` to `config.toml` by hand, a later change of
Home Assistant's address (new IP, host name, port or `https://`) must be made there too,
followed by `rc-service lanscape-atlas restart`. On a scripted install you can instead
move the table into `setup.env` as `HA_URL` and `HA_TOKEN` (both are required) and re-run
the script, which then keeps `config.toml` in step. Until you do, the service keeps trying
the old address. The symptom is a log line like

```text
WARNING lanscape_atlas.collectors.bluetooth_ha: Home Assistant Bluetooth: ConnectionTimeoutError: Connection timeout to host wss://ha.example.com:8123/api/websocket
```

(or `ClientConnectorError: Cannot connect to host ...`), logged when the connection starts
failing and then once an hour, plus the banner "Home Assistant is unreachable" on the
Find page.

Without a `[home_assistant]` table the Find page still shows claimed devices from the
database but says it needs Home Assistant.

### Android phones

A phone is only findable while something advertises. Install the Home Assistant Companion
app and, under *Settings*, *Companion app*, *Manage sensors*, turn on **BLE Transmitter**.
Pick an advertise mode (*Balanced* is a reasonable start; *Low latency* is faster but uses
more battery) and leave *Transmit power* at its default. Then exempt the app from battery
optimisation (Android *Settings*, *Apps*, Home Assistant, *Battery*, *Unrestricted*);
otherwise Android throttles the app and "last heard" lags by many minutes. The sensor
exposes the iBeacon ID (UUID, major, minor); the candidate list shows the same identity as
`<uuid>/<major>/<minor>`.

### Claiming a device

Open `/find`. Under **Candidates** are stable devices heard recently that are not yet
claimed: iBeacons, and addresses that look stable (a known vendor, a static-random
address, or one heard steadily for 30 minutes). Press a remote's button, or hold a tag
next to a proxy, and its signal strength stands out. Candidates are listed strongest
signal first; those weaker than `candidate_min_rssi` (default -80 dBm), usually a
neighbour's, are hidden behind a **Show N weak** link (the API and MCP take
`include_weak`; their candidate list carries `min_rssi` and `weak_hidden`, the number of
weak candidates left out). Each candidate shows the scanner that heard it by name (and room, once
the scanner is linked). Select the candidate, then
under **Claim the selected candidate** either attach it to an existing device or create a
new one (name and type), and press **Claim**. Claims are in History and can
be undone; the device page has an **Unclaim** button.

A neighbour's device that keeps showing up can be hidden with its row's **Not mine**
button. It disappears from the candidate list (and is not counted in **Show N weak**), and
atlas records nothing about it, as for any unclaimed device. Only a salted digest of its
identity and a label (its advert name, else the vendor of its address, else "Unnamed
device") are stored for the hide (a device you once claimed keeps its address in that
claim's History entry). Hidden devices are listed on the **Status** page under **Hidden
Bluetooth devices**, each with an **Unhide** button; a hide is also in History and can be
undone. API: `POST /api/v1/ble/hide` with `{"identity": ...}` (a current candidate),
`GET /api/v1/ble/hidden` and `DELETE /api/v1/ble/hidden/{id}`. MCP: `hide_ble`,
`list_ble_hidden` (the ids) and `unhide_ble`. Claiming a
hidden device through the API or MCP unhides it, in the same undoable batch.

To detach a claim, the API is `DELETE /api/v1/ble/identities/{id}` and MCP is `unclaim_ble`,
with the identity ids from `get_ble_identities(device_id)`.

### Linking scanners

Room-level location comes from where each proxy is. On the **Status** page, under
**Bluetooth scanners**, link each proxy to the atlas device it runs on, then give that
device a room on the floor plan. The page suggests devices whose name matches the proxy
or whose Wi-Fi MAC plus 2 equals the proxy's Bluetooth address (an ESP32's Bluetooth MAC
is usually its Wi-Fi MAC plus 2). An unlinked scanner still records sightings, but
without a room. API: `GET /api/v1/ble/scanners` and
`PUT /api/v1/ble/scanners/{id}/device` with `{"device_id": ...}` (null unlinks). MCP:
`list_ble_scanners` and `link_scanner`.

### What is findable

| Kind | How it is matched | What "last heard" means |
|---|---|---|
| Android phone | HA Companion app "BLE Transmitter" iBeacon (UUID, major, minor) | Current, to about one snapshot interval (default 30 s). Lags if Android battery optimisation throttles the app. |
| Beaconing remote (advertises every few seconds) | Static or public address | Current, to about one snapshot interval. |
| Press-to-advertise remote | Static or public address | When it was last pressed. |
| Headphones with a stable address | Static or public address | Last time they were idle and nearby. Many go silent while connected. |
| Anything with a rotating address | Not matched | Not findable. Never shown. |

The Find page badge (steady, intermittent, not heard in 24 hours) comes from observed
behaviour, so you can see which devices are reliable.

### ESPHome example

`deploy/esphome/ble-proxy.example.yaml` is a generic classic-ESP32 proxy: passive scanning
with a moderate duty cycle (a Wi-Fi ESP32 shares one radio), and only `!secret` references
for credentials. It is a reference. Adopt your proxies in Home Assistant's ESPHome
integration and keep the real per-proxy YAML and `secrets.yaml` there, not in this
repository.

### Limitations

- Each sighting is attributed to the one scanner that owns the advert in Home Assistant, so
  the "room" is that scanner's room. A device between two rooms flips when ownership
  changes; switching is coarse, not trilateration.
- Home Assistant must be reachable. While the link is down the Find page shows a banner and
  no new sightings are recorded. On reconnect, Home Assistant's replay restores only each
  device's latest advert (filed at the time it was heard), not everything in between.
- The advert count of a sighting counts snapshots and content changes that saw the device
  in that minute, not every advert on the air.
- Devices that rotate their address (iPhones, AirPods and most modern phones and earbuds)
  cannot be matched and are not findable.

## Notifications

Atlas can tell you when a device it has never seen joins the network, and, for devices
you choose, when one goes offline or comes back. It posts to one target, set in the
`[notify]` table:

- `kind = "webhook"`: a JSON `POST` to `url` with `event` (`new_device`, `online` or
  `offline`), `at` (UTC), `title`, `message`, and `device` (`id`, `name`, `type`,
  `vendor`, `ipv4`, `macs`, `online`, `trust`).
- `kind = "ntfy"`: `url` is the topic URL, e.g. `https://ntfy.example.com/atlas`. Atlas
  publishes JSON to the server root with the topic, a title, and the message, so device
  names with any characters arrive intact.

```toml
[notify]
url = "https://ntfy.example.com/atlas"
kind = "ntfy"
quiet_hours = "22:00-07:00"
```

Online and offline notifications are off for every device until you set **Online/offline
alerts** to `on` on its page (or set the device field `notify_presence` to `true` through the
API or MCP). New-device notifications do not depend on it.

What is sent, and when:

- A new device is announced once. Devices with a randomised MAC (phones that rotate their
  address) are skipped unless `random_macs = true`, or every rotation would notify.
- An online or offline change is sent only after it has held for `hold_min` minutes. A
  device that drops off and comes back within that time sends nothing.
- Nothing is sent for a restart. Changes seen while atlas starts (the startup hold on the
  offline sweep, plus `hold_min`, at least 2 minutes) are taken as the starting state, so
  a device that left or came back while atlas was down is not announced. On the very first
  start, the devices the first scans find are the inventory, not news.
- Inside `quiet_hours` (local time; the window may span midnight) nothing is sent and the
  Status page counts what was held back. New devices still land in the Inbox.

Delivery never holds up scanning: notifications wait in a queue of 100. Each one is tried
up to 5 times, with a growing pause, after a network error, a timeout, `408`, `429`, or a
`5xx`; any other answer is final. Redirects are not followed. When the queue is full the
oldest waiting notification is dropped and counted, with a warning in the log at most once
a minute. The Status page shows sent, failed, dropped, and quiet-hours counts since the last
start, the last success, and the last error. Notifications waiting at shutdown are not sent.

`url` must be `http://` or `https://`, with no user or password in it and no `#fragment`.
Put a token in `secret` (or `LANSCAPE_NOTIFY_SECRET`): it is sent as
`Authorization: Bearer <secret>` and never logged. Logs and the Status page name the target
by scheme and host only, because an ntfy topic name works like a password on a public
server.

## Home Screen app and theme

The page can be added to a phone's Home Screen (Add to Home Screen in Safari, or Install app
or Add to Home screen in Chrome). It opens standalone, with no browser bar. There is no
service worker and nothing is cached offline, so the inventory is always live.
Browsers install only from a secure origin, so over plain HTTP on the LAN Android Chrome may
offer just a shortcut. iOS Safari is not affected.

The header has a **System / Light / Dark** switch. System follows the device setting.
A light or dark choice is kept in this browser's `localStorage` (key `atlas-theme`) and applies
on every page of the app. It is per browser, not per server. The choice is applied before the
page is drawn, so there is no flash of the other theme.

## Requirements

- Python 3.12 or newer, `arp-scan` and `nmap`.
- The host or container must be **bridged onto the LAN segment it scans**. ARP and
  mDNS only work with layer-2 adjacency; a NATed or routed container will see
  almost nothing.
- IPv4 only.

## Install on an Alpine LXC

Run as root inside a container that is bridged to your LAN. Alpine's `python3`
package normally includes the `venv` module; if `python3 -m venv` reports it
missing on your release, install `py3-virtualenv` and use `virtualenv` instead.

```sh
apk add python3 py3-pip git arp-scan nmap logrotate

# Get the code; every later step runs from inside the checkout
git clone https://github.com/SDNick484/lanscape-atlas.git
cd lanscape-atlas

# Application and virtualenv
python3 -m venv /opt/lanscape-atlas/venv
/opt/lanscape-atlas/venv/bin/pip install -c constraints.txt .

# Service user, group and data directory
addgroup -S lanscape
adduser -S -D -H -G lanscape -h /var/lib/lanscape-atlas lanscape
install -d -m 0700 -o lanscape -g lanscape /var/lib/lanscape-atlas
install -d -m 0750 -o lanscape -g lanscape /var/lib/lanscape-atlas/floorplan

# Configuration
cp config.example.toml /var/lib/lanscape-atlas/config.toml
chown lanscape:lanscape /var/lib/lanscape-atlas/config.toml
chmod 600 /var/lib/lanscape-atlas/config.toml
$EDITOR /var/lib/lanscape-atlas/config.toml

# Create the database and fetch the vendor list
su -s /bin/sh lanscape -c '/opt/lanscape-atlas/venv/bin/lanscape-atlas migrate'
su -s /bin/sh lanscape -c '/opt/lanscape-atlas/venv/bin/lanscape-atlas update-oui'

# Service
install -m 0755 deploy/openrc/lanscape-atlas /etc/init.d/lanscape-atlas
rc-update add lanscape-atlas default
rc-service lanscape-atlas start

# Log rotation (logrotate runs daily from /etc/periodic/daily)
install -m 0644 deploy/logrotate/lanscape-atlas /etc/logrotate.d/lanscape-atlas
```

**Make it reachable from the LAN.** By default `serve` listens on `127.0.0.1`
only, so other machines cannot open the UI. Set `bind_host` in
`/var/lib/lanscape-atlas/config.toml` to the container's LAN address (for example
`bind_host = "192.0.2.50"`) or to `"0.0.0.0"`, then restart:

```sh
rc-service lanscape-atlas restart
```

The UI is then at `http://<bind_host>:8720`. The app only answers to `localhost`,
`bind_host` and the names in `allowed_hosts` (see below), with or without an
`api_token`: with `0.0.0.0`, or if you browse by a DNS name, add the address or name
you type in the browser to `allowed_hosts` **with a port pattern**, e.g.
`allowed_hosts = ["192.0.2.50:*", "atlas.example.com"]` (a bare entry matches only a
Host header without a port, which is what a reverse proxy on 80/443 sends). A request
for any other name gets `421` and a message naming the refused Host.

An `api_token` protects only `/api`, `/mcp` and `/metrics`. `/healthz` stays open (it
carries no inventory data). The pages and `/topology` stay open
to anyone who can reach the port, so put an authenticating proxy (e.g. Cloudflare
Access) in front before exposing the app beyond a network you trust, and add the
name the proxy forwards to `allowed_hosts`.

**Upgrading.** Earlier versions switched the Host check off whenever an `api_token`
was set, which includes every install made by `deploy/setup-alpine.sh`. The check
now stays on. If you reach such an install by a DNS name, through a reverse proxy, or
by an address other than `bind_host` (for example with `bind_host = "0.0.0.0"`), set
`allowed_hosts` in `config.toml` (`ALLOWED_HOSTS` in `setup.env` for the installer)
**before** upgrading; otherwise the app answers `421` until you do. The refused name
is in the `421` response and, once per name, in the log.

`arp-scan` and `nmap` need raw sockets. The init script grants
`cap_net_raw` and `cap_net_admin` to the unprivileged `lanscape` user through
`capabilities="^cap_net_raw,^cap_net_admin"` and exports `NMAP_PRIVILEGED=1` so
nmap uses them. Ambient capabilities under `supervise-daemon` require
**OpenRC 0.45 or newer**; on older versions run the service as root, or set file
capabilities on the binaries and remove the `NMAP_PRIVILEGED` line. Why the init script
does not use file capabilities itself: see [Remote access and security](#remote-access-and-security).

The service logs (INFO level, with time, level and logger name) to
`/var/log/lanscape-atlas.log`. `deploy/logrotate/lanscape-atlas` rotates it weekly, or
as soon as the daily logrotate run finds it over 10 MB, and keeps four old logs. If the
service crashes, `supervise-daemon` starts it again after 5 s, but gives up after 5
restarts within 5 minutes; `rc-service lanscape-atlas status` then says `crashed`. Fix
the cause (see the log), then `rc-service lanscape-atlas zap` and
`rc-service lanscape-atlas start`.

The init script also has a health check: from 120 s after the start, and then every 60 s,
`supervise-daemon` asks `GET /healthz` on the address in `bind_host` and `bind_port`
(a wildcard bind is asked on loopback). When that is not HTTP 200, or does not answer
within 5 s, the service is restarted. A `config.toml` the check cannot read or parse does
not count as unhealthy. See [Health and metrics](#http-api-health-and-metrics).

`lanscape-atlas update-oui` re-downloads the IEEE MA-L list. It validates the file
before replacing the old one and leaves the old file in place on any failure, so it
is safe to run from cron. A running service needs no restart: it checks the file's
modification time at most once a minute and reloads the vendor table when it changes
(a file that fails to parse keeps the table already loaded and logs one warning). To
refresh it weekly as the `lanscape` user, add this line
to `/etc/crontabs/root` and make sure `crond` runs (`rc-update add crond default`,
`rc-service crond start`):

```sh
17 4 * * 0 su -s /bin/sh lanscape -c '/opt/lanscape-atlas/venv/bin/lanscape-atlas update-oui'
```

The scripted install below sets this up for you (as a weekly `/etc/periodic` job).

### Scripted install and upgrade

`deploy/setup-alpine.sh` performs the steps above and is safe to re-run, so the same
command installs and later upgrades. It needs root, an Alpine container with OpenRC
0.45 or newer, and Python 3.12 or newer. It only touches `/opt/lanscape-atlas`,
`/etc/lanscape-atlas`, `/var/lib/lanscape-atlas`, the log file, its own init script,
logrotate entry and weekly job, and its lock; it never upgrades packages or restarts
other services.

1. Copy `deploy/setup.env.example` to `/etc/lanscape-atlas/setup.env`, fill it in and
   `chmod 600` it. It holds your router password, API token and (for Bluetooth Find)
   your Home Assistant token, so keep it out of the repository.
2. Copy the script to the container (for a private repository there is nothing to
   clone from yet) and look before you leap:

   ```sh
   sh setup-alpine.sh --dry-run
   ```

3. Run it without `--dry-run`. For a private repository it first generates a
   read-only deploy key, prints the public half and exits (status 3); add it under
   the repository's Settings, Deploy keys, then run it again.

Each run does everything that needs the network while the installed version is still
running: it fetches and checks out `--ref` (default `main`), then downloads and builds
the app and its dependencies as wheels (`pip wheel`, into a temporary directory under
`/opt/lanscape-atlas`) at the versions pinned in the checkout's `constraints.txt`. If
GitHub or PyPI cannot be reached, or a dependency has no usable wheel, the run ends
there and the service was never stopped. Only then does it
stop the service, install from those wheels (no network), back up the database and the
floor plans (`lanscape-atlas backup`, as `lanscape`; last three kept) when the code
changed, render `config.toml` from `setup.env`, migrate and start the service. It finishes by refreshing the vendor list (`update-oui`; a failed
download is only a warning; the running service picks up a new list without a restart)
and a smoke test of `/healthz`, `/api/v1/collectors` and `/api/v1/devices`. The API token is
generated on the first run and kept afterwards unless you set `API_TOKEN`; the script
never prints it.

If a run fails after the service was stopped and before it was started again, the
script starts the service again with whatever is installed at that point and says what
that is: the step that failed, whether it is the previous version, the new code or a
half-updated virtualenv, and whether the database migration had already started (in
which case the code may not match the database and may not start; the pre-upgrade backup
is in `/var/lib/lanscape-atlas/backups`, and `--restore` below goes back to it). It reports the service as started only if
`rc-service lanscape-atlas status` says so afterwards, and otherwise says it is down. A
service that was not running when the script began is not started by a failed run.

Other things a run takes care of:

- **Dependency versions.** `constraints.txt` pins every dependency, direct and
  transitive, to the version CI tested (all three CI Python versions and the Alpine job,
  which has no compiler). Both the wheel build and the install use it (`-c`), so an
  upgrade moves the installed dependencies to that set, including security fixes, and a
  rebuilt virtualenv gets the same set rather than whatever PyPI serves that day. A
  checkout without the file stops the run before the service is touched. Nothing
  outside the pinned set is upgraded (no `--upgrade`). Setting up by hand, pass the
  same file: `pip install -c constraints.txt .`.

- **One run at a time.** A run holds `/run/lanscape-atlas-setup.lock` (a directory with
  its PID) from after the first config check until it exits; a second run stops with the
  PID of the first. A lock whose PID no longer runs (the run was killed with `kill -9`)
  is stale and is taken over with a warning. `--dry-run` takes no lock.
- **A crashed service.** If `rc-service lanscape-atlas status` says `crashed` (it gave
  up respawning), the script resets it with `rc-service lanscape-atlas zap`, which
  `rc-service lanscape-atlas start` needs before it starts anything, and then starts it
  as usual; a failed run starts it again too.
- **A changed `REPO_URL`.** The checkout follows `REPO_URL` in `setup.env`: when it
  differs from the checkout's `origin`, the script runs `git remote set-url origin`
  before fetching (the URLs are not printed).
- **A Python upgrade.** After an Alpine upgrade from, say, Python 3.12 to 3.13 the old
  virtualenv's `python` still runs but has no packages and no pip. The script compares
  the version in the virtualenv's `pyvenv.cfg` with `python3` and checks
  `python -m pip --version`, and rebuilds the virtualenv from the wheels when either
  fails.
- **Temporary files.** Everything goes in one temporary directory (plus a file next to
  `config.toml` while it is replaced), removed when the script exits, whatever the
  outcome. The config checks and `--dry-run` render `config.toml` in memory only, so
  its secrets are never written to a temporary file.
- **The smoke test** passes only when `/healthz` answers 200 (the database answers and
  the scheduler runs) and a collector finished a run after this start, not
  on a `last_ok` left in the database by the previous version. When it fails, it says
  whether `rc-service` reports the service running.
- **The weekly vendor list refresh.** The script installs
  `/etc/periodic/weekly/lanscape-atlas-update-oui`, which runs `update-oui` as
  `lanscape` and appends its output to the service log. Alpine's root crontab runs
  `/etc/periodic/weekly` (Saturday 03:00) as long as `crond` runs; the script warns if
  it is not in the default runlevel, but does not start it. To opt out, set
  `UPDATE_OUI_WEEKLY=false` in `setup.env` and re-run: the job is removed. If
  `/etc/crontabs/root` already has an `update-oui` line (the manual install above), no
  job is added.

Edit `setup.env`, not `config.toml`: the latter is regenerated from `setup.env` on every
run. Its second line, `# sha256: ...`, lets the script recognise a hand edit. If a hand
edit to `config.toml` would be lost or changed by the new render, the script stops
before replacing it, leaves it unchanged, and lists those settings by name (never their
values), each with the `setup.env` key that controls it. Move them into `setup.env` and
re-run, or re-run with `--discard-config-edits` to overwrite them. If every setting in
the edited file already equals what `setup.env` renders (for example, you copied a
hand-added table into `setup.env`, or only added a comment), the file is simply
replaced, with a backup.

A `config.toml` written by an older script (no `# sha256:` line) counts as hand-edited
if it has a setting the new render would drop, or a different value for a key that
`setup.env` leaves unset or empty. An unset key falls back to the script's default
(for example `BIND_PORT=8720`), and that default does not override your file; set the key
in `setup.env` to change the value. `--dry-run` reports a hand edit too.

A file with the `# sha256:` line is checked right after preflight, before the service is
stopped. Every file is checked again right after the new code is checked out, against
its `config.example.toml`, before the service is stopped and before anything is
installed, so a hand edit normally ends the run with the old install still running. If
the service was already stopped (an upgrade started by an older copy of the script, which
stopped it first), the script starts the old, untouched install again with your unchanged
`config.toml` (or, if that fails, tells you to run `rc-service lanscape-atlas start`).

Before each replace, the current file is copied to
`/var/lib/lanscape-atlas/config.toml.YYYYmmdd-HHMMSS` (UTC, mode 0600); the newest five
are kept. A `config.toml.prev` left by older versions of the script is not touched;
delete it yourself once you no longer need it.

### Upgrade and rollback

Every run that changes the code takes a backup before it migrates the database:
`/var/lib/lanscape-atlas/backups/atlas-backup-<UTC time>-<commit>.tar.gz`, the archive
`lanscape-atlas backup` writes (the database and the floor plan images, mode 0600), made as
`lanscape`. `<commit>` is the full hash of the version that was deployed until then, the one
that wrote the data. The newest three archives named that way are kept. Other files in the
directory are never pruned: a backup you made yourself, and the `atlas-*.db` copies that older
versions of the script wrote (no floor plans in those; delete them when you no longer need
them). A run that changes nothing, or a first install, takes none.

To upgrade, run the script again; it deploys `REF` from `setup.env` (default `main`), or
`--ref REF` for one run. Going back by running it with `--ref <old commit>` does not work
once a migration has run: the older code stops at `database schema version N is newer
than supported`, and the service is down. Use `--restore` instead:

```sh
sh setup-alpine.sh --restore --dry-run   # which backup and commit; changes nothing
sh setup-alpine.sh --restore             # the newest upgrade backup, and the commit in its name
sh setup-alpine.sh --restore atlas-backup-20261130-120000-<commit>.tar.gz
sh setup-alpine.sh --restore /root/atlas-backup-20261101-000000.tar.gz --ref v0.3.0
```

Run it as root, from the checkout (`/opt/lanscape-atlas/src/deploy/setup-alpine.sh`) or from
your copy; it asks nothing, so it can run from a script. In `--restore FILE`, `FILE` is a
name in the backup directory or a path (the `lanscape` user must be able to read it). Without one, the newest
backup that names a commit is used. `--ref` replaces the commit in the name, and is required
for an archive that has none (one from `lanscape-atlas backup` run by hand). A restore:

1. checks out the commit, builds its wheels (the network, as for an upgrade) and compares the
   backup's schema version with the one that commit supports; a backup from a newer schema
   than the code ends the run here, with the service still running;
2. stops the service and restores the data with the installed `lanscape-atlas restore` (the
   older commit may not have that command), which moves the current `atlas.db` and
   `floorplan/` to `/var/lib/lanscape-atlas/replaced-<time>/` instead of deleting them. It
   does not merge: whatever was recorded after the backup is only in that directory;
3. installs the older code and starts the service; the smoke test runs as after an upgrade.

Things that differ from an upgrade: the script that came with the older commit is not run
(it knows nothing of `--restore`); `config.toml` is left as it is and not rendered again,
so an older version that rejects a setting added since must be fixed by hand (the run says
`the app cannot load config.toml`); no new backup is taken; and a commit older than
`constraints.txt` is installed without it, with a warning, at the newest dependency
versions its `pyproject.toml` allows, which is what a fresh install of it would have done.

A later plain run deploys `REF` again and migrates the restored data forward again. To stay
on the restored version, set `REF=<commit>` in `setup.env` (the script prints the line).
Delete `replaced-*` once you no longer need it. If the restore itself fails after the
service was stopped, the script starts the service again with what is installed and says
whether the data had already been restored.

This path was written against stubs of `rc-service`, `pip` and `su`, and against this
checkout's own `lanscape-atlas backup` and `restore`; it was not tested on Alpine itself
(OpenRC, `su`, busybox `ls`, `sort` and `grep`, a real downgrade of the dependencies).

### Commands

| Command | Purpose |
|---|---|
| `lanscape-atlas migrate` | Create the data directory (mode 0700) and database; prints the DB path |
| `lanscape-atlas serve [--host H] [--port P]` | Run the web app, API and MCP server |
| `lanscape-atlas update-oui` | Download and validate the IEEE OUI vendor list |
| `lanscape-atlas ingest-file FILE.json` | Ingest serialized observations (useful for demos and tests) |

`serve` honors proxy headers from the addresses in `LANSCAPE_FORWARDED_ALLOW_IPS`
(comma-separated, default `127.0.0.1`). Set it to your reverse proxy's address if
the proxy is not on the same host.

## Configuration

Settings live in `$LANSCAPE_DATA_DIR/config.toml` (default data directory
`/var/lib/lanscape-atlas`). `config.example.toml` is a complete, commented starting
point.

| Key | Default | Meaning |
|---|---|---|
| `data_dir` | `/var/lib/lanscape-atlas` | Holds `atlas.db`, `config.toml`, `oui.csv` |
| `bind_host` | `127.0.0.1` | Address `serve` listens on |
| `bind_port` | `8720` | Port `serve` listens on |
| `scan_interface` | `eth0` | Interface `arp-scan` uses |
| `observation_retention_days` | `3` | Days of raw observations kept, pruned nightly. Device history does not depend on them; about 40 MB a day per 100 devices |
| `uncurated_device_retention_days` | `30` | Days after last seen that a never-curated device is forgotten, checked nightly; `0` never. See [Expiry of old inventory](#expiry-of-old-inventory) |
| `closed_lease_retention_days` | `30` | Days a closed IP lease is kept after it was last seen; `0` never |
| `service_retention_days` | `30` | Days after last seen that a service (port) row is dropped; `0` never |
| `history_retention_days` | `365` | Days of change log (History) kept, pruned nightly; a batch older than this can no longer be undone. `0` keeps everything. See [History retention](#history-retention) |
| `ip_match_window_min` | `10` | Window for correlating an IP-only sighting to a known device |
| `api_token` | unset | Static bearer token required for `/api`, `/mcp` and `/metrics` |
| `allowed_hosts` | `[]` | Extra `Host` headers the app accepts (with or without `api_token`) |
| `presence_grace_min` | derived | Minutes a device may go unseen before it is marked offline. Unset, it is twice the interval of the slowest enabled `arp` or `asusrouter` scan, never under 10 |
| `mobile_presence_grace_min` | derived | The same for phones, tablets, and laptops. Unset, it is three times the grace, never under 30 |

`[router]` configures the ASUS collector; remove the table or leave `host` empty to
disable it.

| Key | Default | Meaning |
|---|---|---|
| `host` | none | Router address, e.g. `192.0.2.1` |
| `username` | `admin` | Router login |
| `password` | empty | Router password |
| `use_ssl` | `true` | Use HTTPS to the router |

`[notify]` turns on [notifications](#notifications); leave `url` empty or remove the
table to turn them off.

| Key | Default | Meaning |
|---|---|---|
| `url` | none | Webhook URL, or the ntfy topic URL |
| `kind` | `webhook` | `webhook` (JSON POST) or `ntfy` |
| `secret` | empty | Sent as `Authorization: Bearer`; or `LANSCAPE_NOTIFY_SECRET` |
| `events` | all three | Which of `new_device`, `online`, `offline` to send |
| `random_macs` | `false` | Also announce new devices with a randomised MAC |
| `hold_min` | `5` | Minutes an online or offline change must hold before it is sent (0 to 1440) |
| `quiet_hours` | none | Local `"HH:MM-HH:MM"` window in which nothing is sent |
| `timeout_s` | `10` | Seconds per delivery attempt (above 0, at most 120) |

Each collector has its own table, `[collectors.<name>]`, with `enabled`,
`timeout_s`, and either `interval_s` or (for `nmap_light`) a `cron` expression.

| Collector | Default schedule |
|---|---|
| `asusrouter` | every 120 s (enabled when `[router]` is set) |
| `arp` | every 300 s |
| `mdns` | flushed every 60 s |
| `ssdp` | every 600 s |
| `nmap_light` | cron `17 3 * * *` (nightly) |

Setting `interval_s` on a collector clears its default `cron`, and setting `cron`
clears its default `interval_s`; setting both in one table is an error. A `cron`
string is checked when the file loads (five fields, e.g. `"17 3 * * *"`), so a bad
one stops startup before any collector runs.

Online and offline follow the newest sighting of any of a device's interfaces. With the
defaults a device goes offline 10 minutes after its last sighting (30 for phones, tablets,
and laptops). Only `arp` and `asusrouter` count when deriving the grace, because they see
every device by MAC address; `mdns` and `ssdp` only add sightings, and a collector on a
`cron` schedule is ignored. So `arp` at `interval_s = 1200` gives a 40 minute grace and a
120 minute one for phones, instead of every device flapping offline between scans. Set
`presence_grace_min` and `mobile_presence_grace_min` (whole minutes, at least 1) to use your own values.

After a restart no device is marked offline until every enabled interval collector has
completed one run, or one grace period has passed, whichever comes first. Devices that
come back in those first runs never go offline, so a restart after a long downtime does
not publish a burst of offline then online events. A collector that fails to run delays
the sweep by at most one grace period.

Values are checked when the file loads and an out-of-range one stops startup with a
message naming the key: `bind_port` 1 to 65535; `observation_retention_days` and
`ip_match_window_min` at least 1; the four retention keys above at least 0; `interval_s` at least 1; `timeout_s` above 0.

A key that is not recognised (a typo, or one from an older release) does not stop
startup. Atlas logs one warning per key naming the key and its table, e.g.
`unknown key 'usrname' in [router] is ignored`, and then ignores it.

Secrets can come from the environment instead of the file:
`LANSCAPE_ROUTER_PASSWORD`, `LANSCAPE_API_TOKEN`. `LANSCAPE_DATA_DIR` moves the data
directory.

### Expiry of old inventory

The nightly prune (04:41 server time, with the observation and Bluetooth prunes) also
ages out what nobody curated. Each rule has its own setting and `0` turns it off.

- **Devices** (`uncurated_device_retention_days`): a device is forgotten when it is still
  `new`, offline, normally scanned, has no owner, notes, room, floor-plan point or roaming
  flag, no field set by you or Claude (a name a collector found does not count), and no
  interface has been seen for that many days. Trusting, renaming, placing or otherwise
  editing a device keeps it for good. A device with manual links, Bluetooth identities or
  a linked Bluetooth scanner is skipped.
- **Closed leases** (`closed_lease_retention_days`): rows for addresses a device no longer
  has, deleted that many days after they were last seen. Open leases are never touched.
- **Services** (`service_retention_days`): a port the scanner has not seen open for that
  many days is dropped, so closed ports stop counting toward a device's service count. A
  service that a claim moved or merged stays, so Undo of that claim keeps working.

Only the device expiry is in History: one batch per night with actor `system`, covering
every device forgotten that night, and **Undo** restores them all (see *Forgetting a
device*). At most 100 devices are forgotten per night so a first run on a large backlog
does not bury History; the rest go on the following nights. Leases and services are
collector data like observations and are deleted without a History entry. The defaults
are conservative: with the nightly scan a live service is seen again within a day.

### History retention

History (every change and its **Undo**) is bounded too. The nightly prune deletes batches
older than `history_retention_days` (default `365`; `0` keeps everything), oldest first, at
most 5000 a night. A batch goes whole, with all of its changes, and is no longer listed or
undoable. Nothing else changes: the devices, rooms and plan are as they are.

What the prune keeps, so that Undo of everything still listed behaves exactly as before:

- Only the oldest part of the log goes. Undo asks whether a *later* batch touched the same
  things, never an earlier one, so removing the start of the log cannot hide a conflict;
  removing a batch from the middle could. The cut is the first batch inside the window, so a
  clock that was set back cannot leave a hole.
- A batch that a remaining **Undo** batch points at stays, and so does the one that batch
  points at in turn: they are the other half of an undo and its redo, and already undone.
- The newest batch always stays, so batch numbers are never reused.

The prune is not itself a History entry, and the device expiry's batch for the night is
written before it runs. Undo keeps working for databases that began on older versions of
the schema (a plan uploaded before scale and units existed, a device deleted before the
roaming and presence flags existed) for as long as such a batch is in History, which is why
that code is still there.

### `allowed_hosts`

The whole app (pages, `/api`, `/topology`, `/mcp`) only accepts requests whose
`Host` header is `localhost`, `127.0.0.1`, the configured `bind_host` (each with or
without a port), or an entry in `allowed_hosts`; anything else gets `421` with a
plain-text message naming the refused Host. This blocks DNS-rebinding attacks. It
applies with or without an `api_token`, because the token guards only `/api` and
`/mcp`. If you bind to `0.0.0.0` and browse to the container by its LAN address or
name, or publish the app through a reverse proxy, list that address or name here.
Each refused name is logged once as a warning. Matching is exact:

- A bare entry such as `"atlas.example.com"` matches only a `Host` header **without**
  a port.
- `"atlas.example.com:*"` matches that name on **any** port.
- `["*"]` disables the check, and is the only way to do so; avoid it unless
  something else protects the app.

In every mode, a `POST`, `PUT`, `PATCH` or `DELETE` to any path except `/mcp` that
carries an `Origin` header for a different host or port than the request's `Host` is
refused with `403`, so other web pages (including another web app on the same
machine) cannot submit forms, undo changes or start scans from your browser. A
reverse proxy must therefore pass the original `Host` header through. Clients that
send no `Origin` (curl, API clients) are unaffected. `/mcp` instead accepts an
`Origin` only if it is `http://` or `https://` plus an allowed host.

## Text limits

Every user-supplied text field is checked in one place (the Service), so the pages, the
API and MCP agree. Text is trimmed and an empty value clears the field (`" Office "` and
`"Office"` are one place). Text over the limit is refused with a message naming the field
and the limit; it is never cut short.

| Field | Limit (characters, after trimming) |
| --- | --- |
| Device `name`, `type`, `icon`, `owner` | 200 |
| Device `notes` | 4000 |
| Place (room) name | 200 |
| Placeholder device `name` and `type`, new-device `name` and `type` when claiming | 200 |
| Link `detail` | 200 |

JSON request bodies to `/api` and `/mcp` are limited to 64 KiB (413 above that). The
floor plan image upload has its own 10 MiB limit and is not affected.

## Remote access and security

lanscape-atlas has no accounts of its own. Choose one of these setups:

1. **Behind an authenticating proxy (recommended for remote access).** Publish the
   app through Cloudflare Access or another auth proxy for the web pages, for
   example at `https://atlas.example.com`. Set `api_token` so `/api` and `/mcp`
   additionally require `Authorization: Bearer <token>`; automation and MCP clients
   usually cannot complete an interactive proxy login. Add the public hostname to
   `allowed_hosts`, with or without a token.
2. **LAN-only, no auth.** Bind to a LAN interface and set nothing else. This works,
   but **anyone who can reach the port can read and write your inventory**, including
   renaming devices, changing trust, deleting links and triggering scans. Use it only
   on a network you fully trust, and never expose the port to the internet.

**Response headers.** Every response carries `Content-Security-Policy` (`default-src 'self'`,
`frame-ancestors 'none'`, `base-uri 'none'`, `object-src 'none'`, `form-action 'self'`),
`X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` and
`X-Frame-Options: DENY`. Device names come from the network (mDNS, SSDP, Bluetooth), so
the policy keeps a missed escape from becoming script: there is no inline script or style,
and nothing loads from another site. `/docs` additionally allows `data:` images, which the
Swagger UI stylesheet uses. The floor plan image keeps its own stricter policy. A reverse
proxy may add headers of its own; it need not repeat these.

**The service account and the installer.** The app runs as the unprivileged
`lanscape` user, which owns `/var/lib/lanscape-atlas` and can therefore put a symbolic
link (or a hard link) anywhere in it. `deploy/setup-alpine.sh` runs as root, so it never
follows one there: it stops with a message naming the path when `/var/lib/lanscape-atlas`,
its `floorplan` directory, `backups` directory or `config.toml` is a symbolic link
(`--dry-run` reports it). It creates those directories with `mkdir`, which does not
follow a link, and sets their owner and mode through a descriptor opened with
`O_NOFOLLOW` (not `install -d -o`, which follows a linked directory). `config.toml` and
its timestamped backups are written into a temporary file the script made, opened
without following a link and refused if it is no longer a regular file of root's with a
single link, then renamed into place. The backup before a migration (`lanscape-atlas
backup`) is made by `lanscape` itself (into `/var/lib/lanscape-atlas/backups`, 0700, three
upgrade backups kept), and so are the listing, pruning and reading of that directory and the
restore of `--restore`, so root never opens the database or writes into that directory.

**Capabilities.** The init script still grants `cap_net_raw` and `cap_net_admin` as
ambient capabilities, which the whole Python process and every child inherit, not only
`arp-scan` and `nmap`. File capabilities restricted to the `lanscape` group (`arp-scan`
needs only `cap_net_raw`) would be narrower, but are not used yet: `setcap` on
`/usr/bin/arp-scan` and `/usr/bin/nmap` changes files `apk` owns and is lost whenever
`apk` upgrades or reinstalls them, which would stop the collectors until the installer
runs again; private copies under `/opt/lanscape-atlas` would miss nmap's security
updates; and neither has been shown to work for the collectors in an unprivileged
Alpine LXC container, where `setcap` needs namespaced file capabilities. The symbolic
link refusals are covered by the test suite, which CI runs under the shells it has
(including busybox `sh` in an Alpine container); they were not tested on Alpine itself
as root with OpenRC, and file capabilities were not tested at all.

## HTTP API: list responses and paging

The Devices page lists 200 devices a page and History 50 batches a page. Both show the true
total, keep the current filter and sort in their Previous and Next links, and a page past
the end shows the last page. Sorting covers the whole filtered list, not just one page.

`GET /api/v1/devices` and `GET /api/v1/changes`, and the MCP tools `list_devices` and
`recent_changes`, return an envelope, not a bare list, so a caller can always tell whether
the list was cut:

```json
{"items": [...], "total": 412, "limit": 100, "offset": 0, "next_offset": 100}
```

- Devices: `items` are device summaries ordered by id. `total` counts every device the
  filters match, whatever `limit` and `offset` are. `next_offset` is the `offset` to ask for
  next, or `null` when `items` reaches the end. `limit` is 1 to 1000 on the API (default
  100) and 1 to 200 in MCP (default 50); the envelope echoes the limit actually used.
- Changes: `{"items": [...], "total": 87, "limit": 50, "next_before": 8123}`. Rows are
  newest first. Pass `next_before` back as `before` (a change id) to get the next, older
  rows; `null` means there are none. It is a keyset cursor, so changes written while you
  page never shift the next page. `total` counts every row (for `actor` when given). Rows
  are counted, not batches: the last batch on a page can continue on the next one, so group
  rows by `batch_id` across pages.

`GET /api/v1/inbox`, `/services`, `/collectors` and `/search` are unchanged bare lists.
`GET /api/v1/status` returns `{"version": "...", "commit": "..." | null}`; see [Version](#version).

## Version

The version is set once, in `__version__` in `src/lanscape_atlas/__init__.py`. The package
metadata (Hatch reads it there), the MCP server, the OpenAPI description and the Status page
all use that value. The Status page and `GET /api/v1/status` also show the commit the installer
deployed, read from `/opt/lanscape-atlas/.deployed-commit`. The commit is shown as unknown when
that file is missing or unreadable, which is the case for a source checkout. Release notes are
in [CHANGELOG.md](CHANGELOG.md).

## HTTP API: health and metrics

Two read-only endpoints for monitoring, outside `/api/v1`. They have no response model and
are not in the OpenAPI spec: `/healthz` is a small fixed JSON object and `/metrics` is
Prometheus text. Both still pass the `Host` check (`allowed_hosts`).

`GET /healthz` (and `HEAD`) is 200 when the database answers and the scheduler is running,
and 503 otherwise. It never needs the bearer token and returns no inventory data:

```json
{"status": "ok", "database": "ok", "scheduler": "running"}
```

`database` is `ok` or `unavailable` (no answer within 2 s, or an error); `scheduler` is
`running`, or `stopped` while it is starting up or shutting down. The OpenRC init script and
the installer's smoke test use it.

`GET /metrics` is Prometheus text format 0.0.4, written by hand (no dependency). It reveals
counts, so it needs `Authorization: Bearer <api_token>` when `api_token` is set (a scrape job
sets `authorization: {credentials: ...}`), and is open like the rest of the app when it is not.

| Metric | Type | Meaning |
|---|---|---|
| `lanscape_atlas_devices{state}` | gauge | Devices, `state` is `online` or `offline` |
| `lanscape_atlas_inbox_devices` | gauge | Devices waiting in the inbox |
| `lanscape_atlas_collector_last_success_age_seconds{collector}` | gauge | Seconds since the last success (absent until the first) |
| `lanscape_atlas_collector_consecutive_failures{collector}` | gauge | Failed runs since the last success |
| `lanscape_atlas_collector_last_duration_seconds{collector}` | gauge | How long the last run took (collect and ingest); absent until a run in this process, and not kept across a restart |
| `lanscape_atlas_observation_rows` | gauge | Raw sightings stored |
| `lanscape_atlas_ble_sighting_rows` | gauge | Bluetooth sighting rows stored |
| `lanscape_atlas_database_size_bytes` | gauge | SQLite file size, without the write-ahead log |
| `lanscape_atlas_notifications_{sent,failed,dropped,quiet}_total` | counter | Notifications since the process started (only with `[notify]`) |
| `lanscape_atlas_notifications_queued`, `..._consecutive_failures` | gauge | Waiting to send; failures since the last success (only with `[notify]`) |

Bluetooth reports its health as a collector row too, so it appears under `collector` with
an age and a failure count but no duration.

## MCP

The MCP server uses streamable HTTP at `/mcp`. With a token configured:

```sh
claude mcp add --transport http atlas https://atlas.example.com/mcp \
  --header "Authorization: Bearer YOUR_API_TOKEN"
```

Tools: `find_device`, `list_devices`, `get_device`, `list_services`, `update_device`,
`claim_interface`, `set_place`, `forget_device`, `run_deep_scan`, `recent_changes`, `undo`,
`get_floor_plan`, `place_devices`, `where_is`, `ble_candidates`, `claim_ble`, `hide_ble`,
`get_ble_identities`, `unclaim_ble`, `list_ble_hidden`, `unhide_ble`, `list_ble_scanners`,
`link_scanner`, `get_topology`, `add_placeholder`, `add_link`, `remove_link`, `save_room`,
`rename_room`, `get_collector_status`.

`get_collector_status` is `GET /api/v1/collectors`: per collector, when it last worked, its
last (redacted) error and how many runs in a row have failed. Drawing on the floor plan,
the plan image, its scale, units and layout, and the nightly expiry jobs are not tools.

Everything Claude writes is recorded with actor `claude`. It appears in History as
its own batch and can be undone like any other change. Tool output never includes
router credentials or raw configuration.

The server does not yet use the `mcp-server-shared` helpers and could adopt them
through that repository's sync tooling.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -c constraints.txt -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy src
.venv/bin/python scripts/check_leaks.py
.venv/bin/pre-commit install      # runs the leak check on every commit
```

CI runs ruff, mypy, pytest and the leak check, and the browser tests in a separate
job. Tests never touch the network.

### Dependency versions

`constraints.txt` is the set CI installs (`-c constraints.txt` in every job) and
`deploy/setup-alpine.sh` deploys. `pyproject.toml` keeps the ranges; the file pins the
exact versions. It is generated with [uv](https://docs.astral.sh/uv/) and is one file for
Python 3.12, 3.13 and 3.14 (`--universal` adds environment markers where a package
differs):

```sh
uv pip compile pyproject.toml --extra dev --extra browser --universal --upgrade \
    -o constraints.txt
```

Without `--upgrade` uv keeps the pins already in the file and only adds what is new, which
is what to use after adding a dependency to `pyproject.toml`. The scheduled workflow
`.github/workflows/constraints.yml` runs the command with `--upgrade` every week and opens
a pull request when a version moved; the Alpine job in that PR shows whether every new
version still has a musl wheel. `tests/test_constraints.py` fails when `pyproject.toml`
and the file disagree. `asusrouter` has an upper bound in `pyproject.toml` because the
collector imports its internal modules: raise it by hand and run the tests.

The Playwright tests in `tests/browser` drive the UI in Chromium. They are skipped
unless Playwright and a browser are installed:

```sh
.venv/bin/pip install -e '.[browser]'
.venv/bin/playwright install chromium    # add --with-deps on a bare Linux host
.venv/bin/pytest tests/browser
```

With `LANSCAPE_BROWSER_TESTS=1` set a missing Playwright or Chromium fails the run
instead of skipping; the CI browser job sets it.
`lanscape-atlas ingest-file tests/fixtures/fake_house.json` loads the fake-house
dataset for local UI work.

### Errors

The service layer raises `NotFound` (an unknown id, 404) and `Invalid` (a refused input,
422) from `lanscape_atlas.errors`; they subclass `KeyError` and `ValueError`. The web app,
the pages and the MCP server answer only those two (and an integer too large for sqlite)
with the exception's own message, through the one `classify` function in that module. A bare
`KeyError` or `ValueError` is a bug: it is logged with its traceback and the client gets a
generic 500 (`internal error`), never the internal text. New routes and MCP tools raise
`NotFound` and `Invalid` and add nothing of their own.

## Privacy rules for contributors

This repository is public; real network data must never enter it. Fixtures, docs and
examples use only:

- IPv4 `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`
- MACs `00:00:5e:00:53:00` to `00:00:5e:00:53:ff` (and `02:00:5e:00:53:xx` for
  synthetic random MACs)
- generic hostnames and rooms, and `atlas.example.com` for the app itself

Tools:

- `scripts/check_leaks.py` fails on MAC addresses outside the documentation range,
  128-bit UUIDs other than `00000000-0000-4000-8000-0000000000xx` and the Bluetooth base
  (`xxxxxxxx-0000-1000-8000-00805f9b34fb`), IPv4 addresses outside the documentation
  ranges (including RFC 1918, CGNAT (RFC 6598) and public addresses), IPv6 addresses
  outside `2001:db8::/32` (link-local only when it embeds a MAC), and any term from your
  personal denylist. A tracked file that cannot be read also fails. The
  pre-commit hook runs it on staged files; CI runs it on the whole repository.
- The optional denylist lives **outside the repository** at
  `~/.config/lanscape-atlas/denylist.txt` (one term per line, `#` comments). Put your
  hostnames, room names and domain there. Set `LANSCAPE_DENYLIST` to use another
  file; if set, the file must exist and be readable or the check fails.
  `LANSCAPE_LEAK_DENYLIST` names an additional denylist file (for example room
  names) with the same rules; terms from all sources are merged.
- The same script rejects any `.png`, `.jpg`, `.jpeg`, `.svg`, `.gif` or `.webp`
  file outside `docs/screenshots/`: floor plans and photos stay in the data dir.
- `scripts/anonymize.py` rewrites a real capture into documentation values with a
  stable mapping, so relationships between devices survive:

  ```sh
  python scripts/anonymize.py --seed SOME_SEED --names real-hostnames.txt capture.json > fixture.json
  python scripts/check_leaks.py fixture.json
  ```

  `--names` takes a file of real hostnames, one per line; they become `host-1`,
  `host-2`, and so on. Hostnames are not detected automatically, so list them.
  Keep the real capture and names file out of the repository.

  For a Home Assistant Bluetooth advert capture (one JSON list of the advert objects
  `bluetooth/subscribe_advertisements` delivers; JSON lines are not accepted) add `--ble`:

  ```sh
  python scripts/anonymize.py --seed SOME_SEED --ble capture.json > ha_adverts.json
  ```

  Every address and scanner source becomes `00:00:5e:00:53:xx` and every iBeacon UUID
  `00000000-0000-4000-8000-0000000000xx`, consistently within the capture. That includes the
  iBeacon frame and the local name inside HA's `raw` hex (a `raw` that does not parse is
  blanked), MACs inside any string, custom service UUIDs (dashed, or as a bare 32-hex-digit
  string) and `service_data` keys. Advert local names often contain personal names ("Alex's
  phone"), so pass `--names` with them too. Other manufacturer payloads and `service_data`
  values are copied as they are; review them by hand.

Neither tool detects bare 12-hex-digit MACs without separators (for example
`aabbccddeeff`). Review such values by hand before committing.

## Known limitations

- IPv4 only.
- Links behind unmanaged switches cannot be discovered; draw them manually in the
  Topology view.
- Phones and other devices with randomized MACs appear as new interfaces until you
  claim them onto a device in the Inbox.
- The ASUS router collector has only been tested against a simulated router.

## Roadmap

| Phase | Scope |
|---|---|
| 2 (done) | Floor plan: upload an image or SVG, draw rooms, drag devices onto them |
| 3 (done) | Bluetooth "Find" via Home Assistant and ESP32/ESPHome Bluetooth proxies, with rough room location |
| 4 | MQTT / Home Assistant publishing; new-device and online/offline notifications (done) |
| 5 | Z-Wave devices via Hubitat or Home Assistant |

## License

MIT. See [LICENSE](LICENSE).
