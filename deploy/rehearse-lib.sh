# shellcheck shell=sh
# shellcheck disable=SC2034  # the scripts that source this use the variables
# What deploy/rehearse.sh and deploy/rehearse-upgrade.sh share. Sourced, never run: it needs
# `set -eu`, REHEARSAL (the name in the CI error), and a dump function (what to print when a
# check fails) from the script that sources it. Only for a throwaway Alpine container.
# Lint the scripts with `shellcheck -x --shell=sh`, which follows the source line.

SERVICE=lanscape-atlas
SVC_USER=lanscape
DEST=/opt/lanscape-atlas
ENV_FILE=/etc/lanscape-atlas/setup.env
DATA=/var/lib/lanscape-atlas
CONF=$DATA/config.toml
PORT=8720
LOG=/var/log/lanscape-atlas.log
# What REPO_URL names; git is told to fetch it from the local origin instead.
REPO_URL=https://github.com/SDNick484/lanscape-atlas.git

step() { printf '\n==== %s\n' "$*"; }
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=$REHEARSAL failed::$*"
	dump
	exit 1
}
ok() { printf 'ok: %s\n' "$*"; }
health_commit() {   # health_commit [URL]
	curl -s -m 5 "${1:-$HEALTH}" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit") or "")' 2>/dev/null || true
}
wait_commit() {
	for _ in $(seq 150); do [ "$(health_commit)" = "$1" ] && return 0; sleep 0.2; done
	return 1
}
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
# container needs CAP_SYS_PTRACE for these: see the top of the scripts).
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
where() { echo "'$(server_exe)' in '$(server_cwd)'"; }

# Make the container pass for a host that has booted OpenRC. Sets IP and HEALTH.
prepare_host() {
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
}
