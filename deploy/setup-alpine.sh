#!/bin/sh
# setup-alpine.sh - install or upgrade lanscape-atlas on Alpine Linux (OpenRC).
#
# Safe to re-run: every step checks the current state first, so the same command
# both installs and upgrades. Run as root inside a container that is bridged onto
# the LAN it scans. Nothing outside the paths listed below is touched, and no
# other service is stopped, restarted or upgraded.
#
# Order of a run (see "main" at the end). Everything that depends on the network or
# on the new code being buildable happens while the installed version is still
# running, so a GitHub or PyPI outage, or a dependency without a usable wheel, ends
# the run with the service untouched:
#   1. preflight, config.toml hand-edit check, the lock (one run at a time), packages,
#      user, repository access
#   2. git fetch and checkout (the service runs from the virtualenv, not from src/; origin
#      follows REPO_URL), then continue with the setup script that came with the new code
#   3. config.toml hand-edit check against the new config.example.toml
#   4. pip wheel: the app and its dependencies, into a temporary wheelhouse, at the versions
#      pinned in constraints.txt (the set CI tested); then the new code, installed in a
#      throwaway virtualenv, loads the new config.toml (check_new_config), so a value that
#      the app refuses ends the run here
#   5. STOP the service (a crashed one is reset with `rc-service zap`)
#   6. pip install from the wheelhouse (no network; the virtualenv is rebuilt when it was
#      made by another Python minor version or has no working pip), backup of the database
#      and floor plans (`lanscape-atlas backup`, named after the commit being replaced),
#      config.toml, migrate, init script, logrotate and the weekly update-oui job
#   7. START the service, then update-oui (network, never fatal) and the smoke test, which
#      needs a collector run that finished after this start
# If the run fails after 5 and before the start in 7, the EXIT trap starts the
# service again with whatever is installed at that point and says what that is
# (restart_after_failure).
#
#   sh setup-alpine.sh --dry-run     inspect and report; change nothing
#   sh setup-alpine.sh               install / upgrade
#   sh setup-alpine.sh --ref v0.2.0  deploy a tag, branch or commit instead of main
#   sh setup-alpine.sh --restore     roll back: the newest pre-upgrade backup and the commit
#                                    it was made from (see "Rollback" below)
#   sh setup-alpine.sh --restore FILE [--ref REF]
#                                    a named backup (a name in $BACKUP_DIR, or a path)
#
# Rollback (--restore). Each upgrade that changes the code first takes a backup,
# $BACKUP_DIR/atlas-backup-<UTC time>-<40-digit commit>.tar.gz: the database and the floor
# plan images, named after the commit that was deployed and migrated that data (`unknown`
# when none is recorded). The newest $BACKUPS_KEPT of those are kept; other archives in the
# directory are never touched. --restore runs the same sequence as an upgrade, with these
# differences:
#   - the target is the commit in the backup's name (--ref overrides it, and is needed for
#     an archive without one); the checkout is not followed by a re-exec, because the script
#     that came with an older commit knows nothing of --restore;
#   - after the service is stopped, the data is restored with the INSTALLED `lanscape-atlas
#     restore` (an older commit may not have that command), and only then is the older code
#     installed. The data it replaces is moved to $DATA_DIR/replaced-<time>/, not deleted;
#   - no new backup is taken and config.toml is left as it is (not rendered again);
#   - a commit without constraints.txt (older than the pinned dependencies) is installed
#     without it, with a warning.
# Network is needed for the same reason as an upgrade: the older code is built into wheels
# before the service is stopped, so a failure there leaves the service running.
#
# Settings come from a root-owned, mode 0600 env file (default
# /etc/lanscape-atlas/setup.env); see deploy/setup.env.example. That file holds
# secrets and must never be committed. config.toml is re-rendered from it (and
# from config.example.toml) on every run, so edit the env file, not config.toml.
# A setting without a key there goes in /etc/lanscape-atlas/overrides.toml (optional, owned by
# root, in the format of config.toml; see deploy/overrides.example.toml), which is applied
# after setup.env. This script only ever reads that file.
# A hand edit to config.toml stops the run before anything is installed or
# overwritten (see render_config, check_config_early, check_config_after_checkout);
# --discard-config-edits overwrites it anyway. Each replaced
# config.toml is first copied to config.toml.YYYYmmdd-HHMMSS (UTC, newest 5 kept).
#
# Paths:
#   /opt/lanscape-atlas/{src,venv}          code (root-owned, read-only to the service)
#   /etc/lanscape-atlas/                    setup.env, overrides.toml, deploy key, known_hosts
#                                           (root, 0700)
#   /var/lib/lanscape-atlas/                data, config.toml (lanscape, 0700/0600), backups/,
#                                           replaced-<time>/ (the data a --restore moved aside),
#                                           config.toml.YYYYmmdd-HHMMSS (config backups)
#                                           The service user owns this directory and can put a
#                                           symbolic link anywhere in it, so root never follows
#                                           one there: see refuse_link and service_dir
#   /var/log/lanscape-atlas.log             service log (rotated weekly, or at 10 MB)
#   /etc/init.d/lanscape-atlas              OpenRC service
#   /etc/logrotate.d/lanscape-atlas         log rotation
#   /etc/periodic/weekly/lanscape-atlas-update-oui
#                                           weekly vendor list refresh (UPDATE_OUI_WEEKLY)
#   /run/lanscape-atlas-setup.lock/         held while a run is in progress
# Temporary files live in one directory (mktemp -d) and next to config.toml; the EXIT
# trap removes them all. Checks that only need a verdict render config.toml in memory.
#
# Release mode. Once ha-deploy (https://github.com/SDNick484/ha-deploy) has adopted the app,
# $PREFIX/current points at the running release in $PREFIX/releases/<sha> and ha-deploy owns the
# code, the init script, and the restart on every deploy (deploy/app.toml; README "Release
# mode"). This script then steps aside for the code: it does not check out, build, install, back
# up, migrate, stop, or start anything for a new version, and refuses --restore and --ref (a
# rollback is ha-deploy's). It still does what is its own: packages, the service user and data
# directory, config.toml from setup.env and overrides.toml (loaded by the running release's code
# before it replaces the old one; the service is restarted only when that file changed),
# log rotation, the weekly update-oui job, and the default runlevel.
#
# Exit status: 0 ok, 1 error or dry-run problems, 2 smoke test failed (the message says
# whether rc-service reports the service running), 3 deploy key must be added to the
# repository first.

set -eu
umask 022

APP=lanscape-atlas
SVC_USER=lanscape
SVC_GROUP=$SVC_USER
PREFIX=/opt/$APP
SRC=$PREFIX/src
VENV=$PREFIX/venv
STAMP=$PREFIX/.deployed-commit
ETC_DIR=/etc/$APP
DEFAULT_ENV_FILE=$ETC_DIR/setup.env
OVERRIDES_FILE=$ETC_DIR/overrides.toml
DEPLOY_KEY=$ETC_DIR/deploy_key
KNOWN_HOSTS=$ETC_DIR/known_hosts
DATA_DIR=/var/lib/$APP
CONF=$DATA_DIR/config.toml
BACKUP_DIR=$DATA_DIR/backups
BACKUPS_KEPT=3
# The archives this script makes (`lanscape-atlas backup`, with the commit added to the name);
# it prunes only those, never a backup you made, and --restore takes the newest one that
# names a commit.
UPGRADE_NAME_RE='^atlas-backup-[0-9]{8}-[0-9]{6}-([0-9a-f]{40}|unknown)\.tar\.gz$'
RECORDED_NAME_RE='^atlas-backup-[0-9]{8}-[0-9]{6}-[0-9a-f]{40}\.tar\.gz$'
CONFIG_BACKUPS_KEPT=5
# render_config exits with this status when the existing config.toml was edited by hand.
HAND_EDITED_RC=3
# ...and with this one when $OVERRIDES_FILE was refused.
OVERRIDES_RC=4
# Line 1 of a rendered config.toml. Any line 1 starting with the prefix is accepted, so
# rewording it later does not flag files written by earlier versions as hand-edited.
CONF_HEADER_PREFIX="# Generated by deploy/setup-alpine.sh"
CONF_HEADER="$CONF_HEADER_PREFIX from setup.env; hand edits stop the installer (see README)."
HAND_EDITED_MSG="config.toml was edited by hand; move these into setup.env or overrides.toml, or re-run with --discard-config-edits to overwrite (the current file is left unchanged)"
LOG_FILE=/var/log/$APP.log
INIT_FILE=/etc/init.d/$APP
LOGROTATE_FILE=/etc/logrotate.d/$APP
PERIODIC_FILE=/etc/periodic/weekly/$APP-update-oui
CRONTAB=/etc/crontabs/root
# mkdir is atomic: whoever creates it runs. /run is a tmpfs, so a reboot clears it.
LOCK_DIR=/run/$APP-setup.lock
MIN_OPENRC="0.45"
# How long the smoke test waits for a collector run that finished after the start.
SMOKE_RUN_WAIT_S=150
# How long it waits for /healthz to answer 200, and then for the API to answer with the token.
SMOKE_API_WAIT_S=60

DRY_RUN=0
# upgrade (install or upgrade) or restore (--restore).
MODE=upgrade
RESTORE_ARG=""
# The backup archive and the commit a --restore goes back to (select_backup).
RESTORE_FILE=""
# 1 once `lanscape-atlas restore` replaced the data (on_exit says so if the run then fails).
DATA_RESTORED=0
# Empty when the checkout has no constraints.txt (only a --restore accepts that).
PINNED=1
ENV_FILE=$DEFAULT_ENV_FILE
REF_ARG=""
RENDER_OUT=""
EXISTING_CONF=""
CONFIG_HOOK=""
CHECK_HOOK=""
DISCARD_CONFIG_EDITS=0
CONF_HAND_EDITED=0
CODE_INSTALLED=0
# install_app finished: the virtualenv holds the new code completely.
INSTALL_DONE=0
# "$APP migrate" was started: the database may be in the new layout.
MIGRATE_STARTED=0
# The step that is running (for the failure report in on_exit).
CURRENT_STEP="startup"
# Temporary build directory (wheelhouse and its virtualenv); on_exit removes it.
WORK_DIR=""
# This run's temporary directory (logs, scratch files); on_exit removes it.
RUN_TMP=""
# Temporary files next to config.toml while it is written or backed up; on_exit removes them.
CONF_TMP=""
BACKUP_TMP=""
# This run created $LOCK_DIR (or inherited it across the re-exec); on_exit removes it.
LOCK_HELD=0
# UTC time just before `rc-service start` (the smoke test wants a collector run after it).
SVC_STARTED_AT=""
# setup.env keys given a non-empty value (the legacy hand-edit rule needs them).
ENV_SET=""
CONF_CHOWN=1
# 1 once this run replaced config.toml (release mode then restarts the service).
CONF_CHANGED=0
# 1 once this run started or restarted the service (release mode: only for a config change).
SVC_STARTED=0
PROBLEMS=0
# 1 while this run has stopped a service that was running and has not started it again;
# on_exit starts it again if the run fails in that state. It is only ever set by
# stopping a running service, so a service that was down before the run stays down.
# Carried across the re-exec (reexec_if_updated): scripts older than this one stopped
# the service before re-executing.
STOPPED=${LANSCAPE_SETUP_STOPPED:-0}
# What this script is, taken before anything runs: when it is run from the checkout,
# checkout_code replaces the file at $0 (this shell keeps reading the old one), so comparing
# $0 afterwards would always find the new script already there (reexec_if_updated).
SCRIPT_SUM=$(sha256sum "$0" 2>/dev/null | cut -d ' ' -f 1)
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)

# Settings (defaults; overridden by the env file).
REPO_URL=""
REF="main"
ROUTER_HOST=""
ROUTER_USER="admin"
ROUTER_PASSWORD=""
ROUTER_USE_SSL="true"
ROUTER_TLS_SHA256=""
API_TOKEN=""
SCAN_INTERFACE=""
BIND_HOST=""
BIND_PORT="8720"
ALLOWED_HOSTS=""
ASUSROUTER_INTERVAL_S="300"
RETENTION_DAYS="3"
HA_URL=""
HA_TOKEN=""
HA_VERIFY_TLS="true"
BLE_CANDIDATE_MIN_RSSI=""
NOTIFY_URL=""
NOTIFY_KIND=""
NOTIFY_SECRET=""
NOTIFY_EVENTS=""
NOTIFY_RANDOM_MACS=""
NOTIFY_QUIET_HOURS=""
HUBITAT_URL=""
UPDATE_OUI_WEEKLY="true"

# ------------------------------------------------------------------ output

say() { printf '%s\n' "$*"; }
step() {
	CURRENT_STEP=$*
	printf '\n==> %s\n' "$*"
}
note() { printf '    %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() {
	printf 'ERROR: %s\n' "$*" >&2
	exit 1
}

# Fatal on a real run; recorded and reported at the end on --dry-run.
problem() {
	if [ "$DRY_RUN" = 1 ]; then
		printf 'PROBLEM: %s\n' "$*" >&2
		PROBLEMS=$((PROBLEMS + 1))
	else
		die "$*"
	fi
}

# act "what this does" cmd args...   (runs cmd, or just reports it on --dry-run)
act() {
	desc=$1
	shift
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: $desc"
	else
		note "$desc"
		"$@"
	fi
}

# refuse_link PATH WHAT: a problem when PATH is a symbolic link. $SVC_USER owns $DATA_DIR
# and can create links anywhere in it; a root process that followed one could be made to
# chown, chmod or overwrite any file on the system. This check gives the clear message;
# the operations themselves also refuse links (O_NOFOLLOW, mkdir, rename), so a link
# planted after the check is not followed either.
refuse_link() {
	[ -L "$1" ] || return 0
	problem "refusing to $2 $1: it is a symbolic link. The $SVC_USER account can create links in $DATA_DIR, so this may be an attempt to make this script (root) change another file; check where it points (ls -l $1), remove it and re-run"
}

# Called from the EXIT trap when the run failed after it stopped a running service
# and before it started it again: start what is installed now, and report only what
# `rc-service status` shows afterwards.
restart_after_failure() {
	warn "the run failed during step '$CURRENT_STEP' (exit status $1), after $APP was stopped; it did NOT complete"
	if [ "$CODE_INSTALLED" = 0 ]; then
		what="the previously installed version (the virtualenv was not changed)"
	elif [ "$INSTALL_DONE" = 1 ]; then
		what="the NEWLY installed code (${NEW_COMMIT:-unknown commit})"
	else
		what="a virtualenv that was being updated when the run failed and may be incomplete"
	fi
	if [ "$DATA_RESTORED" = 1 ]; then
		warn "the data had already been restored from $RESTORE_FILE (the data it replaced is in $DATA_DIR/replaced-*); code newer than that backup migrates it forward again when it starts"
	fi
	if [ "$MIGRATE_STARTED" = 1 ]; then
		warn "the database migration had started: the database may already be in the new layout, and the code being started may not match it (backups: $BACKUP_DIR)"
	fi
	printf '    %s\n' "starting $APP again: $what" >&2
	start_rc=0
	rc-service "$APP" start >&2 || start_rc=$?
	if [ "$start_rc" = 0 ] && rc-service "$APP" status >/dev/null 2>&1; then
		warn "$APP was started again and rc-service reports it running: $what. That is not proof that it serves: check $LOG_FILE. Fix the error above and re-run."
	else
		warn "$APP could NOT be started again (rc-service start exit status $start_rc) and is DOWN: $what. See $LOG_FILE; fix the error above and re-run, or try: rc-service $APP start"
	fi
}

# One run at a time: $LOCK_DIR holds the PID of the run that made it. A lock whose PID
# is no longer running (a run killed with SIGKILL, or a power cut on a host whose /run
# survives) is stale and is taken over; so is one without a PID file that is more than
# a minute old (its run died between mkdir and writing the PID). The re-exec keeps the
# PID, so the new script recognises its own lock. --dry-run takes no lock: it only says
# whether another run holds it.
acquire_lock() {
	if [ "$DRY_RUN" = 1 ]; then
		holder=$(cat "$LOCK_DIR/pid" 2>/dev/null || true)
		if is_uint "$holder" && [ "$holder" != "$$" ] && [ -d "/proc/$holder" ]; then
			warn "another setup run (PID $holder) is in progress ($LOCK_DIR)"
		fi
		return 0
	fi
	tries=0
	while ! mkdir "$LOCK_DIR" 2>/dev/null; do
		tries=$((tries + 1))
		[ "$tries" -le 3 ] || die "could not create the lock directory $LOCK_DIR"
		[ -d "$LOCK_DIR" ] || continue # removed meanwhile (or not creatable): try again
		holder=$(cat "$LOCK_DIR/pid" 2>/dev/null || true)
		if [ "$holder" = "$$" ]; then # this run, before the re-exec
			LOCK_HELD=1
			return 0
		fi
		if is_uint "$holder" && [ -d "/proc/$holder" ]; then
			die "another setup run (PID $holder) is in progress; wait for it to finish (if none is, remove $LOCK_DIR)"
		fi
		if [ -z "$holder" ] && [ -d "$LOCK_DIR" ] &&
			[ -z "$(find "$LOCK_DIR" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
			die "another setup run is starting ($LOCK_DIR is new); try again in a minute"
		fi
		warn "removing the stale lock $LOCK_DIR (PID ${holder:-unknown} is not running)"
		rm -rf "$LOCK_DIR"
	done
	LOCK_HELD=1
	printf '%s\n' "$$" >"$LOCK_DIR/pid"
}

release_lock() {
	[ "$LOCK_HELD" = 1 ] || return 0
	LOCK_HELD=0
	if [ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" = "$$" ]; then
		rm -rf "$LOCK_DIR" || true
	fi
}

on_exit() {
	rc=$?
	[ -z "$WORK_DIR" ] || rm -rf "$WORK_DIR" || true
	[ -z "$RUN_TMP" ] || rm -rf "$RUN_TMP" || true
	[ -z "$CONF_TMP" ] || rm -f "$CONF_TMP" || true
	[ -z "$BACKUP_TMP" ] || rm -f "$BACKUP_TMP" || true
	# Never on --dry-run or in the internal single-step modes: they stop nothing.
	if [ "$rc" -ne 0 ] && [ "$STOPPED" = 1 ] && [ "$DRY_RUN" = 0 ] &&
		[ -z "$RENDER_OUT$CHECK_HOOK$CONFIG_HOOK" ]; then
		STOPPED=0
		restart_after_failure "$rc"
	fi
	# Last, so that no other run starts while this one restarts the service.
	release_lock
}
trap on_exit EXIT
# A shell killed by a signal skips its EXIT trap (ash, dash); exiting from the
# signal's own trap runs it.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

usage() {
	cat <<EOF
Usage: sh setup-alpine.sh [--dry-run] [--env FILE] [--ref REF] [--discard-config-edits]
                          [--restore [FILE]]

  --dry-run    inspect the system and report what would change; change nothing
  --env FILE   settings file (default $DEFAULT_ENV_FILE, root-owned, mode 0600)
  --ref REF    branch, tag or commit to deploy (default: REF from the env file, else main)
  --discard-config-edits
               overwrite config.toml even if it was edited by hand (a backup is kept)
  --restore [FILE]
               roll back: restore a backup of the database and floor plans and deploy the
               commit it was made from. FILE is a name in $BACKUP_DIR or a path;
               default: the newest backup an upgrade made. An archive whose name has no
               commit needs --ref. The data it replaces is kept in $DATA_DIR/replaced-*.
  -h, --help   show this help
EOF
}

# --------------------------------------------------------------- arguments

while [ $# -gt 0 ]; do
	case $1 in
	--dry-run) DRY_RUN=1 ;;
	--env)
		[ $# -ge 2 ] || die "--env needs a file"
		ENV_FILE=$2
		shift
		;;
	--ref)
		[ $# -ge 2 ] || die "--ref needs a value"
		REF_ARG=$2
		shift
		;;
	--render-config) # internal (tests): render config.toml to FILE and exit
		[ $# -ge 2 ] || die "--render-config needs a file"
		RENDER_OUT=$2
		shift
		;;
	--existing) # internal (tests): existing config.toml (api_token kept, checked for hand edits)
		[ $# -ge 2 ] || die "--existing needs a file"
		EXISTING_CONF=$2
		shift
		;;
	--write-config) # internal (tests): run the config step against FILE (no chown or app check) and exit
		[ $# -ge 2 ] || die "--write-config needs a file"
		CONFIG_HOOK=$2
		shift
		;;
	--check-config) # internal (tests): run the early hand-edit check against FILE and exit
		[ $# -ge 2 ] || die "--check-config needs a file"
		CHECK_HOOK=$2
		shift
		;;
	--overrides) # internal (tests): read this file instead of $OVERRIDES_FILE
		[ $# -ge 2 ] || die "--overrides needs a file"
		OVERRIDES_FILE=$2
		shift
		;;
	--discard-config-edits) DISCARD_CONFIG_EDITS=1 ;;
	--restore)
		MODE=restore
		case ${2:-} in
		'' | -*) ;;
		*)
			RESTORE_ARG=$2
			shift
			;;
		esac
		;;
	-h | --help)
		usage
		exit 0
		;;
	*) die "unknown argument: $1 (try --help)" ;;
	esac
	shift
done

# Every scratch file of this run goes in here (never a rendered config.toml: see
# render_config). 0711 so that the service user can read the one file meant for it
# (write_config's check script, 0644) and nothing else.
RUN_TMP=$(mktemp -d)
chmod 0711 "$RUN_TMP"

# ----------------------------------------------------------------- env file

# Parsed line by line, never sourced or eval'd: the file can hold any characters.
# Values are never printed; error messages name the key and line number only.
load_env() {
	if [ ! -f "$ENV_FILE" ]; then
		problem "env file not found: $ENV_FILE (see deploy/setup.env.example)"
		return 0
	fi
	mode=$(stat -c '%a' "$ENV_FILE")
	owner=$(stat -c '%u' "$ENV_FILE")
	[ "$mode" = 600 ] || problem "$ENV_FILE must be mode 0600 (is $mode): chmod 600 $ENV_FILE"
	[ "$owner" = "$(id -u)" ] || problem "$ENV_FILE must be owned by the user running this script"

	cr=$(printf '\r')
	n=0
	while IFS= read -r line || [ -n "$line" ]; do
		n=$((n + 1))
		line=${line%"$cr"}
		line=${line#"${line%%[![:space:]]*}"}
		line=${line%"${line##*[![:space:]]}"}
		case $line in
		'' | '#'*) continue ;;
		esac
		case $line in
		*=*) ;;
		*)
			problem "$ENV_FILE:$n: expected KEY=VALUE"
			continue
			;;
		esac
		key=${line%%=*}
		val=${line#*=}
		key=${key%"${key##*[![:space:]]}"}
		val=${val#"${val%%[![:space:]]*}"}
		case $val in
		\"*\")
			val=${val#\"}
			val=${val%\"}
			;;
		\'*\')
			val=${val#\'}
			val=${val%\'}
			;;
		esac
		case $key in
		REPO_URL) REPO_URL=$val ;;
		REF) REF=$val ;;
		ROUTER_HOST) ROUTER_HOST=$val ;;
		ROUTER_USER) ROUTER_USER=$val ;;
		ROUTER_PASSWORD) ROUTER_PASSWORD=$val ;;
		ROUTER_USE_SSL) ROUTER_USE_SSL=$val ;;
		ROUTER_TLS_SHA256) ROUTER_TLS_SHA256=$val ;;
		API_TOKEN) API_TOKEN=$val ;;
		SCAN_INTERFACE) SCAN_INTERFACE=$val ;;
		BIND_HOST) BIND_HOST=$val ;;
		BIND_PORT) BIND_PORT=$val ;;
		ALLOWED_HOSTS) ALLOWED_HOSTS=$val ;;
		ASUSROUTER_INTERVAL_S) ASUSROUTER_INTERVAL_S=$val ;;
		RETENTION_DAYS) RETENTION_DAYS=$val ;;
		HA_URL) HA_URL=$val ;;
		HA_TOKEN) HA_TOKEN=$val ;;
		HA_VERIFY_TLS) HA_VERIFY_TLS=$val ;;
		BLE_CANDIDATE_MIN_RSSI) BLE_CANDIDATE_MIN_RSSI=$val ;;
		NOTIFY_URL) NOTIFY_URL=$val ;;
		NOTIFY_KIND) NOTIFY_KIND=$val ;;
		NOTIFY_SECRET) NOTIFY_SECRET=$val ;;
		NOTIFY_EVENTS) NOTIFY_EVENTS=$val ;;
		NOTIFY_RANDOM_MACS) NOTIFY_RANDOM_MACS=$val ;;
		NOTIFY_QUIET_HOURS) NOTIFY_QUIET_HOURS=$val ;;
		HUBITAT_URL) HUBITAT_URL=$val ;;
		UPDATE_OUI_WEEKLY) UPDATE_OUI_WEEKLY=$val ;;
		*) problem "$ENV_FILE:$n: unknown key '$key'" ;;
		esac
		[ -z "$val" ] || ENV_SET="$ENV_SET $key"
	done <"$ENV_FILE"
	[ -z "$REF_ARG" ] || REF=$REF_ARG
}

is_uint() {
	case $1 in
	'' | *[!0-9]*) return 1 ;;
	esac
	return 0
}

# is_dbm VALUE: a whole number from -127 to 0 (an optional minus, then 1-3 digits).
is_dbm() {
	dbm_digits=${1#-}
	if ! is_uint "$dbm_digits" || [ "${#dbm_digits}" -gt 3 ]; then
		return 1
	fi
	if [ "$dbm_digits" = "$1" ]; then
		[ "$dbm_digits" -eq 0 ]
	else
		[ "$dbm_digits" -le 127 ]
	fi
}

# is_hhmm VALUE: a 24-hour time, two digits each (07:00, 22:30).
is_hhmm() {
	case $1 in
	[01][0-9]:[0-5][0-9] | 2[0-3]:[0-5][0-9]) return 0 ;;
	esac
	return 1
}

# notify_events_ok LIST: a comma separated list of new_device, online and offline, with
# at least one entry (spaces around entries and repeats are allowed).
notify_events_ok() {
	ne_seen=0
	ne_rest=$1,
	while [ -n "$ne_rest" ]; do
		ne_item=${ne_rest%%,*}
		ne_rest=${ne_rest#*,}
		ne_item=${ne_item#"${ne_item%%[![:space:]]*}"}
		ne_item=${ne_item%"${ne_item##*[![:space:]]}"}
		case $ne_item in
		'') ;;
		new_device | online | offline) ne_seen=1 ;;
		*) return 1 ;;
		esac
	done
	[ "$ne_seen" = 1 ]
}

# is_sha256 VALUE: 64 hex digits, or 32 pairs joined by colons (the same as
# lanscape_atlas.config). VALUE goes to grep on stdin, never on a command line.
is_sha256() {
	printf '%s\n' "$1" | grep -Eqx '[0-9A-Fa-f]{64}|([0-9A-Fa-f]{2}:){31}[0-9A-Fa-f]{2}'
}

validate_env() {
	[ -n "$REPO_URL" ] || problem "REPO_URL is required"
	case $REPO_URL in
	git@* | ssh://* | https://*) ;;
	'') ;;
	*) problem "REPO_URL must start with git@, ssh:// or https://" ;;
	esac
	case $REPO_URL in
	*[[:space:]]*) problem "REPO_URL must not contain whitespace" ;;
	esac
	case $REF in
	'' | -* | *[!A-Za-z0-9._/-]*) problem "REF must be a branch, tag or commit name (letters, digits, . _ / -)" ;;
	esac
	[ -n "$SCAN_INTERFACE" ] || problem "SCAN_INTERFACE is required (for example eth0)"
	case $SCAN_INTERFACE in
	*[!A-Za-z0-9._-]*) problem "SCAN_INTERFACE has unexpected characters" ;;
	esac
	[ -n "$BIND_HOST" ] || problem "BIND_HOST is required (the address the UI listens on)"
	case $BIND_HOST in
	*[!0-9.]*) problem "BIND_HOST must be an IPv4 address (use 0.0.0.0 to listen on all)" ;;
	esac
	if ! is_uint "$BIND_PORT" || [ "$BIND_PORT" -lt 1 ] || [ "$BIND_PORT" -gt 65535 ]; then
		problem "BIND_PORT must be 1-65535"
	fi
	if ! is_uint "$ASUSROUTER_INTERVAL_S" || [ "$ASUSROUTER_INTERVAL_S" -lt 1 ]; then
		problem "ASUSROUTER_INTERVAL_S must be a positive integer"
	fi
	if ! is_uint "$RETENTION_DAYS" || [ "$RETENTION_DAYS" -lt 1 ]; then
		problem "RETENTION_DAYS must be a positive integer"
	fi
	case $ROUTER_USE_SSL in
	true | false) ;;
	*) problem "ROUTER_USE_SSL must be true or false" ;;
	esac
	if [ -n "$ROUTER_TLS_SHA256" ]; then
		is_sha256 "$ROUTER_TLS_SHA256" ||
			problem "ROUTER_TLS_SHA256 must be a SHA-256 fingerprint: 64 hex digits, with or without colons"
		[ "$ROUTER_USE_SSL" != false ] ||
			problem "ROUTER_TLS_SHA256 needs HTTPS: remove it, or set ROUTER_USE_SSL=true"
	fi
	if [ -n "$ROUTER_HOST" ]; then
		[ -n "$ROUTER_USER" ] || problem "ROUTER_USER is required when ROUTER_HOST is set"
		[ -n "$ROUTER_PASSWORD" ] || problem "ROUTER_PASSWORD is required when ROUTER_HOST is set"
	fi
	case $HA_VERIFY_TLS in
	true | false) ;;
	*) problem "HA_VERIFY_TLS must be true or false" ;;
	esac
	if [ -n "$HA_URL" ]; then
		case $HA_URL in
		http://* | https://*) ;;
		*) problem "HA_URL must start with http:// or https://" ;;
		esac
		case $HA_URL in
		*[[:space:]]*) problem "HA_URL must not contain whitespace" ;;
		esac
		[ -n "$HA_TOKEN" ] || problem "HA_TOKEN is required when HA_URL is set"
	elif [ -n "$HA_TOKEN" ]; then
		problem "HA_URL is required when HA_TOKEN is set"
	fi
	if [ -n "$BLE_CANDIDATE_MIN_RSSI" ] && ! is_dbm "$BLE_CANDIDATE_MIN_RSSI"; then
		problem "BLE_CANDIDATE_MIN_RSSI must be a whole number of dBm from -127 to 0 (e.g. -80)"
	fi
	# The URL's finer points (host, no user or password, no #fragment, an ntfy topic) and
	# NOTIFY_SECRET's characters are checked where config.toml is rendered.
	if [ -n "$NOTIFY_URL" ]; then
		case $NOTIFY_URL in
		http://* | https://*) ;;
		*) problem "NOTIFY_URL must start with http:// or https://" ;;
		esac
		case $NOTIFY_URL in
		*[[:space:]]*) problem "NOTIFY_URL must not contain whitespace" ;;
		esac
		case $NOTIFY_KIND in
		'' | webhook | ntfy) ;;
		*) problem "NOTIFY_KIND must be webhook or ntfy" ;;
		esac
		if [ -n "$NOTIFY_EVENTS" ] && ! notify_events_ok "$NOTIFY_EVENTS"; then
			problem "NOTIFY_EVENTS must be a comma separated list of new_device, online and offline"
		fi
		case $NOTIFY_RANDOM_MACS in
		'' | true | false) ;;
		*) problem "NOTIFY_RANDOM_MACS must be true or false" ;;
		esac
		if [ -n "$NOTIFY_QUIET_HOURS" ]; then
			qh_start=${NOTIFY_QUIET_HOURS%%-*}
			qh_end=${NOTIFY_QUIET_HOURS#*-}
			if ! is_hhmm "$qh_start" || ! is_hhmm "$qh_end" || [ "$qh_start" = "$qh_end" ]; then
				problem "NOTIFY_QUIET_HOURS must look like 22:00-07:00 (24-hour, start and end differ)"
			fi
		fi
	elif [ -n "$NOTIFY_KIND$NOTIFY_SECRET$NOTIFY_EVENTS$NOTIFY_RANDOM_MACS$NOTIFY_QUIET_HOURS" ]; then
		problem "NOTIFY_URL is required when another NOTIFY_ key is set"
	fi
	# The same rules as check_hubitat_url in lanscape_atlas.config: only the hub's address.
	# The port's range and the host's presence are checked where config.toml is rendered.
	if [ -n "$HUBITAT_URL" ]; then
		case $HUBITAT_URL in
		http://* | https://*) ;;
		*) problem "HUBITAT_URL must start with http:// or https://" ;;
		esac
		case $HUBITAT_URL in
		*[[:space:]]*) problem "HUBITAT_URL must not contain whitespace" ;;
		esac
		hub_rest=${HUBITAT_URL#*://}
		while [ "${hub_rest%/}" != "$hub_rest" ]; do hub_rest=${hub_rest%/}; done
		case $hub_rest in
		'') problem "HUBITAT_URL has no host" ;;
		*@*) problem "HUBITAT_URL must not contain a user or password" ;;
		*\?* | *\#*) problem "HUBITAT_URL must be only the hub's address (no query or fragment)" ;;
		*/*) problem "HUBITAT_URL must be only the hub's address, such as http://192.0.2.20 (no path)" ;;
		esac
	fi
	case $UPDATE_OUI_WEEKLY in
	true | false) ;;
	*) problem "UPDATE_OUI_WEEKLY must be true or false" ;;
	esac
	if [ -n "$API_TOKEN" ] && [ "${#API_TOKEN}" -lt 16 ]; then
		problem "API_TOKEN must be at least 16 characters (or leave it unset to generate one)"
	fi
}

uses_ssh() {
	case $REPO_URL in
	git@* | ssh://*) return 0 ;;
	esac
	return 1
}

# ---------------------------------------------------------- config rendering

# render_config OUT EXAMPLE [EXISTING [OWNER]]
#
# Fills config.example.toml from the env settings. Every key it sets must exist in
# the example (so an example that drifts from this script fails loudly), and the
# result is parsed again and compared with what was asked for before it is written.
# Strings go through json.dumps, whose output is a valid TOML basic string, so
# passwords with quotes or backslashes cannot break the file. Secrets travel in
# the environment of this one python process, never on a command line.
#
# $OVERRIDES_FILE, when there is one, is applied after the env settings. It may only hold keys
# that the example has and setup.env does not control. It is opened once, without following a
# link, and its owner and mode are read from that descriptor. When anything is wrong with it,
# the keys (never a value, nor a parser message, which can quote one) are listed and the exit
# status is $OVERRIDES_RC. Ranges are the app's to check: see check_new_config.
#
# Line 2 of the result is "# sha256: <hex>", the SHA-256 of everything after it.
# Before OUT is written, EXISTING (when given) is checked for hand edits:
#   - it has a sha256 line: fine if line 1 starts with $CONF_HEADER_PREFIX and the
#     line matches. Otherwise it was edited, but that only counts as a hand edit if
#     its settings differ from the new render in either direction; when they are all
#     equal (say the edit was since copied into setup.env or $OVERRIDES_FILE), it is
#     simply replaced;
#   - it has none (an older script wrote it, or a person did): hand-edited when one
#     of its settings would be dropped by the new render, or would get a different
#     value without setup.env giving that key a non-empty value (an unset key falls
#     back to the script's default, which does not count as setup.env setting it) or
#     $OVERRIDES_FILE setting it.
# A hand-edited EXISTING lists the settings it would lose or change, by name only
# (never values) with the setup.env key for each, and exits $HAND_EDITED_RC without
# writing OUT; with --discard-config-edits it lists them and carries on.
#
# OUT is never followed if it is a symbolic link; OWNER (user:group) is set on the
# written file through its descriptor.
#
# OUT empty: a check only. Nothing is written anywhere (the render, secrets included,
# stays in this python process); the last line of stdout is "unchanged" when EXISTING
# already holds exactly this render, else "changed".
render_config() {
	CFG_OUT=$1 CFG_EXAMPLE=$2 CFG_EXISTING=${3:-} CFG_DISCARD=$DISCARD_CONFIG_EDITS \
		CFG_HAND_EDITED_RC=$HAND_EDITED_RC CFG_HEADER=$CONF_HEADER \
		CFG_HEADER_PREFIX=$CONF_HEADER_PREFIX CFG_ENV_SET=$ENV_SET \
		CFG_OVERRIDES=$OVERRIDES_FILE CFG_OVERRIDES_RC=$OVERRIDES_RC \
		CFG_BIND_HOST=$BIND_HOST CFG_BIND_PORT=$BIND_PORT CFG_SCAN_INTERFACE=$SCAN_INTERFACE \
		CFG_RETENTION_DAYS=$RETENTION_DAYS CFG_ALLOWED_HOSTS=$ALLOWED_HOSTS CFG_API_TOKEN=$API_TOKEN \
		CFG_ROUTER_HOST=$ROUTER_HOST CFG_ROUTER_USER=$ROUTER_USER CFG_ROUTER_PASSWORD=$ROUTER_PASSWORD \
		CFG_ROUTER_USE_SSL=$ROUTER_USE_SSL CFG_ROUTER_TLS_SHA256=$ROUTER_TLS_SHA256 CFG_ASUS_INTERVAL=$ASUSROUTER_INTERVAL_S \
		CFG_HA_URL=$HA_URL CFG_HA_TOKEN=$HA_TOKEN CFG_HA_VERIFY_TLS=$HA_VERIFY_TLS \
		CFG_BLE_MIN_RSSI=$BLE_CANDIDATE_MIN_RSSI \
		CFG_NOTIFY_URL=$NOTIFY_URL CFG_NOTIFY_KIND=$NOTIFY_KIND CFG_NOTIFY_SECRET=$NOTIFY_SECRET \
		CFG_NOTIFY_EVENTS=$NOTIFY_EVENTS CFG_NOTIFY_RANDOM_MACS=$NOTIFY_RANDOM_MACS \
		CFG_NOTIFY_QUIET_HOURS=$NOTIFY_QUIET_HOURS CFG_HUBITAT_URL=$HUBITAT_URL \
		CFG_DATA_DIR=$DATA_DIR CFG_OWNER=${4:-} python3 -I - <<'PY'
import grp
import hashlib
import json
import math
import os
import pwd
import re
import secrets
import stat
import sys
import tomllib
from urllib.parse import urlsplit

env = os.environ
lines = open(env["CFG_EXAMPLE"], encoding="utf-8").read().splitlines()
HEADER = env["CFG_HEADER"]
# Every key set_key writes (except data_dir, fixed by this script) -> its setup.env key.
SETUP_ENV_KEYS = {
    "bind_host": "BIND_HOST",
    "bind_port": "BIND_PORT",
    "scan_interface": "SCAN_INTERFACE",
    "observation_retention_days": "RETENTION_DAYS",
    "api_token": "API_TOKEN",
    "allowed_hosts": "ALLOWED_HOSTS",
    "router.host": "ROUTER_HOST",
    "router.username": "ROUTER_USER",
    "router.password": "ROUTER_PASSWORD",
    "router.use_ssl": "ROUTER_USE_SSL",
    "router.tls_sha256": "ROUTER_TLS_SHA256",
    "collectors.asusrouter.interval_s": "ASUSROUTER_INTERVAL_S",
    "home_assistant.url": "HA_URL",
    "home_assistant.token": "HA_TOKEN",
    "home_assistant.verify_tls": "HA_VERIFY_TLS",
    "bluetooth.candidate_min_rssi": "BLE_CANDIDATE_MIN_RSSI",
    "notify.url": "NOTIFY_URL",
    "notify.kind": "NOTIFY_KIND",
    "notify.secret": "NOTIFY_SECRET",
    "notify.events": "NOTIFY_EVENTS",
    "notify.random_macs": "NOTIFY_RANDOM_MACS",
    "notify.quiet_hours": "NOTIFY_QUIET_HOURS",
    "hubitat.url": "HUBITAT_URL",
}
written = set()  # dotted keys set_key wrote in this run


def lit(value):
    # JSON string syntax is valid TOML basic-string syntax, except raw DEL.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def set_key(section, key, value, commented=False, replaces=None):
    # replaces: write the line in place of that key's (cron for interval_s, and the reverse).
    old = re.escape(replaces or key)
    pattern = re.compile(r"^" + (r"(#\s*)?" if commented else "") + old + r"\s*=")
    current = ""
    for i, line in enumerate(lines):
        header = re.match(r"^\[([^\]]+)\]\s*$", line)
        if header:
            current = header.group(1)
        elif current == section and pattern.match(line):
            lines[i] = f"{key} = {value}"
            written.add(f"{section}.{key}" if section else key)
            return
    where = f"[{section}]" if section else "the top level"
    sys.exit(f"config.example.toml has no '{key}' in {where}; update deploy/setup-alpine.sh")


def show(name):
    return name if re.fullmatch(r"[A-Za-z0-9_.-]+", name) else json.dumps(name)


def example_keys():
    """The settings config.example.toml has (dotted key -> commented out?), and its tables.

    A commented-out line counts when it is TOML once the "#" is removed, so prose does not.
    """
    keys, tables, table = {}, set(), ""
    for line in lines:
        header = re.match(r"^(?:#\s*)?\[([A-Za-z0-9_.-]+)\]\s*$", line)
        if header:
            table = header.group(1)
            parts = table.split(".")
            tables.update(".".join(parts[: n + 1]) for n in range(len(parts)))
            continue
        setting = re.match(r"^(#\s*)?([A-Za-z0-9_-]+)\s*=", line)
        if not setting:
            continue
        try:
            tomllib.loads(line[len(setting.group(1) or "") :])
        except tomllib.TOMLDecodeError:
            continue
        name = f"{table}.{setting.group(2)}" if table else setting.group(2)
        keys[name] = bool(setting.group(1)) and keys.get(name, True)
    return keys, tables


EXAMPLE_KEYS, EXAMPLE_TABLES = example_keys()


def other_schedule(name):
    """collectors.X.cron for collectors.X.interval_s, and the reverse; else None.

    The app refuses both at once, so the example has only one of them for each collector.
    """
    table, _, key = name.rpartition(".")
    other = {"cron": "interval_s", "interval_s": "cron"}.get(key)
    return f"{table}.{other}" if other and table.startswith("collectors.") else None


def overridable(name):
    if name in SETUP_ENV_KEYS or name == "data_dir":
        return False
    return name in EXAMPLE_KEYS or other_schedule(name) in EXAMPLE_KEYS


def refuse_overrides(rows):
    print(f"{env['CFG_OVERRIDES']} was refused (values are never shown):", file=sys.stderr)
    for row in rows:
        print("    " + row, file=sys.stderr)
    sys.exit(int(env["CFG_OVERRIDES_RC"]))


def read_overrides():
    """The bytes of overrides.toml, or None without one. Everything is checked on the one
    descriptor that is read, so the file cannot be swapped between the check and the read."""
    try:  # O_NONBLOCK: opening a named pipe must not hang
        fd = os.open(env["CFG_OVERRIDES"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if os.path.islink(env["CFG_OVERRIDES"]):
            refuse_overrides(["it is a symbolic link; put the file itself there"])
        refuse_overrides([f"it cannot be opened: {exc.strerror}"])
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        refuse_overrides(["it is not a regular file"])
    problems = []
    if st.st_uid != os.geteuid():  # root: preflight refuses to run as anyone else
        problems.append("it must be owned by root, the user running this script: chown root")
    if st.st_mode & 0o022:
        mode = stat.S_IMODE(st.st_mode)
        problems.append(f"it can be written by group or others (mode {mode:04o}): chmod go-w")
    if problems:
        refuse_overrides(problems)
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


def settings_in(table, path=()):
    for key, value in table.items():
        if isinstance(value, dict) and value:
            yield from settings_in(value, (*path, key))
        else:
            yield (*path, key), value


def toml_value(value):
    """VALUE as TOML, or None for a type no setting has (a date, a table, nan, infinity)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return lit(value)
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return repr(value)
    if isinstance(value, list):
        items = [toml_value(item) for item in value]
        return None if None in items else "[" + ", ".join(items) + "]"
    return None


def load_overrides():
    """overrides.toml as {dotted key: value}, or a refusal that lists every problem in it."""
    raw = read_overrides()
    if raw is None:
        return {}
    try:
        table = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        refuse_overrides(["it is not valid TOML (not UTF-8 text)"])
    except (ValueError, RecursionError) as exc:
        # tomllib's message can quote the file: only the line number is taken from it.
        at = re.search(r"\(at line ([0-9]+), column [0-9]+\)\Z", str(exc))
        refuse_overrides(["it is not valid TOML" + (f" (line {at.group(1)})" if at else "")])
    found, rows = {}, []
    for path, value in settings_in(table):
        # A quoted key with a dot in it is not the nested key it would look like here.
        plain = all(re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in path)
        name = ".".join(path if plain else map(json.dumps, path))
        if plain and value == {} and name in EXAMPLE_TABLES:
            continue  # an empty table sets nothing
        if plain and name in SETUP_ENV_KEYS:
            rows.append(f"{name}: set {SETUP_ENV_KEYS[name]} in setup.env instead")
        elif plain and name == "data_dir":
            rows.append("data_dir: fixed by this script, it cannot be changed")
        elif not plain or not overridable(name):
            rows.append(f"{name}: config.example.toml has no such setting")
        elif toml_value(value) is None:
            rows.append(f"{name}: no setting takes this type of value")
        else:
            found[name] = value
    for name in found:
        if name.endswith(".cron") and other_schedule(name) in found:
            rows.append(f"{name} and {other_schedule(name)}: use one, not both")
    if rows:
        refuse_overrides(rows)
    return found


def apply_override(name, value):
    table, _, key = name.rpartition(".")
    if table and f"[{table}]" not in (line.rstrip() for line in lines):
        header = re.compile(r"^#\s*\[" + re.escape(table) + r"\]\s*$")
        at = next(i for i, line in enumerate(lines) if header.match(line))
        lines[at] = f"[{table}]"
    # Take the place of the other schedule key when that one is rendered or is the only one.
    other = other_schedule(name)
    if other in EXAMPLE_KEYS and (name not in EXAMPLE_KEYS or not EXAMPLE_KEYS[other]):
        old = other.rpartition(".")[2]
        set_key(table, key, toml_value(value), EXAMPLE_KEYS[other], replaces=old)
        written.discard(other)
    else:
        set_key(table, key, toml_value(value), EXAMPLE_KEYS[name])


overrides = load_overrides()

existing_raw = None  # bytes of the existing config.toml, if any
existing_cfg = None  # ...parsed, if it is valid TOML
if env.get("CFG_EXISTING") and os.path.isfile(env["CFG_EXISTING"]):
    try:  # never through a symbolic link (refuse_link gives the message first)
        fd = os.open(env["CFG_EXISTING"], os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        sys.exit(f"ERROR: refusing to read {env['CFG_EXISTING']}: {exc.strerror}")
    with os.fdopen(fd, "rb") as fh:
        existing_raw = fh.read()
    try:
        existing_cfg = tomllib.loads(existing_raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        existing_cfg = None

token = env["CFG_API_TOKEN"]
source = "from setup.env"
if not token and existing_cfg is not None:
    old = existing_cfg.get("api_token", "")
    if isinstance(old, str) and old:
        token, source = old, "kept from the existing config.toml"
if not token:
    token, source = secrets.token_hex(32), "generated"

allowed = [h.strip() for h in env["CFG_ALLOWED_HOSTS"].split(",") if h.strip()]
router_on = bool(env["CFG_ROUTER_HOST"])

# The init script and the app must agree on the data dir.
set_key("", "data_dir", lit(env["CFG_DATA_DIR"]))
set_key("", "bind_host", lit(env["CFG_BIND_HOST"]))
set_key("", "bind_port", str(int(env["CFG_BIND_PORT"])))
set_key("", "scan_interface", lit(env["CFG_SCAN_INTERFACE"]))
set_key("", "observation_retention_days", str(int(env["CFG_RETENTION_DAYS"])))
set_key("", "api_token", lit(token), commented=True)
if allowed:
    set_key("", "allowed_hosts", json.dumps(allowed), commented=True)
set_key("router", "host", lit(env["CFG_ROUTER_HOST"]))
set_key("router", "username", lit(env["CFG_ROUTER_USER"] if router_on else "admin"))
set_key("router", "password", lit(env["CFG_ROUTER_PASSWORD"] if router_on else ""))
set_key("router", "use_ssl", env["CFG_ROUTER_USE_SSL"])
router_pin = env["CFG_ROUTER_TLS_SHA256"].replace(":", "").lower()  # validate_env checked it
if router_on and router_pin:
    set_key("router", "tls_sha256", lit(router_pin), commented=True)
elif router_pin:
    print("ROUTER_TLS_SHA256 is not used: ROUTER_HOST is empty")
set_key("collectors.asusrouter", "interval_s", str(int(env["CFG_ASUS_INTERVAL"])))

# The example ships [home_assistant] commented out (a URL without a token is an error).
ha_on = bool(env["CFG_HA_URL"])
if ha_on:
    header = re.compile(r"^#\s*\[home_assistant\]\s*$")
    for i, line in enumerate(lines):
        if header.match(line):
            lines[i] = "[home_assistant]"
            break
    else:
        sys.exit("config.example.toml has no '# [home_assistant]'; update deploy/setup-alpine.sh")
    set_key("home_assistant", "url", lit(env["CFG_HA_URL"]), commented=True)
    set_key("home_assistant", "token", lit(env["CFG_HA_TOKEN"]), commented=True)
    set_key("home_assistant", "verify_tls", env["CFG_HA_VERIFY_TLS"], commented=True)

# Unset: the example's default stays.
min_rssi = int(env["CFG_BLE_MIN_RSSI"]) if env["CFG_BLE_MIN_RSSI"] else None
if min_rssi is not None:
    set_key("bluetooth", "candidate_min_rssi", str(min_rssi))

# The example ships [notify] commented out too. Keys setup.env leaves empty stay commented,
# so the app's defaults apply. The same checks as lanscape_atlas.config, which this process
# cannot import: a bad value must stop the installer, not the service after a restart.
notify_on = bool(env["CFG_NOTIFY_URL"])
want_notify = None
if notify_on:
    n_url = env["CFG_NOTIFY_URL"]
    n_kind = env["CFG_NOTIFY_KIND"] or "webhook"
    try:
        parts = urlsplit(n_url)
        _ = parts.port
    except ValueError:
        sys.exit("NOTIFY_URL is not a valid URL")
    if not parts.hostname:
        sys.exit("NOTIFY_URL has no host")
    if parts.username is not None or parts.password is not None:
        sys.exit("NOTIFY_URL must not contain a user or password; put a token in NOTIFY_SECRET")
    if parts.fragment:
        sys.exit("NOTIFY_URL must not have a #fragment")
    if n_kind == "ntfy":
        topic = parts.path.rstrip("/").rsplit("/", 1)[-1]
        if parts.query or not re.fullmatch(r"[-_A-Za-z0-9]{1,64}", topic):
            sys.exit(
                "NOTIFY_URL must be an ntfy topic URL such as https://ntfy.example.com/atlas "
                "(topic: letters, digits, - and _; no query)"
            )
    n_secret = env["CFG_NOTIFY_SECRET"]
    if n_secret and not (
        n_secret.isascii() and n_secret.isprintable() and n_secret.strip() == n_secret
    ):
        sys.exit("NOTIFY_SECRET must be printable ASCII without surrounding spaces")
    header = re.compile(r"^#\s*\[notify\]\s*$")
    for i, line in enumerate(lines):
        if header.match(line):
            lines[i] = "[notify]"
            break
    else:
        sys.exit("config.example.toml has no '# [notify]'; update deploy/setup-alpine.sh")
    want_notify = {"url": n_url, "kind": n_kind}
    set_key("notify", "url", lit(n_url), commented=True)
    set_key("notify", "kind", lit(n_kind), commented=True)
    if n_secret:
        want_notify["secret"] = n_secret
        set_key("notify", "secret", lit(n_secret), commented=True)
    if env["CFG_NOTIFY_EVENTS"]:
        items = [e.strip() for e in env["CFG_NOTIFY_EVENTS"].split(",") if e.strip()]
        want_notify["events"] = list(dict.fromkeys(items))
        set_key("notify", "events", json.dumps(want_notify["events"]), commented=True)
    if env["CFG_NOTIFY_RANDOM_MACS"]:
        want_notify["random_macs"] = env["CFG_NOTIFY_RANDOM_MACS"] == "true"
        set_key("notify", "random_macs", env["CFG_NOTIFY_RANDOM_MACS"], commented=True)
    if env["CFG_NOTIFY_QUIET_HOURS"]:
        want_notify["quiet_hours"] = env["CFG_NOTIFY_QUIET_HOURS"]
        set_key("notify", "quiet_hours", lit(env["CFG_NOTIFY_QUIET_HOURS"]), commented=True)

# [hubitat] is commented out in the example as well. A URL switches the collector on in the
# app, so nothing else is written. The same checks as lanscape_atlas.config.check_hubitat_url
# (this process cannot import it), after the same trailing-slash strip load_settings does.
h_url = env["CFG_HUBITAT_URL"].strip().rstrip("/")
want_hubitat = None
if h_url:
    try:
        parts = urlsplit(h_url)
        _ = parts.port
    except ValueError:
        sys.exit("HUBITAT_URL is not a valid URL")
    if parts.scheme not in ("http", "https"):
        sys.exit("HUBITAT_URL must start with http:// or https://")
    if not parts.hostname:
        sys.exit("HUBITAT_URL has no host")
    if parts.username is not None or parts.password is not None:
        sys.exit("HUBITAT_URL must not contain a user or password")
    if parts.path or parts.query or parts.fragment or "?" in h_url or "#" in h_url:
        sys.exit(
            "HUBITAT_URL must be only the hub's address, such as http://192.0.2.20 "
            "(no path, query, or fragment)"
        )
    header = re.compile(r"^#\s*\[hubitat\]\s*$")
    for i, line in enumerate(lines):
        if header.match(line):
            lines[i] = "[hubitat]"
            break
    else:
        sys.exit("config.example.toml has no '# [hubitat]'; update deploy/setup-alpine.sh")
    want_hubitat = {"url": h_url}
    set_key("hubitat", "url", lit(h_url), commented=True)

for name, value in overrides.items():
    apply_override(name, value)
if overrides:
    print(f"overrides.toml sets: {', '.join(sorted(overrides))}")
asus_cron = "collectors.asusrouter.cron" in overrides
if asus_cron:
    print("ASUSROUTER_INTERVAL_S is not used: overrides.toml sets collectors.asusrouter.cron")

unlisted = written - SETUP_ENV_KEYS.keys() - overrides.keys() - {"data_dir"}
if unlisted:
    sys.exit(f"SETUP_ENV_KEYS lacks {sorted(unlisted)}; update deploy/setup-alpine.sh")

body = "\n".join(lines) + "\n"
text = f"{HEADER}\n# sha256: {hashlib.sha256(body.encode('utf-8')).hexdigest()}\n{body}"

cfg = tomllib.loads(text)
expected = {
    "data_dir": env["CFG_DATA_DIR"],
    "bind_host": env["CFG_BIND_HOST"],
    "bind_port": int(env["CFG_BIND_PORT"]),
    "scan_interface": env["CFG_SCAN_INTERFACE"],
    "observation_retention_days": int(env["CFG_RETENTION_DAYS"]),
    "api_token": token,
}
for key, want in expected.items():
    if cfg.get(key) != want:
        sys.exit(f"rendered config.toml does not round-trip: {key}")
if bool(cfg.get("allowed_hosts")) != bool(allowed) or (allowed and cfg["allowed_hosts"] != allowed):
    sys.exit("rendered config.toml does not round-trip: allowed_hosts")
if cfg["router"]["host"] != env["CFG_ROUTER_HOST"] or (
    router_on and cfg["router"]["password"] != env["CFG_ROUTER_PASSWORD"]
):
    sys.exit("rendered config.toml does not round-trip: router")
if cfg["router"].get("tls_sha256") != ((router_pin or None) if router_on else None):
    sys.exit("rendered config.toml does not round-trip: router.tls_sha256")
want_interval = None if asus_cron else int(env["CFG_ASUS_INTERVAL"])
if cfg["collectors"]["asusrouter"].get("interval_s") != want_interval:
    sys.exit("rendered config.toml does not round-trip: collectors.asusrouter.interval_s")
want_ha = (
    {
        "url": env["CFG_HA_URL"],
        "token": env["CFG_HA_TOKEN"],
        "verify_tls": env["CFG_HA_VERIFY_TLS"] == "true",
    }
    if ha_on
    else None
)
if cfg.get("home_assistant") != want_ha:
    sys.exit("rendered config.toml does not round-trip: home_assistant")
if min_rssi is not None and cfg["bluetooth"]["candidate_min_rssi"] != min_rssi:
    sys.exit("rendered config.toml does not round-trip: bluetooth.candidate_min_rssi")


def from_setup_env(table):
    """The rendered TABLE without what overrides.toml set in it; None when that is nothing."""
    rest = {k: v for k, v in cfg.get(table, {}).items() if f"{table}.{k}" not in overrides}
    return rest or None


if from_setup_env("notify") != want_notify:
    sys.exit("rendered config.toml does not round-trip: notify")
if from_setup_env("hubitat") != want_hubitat:
    sys.exit("rendered config.toml does not round-trip: hubitat")


def flat(table, prefix=""):
    out = {}
    for key, value in table.items():
        if isinstance(value, dict):
            out.update(flat(value, f"{prefix}{key}."))
        else:
            out[f"{prefix}{key}"] = value
    return out


def same(a, b):
    return type(a) is type(b) and a == b


new_flat = flat(cfg)
for name, value in overrides.items():
    if not same(new_flat.get(name), value) or other_schedule(name) in new_flat:
        sys.exit(f"rendered config.toml does not round-trip: {name}")

if existing_raw is not None:
    old_flat = flat(existing_cfg) if existing_cfg is not None else None
    # Settings of the existing file that the new render would drop or change.
    changed = (
        None
        if old_flat is None
        else [k for k, v in old_flat.items() if k not in new_flat or not same(v, new_flat[k])]
    )
    covered = False  # edited, but every setting equals the new render
    if re.search(rb"^#\s*sha256:", existing_raw, re.M):
        parts = existing_raw.split(b"\n", 2)
        sum_line = re.fullmatch(rb"# sha256: ([0-9a-f]{64})", parts[1]) if len(parts) == 3 else None
        intact = bool(
            sum_line
            and parts[0].startswith(env["CFG_HEADER_PREFIX"].encode())
            and sum_line.group(1).decode() == hashlib.sha256(parts[2]).hexdigest()
        )
        covered = (
            not intact
            and old_flat is not None
            and old_flat.keys() == new_flat.keys()
            and all(same(v, new_flat[k]) for k, v in old_flat.items())
        )
        hand_edited = not intact and not covered
    else:
        env_set = set(env["CFG_ENV_SET"].split())
        from_env = {k for k in written if SETUP_ENV_KEYS.get(k) in env_set}
        # The same for what overrides.toml sets, and the schedule key that drops.
        from_env |= overrides.keys() | {other_schedule(k) for k in overrides}
        hand_edited = changed is None or any(
            k not in from_env or (k not in new_flat and other_schedule(k) not in overrides)
            for k in changed
        )
    if covered:
        by = "setup.env and overrides.toml now cover" if overrides else "setup.env now covers"
        print(f"config.toml had hand edits that {by}; replaced (a backup is kept)")
    if hand_edited:
        if changed is None:
            listing = ["(it is not valid TOML, so its settings cannot be listed)"]
        elif not changed:
            listing = ["(no setting would be lost or changed: only comments, layout or removed keys differ)"]
        else:
            width = max(len(show(k)) for k in changed)
            listing = []
            for k in changed:
                if k in SETUP_ENV_KEYS:
                    where = SETUP_ENV_KEYS[k]
                elif overridable(k):
                    where = "no setup.env key: set it in overrides.toml"
                elif k == "data_dir":
                    where = "fixed by this script"
                else:
                    where = "not in config.example.toml, so it cannot be kept"
                listing.append(f"{show(k):<{width}}  ({where})")
        if env["CFG_DISCARD"] == "1":
            print("discarding hand edits to config.toml; these settings change (values not shown):")
            for row in listing:
                print("  " + row)
        else:
            print("config.toml has hand edits; these settings would be lost or changed (values not shown):", file=sys.stderr)
            for row in listing:
                print("    " + row, file=sys.stderr)
            sys.exit(int(env["CFG_HAND_EDITED_RC"]))

if not env["CFG_OUT"]:
    print("unchanged" if existing_raw == text.encode("utf-8") else "changed")
    sys.exit(0)

# OUT is the temp file update_config made next to config.toml, in a directory the service
# user owns: it may have been swapped for a link since. Never follow a symbolic link, and
# write only into a file this process owns with no other name (a hard link to another
# file would be overwritten too). Owner and mode are set on the descriptor, not the name.
try:
    fd = os.open(env["CFG_OUT"], os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
except OSError as exc:
    sys.exit(f"ERROR: refusing to write {env['CFG_OUT']}: {exc.strerror} (a symbolic link?)")
st = os.fstat(fd)
if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
    os.close(fd)
    sys.exit(f"ERROR: refusing to write {env['CFG_OUT']}: not a regular file of this user with one link")
os.ftruncate(fd, 0)
os.fchmod(fd, 0o600)
if env["CFG_OWNER"]:
    user, group = env["CFG_OWNER"].split(":")
    os.fchown(fd, pwd.getpwnam(user).pw_uid, grp.getgrnam(group).gr_gid)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(text)
print(f"api_token: {source} (it is stored only in config.toml)")
PY
}

have_python() { command -v python3 >/dev/null 2>&1; }

# ha-deploy's release mode: $PREFIX/current exists (see "Release mode" at the top).
release_mode() {
	[ -e "$PREFIX/current" ] || [ -L "$PREFIX/current" ]
}

# skip_in_release WHAT: in release mode, say that WHAT is ha-deploy's and succeed, so the
# caller can `skip_in_release ... && return 0`; otherwise fail without a word.
skip_in_release() {
	release_mode || return 1
	note "$1: ha-deploy's release mode ($PREFIX/current), skipped"
}

# The python that runs the installed code: the release's venv in release mode, else $VENV.
app_python() {
	if release_mode; then
		echo "$PREFIX/current/venv/bin/python"
	else
		echo "$VENV/bin/python"
	fi
}

# The config.example.toml that config.toml is rendered from: the release's in release mode
# (deploy/build.sh ships it), else the checkout's, else the one beside this script.
config_example() {
	if release_mode; then
		echo "$PREFIX/current/config.example.toml"
	elif [ -f "$SRC/config.example.toml" ]; then
		echo "$SRC/config.example.toml"
	else
		echo "$SCRIPT_DIR/../config.example.toml"
	fi
}

# A hand-edit stop: a problem on --dry-run; otherwise, if this run (or an older
# script before the re-exec) stopped the service, start it again with the unchanged
# config.toml, then stop. Normally the checks run before the service is stopped
# (check_config_early, check_config_after_checkout); if the defensive re-check in
# write_config fires, the new code is already in the venv, and the message says so.
hand_edit_stop() {
	if [ "$DRY_RUN" = 1 ]; then
		problem "$HAND_EDITED_MSG"
		return 0
	fi
	if [ "$STOPPED" = 1 ]; then
		if [ "$CODE_INSTALLED" = 1 ]; then
			restarted="service restarted with your existing config.toml on the newly installed code ($NEW_COMMIT); config.toml was not overwritten"
		else
			restarted="service restarted with your existing config.toml; nothing was overwritten"
		fi
		if rc-service "$APP" start >&2; then
			printf '    %s\n' "$restarted" >&2
		else
			warn "could not restart $APP (config.toml is unchanged); start it with: rc-service $APP start"
		fi
		STOPPED=0 # reported above; on_exit need not
	fi
	die "$HAND_EDITED_MSG"
}

# checksum_state FILE: "none" (no sha256 line), "ok" or "bad". Same rule as
# render_config's python: line 1 starts with $CONF_HEADER_PREFIX, line 2 is
# "# sha256: <hex>" of the rest.
checksum_state() {
	if ! grep -q '^#[[:space:]]*sha256:' "$1"; then
		echo none
		return 0
	fi
	want=$(sed -n '2s/^# sha256: \([0-9a-f]\{64\}\)$/\1/p' "$1")
	have=$(tail -n +3 "$1" | sha256sum | cut -d ' ' -f 1)
	case $(sed -n 1p "$1") in
	"$CONF_HEADER_PREFIX"*) ;;
	*) want="" ;;
	esac
	if [ "$(wc -l <"$1")" -ge 2 ] && [ -n "$want" ] && [ "$want" = "$have" ]; then
		echo ok
	else
		echo bad
	fi
}

# Before anything is stopped or changed: a config.toml with a sha256 line can be
# checked for hand edits without the new code. (One without needs the new render,
# so update_config checks it later.) The keys are listed against the current
# checkout's config.example.toml when there is one.
check_config_early() {
	[ "$MODE" = upgrade ] || return 0 # --restore leaves config.toml as it is
	refuse_link "$CONF" "read or replace"
	[ ! -L "$CONF" ] || return 0 # --dry-run: reported
	[ -f "$CONF" ] && [ -r "$CONF" ] || return 0
	case $(checksum_state "$CONF") in
	none) return 0 ;;
	ok)
		note "config.toml has no hand edits"
		return 0
		;;
	esac
	if [ "$DISCARD_CONFIG_EDITS" = 1 ]; then
		note "config.toml was edited by hand; --discard-config-edits: it will be overwritten (a backup is kept)"
		return 0
	fi
	example=$(config_example)
	rc=1
	if [ -f "$example" ] && have_python; then
		err=$RUN_TMP/render.err
		rc=0
		render_config "" "$example" "$CONF" >/dev/null 2>"$err" || rc=$?
		[ "$rc" != "$HAND_EDITED_RC" ] || cat "$err" >&2
		rm -f "$err"
	fi
	if [ "$rc" = 0 ]; then
		note "config.toml had hand edits that setup.env or overrides.toml now covers; it will be replaced (a backup is kept)"
		return 0
	fi
	if [ "$rc" = "$OVERRIDES_RC" ]; then
		# It may set something that only the new config.example.toml has. The checks after
		# the checkout decide, still before the service is touched (--dry-run: write_config).
		note "config.toml was edited by hand, and $OVERRIDES_FILE cannot be applied yet; both are checked again below"
		return 0
	fi
	CONF_HAND_EDITED=1
	if [ "$rc" != "$HAND_EDITED_RC" ]; then
		printf '%s\n' "config.toml has hand edits:" \
			"    (settings changed by hand; without the current config.example.toml they cannot be listed)" >&2
	fi
	hand_edit_stop
}

# Copy $CONF to $CONF.YYYYmmdd-HHMMSS[-N] (same owner, 0600) and keep the newest
# $CONFIG_BACKUPS_KEPT such copies. The copy is made in a fresh temp file and renamed,
# so nothing is written through a symlink; names already taken by anything (a dangling
# link included) are skipped. config.toml.prev (older scripts) is left alone.
# The temp file sits in a directory the service user owns, so copy_into_tmp writes it
# without following a link or writing into a hard link, and sets owner and mode on the
# descriptor; mv replaces a name and never follows a link.
backup_config() {
	stamp=$(date -u +%Y%m%d-%H%M%S)
	dest=$CONF.$stamp
	n=1
	while [ -e "$dest" ] || [ -L "$dest" ]; do # taken (two runs in one second, or planted)
		dest=$CONF.$stamp-$n
		n=$((n + 1))
	done
	BACKUP_TMP=$(mktemp "$(dirname "$CONF")/.config-backup.XXXXXX")
	copy_into_tmp "$CONF" "$BACKUP_TMP"
	if [ -e "$dest" ] || [ -L "$dest" ]; then
		die "$dest appeared while backing up config.toml; nothing was changed"
	fi
	mv -f "$BACKUP_TMP" "$dest"
	BACKUP_TMP=""
	note "previous config.toml backed up to $dest"
	prune_config_backups
}

# copy_into_tmp SRC TMP: copy SRC into TMP, a file this run made with mktemp, mode 0600
# and SRC's owner and group (as cp -p would). Refuses, without writing anything, when
# either is a symbolic link, or TMP is no longer a regular file of root's with one link.
copy_into_tmp() {
	python3 -I - "$1" "$2" <<'PY'
import os
import stat
import sys

src, tmp = sys.argv[1], sys.argv[2]
try:
    sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    dfd = os.open(tmp, os.O_WRONLY | os.O_NOFOLLOW)
except OSError as exc:
    sys.exit(f"ERROR: refusing to back up {src} to {tmp}: {exc.strerror} (a symbolic link?)")
sst, dst = os.fstat(sfd), os.fstat(dfd)
if not stat.S_ISREG(sst.st_mode):
    sys.exit(f"ERROR: refusing to back up {src}: not a regular file")
if not stat.S_ISREG(dst.st_mode) or dst.st_nlink != 1 or dst.st_uid != os.geteuid():
    sys.exit(f"ERROR: refusing to write {tmp}: not a regular file of this user with one link")
os.ftruncate(dfd, 0)
os.fchmod(dfd, 0o600)
with os.fdopen(sfd, "rb") as fin, os.fdopen(dfd, "wb") as fout:
    fout.write(fin.read())
    os.fchown(fout.fileno(), sst.st_uid, sst.st_gid)
PY
}

# is_config_backup SUFFIX: SUFFIX (after "config.toml.") is YYYYmmdd-HHMMSS or
# YYYYmmdd-HHMMSS-N, N a number.
is_config_backup() {
	case $1 in
	[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9]) return 0 ;;
	[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9]-*) is_uint "${1#*-*-}" ;;
	*) return 1 ;;
	esac
}

# Delete all but the newest $CONFIG_BACKUPS_KEPT backups (regular files with a backup
# name only), ordered by timestamp, then by N as a number (-10 is newer than -2).
prune_config_backups() {
	for f in "$CONF".*; do
		suffix=${f#"$CONF".}
		is_config_backup "$suffix" || continue
		[ -f "$f" ] && [ ! -L "$f" ] || continue
		case $suffix in
		*-*-*) printf '%s %s %s\n' "${suffix%-*}" "${suffix##*-}" "$f" ;;
		*) printf '%s 0 %s\n' "$suffix" "$f" ;;
		esac
	done | LC_ALL=C sort -k1,1r -k2,2nr | tail -n +$((CONFIG_BACKUPS_KEPT + 1)) |
		cut -d ' ' -f 3- | while IFS= read -r old; do
		rm -f "$old"
	done
}

# render_failure RC: why render_config failed, for a message (its own output has the detail).
render_failure() {
	if [ "$1" = "$OVERRIDES_RC" ]; then
		echo "$OVERRIDES_FILE was refused (see above); config.toml was not changed"
	else
		echo "config.toml could not be rendered from $ENV_FILE"
	fi
}

# render_candidate EXAMPLE: render into CONF_TMP, a new file next to config.toml (mode 0700
# directory), so that renaming it over $CONF is atomic; what render_config says goes to
# $RUN_TMP/render.out. The service user can swap the temp file for a link before
# render_config writes it: render_config refuses that, and sets owner and mode on the file
# it opened. A hand edit, or any other failure, ends the run with $CONF unchanged.
render_candidate() {
	CONF_TMP=$(mktemp "$(dirname "$CONF")/.config.XXXXXX")
	owner=""
	[ "$CONF_CHOWN" = 0 ] || owner=$SVC_USER:$SVC_GROUP
	rc=0
	render_config "$CONF_TMP" "$1" "$CONF" "$owner" >"$RUN_TMP/render.out" || rc=$?
	if [ "$rc" != 0 ]; then
		drop_candidate
		[ "$rc" != "$HAND_EDITED_RC" ] || hand_edit_stop
		die "$(render_failure "$rc")"
	fi
}

drop_candidate() {
	rm -f "$CONF_TMP" "$RUN_TMP/render.out"
	CONF_TMP=""
}

# app_loads PYTHON [FILE]: load FILE (default: the installed config.toml) exactly as the
# service will: as the service user, through the parser of the app that PYTHON has. Sets
# $app_check to a summary. On a failure only the key is printed: the app's own message can
# quote the value.
app_loads() {
	check_py=$RUN_TMP/check-config.py
	cat >"$check_py" <<'PY'
import re
import sys
from pathlib import Path

from lanscape_atlas.config import load_settings

try:
    if sys.argv[1]:
        # load_settings takes a file it cannot see for no settings at all.
        with open(sys.argv[1], "rb"):
            pass
        s = load_settings(Path(sys.argv[1]))
    else:
        s = load_settings()
except Exception as exc:
    key = re.match(r"config keys? ([A-Za-z0-9_.]*)'([A-Za-z0-9_.]+)'", str(exc))
    if key:
        what = f"the value of {key.group(1)}{key.group(2)}"
    else:
        what = f"the settings ({type(exc).__name__})"
    sys.exit(f"    the app refuses {what}; its message is not shown, as it can quote the value")
print(
    "bind %s:%d, token %s, router %s, retention %sd"
    % (
        s.bind_host,
        s.bind_port,
        "set" if s.api_token else "unset",
        "on" if s.router else "off",
        getattr(s, "observation_retention_days", "?"),  # an older version may lack it
    )
)
PY
	chmod 0644 "$check_py"
	app_rc=0
	app_check=$(as_service_user "LANSCAPE_DATA_DIR='$DATA_DIR' '$1' -I '$check_py' '${2:-}'") || app_rc=$?
	rm -f "$check_py"
	return "$app_rc"
}

# check_candidate PYTHON: end the run, with $CONF unchanged, unless the app loads CONF_TMP.
check_candidate() {
	app_loads "$1" "$CONF_TMP" ||
		die "the app cannot load the new config.toml; config.toml was not changed. Correct the value in $ENV_FILE or $OVERRIDES_FILE (README \"Configuration\" has the ranges)"
}

# update_config EXAMPLE: render config.toml into $CONF, stopping (a problem on
# --dry-run) if $CONF was edited by hand, unless --discard-config-edits. A changed
# file is backed up first; an unchanged one is left alone.
update_config() {
	example=$1
	refuse_link "$CONF" "read or replace"
	[ ! -L "$CONF" ] || return 0 # --dry-run: reported
	if [ "$DRY_RUN" = 1 ]; then
		if [ "$CONF_HAND_EDITED" = 1 ]; then
			note "(dry-run) hand edits to config.toml are reported above"
			return 0
		fi
		if [ ! -f "$example" ] || ! have_python; then
			note "(dry-run) config.example.toml or python3 not available yet; skipping the render check"
			return 0
		fi
		# Validate the rendering for real, in memory only.
		rc=0
		verdict=$(render_config "" "$example" "$CONF") || rc=$?
		if [ "$rc" = 0 ]; then
			if [ ! -f "$CONF" ]; then
				note "(dry-run) config.toml renders and validates; would write $CONF (0600, $SVC_USER)"
			elif [ "$(printf '%s\n' "$verdict" | tail -n 1)" = unchanged ]; then
				note "(dry-run) config.toml renders and validates; $CONF is unchanged"
			else
				note "(dry-run) config.toml renders and validates; would back up and replace $CONF"
			fi
			note "(dry-run) the app itself checks the values on a real run, before the service is touched"
		elif [ "$rc" = "$HAND_EDITED_RC" ]; then
			hand_edit_stop
		else
			problem "$(render_failure "$rc")"
			[ "$rc" != "$OVERRIDES_RC" ] ||
				note "(dry-run) a setting that only a newer version has is accepted once that version is checked out"
		fi
		return 0
	fi
	render_candidate "$example"
	sed 's/^/    /' "$RUN_TMP/render.out"
	if [ -f "$CONF" ] && cmp -s "$CONF_TMP" "$CONF"; then
		note "config.toml unchanged"
		drop_candidate
		return 0
	fi
	# check_new_config did this too, but setup.env or overrides.toml may have changed since.
	[ "$CONF_CHOWN" = 0 ] || check_candidate "$(app_python)"
	[ ! -f "$CONF" ] || backup_config
	# The rename replaces a name and never follows a link.
	mv -f "$CONF_TMP" "$CONF"
	CONF_TMP=""
	rm -f "$RUN_TMP/render.out"
	CONF_CHANGED=1
	note "wrote $CONF (0600)"
}

# After the new code is checked out, before the service is stopped and before
# anything is installed: render config.toml against the new config.example.toml
# (system python3) and discard it. A hand-edit stop here leaves the old install
# running (or restarts it, if an older script stopped it before the re-exec), and so
# does anything else that keeps config.toml from being rendered, such as a refused
# overrides.toml. --dry-run: write_config does this check. Release mode:
# check_new_config does.
check_config_after_checkout() {
	[ "$DRY_RUN" = 0 ] || return 0
	[ "$MODE" = upgrade ] || return 0
	refuse_link "$CONF" "read or replace"
	release_mode && return 0 # no new code
	step "Configuration check"
	example=$(config_example)
	rc=0
	render_config "" "$example" "$CONF" >/dev/null || rc=$?
	[ "$rc" != "$HAND_EDITED_RC" ] || hand_edit_stop
	[ "$rc" = 0 ] || die "$(render_failure "$rc")"
	if [ -f "$CONF" ] && [ "$DISCARD_CONFIG_EDITS" = 0 ]; then
		note "config.toml has no hand edits that setup.env would undo"
	else
		note "config.toml can be rendered"
	fi
}

# The last step before stop_service (and, in release mode, before config.toml is replaced
# and the service restarted): the code being installed loads the new config.toml, so a value
# it refuses, such as one out of range, ends the run with the old version and the old
# config.toml in use. The code is the release's in release mode; the installed one when it is
# already this commit; else the new wheels, in the virtualenv that built them. The render
# goes to a temporary file with the owner and mode of config.toml, removed at once.
check_new_config() {
	[ "$DRY_RUN" = 0 ] || return 0
	[ "$MODE" = upgrade ] || return 0 # --restore leaves config.toml as it is
	step "Settings check (by the app, before the service is touched)"
	refuse_link "$CONF" "read or replace"
	python=$(app_python)
	if ! release_mode && [ "$NEED_INSTALL" = 1 ]; then
		python=$WORK_DIR/venv/bin/python
		pip_log=$RUN_TMP/pip-check.log
		if ! "$WORK_DIR/venv/bin/pip" install --quiet --disable-pip-version-check --no-input \
			--no-index -c "$SRC/constraints.txt" --find-links "$WHEELHOUSE" "$APP_WHEEL" >"$pip_log" 2>&1; then
			tail -n 40 "$pip_log" >&2
			die "pip install into a temporary virtualenv failed (output above); the installed version was not changed"
		fi
		rm -f "$pip_log"
		chmod 0711 "$WORK_DIR" # the service user runs that python; mktemp made it 0700
	fi
	render_candidate "$(config_example)"
	check_candidate "$python"
	drop_candidate
	note "the app loads the new config.toml"
}

# --------------------------------------------------------- render-only mode

load_env
validate_env
if [ "$PROBLEMS" -gt 0 ]; then
	# Dry run too: later checks assume sane values, and a bad value must not
	# be echoed back by some tool further down.
	say "fix the $PROBLEMS problem(s) above in $ENV_FILE first"
	exit 1
fi
if [ -n "$RENDER_OUT" ]; then
	rc=0
	render_config "$RENDER_OUT" "$SCRIPT_DIR/../config.example.toml" "$EXISTING_CONF" || rc=$?
	[ "$rc" != "$HAND_EDITED_RC" ] || hand_edit_stop
	[ "$rc" != "$OVERRIDES_RC" ] || die "$(render_failure "$rc")"
	exit "$rc"
fi
if [ -n "$CHECK_HOOK" ]; then
	CONF=$CHECK_HOOK
	check_config_early
	[ "$PROBLEMS" = 0 ] || exit 1
	exit 0
fi
if [ -n "$CONFIG_HOOK" ]; then
	CONF=$CONFIG_HOOK
	CONF_CHOWN=0
	update_config "$SCRIPT_DIR/../config.example.toml"
	[ "$PROBLEMS" = 0 ] || exit 1
	exit 0
fi

# ---------------------------------------------------------------- preflight

openrc_version() {
	openrc --version 2>/dev/null |
		awk '{ for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+\.[0-9]+(\.[0-9]+)?$/) { print $i; exit } }'
}

version_ge() { # version_ge A B: A >= B for dotted numeric versions
	awk -v a="$1" -v b="$2" 'BEGIN {
		na = split(a, x, "."); nb = split(b, y, ".")
		n = (na > nb) ? na : nb
		for (i = 1; i <= n; i++) {
			if ((x[i] + 0) > (y[i] + 0)) exit 0
			if ((x[i] + 0) < (y[i] + 0)) exit 1
		}
		exit 0
	}'
}

preflight() {
	step "Preflight"
	[ "$(id -u)" = 0 ] || problem "run as root"
	if release_mode; then
		note "$PREFIX/current exists: the app is deployed by ha-deploy, so its code, init script, and releases are left as they are"
		[ "$MODE" = upgrade ] || problem "--restore: ha-deploy rolls back a failed deploy itself, and keeps the snapshots (see README \"Release mode\")"
		[ -z "$REF_ARG" ] || problem "--ref: ha-deploy deploys every green merge to main; this script installs no code in release mode"
	fi
	[ -f /etc/alpine-release ] || problem "this script targets Alpine Linux (no /etc/alpine-release)"
	command -v rc-service >/dev/null 2>&1 || problem "OpenRC not found (rc-service missing)"
	if command -v openrc >/dev/null 2>&1; then
		ver=$(openrc_version)
		if [ -z "$ver" ]; then
			warn "could not read the OpenRC version; ambient capabilities need >= $MIN_OPENRC"
		elif version_ge "$ver" "$MIN_OPENRC"; then
			note "OpenRC $ver (>= $MIN_OPENRC: ambient capabilities supported)"
		else
			problem "OpenRC $ver is older than $MIN_OPENRC; arp-scan and nmap need ambient capabilities"
		fi
	fi
	if have_python; then
		if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
			note "python3 $(python3 -c 'import platform; print(platform.python_version())') (>= 3.12)"
		else
			problem "python3 3.12 or newer is required"
		fi
	else
		note "python3 is not installed yet; it is installed below (version is checked afterwards)"
	fi
	if [ ! -d "/sys/class/net/$SCAN_INTERFACE" ]; then
		problem "SCAN_INTERFACE '$SCAN_INTERFACE' does not exist (see: ip -br addr)"
	fi
	case $BIND_HOST in
	0.0.0.0 | 127.*) ;;
	*)
		bound=$(ip -4 -o addr show 2>/dev/null | grep -c "inet $BIND_HOST/" || true)
		[ "$bound" -gt 0 ] || problem "BIND_HOST $BIND_HOST is not an address of this host"
		;;
	esac
	if [ "$BIND_HOST" = 0.0.0.0 ]; then
		warn "BIND_HOST=0.0.0.0 also listens on tailscale0 and docker0; prefer the LAN address"
		if [ -z "$ALLOWED_HOSTS" ]; then
			warn "BIND_HOST=0.0.0.0 without ALLOWED_HOSTS: the UI answers only to localhost (HTTP 421 otherwise); set ALLOWED_HOSTS to the address or name you browse to, e.g. 192.0.2.50:*"
		fi
	fi
}

# ------------------------------------------------------------------ steps

install_packages() {
	step "Packages"
	missing=""
	# nmap-nselibs and nmap-scripts hold NSE, which nmap -sV (the deep scan) needs;
	# Alpine's nmap package does not depend on them.
	for p in python3 py3-pip arp-scan nmap nmap-nselibs nmap-scripts git logrotate; do
		apk info -e "$p" >/dev/null 2>&1 || missing="$missing $p"
	done
	if uses_ssh; then
		command -v ssh >/dev/null 2>&1 || missing="$missing openssh-client-default"
		command -v ssh-keygen >/dev/null 2>&1 || missing="$missing openssh-keygen"
	fi
	if [ -z "$missing" ]; then
		note "all required packages are installed"
	else
		# apk add never upgrades packages that are already installed.
		# shellcheck disable=SC2086 # $missing is a list of package names
		act "apk add --no-cache$missing" apk add --no-cache $missing
	fi
	if [ "$DRY_RUN" = 0 ]; then
		python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' ||
			die "python3 3.12 or newer is required (this Alpine ships $(python3 --version 2>&1))"
		python3 -m venv --help >/dev/null 2>&1 || die "python3 has no venv module (install py3-virtualenv)"
	fi
}

ensure_user() {
	step "Service user and data directory"
	if grep -q "^$SVC_USER:" /etc/group; then
		note "group $SVC_USER exists"
	else
		act "addgroup -S $SVC_USER" addgroup -S "$SVC_USER"
	fi
	if id "$SVC_USER" >/dev/null 2>&1; then
		note "user $SVC_USER exists"
	else
		act "adduser -S -D -H -G $SVC_USER -h $DATA_DIR $SVC_USER" \
			adduser -S -D -H -G "$SVC_USER" -h "$DATA_DIR" "$SVC_USER"
	fi
	make_data_dirs
	act "config dir $ETC_DIR (0700, root)" install -d -m 0700 "$ETC_DIR"
}

make_data_dirs() {
	refuse_link "$DATA_DIR" "create or chown"
	refuse_link "$DATA_DIR/floorplan" "create or chown"
	act "data dir $DATA_DIR (0700, $SVC_USER)" service_dir "$DATA_DIR" 0700
	act "floor plan dir $DATA_DIR/floorplan (0750, $SVC_USER)" service_dir "$DATA_DIR/floorplan" 0750
}

# service_dir PATH MODE: PATH is a directory owned by $SVC_USER:$SVC_GROUP with MODE.
# Not `install -d -o`: that follows a symbolic link at PATH (GNU install does; busybox
# was not checked), and the service user can plant one inside $DATA_DIR. mkdir never
# follows a link; the directory is then opened with O_NOFOLLOW and changed through that
# descriptor, so a link (planted before or during the run) is refused, never followed.
service_dir() {
	refuse_link "$1" "create or chown"
	python3 -I - "$1" "$2" "$SVC_USER" "$SVC_GROUP" <<'PY'
import grp
import os
import pwd
import sys

path, mode, user, group = sys.argv[1], int(sys.argv[2], 8), sys.argv[3], sys.argv[4]
try:
    os.mkdir(path, 0o700)
except FileExistsError:
    pass
try:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
except OSError as exc:  # ELOOP: a symbolic link; ENOTDIR: not a directory
    sys.exit(f"ERROR: refusing to chown {path}: it is a symbolic link or not a directory ({exc.strerror})")
try:
    os.fchown(fd, pwd.getpwnam(user).pw_uid, grp.getgrnam(group).gr_gid)
    os.fchmod(fd, mode)
finally:
    os.close(fd)
PY
}

GIT_SSH="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=$KNOWN_HOSTS"

git_run() {
	GIT_SSH_COMMAND=$GIT_SSH GIT_TERMINAL_PROMPT=0 git "$@"
}

show_deploy_key_instructions() {
	say ""
	say "Add this key to the repository as a READ-ONLY deploy key:"
	say "  GitHub -> the repository -> Settings -> Deploy keys -> Add deploy key"
	say "  (leave 'Allow write access' unchecked), then re-run this script."
	say ""
	cat "$DEPLOY_KEY.pub"
	say ""
}

ensure_repo_access() {
	step "Repository access"
	skip_in_release "the checkout and its deploy key" && return 0
	if ! uses_ssh; then
		note "REPO_URL is https; no deploy key needed (a private repo needs an SSH REPO_URL)"
		return 0
	fi
	if [ ! -f "$DEPLOY_KEY" ]; then
		if [ "$DRY_RUN" = 1 ]; then
			note "(dry-run) would: generate an ed25519 deploy key at $DEPLOY_KEY and stop so you can add it"
			return 0
		fi
		note "generating a deploy key (ed25519, no passphrase) at $DEPLOY_KEY"
		(umask 077 && ssh-keygen -q -t ed25519 -N '' -C "$APP-deploy" -f "$DEPLOY_KEY")
		show_deploy_key_instructions
		exit 3
	fi
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: verify read access with git ls-remote"
		return 0
	fi
	fresh_hosts=0
	[ -f "$KNOWN_HOSTS" ] || fresh_hosts=1
	if git_run ls-remote --exit-code "$REPO_URL" HEAD >/dev/null 2>&1; then
		note "repository is readable with the deploy key"
		if [ "$fresh_hosts" = 1 ] && [ -f "$KNOWN_HOSTS" ]; then
			note "first connection: compare these host key fingerprints with the ones GitHub publishes:"
			ssh-keygen -lf "$KNOWN_HOSTS" | sed 's/^/        /'
		fi
	else
		warn "cannot read $REPO_URL with the deploy key"
		show_deploy_key_instructions
		exit 3
	fi
}

# service_status: "running", "crashed" or "stopped", from `rc-service status`. OpenRC
# exits 0 for a started service and 32 for a crashed one (marked started, but its
# daemon is gone; `rc-service start` then does nothing, as the service counts as started).
service_status() {
	st_rc=0
	st_out=$(rc-service "$APP" status 2>&1) || st_rc=$?
	if [ "$st_rc" = 0 ]; then
		echo running
	elif [ "$st_rc" = 32 ]; then
		echo crashed
	else
		case $st_out in
		*crashed*) echo crashed ;;
		*) echo stopped ;;
		esac
	fi
}

stop_service() {
	step "Stop service"
	skip_in_release "stopping $APP for new code (it keeps running)" && return 0
	state=stopped
	[ ! -x "$INIT_FILE" ] || state=$(service_status)
	if [ "$state" = running ]; then
		# Set first: a stop that fails half-way must also end in a start attempt.
		[ "$DRY_RUN" = 1 ] || STOPPED=1
		act "rc-service $APP stop" rc-service "$APP" stop
	elif [ "$state" = crashed ]; then
		# It was meant to run: reset it to stopped so that start_service (or, on a
		# failure, on_exit) really starts it.
		warn "$APP has crashed (rc-service status: crashed); see $LOG_FILE"
		[ "$DRY_RUN" = 1 ] || STOPPED=1
		act "rc-service $APP zap (reset the crashed state so that it can be started)" \
			rc-service "$APP" zap
	elif [ "$STOPPED" = 1 ]; then
		note "$APP was already stopped before the setup script was updated"
	else
		note "$APP is not running"
	fi
}

# The checkout's origin URL as configured (no insteadOf rewriting), or nothing.
origin_url() {
	git -C "$SRC" config --get remote.origin.url 2>/dev/null || true
}

OLD_COMMIT=${LANSCAPE_SETUP_OLD:-}
NEW_COMMIT=""
NEW_FULL=""

# Runs while the service is up: the service runs from the non-editable install in
# $VENV (a built wheel) and from /etc/init.d, never from $SRC.
checkout_code() {
	step "Code ($REF)"
	skip_in_release "the checkout" && return 0
	if [ "$DRY_RUN" = 1 ]; then
		if [ -d "$SRC/.git" ]; then
			note "currently at $(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo unknown)"
			[ "$(origin_url)" = "$REPO_URL" ] ||
				note "(dry-run) would: point the checkout's origin at REPO_URL (it differs)"
		fi
		note "(dry-run) would: fetch and check out $REF in $SRC"
		return 0
	fi
	if [ ! -d "$SRC/.git" ]; then
		note "cloning into $SRC"
		install -d -m 0755 "$PREFIX"
		git_run clone --quiet "$REPO_URL" "$SRC"
	elif [ "$(origin_url)" != "$REPO_URL" ]; then
		# The URLs are not printed: an https URL can carry a token.
		note "REPO_URL differs from the checkout's origin; pointing origin at REPO_URL"
		if git -C "$SRC" remote get-url origin >/dev/null 2>&1; then
			git -C "$SRC" remote set-url origin "$REPO_URL"
		else
			git -C "$SRC" remote add origin "$REPO_URL"
		fi
	fi
	[ -n "$OLD_COMMIT" ] || OLD_COMMIT=$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo none)
	git_run -C "$SRC" fetch --quiet --prune --tags origin
	if git -C "$SRC" rev-parse --verify --quiet "origin/$REF^{commit}" >/dev/null; then
		target=origin/$REF
	else
		target=$REF
	fi
	git -C "$SRC" rev-parse --verify --quiet "$target^{commit}" >/dev/null ||
		die "ref '$REF' not found in the repository"
	# $SRC is deploy-only; local changes there are discarded.
	git -C "$SRC" checkout --quiet --force --detach "$target"
	NEW_COMMIT=$(git -C "$SRC" rev-parse --short HEAD)
	NEW_FULL=$(git -C "$SRC" rev-parse HEAD)
	if [ "$OLD_COMMIT" = "$NEW_COMMIT" ]; then
		note "already at $NEW_COMMIT"
	else
		note "$OLD_COMMIT -> $NEW_COMMIT"
	fi
}

# After the checkout, continue with the script that came with the new code. The new
# script starts again from the top; LANSCAPE_SETUP_* carry what it cannot find out again.
reexec_if_updated() {
	[ "$DRY_RUN" = 0 ] || return 0
	release_mode && return 0
	# An older commit's script knows nothing of --restore (or of what the newer code
	# needs): a rollback carries on with this one.
	[ "$MODE" = upgrade ] || return 0
	[ -z "${LANSCAPE_SETUP_REEXEC:-}" ] || return 0
	new_script=$SRC/deploy/setup-alpine.sh
	[ -f "$new_script" ] || return 0
	if [ "$SCRIPT_SUM" != "$(sha256sum "$new_script" | cut -d ' ' -f 1)" ]; then
		note "setup script updated in the checkout; continuing with the new version"
		LANSCAPE_SETUP_REEXEC=1
		LANSCAPE_SETUP_STOPPED=$STOPPED
		LANSCAPE_SETUP_OLD=$OLD_COMMIT
		export LANSCAPE_SETUP_REEXEC LANSCAPE_SETUP_STOPPED LANSCAPE_SETUP_OLD
		set -- --env "$ENV_FILE" --ref "$REF"
		[ "$DISCARD_CONFIG_EDITS" = 0 ] || set -- "$@" --discard-config-edits
		# exec skips the EXIT trap: the new script makes its own temp dir and keeps the
		# lock (same PID).
		rm -rf "$RUN_TMP"
		exec sh "$new_script" "$@"
	fi
}

# The virtualenv was made by the python3 installed now (pyvenv.cfg, major.minor) and its
# pip works. After an Alpine Python minor upgrade (say 3.12 -> 3.13) venv/bin/python
# still runs, but it is the new interpreter, while pip and every package sit in
# lib/python3.12: such a virtualenv has to be rebuilt.
venv_matches_python() {
	[ -x "$VENV/bin/python" ] && [ -f "$VENV/pyvenv.cfg" ] || return 1
	want=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null) || return 1
	have=$(sed -n 's/^version[[:space:]]*=[[:space:]]*\([0-9]*\.[0-9]*\).*/\1/p' "$VENV/pyvenv.cfg" | head -n 1)
	[ -n "$want" ] && [ "$have" = "$want" ] || return 1
	"$VENV/bin/python" -m pip --version >/dev/null 2>&1
}

venv_ok() {
	venv_matches_python && [ -x "$VENV/bin/$APP" ] &&
		"$VENV/bin/python" -c 'import lanscape_atlas' >/dev/null 2>&1
}

NEED_INSTALL=1
WHEELHOUSE=""
APP_WHEEL=""

# Before the service is stopped: everything pip needs from the network or has to
# build. The app and all its dependencies become wheels in a temporary wheelhouse,
# made by the pip of a throwaway virtualenv so that the service's own virtualenv is
# not touched while it runs. A failure here leaves the installed version as it was.
# --prefer-binary: there is no compiler, so an older release with a wheel beats a
# newer one that is source-only. -c constraints.txt (from the checkout) pins every
# dependency to the version CI tested, so what runs here is what the tests ran on and a
# rebuilt virtualenv gets the same set; regenerating that file is how dependencies move.
# Only a --restore to a commit that has no constraints.txt goes without it (PINNED empty).
build_wheels() {
	step "Wheels (network; the service is not stopped yet)"
	skip_in_release "building the code" && return 0
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: pip wheel $SRC and its dependencies into a temporary wheelhouse"
		return 0
	fi
	if [ ! -f "$SRC/constraints.txt" ]; then
		[ "$MODE" = restore ] || die "$SRC/constraints.txt is missing (the tested dependency versions)"
		# A commit older than the pinned dependencies was always installed this way.
		PINNED=""
		warn "$REF has no constraints.txt (it is older than the pinned dependencies): its dependencies are installed unpinned, at the newest versions its pyproject.toml allows; that set was never tested with it"
	fi
	stamped=""
	[ ! -f "$STAMP" ] || stamped=$(cat "$STAMP")
	if [ "$stamped" = "$NEW_FULL" ] && venv_ok; then
		NEED_INSTALL=0
		note "$NEW_COMMIT already installed; skipping pip"
		return 0
	fi
	rm -rf "${PREFIX:?}"/.build.* # left behind by a run that was killed
	WORK_DIR=$(mktemp -d "$PREFIX/.build.XXXXXX")
	WHEELHOUSE=$WORK_DIR/wheels
	pip_log=$WORK_DIR/pip-wheel.log
	note "pip wheel (the app and its dependencies) into $WHEELHOUSE"
	if ! {
		python3 -m venv "$WORK_DIR/venv" &&
			"$WORK_DIR/venv/bin/pip" wheel --quiet --disable-pip-version-check --no-input \
				--prefer-binary ${PINNED:+-c "$SRC/constraints.txt"} --wheel-dir "$WHEELHOUSE" "$SRC"
	} >"$pip_log" 2>&1; then
		tail -n 40 "$pip_log" >&2
		die "pip wheel failed (output above); the installed version was not changed"
	fi
	for wheel in "$WHEELHOUSE"/lanscape_atlas-*.whl; do
		if [ -f "$wheel" ]; then
			APP_WHEEL=$wheel
		fi
	done
	[ -n "$APP_WHEEL" ] || die "pip wheel left no lanscape_atlas wheel in $WHEELHOUSE"
}

# After the service is stopped: no network. Everything comes from the wheelhouse, which
# holds the versions pinned in constraints.txt. The same -c makes pip replace a
# dependency the virtualenv has at another version (an upgrade moves them to the tested
# set); no --upgrade, so nothing outside that set is touched.
install_app() {
	step "Virtualenv and package"
	skip_in_release "installing the code" && return 0
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: create or refresh $VENV and pip install from the wheelhouse"
		return 0
	fi
	if [ "$NEED_INSTALL" = 0 ]; then
		note "$NEW_COMMIT already installed; nothing to do"
		return 0
	fi
	CODE_INSTALLED=1 # from here on the venv may be rebuilt or hold the new code
	if ! venv_matches_python; then
		if [ -e "$VENV" ]; then
			note "rebuilding virtualenv $VENV (made by another Python version, or its pip does not work)"
		else
			note "creating virtualenv $VENV"
		fi
		rm -rf "$VENV"
		python3 -m venv "$VENV"
	fi
	pip_log=$RUN_TMP/pip-install.log
	note "pip install from the wheelhouse (dependencies, then the app itself)"
	if ! {
		"$VENV/bin/pip" install --quiet --disable-pip-version-check --no-input \
			--no-index ${PINNED:+-c "$SRC/constraints.txt"} --find-links "$WHEELHOUSE" "$APP_WHEEL" &&
			"$VENV/bin/pip" install --quiet --disable-pip-version-check --no-input \
				--no-index ${PINNED:+-c "$SRC/constraints.txt"} --force-reinstall --no-deps "$APP_WHEEL"
	} >"$pip_log" 2>&1; then
		tail -n 40 "$pip_log" >&2
		rm -f "$pip_log"
		die "pip install failed (output above)"
	fi
	rm -f "$pip_log"
	INSTALL_DONE=1
}

# list_backups REGEX: the names in $BACKUP_DIR that match REGEX, newest first (the names
# start with a UTC time). The directory is listed by the service user: it owns it and can
# plant anything there, so root never reads it. Names are text here and nothing else.
list_backups() {
	{ as_service_user "ls -1 '$BACKUP_DIR' 2>/dev/null" || true; } | grep -E "$1" | sort -r
}

# The full commit that was deployed (and migrated the data) before this run: what the
# stamp file says, else the checkout's HEAD from before the run, else "unknown".
deployed_commit() {
	c=""
	[ ! -f "$STAMP" ] || c=$(cat "$STAMP")
	if [ "${#c}" != 40 ]; then
		c=""
		if [ -n "$OLD_COMMIT" ] && [ "$OLD_COMMIT" != none ]; then
			c=$(git -C "$SRC" rev-parse --verify --quiet "$OLD_COMMIT^{commit}" 2>/dev/null) || c=""
		fi
	fi
	case $c in
	*[!0-9a-f]*) c="" ;;
	esac
	[ "${#c}" = 40 ] || c=unknown
	printf '%s\n' "$c"
}

# Before the migration: `lanscape-atlas backup` (the database and the floor plan images in
# one archive), made by the service user, never by root: the database, its -wal/-shm/
# -journal files, the floor plans and $BACKUP_DIR are all in $DATA_DIR, where the service
# user could plant a symbolic link for root to open, write or chown. The archive's name
# carries the commit that was deployed until now, which is what --restore deploys again.
# The newest $BACKUPS_KEPT archives named that way are kept; backups you made are not.
backup_db() {
	[ "$MODE" = upgrade ] || return 0 # a restore moves the current data aside instead
	step "Database backup"
	skip_in_release "the pre-upgrade backup (ha-deploy snapshots the data before each deploy)" && return 0
	db=$DATA_DIR/atlas.db
	if [ ! -f "$db" ]; then
		note "no database yet"
		return 0
	fi
	if [ "$DRY_RUN" = 1 ]; then
		refuse_link "$BACKUP_DIR" "write database backups into"
		note "(dry-run) would: $APP backup (database and floor plans) to $BACKUP_DIR as $SVC_USER if the code changed (keep $BACKUPS_KEPT)"
		return 0
	fi
	if [ "$NEED_INSTALL" = 0 ]; then
		note "code unchanged; no backup needed"
		return 0
	fi
	refuse_link "$BACKUP_DIR" "write database backups into"
	name=atlas-backup-$(date -u +%Y%m%d-%H%M%S)-$(deployed_commit).tar.gz
	run_as_service_user "backup --out '$BACKUP_DIR/$name' --keep 0" >/dev/null ||
		die "the backup (as $SVC_USER) failed; nothing was migrated"
	note "backed up to $BACKUP_DIR/$name"
	list_backups "$UPGRADE_NAME_RE" | tail -n +$((BACKUPS_KEPT + 1)) | while IFS= read -r old; do
		as_service_user "rm -f -- '$BACKUP_DIR/$old'"
	done
}

# --restore, first step: which archive, and so which commit. FILE is a name in $BACKUP_DIR
# or a path; without it, the newest archive an upgrade made. The commit is the one in the
# name; --ref replaces it, and an archive without one needs --ref.
select_backup() {
	[ "$MODE" = restore ] || return 0
	step "Backup to restore"
	refuse_link "$BACKUP_DIR" "read backups from"
	if [ -n "$RESTORE_ARG" ]; then
		case $RESTORE_ARG in
		*"'"*) problem "the backup path must not contain a single quote" ;;
		/*) RESTORE_FILE=$RESTORE_ARG ;;
		*/*) RESTORE_FILE=$(pwd)/$RESTORE_ARG ;;
		*) RESTORE_FILE=$BACKUP_DIR/$RESTORE_ARG ;;
		esac
	else
		newest=$(list_backups "$RECORDED_NAME_RE" | head -n 1)
		if [ -z "$newest" ]; then
			problem "no backup from an upgrade in $BACKUP_DIR; name one: --restore FILE [--ref REF]"
			return 0
		fi
		RESTORE_FILE=$BACKUP_DIR/$newest
	fi
	[ -n "$RESTORE_FILE" ] || return 0
	if ! as_service_user "test -f '$RESTORE_FILE' && test -r '$RESTORE_FILE'"; then
		problem "$RESTORE_FILE is not a readable file for $SVC_USER (put it in $BACKUP_DIR, or make it readable)"
		return 0
	fi
	note "backup: $RESTORE_FILE"
	if [ -n "$REF_ARG" ]; then
		note "deploying $REF_ARG (--ref)"
		return 0
	fi
	stem=${RESTORE_FILE##*/}
	stem=${stem%.tar.gz}
	stem=${stem##*-}
	case $stem in
	*[!0-9a-f]*) stem="" ;;
	esac
	if [ "${#stem}" != 40 ]; then
		problem "the name of $RESTORE_FILE has no commit: name the version that wrote it with --ref REF (a tag or commit)"
		return 0
	fi
	REF=$stem
	note "deploying the commit it was made from: $REF"
}

# --restore, after the checkout and before anything is stopped: the commit being deployed
# must be able to open the backup. A backup from a newer schema than that code supports
# would be refused by its `migrate` with the data already replaced. Names the two versions.
check_restore() {
	[ "$MODE" = restore ] || return 0
	[ "$DRY_RUN" = 0 ] || return 0
	step "Restore check"
	check_py=$RUN_TMP/backup-schema.py
	cat >"$check_py" <<'PY'
import json
import sys
import tarfile

with tarfile.open(sys.argv[1], "r:gz") as tar:
    member = tar.extractfile("manifest.json")
    assert member is not None
    print(int(json.load(member)["schema_version"]))
PY
	chmod 0644 "$check_py"
	python=$(command -v python3)
	have=$(as_service_user "'$python' -I '$check_py' '$RESTORE_FILE'") ||
		die "$RESTORE_FILE is not a readable lanscape-atlas backup"
	rm -f "$check_py"
	want=""
	if [ -f "$SRC/src/lanscape_atlas/store/db.py" ]; then
		want=$(sed -n 's/^SCHEMA_VERSION[[:space:]]*=[[:space:]]*\([0-9][0-9]*\).*/\1/p' \
			"$SRC/src/lanscape_atlas/store/db.py" | head -n 1)
	fi
	if ! is_uint "$have"; then
		die "$RESTORE_FILE has no usable schema version"
	elif ! is_uint "$want"; then
		note "the backup has schema version $have; the schema version of $NEW_COMMIT could not be read, so it is not compared"
	elif [ "$have" -gt "$want" ]; then
		die "the backup has schema version $have, but $NEW_COMMIT supports only $want and would refuse to open it; nothing was changed. Name the commit that wrote it with --ref"
	else
		note "the backup has schema version $have; $NEW_COMMIT supports up to $want"
	fi
}

# --restore, after the stop and before the older code is installed: the INSTALLED
# `lanscape-atlas restore` replaces the data (an older commit may not have that command,
# and this way the data is back before any other change). It checks the archive end to
# end first and moves the data it replaces, the floor plans included, to
# $DATA_DIR/replaced-<time>/.
restore_data() {
	[ "$MODE" = restore ] || return 0
	step "Restore data"
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: $APP restore $RESTORE_FILE (as $SVC_USER); the data it replaces is moved to $DATA_DIR/replaced-<time>/"
		return 0
	fi
	[ -x "$VENV/bin/$APP" ] ||
		die "no installed $APP ($VENV/bin/$APP) to restore with; run this script without --restore first, then again with it"
	refuse_link "$BACKUP_DIR" "read backups from"
	msg=$(run_as_service_user "restore '$RESTORE_FILE'") ||
		die "the restore failed (see above); nothing was replaced unless it says so"
	DATA_RESTORED=1
	note "$msg"
	make_data_dirs # the restored floorplan/ directory is made 0700; give it the install's mode
}

write_config() {
	step "Configuration"
	if [ "$MODE" = restore ]; then
		# Not rendered again: setup.env was written for the newer code, and the older
		# one may not know every key the current example has.
		note "config.toml is left as it is"
	else
		update_config "$(config_example)"
	fi
	[ "$DRY_RUN" = 0 ] || return 0
	app_loads "$(app_python)" || die "the app cannot load config.toml"
	note "app loads it: $app_check"
}

run_as_service_user() {
	if release_mode; then
		# A release's console script names the build directory's python: run the module.
		as_service_user "LANSCAPE_DATA_DIR='$DATA_DIR' '$(app_python)' -m lanscape_atlas $1"
	else
		as_service_user "LANSCAPE_DATA_DIR='$DATA_DIR' '$VENV/bin/$APP' $1"
	fi
}

# as_service_user COMMAND: run a shell command line as $SVC_USER.
as_service_user() {
	su -s /bin/sh "$SVC_USER" -c "$1"
}

OUI_FETCHED=0

# fetch_oui NOTE-SUFFIX. Never fatal. update-oui replaces oui.csv atomically once the
# download validates, so it is safe while the service runs.
fetch_oui() {
	OUI_FETCHED=1
	if run_as_service_user update-oui >/dev/null 2>&1; then
		note "vendor list updated$1"
	else
		warn "update-oui failed (no network?); the previous vendor list stays in place"
	fi
}

migrate_db() {
	step "Database migration"
	skip_in_release "the migration (the app migrates when it starts)" && return 0
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: $APP migrate (as $SVC_USER)"
		return 0
	fi
	MIGRATE_STARTED=1
	db_path=$(run_as_service_user migrate) || die "$APP migrate failed"
	note "migrated: $db_path"
	if [ ! -f "$DATA_DIR/oui.csv" ]; then
		# No list yet (first install): without it the service would start with the
		# small bundled sample and keep it until its next start.
		fetch_oui ""
	fi
	[ -z "$NEW_FULL" ] || printf '%s\n' "$NEW_FULL" >"$STAMP"
}

# After the service is started, so the download (up to 60 s against IEEE) costs no
# downtime. The service reads oui.csv when it starts: it uses the new list from its
# next start.
update_oui() {
	step "Vendor list"
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: $APP update-oui (as $SVC_USER; a failure is only a warning)"
		return 0
	fi
	if [ "$OUI_FETCHED" = 1 ]; then
		note "already fetched before the service was started"
		return 0
	fi
	fetch_oui " (the running service uses it from its next start)"
}

install_if_changed() { # install_if_changed SRC DEST MODE
	if cmp -s "$1" "$2" 2>/dev/null; then
		note "$2 up to date"
	else
		act "install $2" install -m "$3" "$1" "$2"
	fi
}

in_default_runlevel() { # in_default_runlevel SERVICE
	rc-update show default 2>/dev/null | awk '{print $1}' | grep -qx "$1"
}

# The weekly vendor list refresh the README describes, as an /etc/periodic/weekly job
# (Alpine's root crontab runs that directory). UPDATE_OUI_WEEKLY=false in setup.env
# removes it. An update-oui line already in the root crontab (the manual install) is
# left as it is, and no second job is added.
install_oui_job() {
	if [ "$UPDATE_OUI_WEEKLY" = false ]; then
		if [ -e "$PERIODIC_FILE" ]; then
			act "remove $PERIODIC_FILE (UPDATE_OUI_WEEKLY=false)" rm -f "$PERIODIC_FILE"
		else
			note "weekly update-oui: off (UPDATE_OUI_WEEKLY=false)"
		fi
		return 0
	fi
	if grep -qs "$APP update-oui" "$CRONTAB"; then
		note "weekly update-oui: already in $CRONTAB; $PERIODIC_FILE not added"
		return 0
	fi
	job=$RUN_TMP/update-oui.periodic
	cat >"$job" <<EOF
#!/bin/sh
# Installed by deploy/setup-alpine.sh: refresh the IEEE vendor list weekly.
# To turn it off, set UPDATE_OUI_WEEKLY=false in $DEFAULT_ENV_FILE and re-run the script.
# It runs the release ha-deploy deployed ($PREFIX/current) when there is one, else the
# installer's virtualenv. A release runs the module: its console script names the python of
# the directory it was built in.
cmd='$VENV/bin/$APP update-oui'
[ ! -e $PREFIX/current ] || cmd='$PREFIX/current/venv/bin/python -m lanscape_atlas update-oui'
su -s /bin/sh $SVC_USER -c "\$cmd" >>$LOG_FILE 2>&1
EOF
	act "mkdir $(dirname "$PERIODIC_FILE")" install -d -m 0755 "$(dirname "$PERIODIC_FILE")"
	install_if_changed "$job" "$PERIODIC_FILE" 0755
	rm -f "$job"
	grep -qs 'periodic/weekly' "$CRONTAB" ||
		warn "$CRONTAB does not run /etc/periodic/weekly; the weekly update-oui will not run"
	in_default_runlevel crond ||
		warn "crond is not in the default runlevel, so the weekly update-oui will not run (rc-update add crond default; rc-service crond start)"
}

install_service_files() {
	step "OpenRC service, log rotation and weekly vendor list"
	install_oui_job
	if release_mode; then
		# ha-deploy installs the release's init script on every deploy.
		note "$INIT_FILE: installed by ha-deploy from the release, left as it is"
		act "mkdir $(dirname "$LOGROTATE_FILE")" install -d -m 0755 "$(dirname "$LOGROTATE_FILE")"
		if [ -f "$PREFIX/current/deploy/logrotate/$APP" ]; then
			install_if_changed "$PREFIX/current/deploy/logrotate/$APP" "$LOGROTATE_FILE" 0644
		else
			warn "the release has no deploy/logrotate/$APP; $LOGROTATE_FILE is left as it is"
		fi
		if in_default_runlevel "$APP"; then
			note "$APP is in the default runlevel"
		else
			act "rc-update add $APP default" rc-update add "$APP" default
		fi
		return 0
	fi
	if [ ! -f "$SRC/deploy/openrc/$APP" ]; then
		[ "$DRY_RUN" = 1 ] || die "$SRC/deploy/openrc/$APP is missing"
		note "(dry-run) would: install the init script and logrotate config from the checkout"
		return 0
	fi
	install_if_changed "$SRC/deploy/openrc/$APP" "$INIT_FILE" 0755
	act "mkdir $(dirname "$LOGROTATE_FILE")" install -d -m 0755 "$(dirname "$LOGROTATE_FILE")"
	if [ -f "$SRC/deploy/logrotate/$APP" ]; then
		install_if_changed "$SRC/deploy/logrotate/$APP" "$LOGROTATE_FILE" 0644
	else
		warn "this checkout has no deploy/logrotate/$APP; the log will not be rotated"
	fi
	if in_default_runlevel "$APP"; then
		note "$APP is in the default runlevel"
	else
		act "rc-update add $APP default" rc-update add "$APP" default
	fi
	[ -x /etc/periodic/daily/logrotate ] || warn "no /etc/periodic/daily/logrotate; is logrotate scheduled?"
}

port_free() {
	python3 -I -c '
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind((sys.argv[1], int(sys.argv[2])))
except OSError as exc:
    print(exc)
    sys.exit(1)
' "$BIND_HOST" "$BIND_PORT"
}

start_service() {
	step "Start service"
	if release_mode; then
		if [ "$CONF_CHANGED" = 0 ]; then
			note "$APP is left as it is (config.toml unchanged; ha-deploy restarts it on a deploy)"
			return 0
		fi
		if [ "$(service_status)" != running ]; then
			note "config.toml changed; $APP is not running, so it reads it when it next starts"
			return 0
		fi
		SVC_STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
		note "rc-service $APP restart (config.toml changed)"
		rc-service "$APP" restart
		SVC_STARTED=1
		return 0
	fi
	if [ "$DRY_RUN" = 1 ]; then
		if have_python; then
			if reason=$(port_free); then
				note "port $BIND_HOST:$BIND_PORT is free"
			else
				note "port $BIND_HOST:$BIND_PORT: $reason (informational: $APP itself may hold it)"
			fi
		fi
		note "(dry-run) would: rc-service $APP start"
		return 0
	fi
	if ! reason=$(port_free); then
		die "cannot listen on $BIND_HOST:$BIND_PORT: $reason"
	fi
	# stop_service reset a crashed service; this covers one that crashed since.
	if [ "$(service_status)" = crashed ]; then
		note "rc-service $APP zap (it crashed)"
		rc-service "$APP" zap
	fi
	SVC_STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
	note "rc-service $APP start"
	rc-service "$APP" start
	STOPPED=0
	SVC_STARTED=1
}

# The token is read from config.toml inside python and sent as a header; it is never
# on a command line or printed. Exit status 1 = something is wrong.
run_smoke() { # run_smoke OUTFILE
	python3 -I - "$BIND_HOST" "$BIND_PORT" "$CONF" "$SVC_STARTED_AT" "$SMOKE_RUN_WAIT_S" "$SMOKE_API_WAIT_S" >"$1" 2>&1 <<'PY'
import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.request

host, port, conf, started, run_wait, api_wait = sys.argv[1:7]
# config.toml is in the service user's directory: never read it through a link.
with os.fdopen(os.open(conf, os.O_RDONLY | os.O_NOFOLLOW), "rb") as fh:
    token = tomllib.load(fh).get("api_token", "") or ""
base = f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}"


def get(path, auth=True):
    req = urllib.request.Request(base + path)
    if auth and token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def wait(fn, seconds):
    deadline = time.time() + seconds
    while True:
        try:
            value = fn()
            if value:
                return value
        except (urllib.error.URLError, OSError, ValueError):
            pass
        if time.time() > deadline:
            return None
        time.sleep(3)


def healthy():
    # /healthz is 200 only while the database answers and the scheduler runs; it needs no
    # token (a 503 raises HTTPError, which wait() treats as not yet).
    with urllib.request.urlopen(base + "/healthz", timeout=10) as resp:
        return resp.status == 200


if not wait(healthy, int(api_wait)):
    print(f"/healthz did not answer 200 within {api_wait} s")
    sys.exit(1)
if not wait(lambda: get("/api/v1/collectors") is not None, int(api_wait)):
    print(f"API did not answer with the token within {api_wait} s")
    sys.exit(1)
print("API is up")

if token:
    try:
        get("/api/v1/collectors", auth=False)
        print("AUTH PROBLEM: /api answered without the token")
        sys.exit(1)
    except urllib.error.HTTPError as exc:
        print(f"auth enforced (no token -> HTTP {exc.code})")


def fresh(row):
    # last_ok and started are both YYYY-MM-DDTHH:MM:SSZ (UTC), so they compare as text.
    # A last_ok kept in the database from before this start does not count.
    return bool(row["last_ok"]) and (not started or row["last_ok"] >= started)


def first_runs():
    rows = get("/api/v1/collectors")
    return rows if any(fresh(r) for r in rows) else None


rows = wait(first_runs, int(run_wait))
ran = rows is not None
rows = rows or get("/api/v1/collectors")
print(f"{'collector':<14} {'last_ok':<27} {'fails':<5} last_error")
for row in rows:
    err = (row["last_error"] or "").replace("\n", " ")[:90]
    print(f"{row['name']:<14} {row['last_ok'] or '-':<27} {row['consecutive_failures']:<5} {err}")

total = online = 0
offset = 0
while offset is not None:
    page = get(f"/api/v1/devices?limit=1000&offset={offset}")
    # /api/v1/devices returns {items, total, limit, offset, next_offset}. A --restore to a
    # commit older than that runs this check against a version that returns a bare list.
    items = page["items"] if isinstance(page, dict) else page
    total += len(items)
    online += sum(1 for d in items if d.get("online"))
    if isinstance(page, dict):
        offset = page.get("next_offset")
    else:
        offset = offset + 1000 if len(items) >= 1000 else None
print(f"devices: {total} ({online} online)")
if not ran:
    print(f"no collector completed a run since the start ({started or 'unknown'}) within {run_wait} s")
    sys.exit(1)
PY
}

smoke_test() {
	step "Smoke test"
	if release_mode && [ "$SVC_STARTED" = 0 ]; then
		note "not restarted, so not tested (ha-deploy checks /healthz after each deploy)"
		return 0
	fi
	if [ "$DRY_RUN" = 1 ]; then
		note "(dry-run) would: query /healthz, then /api/v1/collectors and /api/v1/devices with the token, then tail $LOG_FILE"
		return 0
	fi
	out=$RUN_TMP/smoke.out
	status=0
	run_smoke "$out" || status=$?
	sed 's/^/    /' "$out"
	rm -f "$out"
	say ""
	say "    last lines of $LOG_FILE:"
	tail -n 15 "$LOG_FILE" 2>/dev/null | sed 's/^/      /' || true
	if [ "$status" -ne 0 ]; then
		state=$(service_status)
		if [ "$state" = running ]; then
			warn "smoke test failed; rc-service reports $APP running. See the output above and: rc-service $APP status"
		else
			warn "smoke test failed and $APP is NOT running (rc-service status: $state). See $LOG_FILE and the output above"
		fi
		exit 2
	fi
}

# --------------------------------------------------------------------- main

if [ "$DRY_RUN" = 1 ]; then
	say "lanscape-atlas setup: DRY RUN (nothing will be changed)"
fi
preflight
check_config_early
acquire_lock
install_packages
ensure_user
ensure_repo_access
# Network and build steps first, while the installed version keeps running.
select_backup
checkout_code
reexec_if_updated
check_config_after_checkout
check_restore
build_wheels
check_new_config
# From here to start_service the service is down; on_exit restarts it on a failure.
stop_service
restore_data
install_app
backup_db
write_config
migrate_db
install_service_files
start_service
update_oui
smoke_test

step "Done"
if [ "$DRY_RUN" = 1 ]; then
	if [ "$PROBLEMS" -gt 0 ]; then
		say "dry-run found $PROBLEMS problem(s) (see PROBLEM lines above)"
		exit 1
	fi
	say "dry-run found no problems; run again without --dry-run to apply"
else
	if [ "$MODE" = restore ]; then
		say "    restored $RESTORE_FILE and deployed ${NEW_COMMIT:-$REF}"
		say "    the data it replaced is in $DATA_DIR/replaced-* (delete it when you no longer need it)"
		say "    running this script without --restore deploys REF from $ENV_FILE again; to stay on this version, set REF=${NEW_FULL:-$REF} there"
	fi
	say "    UI: http://$BIND_HOST:$BIND_PORT"
	say "    API token: grep '^api_token' $CONF   (only root and $SVC_USER can read it)"
	say "    logs: tail -f $LOG_FILE"
fi
