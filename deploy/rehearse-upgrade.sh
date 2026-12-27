#!/bin/sh
# CI: rehearse the installer's own upgrade and rollback, from a real older version, in a
# throwaway Alpine container with OpenRC.
#
#   docker run --rm --cap-add NET_ADMIN --cap-add SYS_PTRACE -v "$PWD":/src:ro alpine:3.24 \
#       sh /src/deploy/rehearse-upgrade.sh
#
# The capabilities are needed for the same reasons as in deploy/rehearse.sh, which rehearses
# ha-deploy's release mode. /src needs the history back to OLD (`fetch-depth: 0` in CI). It
# tests the commit that is checked out (HEAD, "NEW" below), not uncommitted changes:
#   1. installs OLD with --ref, with OLD's own script
#   2. adds a device, gives it a name, and uploads a floor plan image, through the app
#   3. upgrades to NEW, starting from the copy of OLD's script (it hands over to NEW's):
#      the schema is migrated, the data is intact, and one backup is named after OLD
#   4. adds a second device, which the backup does not have
#   5. --restore --dry-run names that backup and OLD, and changes nothing
#   6. --restore, from the installed checkout, whose script the restore itself replaces: OLD runs
#      with its schema, its dependencies, and the data of step 3; the second device is only in
#      replaced-<time>/; config.toml and setup.env are untouched
#   7. upgrades to NEW again: the restored data is migrated and intact
#   8. an upgrade to a commit that cannot be built fails before the service is stopped, and
#      NEW stays up, in the same process
# Prints "ALL OK" last.
# What it cannot show: OpenRC as PID 1, an unprivileged LXC container, file capabilities, and
# the real LAN, router, settings, and data. It needs the network for Alpine's and Python's
# package indexes (and tries the IEEE vendor list, which is never fatal).
set -eu

# The version to upgrade from: a merge to main shortly before schema migration 11 (Z-Wave), so
# the upgrade crosses a real migration and changes real dependencies (17 installed packages
# when this was written), and the restore takes both back. It is new enough to have what the
# steps need: constraints.txt, backups named after the commit, and the commit on /healthz. Its
# pins need musl wheels for the Python of the Alpine release CI uses: when a newer Python has
# none for them, move OLD to a later commit that is still behind a migration (and OLD_SCHEMA
# and the /zwave/mesh probe with it).
OLD=0bad89a1fb53932b2ad64758b7813abb0c743917
OLD_SCHEMA=10

REHEARSAL="Upgrade rehearsal"
# shellcheck source-path=SCRIPTDIR source=rehearse-lib.sh
. "$(dirname "$0")/rehearse-lib.sh"

SRC=$DEST/src
VENV=$DEST/venv
STAMP=$DEST/.deployed-commit
BACKUPS=$DATA/backups
ORIGIN=/srv/origin/lanscape-atlas.git
WORK=/srv/origin/work
T=/tmp/rehearsal
CLIENT=$T/client.py
DEVICE="Rehearsal switch"
DEVICE2="Added after the upgrade"

dump() {
	printf '\n---- state\n'
	rc-service $SERVICE status 2>&1 || true
	echo "service: pid '$(server_pid)', $(where)"
	echo "healthz: $(curl -s -m 5 "${HEALTH:-}" 2>&1 || true)"
	echo "deployed commit: $(cat $STAMP 2>&1 || true)"
	echo "checkout: $(git -C $SRC log -1 --format='%H %s' 2>&1 || true)"
	echo "database schema: $(db_schema 2>&1 || true)"
	ls -la $DEST $DATA $DATA/floorplan $BACKUPS $DATA/replaced-* 2>&1 || true
	if [ -f $LOG ]; then printf '\n---- %s\n' $LOG; tail -n 80 $LOG; fi
	return 0
}

# installer NAME STATUS SCRIPT [ARGS]: run it, print its whole output, and check its exit status.
installer() {
	name=$1
	want=$2
	shift 2
	echo "running: sh $*"
	t0=$(date +%s)
	rc=0
	sh "$@" >"$T/$name.log" 2>&1 || rc=$?
	echo "::group::installer output: $name"
	cat "$T/$name.log"
	echo "::endgroup::"
	echo "exit status $rc after $(($(date +%s) - t0)) s"
	[ "$rc" = "$want" ] || fail "the installer ($name) exited with $rc, expected $want"
	[ ! -e /run/lanscape-atlas-setup.lock ] || fail "the installer ($name) left its lock"
	[ -z "$(find $DEST -maxdepth 1 -name '.build.*')" ] || fail "the installer ($name) left a build directory"
}
says() {   # says NAME TEXT: the installer's output has it
	grep -qF -- "$2" "$T/$1.log" || fail "the installer ($1) did not say: $2"
}
says_not() {
	if grep -qF -- "$2" "$T/$1.log"; then fail "the installer ($1) said: $2"; fi
}

client() { python3 -I "$CLIENT" "http://$IP:$PORT" $CONF "$@"; }
has_device() { client names >"$T/names" || fail "cannot list the devices"; grep -qxF -- "$1" "$T/names"; }
# As the service user, so that root never creates a file beside the live database.
db_schema() {
	su-exec $SVC_USER python3 -I -c '
import sqlite3
print(sqlite3.connect("file:'$DATA'/atlas.db?mode=ro", uri=True).execute("PRAGMA user_version").fetchone()[0])'
}
schema_of() {   # schema_of COMMIT: the SCHEMA_VERSION in its source
	git -C $ORIGIN show "$1:src/lanscape_atlas/store/db.py" | sed -n 's/^SCHEMA_VERSION = \([0-9]*\)$/\1/p'
}

# runs COMMIT SCHEMA MESH: what is up is that commit. /healthz reads the commit from the
# installer's stamp, so it does not prove which code answers. The schema does, and so does
# the status of an API route that only NEW has (MESH: 404 or 200).
runs() {
	wait_commit "$1" || fail "health reports '$(health_commit)', expected $1"
	rc-service $SERVICE status >/dev/null 2>&1 || fail "rc-service does not report $SERVICE started"
	[ "$(server_exe)" = "$(readlink -f /usr/bin/python3)" ] && [ "$(server_cwd)" = $DEST ] ||
		fail "the service runs $(where)"
	got=$(db_schema) || fail "cannot read the database's schema version"
	[ "$got" = "$2" ] || fail "the database has schema $got, expected $2"
	got=$(client status /api/v1/zwave/mesh) || fail "the API does not answer"
	[ "$got" = "$3" ] || fail "/api/v1/zwave/mesh answers $got, expected $3: another version is running"
	git -C $ORIGIN show "$1:constraints.txt" >"$T/constraints.txt"
	pins=$($VENV/bin/python -I -B - "$T/constraints.txt" <<'PY'
import re
import sys
from importlib.metadata import PackageNotFoundError, version

checked, wrong = 0, []
for line in open(sys.argv[1], encoding="utf-8"):
    pin = re.match(r"([A-Za-z0-9._-]+)==([^\s;]+)", line)
    if not pin:
        continue
    try:
        got = version(pin[1])
    except PackageNotFoundError:
        continue  # a development tool, or for another platform
    checked += 1
    if got != pin[2]:
        wrong.append(f"{pin[1]} is {got}, pinned to {pin[2]}")
print("; ".join(wrong) if wrong else f"{checked} packages")
sys.exit(1 if wrong or checked < 20 else 0)
PY
	) || fail "the virtualenv does not match the constraints.txt of $1: $pins"
	cmp -s "$SRC/deploy/openrc/$SERVICE" /etc/init.d/$SERVICE || fail "the init script is not the checkout's"
	[ "$(git -C $SRC rev-parse HEAD)" = "$1" ] || fail "the checkout is at $(git -C $SRC rev-parse HEAD)"
	ok "$1 runs: health, schema $2, /zwave/mesh $3, and $pins at its pinned versions"
}
data_intact() {
	got=$(client device "$DEVICE_ID") || fail "$1: device $DEVICE_ID is gone"
	[ "$got" = "$DEVICE (set by user)" ] || fail "$1: device $DEVICE_ID is '$got'"
	got=$(client plan-sha256) || fail "$1: the floor plan image is not served"
	[ "$got" = "$PLAN_SHA" ] || fail "$1: the floor plan image is $got, expected $PLAN_SHA"
	ok "$1: the device keeps its name, and the floor plan image is the one uploaded"
}
backups() { find $BACKUPS -mindepth 1 -maxdepth 1 | sed 's#.*/##' | sort; }
backups_are_old() {   # backups_are_old N: exactly N archives, each named after OLD
	backups >"$T/backups"
	cat "$T/backups"
	[ "$(wc -l <"$T/backups")" -eq "$1" ] || fail "expected $1 backup(s) in $BACKUPS"
	[ "$(grep -cE "^atlas-backup-[0-9]{8}-[0-9]{6}-$OLD\.tar\.gz\$" "$T/backups")" -eq "$1" ] ||
		fail "a backup is not named after $OLD"
}
# The files the owner's settings are in: content, owner, and mode.
settings_print() { sha256sum $CONF $ENV_FILE; stat -c '%n %a %U:%G' $CONF $ENV_FILE; }
# Everything a --dry-run must leave alone. The live database is left out (the service writes
# it), and the data directory's own entries are listed by name.
host_print() {
	find $DEST /etc/lanscape-atlas /etc/init.d/$SERVICE /etc/logrotate.d/$SERVICE \
		/etc/periodic/weekly $BACKUPS $DATA/floorplan $CONF \
		-exec stat -c '%n %F %s %Y %a %U:%G' {} + | sort
	find $DATA -mindepth 1 -maxdepth 1 ! -name 'atlas.db*' | sort
	echo "pid $(server_pid)"
}

mkdir -p $T
cat >"$CLIENT" <<'PY'
"""client.py BASE_URL CONFIG COMMAND [ARG]: the few requests the rehearsal makes to the app."""

import hashlib
import json
import struct
import sys
import tomllib
import urllib.error
import urllib.request
import zlib

base, conf, command, *args = sys.argv[1:]
with open(conf, "rb") as fh:
    token = tomllib.load(fh)["api_token"]


def request(path, data=None, method=None, headers=None):
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
    return urllib.request.urlopen(req, timeout=30)


def api(path, body=None, method=None):
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    data = None if body is None else json.dumps(body).encode()
    with request("/api/v1" + path, data, method, headers) as resp:
        return json.load(resp)


def chunk(kind, data):
    crc = struct.pack(">I", zlib.crc32(kind + data))
    return struct.pack(">I", len(data)) + kind + data + crc


def png(width, height):
    rows = b"".join(b"\0" + bytes((x * y) % 256 for x in range(width)) for y in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    body = chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body


def upload():
    """The floor plan page's upload form; prints the image's SHA-256."""
    image = png(120, 80)
    with request("/floorplan") as resp:
        cookie = resp.headers["Set-Cookie"].split(";")[0]
    csrf = cookie.split("=", 1)[1]
    mark = "rehearsal-boundary"
    form = (
        f'--{mark}\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n{csrf}\r\n'
        f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="plan.png"\r\n'
        "Content-Type: image/png\r\n\r\n"
    ).encode()
    form += image + f"\r\n--{mark}--\r\n".encode()
    kind = f"multipart/form-data; boundary={mark}"
    with request("/floorplan/plan", form, "POST", {"Cookie": cookie, "Content-Type": kind}) as r:
        if "saved=plan" not in r.url:
            sys.exit(f"the upload ended at {r.url}")
    print(hashlib.sha256(image).hexdigest())


try:
    if command == "add-device":
        # Made with one name and renamed: the name is then an edit of the user's.
        made = api("/devices/placeholder", {"name": "unnamed", "type": "switch"})
        api(f"/devices/{made['device_id']}", {"fields": {"name": args[0]}}, "PATCH")
        print(made["device_id"])
    elif command == "device":
        device = api(f"/devices/{args[0]}")
        print(f"{device['name']} (set by {device['field_sources']['name'][0]})")
    elif command == "names":
        for item in api("/devices?limit=1000")["items"]:
            print(item["name"])
    elif command == "upload-plan":
        upload()
    elif command == "plan-sha256":
        with request("/floorplan/plan.png") as resp:
            print(hashlib.sha256(resp.read()).hexdigest())
    elif command == "status":
        try:
            with request(args[0], headers={"Authorization": "Bearer " + token}) as resp:
                print(resp.status)
        except urllib.error.HTTPError as exc:
            print(exc.code)
    else:
        sys.exit(f"unknown command {command}")
except urllib.error.HTTPError as exc:
    sys.exit(f"{command}: HTTP {exc.code}: {exc.read()[:2000].decode(errors='replace')}")
except OSError as exc:
    sys.exit(f"{command}: {exc}")
PY

prepare_host

step "The repo: OLD is $OLD, NEW is the commit under test, BROKEN cannot be built"
# /src belongs to another user, which git refuses to read otherwise.
git config --system --add safe.directory '*'
NEW=$(git -C /src rev-parse HEAD)
install -d /srv/origin
git clone -q --bare file:///src $ORIGIN
git -C $ORIGIN cat-file -e "$OLD^{commit}" 2>/dev/null ||
	fail "the checkout does not have $OLD: it needs the full history (fetch-depth: 0)"
git -C $ORIGIN merge-base --is-ancestor $OLD "$NEW" || fail "$OLD is not an ancestor of $NEW"
NEW_SCHEMA=$(schema_of "$NEW")
[ "$(schema_of $OLD)" = $OLD_SCHEMA ] || fail "OLD has schema '$(schema_of $OLD)', expected $OLD_SCHEMA"
[ "$NEW_SCHEMA" -gt $OLD_SCHEMA ] || fail "NEW has schema '$NEW_SCHEMA': no migration to cross"
git -C $ORIGIN update-ref refs/heads/main "$NEW"
git clone -q $ORIGIN $WORK
git -C $WORK checkout -q -B broken "$NEW"
# The build fails at once, without the network; and the script differs from NEW's.
echo 'rehearsal: this is not TOML' >>$WORK/pyproject.toml
echo '# rehearsal: the script of a later commit' >>$WORK/deploy/setup-alpine.sh
git -C $WORK -c user.name=Rehearsal -c user.email=rehearsal@example.com commit -q -am BROKEN
git -C $WORK push -q origin broken
# The installer clones REPO_URL: fetch it from the local origin.
git config --system url."file://$ORIGIN".insteadOf "$REPO_URL"
# The owner's own copy of the script, from when OLD was new.
git -C $ORIGIN show "$OLD:deploy/setup-alpine.sh" >/root/setup-alpine.sh
echo "OLD=$OLD (schema $OLD_SCHEMA) NEW=$NEW (schema $NEW_SCHEMA) BROKEN=$(git -C $WORK rev-parse HEAD)"

step "1. install OLD with --ref"
install -d -m 0700 "${ENV_FILE%/*}"
cat >$ENV_FILE <<EOF
REPO_URL=$REPO_URL
REF=main
SCAN_INTERFACE=eth0
BIND_HOST=$IP
ROUTER_HOST=
# rehearsal marker
EOF
chmod 600 $ENV_FILE
installer 1-install 0 /root/setup-alpine.sh --ref $OLD
runs $OLD $OLD_SCHEMA 404
[ ! -e $BACKUPS ] || fail "a first install made $BACKUPS"

step "2. add a named device and a floor plan image"
DEVICE_ID=$(client add-device "$DEVICE") || fail "could not add a device"
PLAN_SHA=$(client upload-plan) || fail "could not upload the floor plan image"
echo "device $DEVICE_ID, floor plan image $PLAN_SHA"
data_intact "OLD"

step "3. upgrade to NEW, across the migration"
installer 3-upgrade 0 /root/setup-alpine.sh
says 3-upgrade "setup script updated in the checkout; continuing with the new version"
runs "$NEW" "$NEW_SCHEMA" 200
data_intact "after the upgrade"
backups_are_old 1
BACKUP=$(cat "$T/backups")
[ "$(stat -c '%a %U' "$BACKUPS/$BACKUP")" = "600 $SVC_USER" ] || fail "$BACKUP is $(stat -c '%a %U' "$BACKUPS/$BACKUP")"
ok "one backup, named after OLD"

step "4. add a second device, after the backup"
client add-device "$DEVICE2" >/dev/null || fail "could not add the second device"
has_device "$DEVICE2" || fail "the second device is not listed"
ok "NEW has '$DEVICE2'"

step "5. --restore --dry-run"
host_print >"$T/host.before"
installer 5-dry-run 0 $SRC/deploy/setup-alpine.sh --restore --dry-run
says 5-dry-run "backup: $BACKUPS/$BACKUP"
says 5-dry-run "deploying the commit it was made from: $OLD"
says 5-dry-run "dry-run found no problems"
host_print >"$T/host.after"
diff "$T/host.before" "$T/host.after" || fail "--restore --dry-run changed the host (diff above)"
runs "$NEW" "$NEW_SCHEMA" 200
has_device "$DEVICE2" || fail "--restore --dry-run lost the second device"
ok "the dry run names the backup and OLD, and changed none of $(wc -l <"$T/host.before") paths"

step "6. --restore"
settings_print >"$T/settings.before"
installer 6-restore 0 $SRC/deploy/setup-alpine.sh --restore
says 6-restore "backup: $BACKUPS/$BACKUP"
says 6-restore "the backup has schema version $OLD_SCHEMA"
runs $OLD $OLD_SCHEMA 404
data_intact "after the restore"
if has_device "$DEVICE2"; then fail "the restored data still has the second device"; fi
settings_print >"$T/settings.after"
diff "$T/settings.before" "$T/settings.after" || fail "--restore changed config.toml or setup.env (diff above)"
backups_are_old 1
find $DATA -mindepth 1 -maxdepth 1 -name 'replaced-*' >"$T/replaced"
cat "$T/replaced"
[ "$(wc -l <"$T/replaced")" -eq 1 ] || fail "expected one replaced-<time>/ directory"
REPLACED=$(cat "$T/replaced")
# Read a copy: opening the database may write beside it.
cp -a "$REPLACED" $T/replaced-copy
python3 -I - $T/replaced-copy/atlas.db "$NEW_SCHEMA" "$DEVICE" "$DEVICE2" <<'PY' || fail "$REPLACED does not hold the replaced data"
import sqlite3
import sys

path, schema, *wanted = sys.argv[1:]
db = sqlite3.connect(path)
got = db.execute("PRAGMA user_version").fetchone()[0]
names = [row[0] for row in db.execute("SELECT name FROM device")]
print(f"replaced database: schema {got}, {len(names)} devices")
sys.exit(0 if str(got) == schema and all(names.count(n) == 1 for n in wanted) else 1)
PY
[ "$(sha256sum <"$REPLACED/floorplan/$PLAN_SHA.png" | cut -d ' ' -f 1)" = "$PLAN_SHA" ] ||
	fail "$REPLACED does not hold the floor plan image"
ok "OLD is back with its data; '$DEVICE2' is only in ${REPLACED##*/}; the settings are untouched"

step "7. upgrade to NEW again"
installer 7-upgrade 0 /src/deploy/setup-alpine.sh
runs "$NEW" "$NEW_SCHEMA" 200
data_intact "after the second upgrade"
if has_device "$DEVICE2"; then fail "the second device came back"; fi
backups_are_old 2
[ -f "$REPLACED/atlas.db" ] || fail "the upgrade removed $REPLACED"
ok "the restored data was migrated again"

step "8. an upgrade that cannot be built, run from the installed checkout"
pid=$(server_pid)
installer 8-broken 1 $SRC/deploy/setup-alpine.sh --ref broken
says 8-broken "setup script updated in the checkout; continuing with the new version"
says 8-broken "pip wheel failed (output above); the installed version was not changed"
says_not 8-broken "==> Stop service"
[ "$(server_pid)" = "$pid" ] || fail "the failed upgrade restarted the service"
[ "$(health_commit)" = "$NEW" ] || fail "health reports '$(health_commit)', expected NEW"
[ "$(client status /api/v1/zwave/mesh)" = 200 ] || fail "NEW does not answer after the failed upgrade"
data_intact "after the failed upgrade"
backups_are_old 2
ok "NEW is still up, in the same process"

rc-service $SERVICE stop >/dev/null
printf '\nALL OK\n'
