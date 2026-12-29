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
  refused (not queued) until one finishes. The device page shows the latest deep scan:
  running, finished with its open port count, or failed with nmap's error.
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
  See [Topology](#topology).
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
  set its scale, draw rooms, place devices. See [docs/floorplan.md](docs/floorplan.md).
- **Bluetooth Find** (Phase 3): where was my remote or phone last heard, by room, from
  ESP32 Bluetooth proxies through Home Assistant. See [docs/bluetooth.md](docs/bluetooth.md).
- **Notifications** to a webhook or an ntfy topic when a never-seen device joins, and
  optionally when chosen devices go offline or come back. See
  [Notifications](#notifications).
- **Z-Wave through Hubitat** (Phase 5): the Z-Wave devices a Hubitat hub knows, with
  each one's route, signal, and history, the mesh as a graph and on the floor plan, and a
  one-click swap when you replace a dead switch. Read-only. See
  [Z-Wave (Hubitat)](#z-wave-hubitat).
- **Live updates**: open pages refresh when something changes instead of waiting for a
  poll. See [Live updates](#live-updates).

## Documentation

| Page | What it covers |
|---|---|
| This README | Features, install, upgrade, backup, configuration, security model, troubleshooting, the HTTP API and MCP summary |
| [docs/deploy.md](docs/deploy.md) | The service on Alpine: capabilities, logs, health check, the scripted installer, upgrade and rollback in full, installer hardening |
| [docs/floorplan.md](docs/floorplan.md) | The Floor plan page: plans, scale, drawing, placing devices |
| [docs/bluetooth.md](docs/bluetooth.md) | The Find page: Home Assistant connection, ESP32 proxies, claiming devices |
| [CHANGELOG.md](CHANGELOG.md) | What changed |
| [docs/superpowers/](docs/superpowers/) | Design specs and implementation plans, kept as history (each has a status line) |

## Requirements

- Python 3.12 or newer, `arp-scan` and `nmap`. The deep scan (`nmap -sV`) also needs nmap's
  script engine; on Alpine that is the separate `nmap-nselibs` and `nmap-scripts` packages.
- The host or container must be **bridged onto the LAN segment it scans**. ARP and
  mDNS only work with layer-2 adjacency; a NATed or routed container will see
  almost nothing.
- IPv4 only.

## Install on an Alpine LXC

Two routes lead to the same install. The **scripted install**,
`deploy/setup-alpine.sh`, is the recommended one: it creates the service user, the
virtualenv, `config.toml` (rendered from a `setup.env` file), the OpenRC service, log
rotation and the weekly vendor list refresh, and the same command later upgrades. It is
described in [docs/deploy.md](docs/deploy.md#scripted-install-and-upgrade). The manual steps
below do the same by hand.

Run them as root inside a container that is bridged to your LAN. Alpine's `python3`
package normally includes the `venv` module; if `python3 -m venv` reports it
missing on your release, install `py3-virtualenv` and use `virtualenv` instead.

```sh
apk add python3 py3-pip git arp-scan nmap nmap-nselibs nmap-scripts logrotate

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
`bind_host` and the names in `allowed_hosts` (see [`allowed_hosts`](#allowed_hosts)), with or without an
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

How the service is run (capabilities for `arp-scan` and `nmap`, the log file, the health
check, the weekly vendor list refresh) is in [docs/deploy.md](docs/deploy.md#the-service).

### Commands

| Command | Purpose |
|---|---|
| `lanscape-atlas migrate` | Create the data directory (mode 0700) and database; prints the DB path |
| `lanscape-atlas serve [--host H] [--port P]` | Run the web app, API and MCP server |
| `lanscape-atlas update-oui` | Download and validate the IEEE OUI vendor list |
| `lanscape-atlas router-fingerprint` | Print the SHA-256 fingerprint of the router's certificate, for `[router] tls_sha256` (TLS handshake only, no login) |
| `lanscape-atlas ingest-file FILE.json` | Ingest serialized observations (useful for demos and tests) |

`serve` honors proxy headers from the addresses in `LANSCAPE_FORWARDED_ALLOW_IPS`
(comma-separated, default `127.0.0.1`). Set it to your reverse proxy's address if
the proxy is not on the same host.

## Upgrade and rollback

On the scripted install, upgrade by running the script again; it deploys `REF` from
`setup.env` (default `main`), or `--ref REF` for one run. Everything that needs the network
happens while the old version is still running, and a run that changes the code backs up
the database and floor plans first. To go back, use `setup-alpine.sh --restore`, which
restores that backup together with the matching code. Going back with `--ref <old commit>`
does not work once a migration has run. The full procedure, with every flag and what each
step does, is in [docs/deploy.md](docs/deploy.md#upgrade-and-rollback). CI rehearses an upgrade
across a migration, the rollback, and a second upgrade in an Alpine container with OpenRC
(`deploy/rehearse-upgrade.sh`); an unprivileged LXC container and real data are still unproven.

```sh
sh setup-alpine.sh --dry-run               # look first; changes nothing
sh setup-alpine.sh                         # upgrade (or first install)
sh setup-alpine.sh --restore --dry-run     # which backup and commit a rollback would use
sh setup-alpine.sh --restore               # roll back to the newest upgrade backup
```

On a manual install, take a [backup](#backup-and-restore) first, because code older than the
database cannot open it. Then stop the service, update the checkout, run
`pip install -c constraints.txt .` with the virtualenv's pip, run `lanscape-atlas migrate`,
and start the service.

Edit `setup.env`, not `config.toml`, on a scripted install, and put a setting that has no
`setup.env` key in `overrides.toml` (see [Configuration](#configuration)). The installer
regenerates `config.toml` from both and stops, naming the settings, when a hand edit would be lost
(`--discard-config-edits` overwrites them; each replaced file is kept as
`config.toml.YYYYmmdd-HHMMSS`). See [docs/deploy.md](docs/deploy.md#scripted-install-and-upgrade).

**Upgrading.** Earlier versions switched the Host check off whenever an `api_token`
was set, which includes every install made by `deploy/setup-alpine.sh`. The check
now stays on. If you reach such an install by a DNS name, through a reverse proxy, or
by an address other than `bind_host` (for example with `bind_host = "0.0.0.0"`), set
`allowed_hosts` in `config.toml` (`ALLOWED_HOSTS` in `setup.env` for the installer)
**before** upgrading; otherwise the app answers `421` until you do. The refused name
is in the `421` response and, once per name, in the log.

## Release mode

[ha-deploy](https://github.com/SDNick484/ha-deploy) can deploy this repo instead of the
installer: it builds every green merge to `main`, snapshots the data, restarts the service,
checks `/healthz`, and rolls back by itself when the new commit does not answer with its own
SHA. What it needs is in the repo:

- `deploy/app.toml`, the manifest: service `lanscape-atlas`, user `lanscape`, data
  `/var/lib/lanscape-atlas` (the installer's `backups/` left out of the snapshots), and the
  same Alpine packages as the installer (`tests/test_release.py` compares them).
- `deploy/build.sh` builds a release as an unprivileged user: a `venv --copies` with the app
  and the versions in `constraints.txt`, `config.example.toml`, and the logrotate file. ha-deploy
  installs it as `/opt/lanscape-atlas/releases/<sha>` and points `/opt/lanscape-atlas/current`
  at it.
- `deploy/openrc/lanscape-atlas` runs `current/venv/bin/python -m lanscape_atlas serve` from
  `/opt/lanscape-atlas/current` once that exists (else the installer's `/opt/lanscape-atlas/venv`),
  with the same ambient capabilities as before.
- `/healthz` reports `commit`, the first line of the release's `COMMIT` (else the installer's
  stamp), read on every request.
- `deploy/rehearse.sh`, the CI `release` job, runs the installer, then a real adopt, deploy, and
  rollback with ha-deploy in an Alpine container. ha-deploy waits for that check.

The health URL in the ha-deploy registry is the address the service listens on. The installer
binds `BIND_HOST`, the LAN address, so `127.0.0.1` does not answer: use
`http://<BIND_HOST>:8720/healthz` (the Host check always accepts `bind_host`). Only with
`BIND_HOST=0.0.0.0` does loopback answer as well.

Once `/opt/lanscape-atlas/current` exists, `setup-alpine.sh` steps aside for the code. It no
longer checks out, builds, installs, backs up, migrates, stops, or starts anything for a new
version, refuses `--restore` and `--ref` (rollback is ha-deploy's), and leaves
`/etc/init.d/lanscape-atlas` to ha-deploy. It still installs packages, keeps the service user
and data directory, renders `config.toml` from `setup.env` and `overrides.toml` (and restarts the service only when
that file changed), and installs log rotation and the weekly `update-oui` job, which runs the
release. Keep using it for settings: edit either file and run it again.

A dashboard deploy from ha-deploy ships code only and does not read either file. To change a
setting under release mode (for example `HUBITAT_URL` for [Z-Wave](#z-wave-hubitat), or a
`NOTIFY_*` key), edit `/etc/lanscape-atlas/setup.env`, or
`/etc/lanscape-atlas/overrides.toml` for a setting without a key there, and run
`setup-alpine.sh` as root. It renders `config.toml`, has the running release load it first (a
value the app refuses changes nothing), and restarts the service only when that file changed.

After adoption, `/opt/lanscape-atlas/src`, `venv`, and `.deployed-commit` are no longer used
and can be removed. A hand-made `update-oui` line in `/etc/crontabs/root` (the manual install)
still names `venv/bin/lanscape-atlas`: replace it with
`/opt/lanscape-atlas/current/venv/bin/python -m lanscape_atlas update-oui` first, or remove it
and let the installer add the weekly job.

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

## Configuration

Settings live in `$LANSCAPE_DATA_DIR/config.toml` (default data directory
`/var/lib/lanscape-atlas`). `config.example.toml` is a commented starting
point with every key; an unset key takes the default in the tables below.

On a scripted install, `config.toml` is generated: set the keys that
`deploy/setup.env.example` lists in `/etc/lanscape-atlas/setup.env`, and any other setting in
`/etc/lanscape-atlas/overrides.toml`, then run `setup-alpine.sh` again. `overrides.toml` has the
format of `config.toml` and holds only what you change; start from
`deploy/overrides.example.toml`. See [docs/deploy.md](docs/deploy.md#settings-without-a-setupenv-key).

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
| `tls_sha256` | empty | SHA-256 fingerprint of the router's certificate; set, the password is sent only to a router that presents it. 64 hex digits, colons and upper case accepted. Needs `use_ssl = true`. See [The router's certificate](#the-routers-certificate) |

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

`[hubitat]` turns on [Z-Wave](#z-wave-hubitat); leave `url` empty or remove the table to
turn it off. There is no secret: the hub's pages are read without a login.

| Key | Default | Meaning |
|---|---|---|
| `url` | none | The hub's address and nothing else: `http://` or `https://`, a host, an optional port. No user, path, query, or fragment. Use the hub's IP address, e.g. `http://192.0.2.20` |
| `retention_days` | `30` | Days of Z-Wave signal and route history kept, pruned nightly (at least 1) |

Each collector has its own table, `[collectors.<name>]`, with `enabled`,
`timeout_s`, and either `interval_s` or (for `nmap_light`) a `cron` expression.

| Collector | Default schedule |
|---|---|
| `asusrouter` | every 120 s (enabled when `[router]` is set); the scripted install writes 300 s, see below |
| `arp` | every 300 s |
| `mdns` | flushed every 60 s |
| `ssdp` | every 600 s |
| `nmap_light` | cron `17 3 * * *` (nightly) |
| `hubitat` | every 120 s, 15 s timeout; on when `[hubitat]` is set |

The router allows one admin session at a time, so polling it often can log you out of its
web UI. That is why `deploy/setup-alpine.sh` renders `interval_s = 300` for `asusrouter`
(`ASUSROUTER_INTERVAL_S` in `setup.env`, default `300`), while atlas itself uses 120 s when
the key is absent and `config.example.toml` shows 120. On a scripted install the effective
interval is the `setup.env` value; with a hand-made `config.toml` it is whatever that file
says, or 120 s. Both feed the derived presence grace below.

Setting `interval_s` on a collector clears its default `cron`, and setting `cron`
clears its default `interval_s`; setting both in one table is an error. A `cron`
string is checked when the file loads (five fields, e.g. `"17 3 * * *"`), so a bad
one stops startup before any collector runs.

Online and offline follow the newest sighting of any of a device's interfaces. With the
defaults a device goes offline 10 minutes after its last sighting (30 for phones, tablets,
and laptops). Only `arp`, `asusrouter`, and `hubitat` count when deriving the grace: the first two see
every network device by MAC address, and `hubitat` is the only source of Z-Wave sightings (a slow
`hubitat` interval lengthens the grace for every device). `mdns` and `ssdp` only add sightings, and a collector on a
`cron` schedule is ignored. So `arp` at `interval_s = 1200` gives a 40 minute grace and a
120 minute one for phones, instead of every device flapping offline between scans. Set
`presence_grace_min` and `mobile_presence_grace_min` (whole minutes, at least 1) to use your own
values, on a scripted install in `overrides.toml`.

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

The `[home_assistant]` and `[bluetooth]` tables are described with the Find page, in
[docs/bluetooth.md](docs/bluetooth.md#connecting-to-home-assistant); `[bluetooth]` has
`retention_days` (14), `flush_s` (60), `snapshot_s` (30) and `candidate_min_rssi` (-80).

Secrets can come from the environment instead of the file, and the environment wins:
`LANSCAPE_ROUTER_PASSWORD` (`[router] password`), `LANSCAPE_API_TOKEN` (`api_token`),
`LANSCAPE_HA_TOKEN` (`[home_assistant] token`) and `LANSCAPE_NOTIFY_SECRET` (`[notify]
secret`). `[hubitat]` has no secret. `LANSCAPE_DATA_DIR` moves the data directory, and `LANSCAPE_FORWARDED_ALLOW_IPS`
sets which proxies may send forwarded headers (see [Commands](#commands)). The scripted
install keeps the secrets in `/etc/lanscape-atlas/setup.env` and writes them into
`config.toml` (mode 0600).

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

## Security model

lanscape-atlas has no accounts of its own. What a caller can reach depends on one setting,
`api_token`, and on what sits in front of the port. The app serves plain HTTP (no TLS of
its own), so on the LAN a bearer token travels unencrypted unless a TLS proxy is in front.

### Who can reach what

| Path | LAN mode (no `api_token`) | Token mode (`api_token` set) |
|---|---|---|
| Pages and their form posts: `/`, `/devices`, `/devices/export.*`, `/inbox`, `/history`, `/status`, `/find`, `/topology`, `/floorplan`, and the JSON helpers under `/topology/` and `/floorplan/` | Anyone who can reach the port, read and write | The same: **the token does not protect the pages** |
| `/events` (the live update stream) | Anyone who can reach the port | The same |
| `/api/v1/*` and `/api/openapi.json` | Anyone who can reach the port, read and write | `Authorization: Bearer <token>` |
| `/mcp` | Anyone who can reach the port; every tool, including writes and deep scans | `Authorization: Bearer <token>` |
| `/metrics` (counts only) | Anyone who can reach the port | `Authorization: Bearer <token>` |
| `/healthz` (no inventory data) | Anyone who can reach the port | The same, no token |
| `/docs` (Swagger UI, the page only) | Anyone who can reach the port | The same; the page asks for the token to call the API and keeps it in the page |

These checks apply in both modes, to every path:

- The `Host` header must be `localhost`, `127.0.0.1`, `bind_host` or an `allowed_hosts` entry,
  or the answer is `421` (blocks DNS rebinding; see [`allowed_hosts`](#allowed_hosts)).
- A `POST`, `PUT`, `PATCH` or `DELETE` whose `Origin` names another host or port than the
  request's `Host` is refused with `403`, except `/mcp`, which accepts an `Origin` only on an
  allowed host. Clients that send no `Origin` (curl, API clients) are unaffected.
- Every response carries the headers listed under *Response headers* below.

The token is one static value compared in constant time. It has no scopes: whoever holds it
can do everything the pages can, including MCP writes (every change Claude makes is recorded
with actor `claude` and can be undone from History). Rotate it by setting a new value
(`API_TOKEN` in `setup.env`, then re-run the installer, or `api_token` in `config.toml`).

### Choose a setup

1. **Behind an authenticating proxy (recommended for remote access).** Publish the
   app through Cloudflare Access or another auth proxy for the web pages, for
   example at `https://atlas.example.com`. Set `api_token` so `/api` and `/mcp`
   additionally require `Authorization: Bearer <token>`; automation and MCP clients
   usually cannot complete an interactive proxy login. Add the public hostname to
   `allowed_hosts`, with or without a token. The proxy must pass the original `Host`
   header through, and must not buffer `/events` (atlas sends `X-Accel-Buffering: no`).
2. **LAN-only, no auth.** Bind to a LAN interface and set nothing else. This works,
   but **anyone who can reach the port can read and write your inventory**, including
   renaming devices, changing trust, deleting links and triggering scans. Use it only
   on a network you fully trust, and never expose the port to the internet.

### Secrets, data and outbound connections

- `config.toml` and the data directory are readable by the service user only (modes 0600
  and 0700); backups are 0600 because the database is your network inventory. The router
  password, API token, Home Assistant token and notification secret are never logged or
  shown on a page, and the errors on the Status page are redacted.
- An ntfy topic name works like a password on a public server, so logs and the Status page
  show a notification target by scheme and host only.
- Atlas connects out to: the router (`[router]`), Home Assistant (`[home_assistant]`), the
  notification target (`[notify]`), the IEEE vendor list (`update-oui`), and the hosts of
  your own LAN it scans (`arp-scan`, mDNS, SSDP, `nmap`). Pages load nothing from another site.
- The service holds `cap_net_raw` and `cap_net_admin`, and the installer runs as root next to
  a data directory the service user owns: see
  [Installer and service-account hardening](docs/deploy.md#installer-and-service-account-hardening).

### The router's certificate

The `asusrouter` collector signs in with the router's admin password on every poll. HTTPS
(`use_ssl`) encrypts it, but the certificate is **not checked** by default: these routers
sign their own, so any device on the LAN that can take over the router's address can
collect the password. Pinning closes that. With `[router] tls_sha256` set, atlas compares
the certificate on each new connection and sends nothing at all to any other one, and it
never falls back to plain HTTP. Without it, atlas logs one warning at startup. With
`use_ssl = false` the password travels unencrypted and there is no certificate to pin.

To set it up, as the service user on the app host:

```sh
su -s /bin/sh lanscape -c '/opt/lanscape-atlas/venv/bin/python -m lanscape_atlas router-fingerprint'
```

The command makes a TLS handshake with the configured router and prints the certificate's
fingerprint; it sends no request and no password. Compare the output with the SHA-256
fingerprint your browser shows for the router's page (in the certificate details), so that
you do not pin an impostor. Then set `ROUTER_TLS_SHA256` in `setup.env` and run the
installer again, or set `tls_sha256` in `config.toml` on a manual install and restart. In
[release mode](#release-mode) use `/opt/lanscape-atlas/current/venv/bin/python` instead.

A firmware update, a factory reset, or a renewed certificate can change the fingerprint.
The `asusrouter` run then fails with "the router's certificate does not match". Read the
new one and compare it in the browser again before you replace the old value.

### Response headers

Every response carries `Content-Security-Policy` (`default-src 'self'`,
`frame-ancestors 'none'`, `base-uri 'none'`, `object-src 'none'`, `form-action 'self'`),
`X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` and
`X-Frame-Options: DENY`. Device names come from the network (mDNS, SSDP, Bluetooth), so
the policy keeps a missed escape from becoming script: there is no inline script or style,
and nothing loads from another site. `/docs` additionally allows `data:` images, which the
Swagger UI stylesheet uses. The floor plan image keeps its own stricter policy. A reverse
proxy may add headers of its own; it need not repeat these.

## Troubleshooting

The first places to look are the **Status** page (each collector's last success and last
error, redacted) and the log, `/var/log/lanscape-atlas.log` on the Alpine install
(`tail -f` it while you reproduce the problem).

| Symptom | Likely cause and fix |
|---|---|
| The UI does not open from another machine | `bind_host` is `127.0.0.1` by default. Set it to the container's LAN address (or `0.0.0.0`) and restart: `rc-service lanscape-atlas restart`. |
| `421` and a message naming a Host | The name or address you typed is not allowed. Add it to `allowed_hosts` **with a port pattern** (`"192.0.2.50:*"`), or the bare name for a proxy on 80 or 443. See [`allowed_hosts`](#allowed_hosts). |
| `403` "cross-origin request refused" on a form or button | The browser sent an `Origin` that differs from the `Host`. Behind a reverse proxy, make it pass the original `Host` header. |
| `401` `{"detail": "unauthorized"}` from `/api`, `/mcp` or `/metrics` | `api_token` is set; send `Authorization: Bearer <token>`. The pages do not need it. |
| No devices, or only a few | The host must be bridged onto the segment it scans (see [Requirements](#requirements)). Check `scan_interface`, and the Status page for an `arp` error: `arp-scan` needs `cap_net_raw`, which the init script grants on OpenRC 0.45 or newer. |
| Devices flap offline between scans | The presence grace is derived from the slowest `arp` or `asusrouter` interval. Raise `presence_grace_min`, on a scripted install in `/etc/lanscape-atlas/overrides.toml`; see [Configuration](#configuration). |
| No vendor names | `lanscape-atlas update-oui` downloads the vendor list; until then a small packaged sample is used. |
| `rc-service lanscape-atlas status` says `crashed` | The service failed 5 times in 5 minutes. Read the log, fix the cause, then `rc-service lanscape-atlas zap` and `rc-service lanscape-atlas start`. A config error names the key (for example `bind_port`); an unknown key is only a warning. |
| `database schema version N is newer than supported` | Older code found a database a newer version migrated. Run the newer version again, or `setup-alpine.sh --restore` (see [Upgrade and rollback](#upgrade-and-rollback)). |
| A deep scan finds nothing new, and the log says `deep scan of device N failed: CollectorError: nmap exited 1: NSE: failed to initialize the script engine` | nmap's script engine is missing. On Alpine: `apk add nmap-nselibs nmap-scripts`, or run `setup-alpine.sh` again, which installs them. No restart is needed. |
| The Status page shows the `hubitat` collector failing | Check `url` is the hub's address only and that hub login security is off in Hubitat (Atlas does not log in). A hub that is restarting is refused for a poll or two and recovers by itself. See [Z-Wave (Hubitat)](#z-wave-hubitat). |
| The Z-Wave hub node is not linked to a device | `url` has a host name, or no device holds that IPv4 address as its lease. Use the hub's IP address. |
| The Status page says the router's certificate does not match the pinned one | A firmware update, a factory reset, or a renewed certificate changes it, and so does another device answering at the router's address. Run `lanscape-atlas router-fingerprint`, compare the result with what your browser shows, and only then update `ROUTER_TLS_SHA256`. See [The router's certificate](#the-routers-certificate). |
| The router logs you out of its web UI | The ASUS collector uses the router's one admin session. Raise `interval_s` for `asusrouter` (the scripted install uses 300 s). |
| Find says Home Assistant is unreachable | See [docs/bluetooth.md](docs/bluetooth.md#connecting-to-home-assistant) for the log line to look for. Check the URL (scheme, host and port) and that the token is from an administrator account. |
| The installer exits with status 3 | A private repository: it printed a deploy key. Add it under the repository's Deploy keys and run the script again. |
| The installer stopped and names a setting in `config.toml` | A hand edit would be lost. Move it into `setup.env` or `overrides.toml`, as the list says, or re-run with `--discard-config-edits`. |
| The installer says `overrides.toml` was refused, or that the app refuses a value | Nothing was changed, and the service was not touched. The message names the key: correct it in `/etc/lanscape-atlas/overrides.toml` (or `setup.env`) and re-run. See [docs/deploy.md](docs/deploy.md#settings-without-a-setupenv-key). |
| `/healthz` answers 503 | The database did not answer within 2 s, or the scheduler is not running (starting up or shutting down). See [health and metrics](#http-api-health-and-metrics). |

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

## Z-Wave (Hubitat)

Atlas reads the Z-Wave network from a Hubitat hub and shows what the hub knows: which
Z-Wave devices exist, which route each one takes to the hub, how strong its signal is, and how
both changed over time. It is for finding a misbehaving device, deciding where a repeater
would help, and replacing a dead switch without losing its name, place, and notes. It is
**read-only**: Atlas never writes to the hub or the mesh. Inclusion, exclusion, and repair
stay in Hubitat's own pages.

### Turn it on

Set the hub's address in `[hubitat]` in `config.toml`, or on a scripted install set
`HUBITAT_URL` in `/etc/lanscape-atlas/setup.env` and run the installer again:

```toml
[hubitat]
url = "http://192.0.2.20"
```

- The value is only the hub's address: `http://` or `https://`, a host, and an optional port.
  A user, path, query, or fragment is refused at startup, and by the installer before it
  changes anything.
- **Hub login security must be off.** The collector sends two `GET` requests, to
  `/hub/zwaveDetails/json` and `/hub2/roomsList`, every 120 seconds and never logs in. With
  Hubitat's hub security on, those requests are refused and the Status page shows the
  `hubitat` collector failing.
- **Use the hub's IP address, not a host name.** The mesh links its hub node to the device
  that holds that IPv4 address as its lease. Give the hub a fixed lease (or a DHCP reservation)
  so the address does not move. With a host name, or an address no device holds, the hub node
  is still drawn but is not tied to a device.
- On a scripted install under [Release mode](#release-mode), a dashboard deploy does not
  render `setup.env`; run `setup-alpine.sh` as root to apply a change.

Each Z-Wave device becomes an Atlas device with an interface `hubitat:<Hubitat device id>`,
named and typed from Hubitat (a name you set yourself always wins). A node Hubitat lists
with no device behind it is a **ghost**; it is not a device (see Status below). Z-Wave
devices never expire on their own, so a dead switch stays until you forget it.

### Where it shows up

- **Inbox:** a new Z-Wave device is listed like any new device, with a *Z-Wave* tag and its
  Hubitat room where the IP and vendor would be. The first poll after you turn Z-Wave on is the
  baseline: it creates the devices but announces none of them as new.
- **Status:**
  - *Hubitat rooms* lists each Hubitat room with the place it is mapped to and the place whose
    name is closest. Nothing is mapped until you press *Map*. Mapped rooms place their devices
    (room only, no point) on the next poll, as the `collector:hubitat` actor, so History shows
    it and Undo works. A device you place yourself stays where you put it.
  - *Z-Wave ghosts* lists ghost nodes by node id. Remove them in Hubitat's Z-Wave details page.
  - The `hubitat` collector has its own row, like the router.
- **Topology:** with `[hubitat]` set, a **Network | Z-Wave** tab pair appears. The Z-Wave tab
  draws the hub, the repeaters, and the end devices. A line is a hop that at least one device
  routes through; thicker means more routes. A weak hop is amber and dashed, a ghost is red.
  Click a node to light up its route and every device that routes through it. The layout is
  automatic and is never saved.
- **Device page:** a *Z-Wave* panel with the route by name, speed, signal, packet errors,
  neighbours, route changes, last heard, node id, security, and driver; the devices it relays
  for (they lose their path while it is out); a 30-day signal sparkline; and the route
  changes. The state reads in the mesh, failed (Hubitat), or left the mesh.
- **Floor plan:** a *Z-Wave* toggle (off by default, nothing saved) draws the current routes
  between placed devices, using the point if set, else the room's centroid. Devices not on the
  plan are counted in the legend, and the hub's hops are drawn only when the device that holds
  the hub's address is on the plan.
- **HTTP API:** `GET /api/v1/zwave/mesh` (nodes, hops, ghosts, and devices that left the
  mesh), `GET /api/v1/devices/{id}/zwave?days=30` (the device panel's data),
  `GET /api/v1/hubitat/rooms`, and `PUT /api/v1/hubitat/rooms/{id}/place` (the room mapping).
- **MCP:** `get_zwave_mesh`, the same data as `GET /api/v1/zwave/mesh`. There are no Z-Wave
  write tools.

A hop is **weak** when the far node's signal is -15 dB or lower, it has any packet errors, or
its route is three or more hops.

### Replace a device

1. Exclude the old switch in Hubitat. After two polls (about four minutes) it has left the
   mesh: it stays in Atlas, goes offline, and its page says so.
2. Include the new switch in Hubitat and give it the same name. The next poll adds it to
   the Inbox as a new device.
3. In the Inbox, press **Replaces <old name>** on the new device. It appears when the new
   device's Hubitat name matches (ignoring case and extra spaces) that of a device that
   has left the mesh. For a renamed or misspelled replacement, use the claim search on the
   same card.
4. The old device keeps its id, name, notes, place, point, and online/offline alert setting, and
   the new device is merged into it in one History batch. Undo restores both. The old device's
   page then shows both Z-Wave interfaces, so the history before and after the swap stays visible.

### Alerts and failed polls

A new Z-Wave device sends the same `new_device` notice as any other, with "Z-Wave" and its
place (or Hubitat room) where the vendor would be. Offline and online notices work as for
network devices and are off until you set **Online/offline alerts** to `on` on the device's page
and keep `online` and `offline` in `[notify] events`. See [Notifications](#notifications).

A Z-Wave device counts as online while its node is in the mesh and Hubitat reports it `OK`.
Hubitat's own last-heard time is shown but does not decide presence.

**A failed or rejected poll freezes presence for devices that are only Z-Wave.** A hub that is
rebooting or restarting its Z-Wave stack can answer with no nodes or a few. Atlas refuses such
a poll (an empty list while devices are in the mesh, at least two and more than half of the
devices missing at once, or `enabled` or `healthy` false), writes nothing, and does not let those devices
go offline, so a hub reboot sends no offline alerts. A device leaves the mesh only after it is
missing from two successful polls in a row. The Status page shows the collector failing until a
poll succeeds. A poll with an empty rooms list leaves devices in their places and keeps their
Hubitat room hint, and the rest of the poll is ingested as usual.

Z-Wave signal and route history is kept `[hubitat] retention_days` (30 by default).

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

On a scripted install, set these in `setup.env` instead (`NOTIFY_URL`, `NOTIFY_KIND`,
`NOTIFY_SECRET`, `NOTIFY_EVENTS`, `NOTIFY_RANDOM_MACS`, `NOTIFY_QUIET_HOURS`; see
`deploy/setup.env.example`), and `hold_min` and `timeout_s` in
[`overrides.toml`](#configuration), and re-run the installer.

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

### Home Assistant

To get a phone notification through the Home Assistant Companion app, create an automation
with a **Webhook** trigger (POST, local only) and point atlas at it with `kind = "webhook"`
and `url = "http://ADDRESS:8123/api/webhook/WEBHOOK_ID"`. Use a long random webhook ID: anyone
on the LAN who knows it can trigger the automation. Atlas always verifies TLS, so if Home Assistant
serves HTTPS, use `https://` and the host name on its certificate (for example
`https://ha.example.com/api/webhook/WEBHOOK_ID`), resolved to Home Assistant's LAN address:
`local_only` refuses a request that arrives through a public proxy. The automation can read every field of
the payload, for example:

```yaml
triggers:
  - trigger: webhook
    webhook_id: atlas-new-device-CHANGE-ME
    allowed_methods: [POST]
    local_only: true
conditions:
  - condition: template
    value_template: "{{ trigger.json.event == 'new_device' }}"
actions:
  - action: notify.mobile_app_PHONE
    data:
      title: "{{ trigger.json.title }}"
      message: "{{ trigger.json.message }}"
      data:
        clickAction: https://atlas.example.com/inbox
mode: queued
```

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
all use that value. The Status page, `GET /api/v1/status`, and `/healthz` also show the commit
that was deployed: the first line of `COMMIT` in the release under [release mode](#release-mode),
else the installer's `/opt/lanscape-atlas/.deployed-commit`. The commit is shown as unknown when
neither is there or readable, which is the case for a source checkout. Release notes are
in [CHANGELOG.md](CHANGELOG.md).

## HTTP API: health and metrics

Two read-only endpoints for monitoring, outside `/api/v1`. They have no response model and
are not in the OpenAPI spec: `/healthz` is a small fixed JSON object and `/metrics` is
Prometheus text. Both still pass the `Host` check (`allowed_hosts`).

`GET /healthz` (and `HEAD`) is 200 when the database answers and the scheduler is running,
and 503 otherwise. It never needs the bearer token and returns no inventory data:

```json
{"status": "ok", "database": "ok", "scheduler": "running", "commit": "0123456789abcdef0123456789abcdef01234567"}
```

`database` is `ok` or `unavailable` (no answer within 2 s, or an error); `scheduler` is
`running`, or `stopped` while it is starting up or shutting down. `commit` is the deployed
commit (see [Version](#version)), or `null` when none is recorded; a 503 carries it too. The
OpenRC init script, the installer's smoke test, and ha-deploy ([release mode](#release-mode))
use it.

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
`rename_room`, `get_collector_status`, `get_zwave_mesh`.

`get_collector_status` is `GET /api/v1/collectors`: per collector, when it last worked, its
last (redacted) error and how many runs in a row have failed. Drawing on the floor plan,
the plan image, its scale, units and layout, and the nightly expiry jobs are not tools.

Everything Claude writes is recorded with actor `claude`. It appears in History as
its own batch and can be undone like any other change. Tool output never includes
router credentials or raw configuration.

The server does not yet use the shared helpers from
[mcp-server-shared](https://github.com/SDNick484/mcp-server-shared) (there is no `shared.lock`
in this repository) and could adopt them through that repository's sync tooling.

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
job. Tests never touch the network. [CLAUDE.md](CLAUDE.md) sums up the gate, the rules,
and what changes together.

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

  For a Hubitat capture, save the two pages the collector reads (`/hub/zwaveDetails/json` and
  `/hub2/roomsList`) and pass both with `--hubitat`:

  ```sh
  python scripts/anonymize.py --seed SOME_SEED --hubitat zwaveDetails.json roomsList.json --out-dir fixtures/
  ```

  It writes `hubitat_zwave_details.json` and `hubitat_rooms.json` into the folder. Device names
  become `Light 1`, `Light 2`, and so on, room names `Room A`, `Room B`, and so on, and Hubitat
  device ids are renumbered from 101, the same in both files. Node ids, routes, and signal
  values are kept. Every other string goes through `--names` and the address rewriting. Review
  the output for any field the hub added that the script does not know about, such as a
  driver type that names a person's custom code.

Neither tool detects bare 12-hex-digit MACs without separators (for example
`aabbccddeeff`). Review such values by hand before committing.

## Known limitations

What has not been seen on real equipment is listed, with a step to check each claim, in
[HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md).

- IPv4 only.
- Links behind unmanaged switches cannot be discovered; draw them manually in the
  Topology view.
- Phones and other devices with randomized MACs appear as new interfaces until you
  claim them onto a device in the Inbox.
- The ASUS router collector has only been tested against a simulated router.
- Z-Wave is read from Hubitat only, one hub, and read-only. It was built against a Hubitat
  C-7 on firmware 2.5.3; only the node state `OK` has been seen in a capture, so any other
  value is shown as reported and treated as not healthy.
- A Hubitat device that is not on the Z-Wave radio (Zigbee, virtual, cloud) is not shown.

## Roadmap

| Phase | Scope |
|---|---|
| 2 (done) | Floor plan: upload an image or SVG, draw rooms, drag devices onto them |
| 3 (done) | Bluetooth "Find" via Home Assistant and ESP32/ESPHome Bluetooth proxies, with rough room location |
| 4 (done) | New-device and online/offline notifications, to Home Assistant through a webhook trigger or to ntfy. Publishing devices to Home Assistant as MQTT entities is not planned. |
| 5 (done) | Z-Wave devices and mesh routes from a Hubitat hub (read-only). |

## License

MIT. See [LICENSE](LICENSE).
