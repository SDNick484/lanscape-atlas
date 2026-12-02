# Bluetooth (Find)

Part of the [lanscape-atlas README](../README.md). This page is the manual for the Find page and
its Home Assistant connection; the general settings are in the README's
[Configuration](../README.md#configuration).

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

## Prerequisites

- Home Assistant with the **Bluetooth** integration and at least one proxy (ESPHome
  Bluetooth proxy, or a local adapter).
- A **long-lived access token** from an **administrator** account (profile page, *Security*,
  *Long-lived access tokens*). Home Assistant only allows the `bluetooth/subscribe_advertisements`
  command for administrators, so a token from a non-admin user is refused. The token is a
  secret: it can control your whole Home Assistant. Keep it out of the repository and out of
  logs; lanscape-atlas redacts it from its own output.

## Connecting to Home Assistant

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

## Android phones

A phone is only findable while something advertises. Install the Home Assistant Companion
app and, under *Settings*, *Companion app*, *Manage sensors*, turn on **BLE Transmitter**.
Pick an advertise mode (*Balanced* is a reasonable start; *Low latency* is faster but uses
more battery) and leave *Transmit power* at its default. Then exempt the app from battery
optimisation (Android *Settings*, *Apps*, Home Assistant, *Battery*, *Unrestricted*);
otherwise Android throttles the app and "last heard" lags by many minutes. The sensor
exposes the iBeacon ID (UUID, major, minor); the candidate list shows the same identity as
`<uuid>/<major>/<minor>`.

## Claiming a device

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

## Linking scanners

Room-level location comes from where each proxy is. On the **Status** page, under
**Bluetooth scanners**, link each proxy to the atlas device it runs on, then give that
device a room on the floor plan. The page suggests devices whose name matches the proxy
or whose Wi-Fi MAC plus 2 equals the proxy's Bluetooth address (an ESP32's Bluetooth MAC
is usually its Wi-Fi MAC plus 2). An unlinked scanner still records sightings, but
without a room. API: `GET /api/v1/ble/scanners` and
`PUT /api/v1/ble/scanners/{id}/device` with `{"device_id": ...}` (null unlinks). MCP:
`list_ble_scanners` and `link_scanner`.

## What is findable

| Kind | How it is matched | What "last heard" means |
|---|---|---|
| Android phone | HA Companion app "BLE Transmitter" iBeacon (UUID, major, minor) | Current, to about one snapshot interval (default 30 s). Lags if Android battery optimisation throttles the app. |
| Beaconing remote (advertises every few seconds) | Static or public address | Current, to about one snapshot interval. |
| Press-to-advertise remote | Static or public address | When it was last pressed. |
| Headphones with a stable address | Static or public address | Last time they were idle and nearby. Many go silent while connected. |
| Anything with a rotating address | Not matched | Not findable. Never shown. |

The Find page badge (steady, intermittent, not heard in 24 hours) comes from observed
behaviour, so you can see which devices are reliable.

## ESPHome example

`deploy/esphome/ble-proxy.example.yaml` is a generic classic-ESP32 proxy: passive scanning
with a moderate duty cycle (a Wi-Fi ESP32 shares one radio), and only `!secret` references
for credentials. It is a reference. Adopt your proxies in Home Assistant's ESPHome
integration and keep the real per-proxy YAML and `secrets.yaml` there, not in this
repository.

## Limitations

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
