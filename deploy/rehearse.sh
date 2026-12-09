#!/bin/sh
# CI: rehearse ha-deploy's release mode against this repo, with the real deployer, in a
# throwaway Alpine container of the deploy host's release.
#
#   docker run --rm --cap-add NET_ADMIN --cap-add SYS_PTRACE -v "$PWD":/src:ro alpine:3.24 \
#       sh /src/deploy/rehearse.sh
#
# NET_ADMIN: the init script gives the service cap_net_raw and cap_net_admin as ambient
# capabilities (arp-scan and nmap), and those must be in the container's bounding set.
# SYS_PTRACE: those capabilities make the service's process non-dumpable, so only a root with
# CAP_SYS_PTRACE may read its /proc/<pid>/exe and cwd, which say what it really runs.
#
# It installs ha-deploy (pinned below), then:
#   0. runs deploy/setup-alpine.sh (the plain install, from a local copy of the repo), with a
#      marker in setup.env and in the data; /healthz reports the commit under test (A) on the
#      LAN address the service listens on, and loopback does not answer
#   1. adopts the running install into release mode at A: the build runs unprivileged, the
#      service restarts from /opt/lanscape-atlas/current, and the markers survive; then runs
#      the installer once, as on the host, and sees it leave the releases and the service alone
#   2. deploys a second commit (B) and sees /healthz report B
#   3. deploys a commit that cannot start (C) and sees the deployer put B back by itself
#   4. removes what the plain install left in /opt/lanscape-atlas and checks that a restart
#      still serves B and that the weekly update-oui job runs the release; then changes
#      setup.env and checks that the installer rewrites config.toml and restarts the service,
#      still on B, without touching the releases
# Prints "ALL OK" last. It tests the commit that is checked out (HEAD), not uncommitted changes.
# What it cannot show: OpenRC as PID 1, the real LAN and router, and the real settings and data.
# It needs the network for Alpine's and Python's package indexes (and tries the IEEE vendor
# list, which is never fatal).
set -eu

# The ha-deploy commit this was written against. Bump it with the contract.
HA_DEPLOY_REPO=https://github.com/SDNick484/ha-deploy
HA_DEPLOY_SHA=d15fa2a3da2618e81332dfb9efc6d25397aa8ba5

ID=lanscape-atlas
SERVICE=lanscape-atlas
SVC_USER=lanscape
DEST=/opt/lanscape-atlas
ENV_FILE=/etc/lanscape-atlas/setup.env
DATA=/var/lib/lanscape-atlas
CONF=$DATA/config.toml
PORT=8720
CHECKOUT=/srv/apps/lanscape-atlas
ORIGIN=/srv/origin/lanscape-atlas.git
WORK=/srv/origin/work
STATE=/var/lib/ha-deploy-status/$ID.json
LOG=/var/log/lanscape-atlas.log
JOB=/etc/periodic/weekly/lanscape-atlas-update-oui
# What REPO_URL names; git is told to fetch it from the local origin instead.
REPO_URL=https://github.com/SDNick484/lanscape-atlas.git

step() { printf '\n==== %s\n' "$*"; }
dump() {
	# shellcheck disable=SC2012  # newest two by mtime; the deployer names these logs
	for f in $(ls -t /var/log/ha-deploy/$ID/*.log 2>/dev/null | head -n 2); do
		printf '\n---- %s\n' "$f"; tail -n 60 "$f"
	done
	[ -f "$LOG" ] && { printf '\n---- %s\n' "$LOG"; tail -n 40 "$LOG"; }
	[ -f "$STATE" ] && { printf '\n---- %s\n' "$STATE"; cat "$STATE"; }
	return 0
}
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=Release rehearsal failed::$*"
	dump
	exit 1
}
ok() { printf 'ok: %s\n' "$*"; }
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
health_commit() {   # health_commit [URL]
	curl -s -m 5 "${1:-$HEALTH}" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit") or "")' 2>/dev/null || true
}
wait_commit() {
	for _ in $(seq 150); do [ "$(health_commit)" = "$1" ] && return 0; sleep 0.2; done
	return 1
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }
# The pid of the service's python, from /proc (busybox ps cuts long command lines short). The
# supervisor's own command line also holds the arguments, so it is left out by name.
server_pid() {
	for d in /proc/[0-9]*; do
		line=$(tr '\0' ' ' <"$d/cmdline" 2>/dev/null) || continue
		case $line in supervise-daemon* | */supervise-daemon*) continue ;; esac
		if printf '%s\n' "$line" | grep -q -- ' -m lanscape_atlas serve'; then
			echo "${d#/proc/}"
			return 0
		fi
	done
	return 0
}
# What the service really runs: its interpreter and its working directory, both resolved (the
# container needs CAP_SYS_PTRACE for these: see the top).
server_exe() {
	pid=$(server_pid)
	[ -n "$pid" ] || return 0
	readlink "/proc/$pid/exe" 2>/dev/null || true
}
server_cwd() {
	pid=$(server_pid)
	[ -n "$pid" ] || return 0
	readlink "/proc/$pid/cwd" 2>/dev/null || true
}
runs_release() {   # runs_release SHA: the interpreter is the release's copy, and so is the cwd
	case $(server_exe) in "$DEST/releases/$1/venv/bin/python"*) ;; *) return 1 ;; esac
	[ "$(server_cwd)" = "$DEST/releases/$1" ]
}
where() { echo "'$(server_exe)' in '$(server_cwd)'"; }
markers() {
	grep -q '^# rehearsal marker$' $ENV_FILE || fail "$1 lost the marker in $ENV_FILE"
	[ "$(su-exec $SVC_USER cat $DATA/marker)" = marker ] || fail "$1 lost the marker in $DATA"
	su-exec $SVC_USER test -s $DATA/atlas.db || fail "$1 lost $DATA/atlas.db"
}
# Everything about the releases that the installer must not change.
releases_print() {
	readlink $DEST/current
	find $DEST/releases -exec stat -c '%n %F %s %Y %a %U:%G' {} + | sort
}
dest_holds() { find $DEST -mindepth 1 -maxdepth 1 | sed "s#^$DEST/##" | sort | tr '\n' ' '; }
installer() {   # installer LOGNAME: run the installer from the commit under test
	sh /src/deploy/setup-alpine.sh >"/tmp/$1.log" 2>&1 || { cat "/tmp/$1.log"; fail "the installer failed ($1)"; }
}

step "What the host already has: OpenRC, git, curl"
apk add --no-cache openrc git curl su-exec python3 >/dev/null
# OpenRC in a container: it needs to believe it has booted, and that the network (which the
# service `need`s) is provided by the host
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc && touch /run/openrc/softlevel
capeff=$(sed -n 's/^CapEff:[[:space:]]*//p' /proc/self/status)
python3 -c 'import sys; c = int(sys.argv[1], 16); sys.exit(0 if c >> 12 & 1 and c >> 19 & 1 else 1)' "$capeff" ||
	fail "run the container with --cap-add NET_ADMIN --cap-add SYS_PTRACE (see the top of this file)"
IP=$(ip -4 -o addr show dev eth0 | awk '{print $4}' | cut -d/ -f1 | head -n 1)
[ -n "$IP" ] || fail "eth0 has no IPv4 address"
# The registry's health URL: the address the service listens on (BIND_HOST below). With
# BIND_HOST set to the LAN address, as setup.env.example says, loopback does not answer.
HEALTH=http://$IP:$PORT/healthz

step "ha-deploy at ${HA_DEPLOY_SHA%"${HA_DEPLOY_SHA#???????}"}"
git clone -q "$HA_DEPLOY_REPO" /tmp/ha-deploy
git -C /tmp/ha-deploy -c advice.detachedHead=false checkout -q "$HA_DEPLOY_SHA"
sh /tmp/ha-deploy/install.sh >/tmp/ha-deploy-install.log 2>&1 || { cat /tmp/ha-deploy-install.log; fail "ha-deploy's install.sh failed"; }

step "The repo: A is the commit under test, B is a good change, C cannot start"
A=$(git -c safe.directory=/src -C /src rev-parse HEAD)
install -d -o deploy -g deploy /srv/origin /srv/apps
git -c safe.directory='*' clone -q --bare file:///src "$ORIGIN"
chown -R deploy:deploy "$ORIGIN"
git_deploy "clone -q $ORIGIN $WORK"
git_deploy "-C $WORK checkout -q -B main $A"
as_deploy "echo '# rehearsal: release B' >>$WORK/src/lanscape_atlas/__init__.py"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "echo 'raise SystemExit(\"rehearsal: release C cannot start\")' >$WORK/src/lanscape_atlas/__main__.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q -f $ORIGIN $A:refs/heads/main"
git_deploy "clone -q -b main $ORIGIN $CHECKOUT"
# The installer clones REPO_URL as root: fetch it from the local origin.
git config --system url."file://$ORIGIN".insteadOf "$REPO_URL"
git config --system --add safe.directory "$ORIGIN"
echo "A=$A B=$B C=$C"

step "0. the plain install (deploy/setup-alpine.sh), running, with a marker in setup.env and in the data"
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
installer setup-0
su-exec $SVC_USER sh -c "echo marker >$DATA/marker"
wait_commit "$A" || fail "the plain install does not report A on $HEALTH ('$(health_commit)')"
[ -z "$(health_commit "http://127.0.0.1:$PORT/healthz")" ] || fail "loopback answers, though BIND_HOST is $IP"
[ "$(server_exe)" = "$(readlink -f /usr/bin/python3)" ] && [ "$(server_cwd)" = $DEST ] ||
	fail "the plain install runs $(where)"
cmp -s /etc/init.d/$SERVICE /src/deploy/openrc/lanscape-atlas || fail "/etc/init.d/$SERVICE is not deploy/openrc/lanscape-atlas"
grep -q "^cmd='$DEST/venv/bin/lanscape-atlas update-oui'\$" $JOB || fail "$JOB does not run the plain install"
# A host that was installed before this change has the installer's older init script, which
# differs from the tracked one: adoption has to replace it.
echo '# rehearsal: an older init script' >>/etc/init.d/$SERVICE
markers "the plain install"
ok "the installer's service runs from $DEST and reports A on the LAN address only"

step "1. adopt at A, over the running plain install"
cat >/etc/ha-deploy/projects.conf <<REG
$ID name="lanscape-atlas" mode=release repo=SDNick484/lanscape-atlas src=$CHECKOUT dest=$DEST service=$SERVICE user=$SVC_USER health=$HEALTH
REG
/opt/ha-deploy/bin/ha-deploy-root sync-doas
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml" || fail "deploy/app.toml is not a valid manifest"
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml --project $ID" || fail "deploy/app.toml is outside the registry pins"
as_deploy "ha-deploy adopt $ID --sha $A" || fail "adopt failed"
wait_commit "$A" || fail "health reports '$(health_commit)' after adopt, expected A"
[ "$(readlink -f $DEST/current)" = "$DEST/releases/$A" ] || fail "current points at $(readlink -f $DEST/current)"
runs_release "$A" || fail "after adopt the service runs $(where)"
[ "$(state 's["result"]')" = adopted ] || fail "state file result is $(state 's["result"]')"
markers adopt
[ "$(sed -n 1p $DEST/current/COMMIT)" = "$A" ] || fail "COMMIT in the release is not A"
for f in venv/bin/python config.example.toml deploy/logrotate/lanscape-atlas deploy/openrc/lanscape-atlas; do
	[ -e "$DEST/current/$f" ] || fail "the release has no $f"
done
cmp -s /etc/init.d/$SERVICE $DEST/current/deploy/openrc/lanscape-atlas || fail "adopt did not install the release's init script"
ok "adopted: the service runs releases/A, health reports A, and the markers survive"

# The host step after adoption: run the installer once. It must leave the code alone.
before=$(releases_print)
pid=$(server_pid)
installer setup-1
grep -q 'the app is deployed by ha-deploy' /tmp/setup-1.log || { cat /tmp/setup-1.log; fail "the installer did not say the app is deployed by ha-deploy"; }
[ "$(releases_print)" = "$before" ] && [ "$(server_pid)" = "$pid" ] ||
	fail "the installer, right after adoption, changed the releases or restarted the service"
cmp -s /etc/init.d/$SERVICE $DEST/current/deploy/openrc/lanscape-atlas || fail "the installer replaced the init script"
grep -q "|| cmd='$DEST/current/venv/bin/python -m lanscape_atlas update-oui'\$" $JOB || fail "$JOB does not follow current"
markers "the installer, right after adoption,"
ok "the installer left the releases and the running service alone"

step "2. deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
as_deploy "ha-deploy run $ID deploy" >/dev/null || fail "deploy of B failed"
wait_commit "$B" || fail "health reports '$(health_commit)', expected B"
runs_release "$B" || fail "after B the service runs $(where)"
[ "$(state '(s["result"], s["running"], s["previous"])')" = "('deployed', '$B', '$A')" ] || fail "state file after B: $(state 's')"
loose=$(find $DEST/releases $DEST/current ! -type l \( ! -user root -o -perm -0020 -o -perm -0002 \) | head -n 5)
[ -z "$loose" ] || fail "not root-owned, or writable by others, in a release: $loose"
markers "the deploy of B"
ok "deployed B: health reports B from releases/B"

step "3. deploy C, which cannot start: the deployer must put B back"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
if as_deploy "ha-deploy run $ID deploy" >/dev/null; then fail "deploy of C reported success"; fi
wait_commit "$B" || fail "health reports '$(health_commit)' after the rollback, expected B"
runs_release "$B" || fail "after the rollback the service runs $(where)"
[ "$(state 's["result"]')" = rolled_back ] || fail "state file result is $(state 's["result"]')"
[ "$(state '"'"$C"'" in s["bad"]')" = True ] || fail "C is not on the state file's bad list"
markers "the rollback"
ok "C was rolled back: health reports B, C is marked bad, and the markers survive"

step "4. without what the plain install left in $DEST: a restart, the weekly job, and a config change"
find $DEST -mindepth 1 -maxdepth 1 ! -name releases ! -name current -exec rm -rf {} +
[ "$(dest_holds)" = "current releases " ] || fail "$DEST holds: $(dest_holds)"
rc-service $SERVICE restart >/dev/null
wait_commit "$B" || fail "after a restart health reports '$(health_commit)', expected B"
runs_release "$B" || fail "after a restart the service runs $(where)"
ok "the service needs only $DEST/current"

: >$LOG.job
sed "s#>>$LOG #>>$LOG.job #" $JOB >/tmp/update-oui
sh /tmp/update-oui || fail "$JOB failed"
if grep -Eq 'not found|No such file|No module named|Traceback' $LOG.job; then cat $LOG.job; fail "$JOB could not run the release"; fi
grep -Eq 'oui\.csv|update-oui failed' $LOG.job || { cat $LOG.job; fail "$JOB did not run update-oui"; }
ok "the weekly update-oui job runs $DEST/current"

before=$(releases_print)
pid=$(server_pid)
echo 'RETENTION_DAYS=5' >>$ENV_FILE
installer setup-4
grep -q 'observation_retention_days = 5' $CONF || fail "the installer did not render RETENTION_DAYS into $CONF"
grep -q 'config.toml changed' /tmp/setup-4.log || { cat /tmp/setup-4.log; fail "the installer did not restart for the new config.toml"; }
wait_commit "$B" || fail "after the installer health reports '$(health_commit)', expected B"
[ "$(server_pid)" != "$pid" ] || fail "the installer did not restart the service"
runs_release "$B" || fail "after the installer the service runs $(where)"
[ "$(releases_print)" = "$before" ] || fail "the installer changed $DEST/releases or $DEST/current"
[ "$(dest_holds)" = "current releases " ] || fail "the installer put something in $DEST: $(dest_holds)"
cmp -s /etc/init.d/$SERVICE $DEST/current/deploy/openrc/lanscape-atlas || fail "the installer replaced the init script"
markers "the installer"
ok "a config change restarts the service on B, and the releases and init script stay as they are"

rc-service $SERVICE stop >/dev/null
printf '\nALL OK\n'
