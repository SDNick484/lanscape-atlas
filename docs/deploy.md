# Deployment on Alpine

Part of the [lanscape-atlas README](../README.md), which has the short install, the
[configuration](../README.md#configuration) tables and the
[security model](../README.md#security-model). This page is the detail behind them: how the
service runs, what the scripted installer does, how to upgrade and roll back, and why the
installer is written the way it is.

## The service

`arp-scan` and `nmap` need raw sockets. The init script grants
`cap_net_raw` and `cap_net_admin` to the unprivileged `lanscape` user through
`capabilities="^cap_net_raw,^cap_net_admin"` and exports `NMAP_PRIVILEGED=1` so
nmap uses them. Ambient capabilities under `supervise-daemon` require
**OpenRC 0.45 or newer**; on older versions run the service as root, or set file
capabilities on the binaries and remove the `NMAP_PRIVILEGED` line. Why the init script
does not use file capabilities itself: see [Installer and service-account hardening](#installer-and-service-account-hardening).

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
not count as unhealthy. See [HTTP API: health and metrics](../README.md#http-api-health-and-metrics).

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

The scripted install (below) sets this up for you (as a weekly `/etc/periodic` job).

## Scripted install and upgrade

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
there and the service was never stopped. The new code then loads the new `config.toml` (from a
temporary virtualenv, as `lanscape`), so a value the app refuses ends the run there as well.
Only then does it stop the service, install from those wheels (no network), back up the database and the
floor plans (`lanscape-atlas backup`, as `lanscape`; last three kept) when the code
changed, render `config.toml` from `setup.env` and `overrides.toml`, migrate and start the service. It finishes by refreshing the vendor list (`update-oui`; a failed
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
  `config.toml`, with its owner and mode, while the app checks it or it is replaced), removed
  when the script exits, whatever the outcome. The hand-edit checks and `--dry-run` render
  `config.toml` in memory only, and its secrets are never written outside its own directory.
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
  `/etc/crontabs/root` already has an `update-oui` line (the manual install in the [README](../README.md#install-on-an-alpine-lxc)), no
  job is added.

**The router interval.** `ASUSROUTER_INTERVAL_S` defaults to `300` here: the router allows
one admin session at a time, and polling it more often can log you out of its web UI. That is
not atlas's own default, which is 120 s when `interval_s` is absent (and what
`config.example.toml` shows); see [Configuration](../README.md#configuration).

Edit `setup.env`, not `config.toml`: the latter is regenerated from `setup.env` on every
run. Its second line, `# sha256: ...`, lets the script recognise a hand edit. If a hand
edit to `config.toml` would be lost or changed by the new render, the script stops
before replacing it, leaves it unchanged, and lists those settings by name (never their
values), each with the `setup.env` key that controls it, or a note that it belongs in
`overrides.toml` (below). Move them there and re-run, or re-run with `--discard-config-edits` to overwrite them. If every setting in
the edited file already equals the new render (for example, you copied a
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

### Settings without a `setup.env` key

`/etc/lanscape-atlas/overrides.toml` is optional and holds the settings that `setup.env` has
no key for: the presence grace, most retention times, the Bluetooth timings, `hold_min` and
`timeout_s` of the notifications, and the collectors' schedules, timeouts, and `enabled`. It
has the format of `config.toml`, with only what you want to change:

```toml
presence_grace_min = 20

[collectors.nmap_light]
cron = "30 4 * * *"
```

Start from `deploy/overrides.example.toml`, and run the script again after a change. It applies
the file after `setup.env`; `config.example.toml` lists every setting. A setting you remove, or
the whole file, goes back to the default on the next run. The script only reads the file.

- `cron` replaces the collector's `interval_s`, and the reverse. With a `cron` for `asusrouter`,
  `ASUSROUTER_INTERVAL_S` is not used, and the script says so.
- The script refuses the file when it is not valid TOML, is a symbolic link, is not owned by
  root, or can be written by group or others. It also refuses a key that `setup.env` controls
  (it names the one to use), `data_dir`, and a key that `config.example.toml` does not have.
- The app checks the values. The version being installed loads the new `config.toml` before the
  service is stopped (in [release mode](../README.md#release-mode), the running release does,
  before `config.toml` is replaced), so a value out of range ends the run with nothing changed.
- Messages name the key and never the value. `--dry-run` does everything but the app's check.

A version of the script from before `overrides.toml` does not read the file. If your copy is
that old and `config.toml` has a hand edit, it stops and asks for a `setup.env` key: put the
setting in `overrides.toml` and run the current script instead. `--restore` leaves
`config.toml` as it is, but deploying such an old commit with `--ref` renders it without the
overrides until you upgrade again.

## Upgrade and rollback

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

CI runs all of this for every change (`deploy/rehearse-upgrade.sh`, the `rehearse-upgrade`
job), as root in an Alpine container with OpenRC. It installs an older commit, upgrades it
across a schema migration, looks with `--restore --dry-run`, rolls back with `--restore`,
upgrades again, and tries a commit that cannot be built. After each step it checks the commit,
the schema, the dependency versions, a named device, and a floor plan image. Still unproven: an
unprivileged LXC container, OpenRC as the init of a real host, a restore of real (larger) data,
`--restore FILE` and `--ref` with `--restore` (tested only with a stubbed system), and a restore
that fails halfway (the same).

## Installer and service-account hardening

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
(including busybox `sh` in an Alpine container). CI also runs the whole installer as root with
OpenRC in an Alpine container (`deploy/rehearse.sh` and `deploy/rehearse-upgrade.sh`), but
plants no link there: the refusals themselves were not tested as root. An unprivileged LXC
container was not tested, and file capabilities were not tested at all.
