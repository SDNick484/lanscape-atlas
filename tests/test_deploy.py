"""Static checks on the OpenRC service file and README install steps (I5)."""

from __future__ import annotations

import re
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT = (ROOT / "deploy" / "openrc" / "lanscape-atlas").read_text()
README = (ROOT / "README.md").read_text()
DEPLOY_DOC = (ROOT / "docs" / "deploy.md").read_text()  # the service, installer and cron manual
LOG = "/var/log/lanscape-atlas.log"


def test_init_script_runs_nmap_privileged_with_caps() -> None:
    assert 'capabilities="^cap_net_raw,^cap_net_admin"' in INIT
    assert "export NMAP_PRIVILEGED=1" in INIT
    assert "0.45" in INIT


def test_init_script_logs_to_file_owned_by_service_user() -> None:
    assert f'output_log="{LOG}"' in INIT
    assert f'error_log="{LOG}"' in INIT
    assert f"checkpath -f -m 0640 -o lanscape:lanscape {LOG}" in INIT


def test_readme_creates_group_and_user() -> None:
    assert "addgroup -S lanscape" in README
    assert "adduser -S -D -H -G lanscape -h /var/lib/lanscape-atlas lanscape" in README


def test_readme_install_steps() -> None:
    assert "cd lanscape-atlas" in README
    assert "bind_host" in README.split("## Configuration")[0]
    assert "rc-service lanscape-atlas restart" in README
    cron = "su -s /bin/sh lanscape -c '/opt/lanscape-atlas/venv/bin/lanscape-atlas update-oui'"
    assert f"17 4 * * 0 {cron}" in DEPLOY_DOC
    assert "/etc/crontabs/root" in DEPLOY_DOC


def test_init_script_limits_respawns() -> None:
    # A crash loop must end (and stop filling the log): supervise-daemon gives up after
    # respawn_max respawns within respawn_period seconds, respawn_delay apart.
    settings = dict(re.findall(r"^(respawn_\w+)=(\d+)$", INIT, re.M))
    assert set(settings) == {"respawn_delay", "respawn_max", "respawn_period"}
    delay, most, period = (
        int(settings[k]) for k in ("respawn_delay", "respawn_max", "respawn_period")
    )
    assert delay >= 1 and most >= 1
    assert period > delay * most  # otherwise the limit can never be reached


def test_logrotate_has_a_size_cap() -> None:
    conf = (ROOT / "deploy" / "logrotate" / "lanscape-atlas").read_text()
    assert f"{LOG} {{" in conf
    assert re.search(r"^\s+maxsize \d+M$", conf, re.M)
    assert re.search(r"^\s+copytruncate$", conf, re.M)


def test_readme_manual_install_rotates_the_log() -> None:
    install = README.split("## Install on an Alpine LXC", 1)[1].split("```", 2)[1]
    packages = "python3 py3-pip git arp-scan nmap nmap-nselibs nmap-scripts logrotate"
    assert f"apk add {packages}" in install
    rule = "install -m 0644 deploy/logrotate/lanscape-atlas /etc/logrotate.d/lanscape-atlas"
    assert rule in install


def test_installer_installs_nmap_script_engine() -> None:
    """nmap -sV (the deep scan) fails without NSE, which Alpine ships separately."""
    script = (ROOT / "deploy" / "setup-alpine.sh").read_text()
    loop = re.search(r"^\tfor p in (.+); do$", script, re.M)
    assert loop is not None
    assert {"nmap", "nmap-nselibs", "nmap-scripts"} <= set(loop.group(1).split())


# ------------------------------------------------------------------ health check


def test_init_script_has_a_health_check() -> None:
    settings = dict(re.findall(r"^healthcheck_(\w+)=(\d+)$", INIT, re.M))
    assert set(settings) == {"delay", "timer"}
    delay, timer = int(settings["delay"]), int(settings["timer"])
    assert delay >= 60  # the service must be up before the first check
    assert 10 <= timer <= 300
    assert re.search(r"^healthcheck\(\) \{$", INIT, re.M)
    assert re.search(r"^unhealthy\(\) \{$", INIT, re.M)
    assert "/healthz" in INIT
    assert "api_token" not in INIT  # /healthz needs no token; none is read or sent


def _healthcheck_python() -> str:
    m = re.search(r"python\"? -I -c '\n(.*?)\n' ", INIT, re.S)
    assert m, "healthcheck() no longer runs an inline python script"
    return m.group(1)


class _Healthz(BaseHTTPRequestHandler):
    status = 200
    seen_paths: list[str] = []

    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        type(self).seen_paths.append(self.path)
        body = b'{"status": "ok"}'
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _run_healthcheck(conf: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-c", _healthcheck_python(), str(conf)],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_health_check_follows_config_and_the_answer(tmp_path: Path) -> None:
    class Handler(_Healthz):
        seen_paths: list[str] = []

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    conf = tmp_path / "config.toml"
    try:
        for host in ("127.0.0.1", "0.0.0.0"):  # a wildcard bind is asked on loopback
            conf.write_text(f'bind_host = "{host}"\nbind_port = {port}\n')
            Handler.status = 200
            assert _run_healthcheck(conf).returncode == 0
        Handler.status = 503
        failed = _run_healthcheck(conf)
        assert failed.returncode == 1
        assert "503" in failed.stderr
    finally:
        server.shutdown()
        server.server_close()
    assert set(Handler.seen_paths) == {"/healthz"}
    # Nothing listening any more: unhealthy.
    assert _run_healthcheck(conf).returncode == 1


def test_health_check_does_not_restart_what_it_cannot_locate(tmp_path: Path) -> None:
    conf = tmp_path / "config.toml"
    conf.write_text("bind_port = [not toml\n")
    assert _run_healthcheck(conf).returncode == 0
    conf.write_text('bind_port = "eighty"\n')
    assert _run_healthcheck(conf).returncode == 0
    conf.write_text(f"bind_port = {_free_port()}\n")
    assert _run_healthcheck(conf).returncode == 1  # located, and nothing answers
