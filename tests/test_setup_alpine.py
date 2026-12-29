"""Tests for deploy/setup-alpine.sh: env parsing, config rendering and dry-run safety.

The script itself targets Alpine + OpenRC as root, so these tests only drive the parts that
run anywhere: ``--render-config`` (parse setup.env, render config.toml from
config.example.toml) and ``--dry-run`` (inspect and report, change nothing).
"""

from __future__ import annotations

import ast
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import tomllib
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from lanscape_atlas import config as app_config
from lanscape_atlas.backup import create_backup
from lanscape_atlas.config import load_settings

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "setup-alpine.sh"

# A password that exercises TOML escaping: quote, backslash, dollar, hash, spaces, non-ASCII.
PASSWORD = 'p"a\\ss $word #1 é'
TOKEN = "t" * 40
HA_TOKEN = 'eyJ-ha"long\\lived$token #2'  # quote, backslash, dollar, hash
HA_ENV = {"HA_URL": "http://192.0.2.10:8123", "HA_TOKEN": HA_TOKEN}
NOTIFY_URL = "http://192.0.2.10:8123/api/webhook/atlas-new-device-0123456789abcdef"
NOTIFY_SECRET = 'n0tify"secret\\$#'  # quote, backslash, dollar, hash
HUBITAT_URL = "http://192.0.2.20"

BASE_ENV = {
    "REPO_URL": "git@github.com:example/lanscape-atlas.git",
    "ROUTER_HOST": "192.0.2.1",
    "ROUTER_USER": "admin",
    "ROUTER_PASSWORD": PASSWORD,
    "SCAN_INTERFACE": "eth0",
    "BIND_HOST": "192.0.2.50",
    "ALLOWED_HOSTS": "192.0.2.50:*, atlas.example.com",
}

SHELLS = [
    pytest.param(cmd, id=name)
    for name, cmd in (
        ("sh", ["sh"]),
        ("dash", ["dash"]),
        ("bash-posix", ["bash", "--posix"]),
        ("busybox-sh", ["busybox", "sh"]),  # Alpine's shell
    )
    if shutil.which(cmd[0])
]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script")


def write_env(tmp_path: Path, data: dict[str, str], mode: int = 0o600) -> Path:
    path = tmp_path / "setup.env"
    path.write_text("# test env\n" + "".join(f"{k}={v}\n" for k, v in data.items()))
    path.chmod(mode)
    return path


def run(
    shell: list[str],
    *args: str,
    check: bool = False,
    env: dict[str, str] | None = None,
    script: Path = SCRIPT,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*shell, str(script), *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=60,
        env=env,
    )


def render(
    shell: list[str],
    tmp_path: Path,
    data: dict[str, str],
    existing: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "config.toml"
    args = ["--env", str(write_env(tmp_path, data)), "--render-config", str(out)]
    if existing is not None:
        args += ["--existing", str(existing)]
    return run(shell, *args), out


@pytest.mark.parametrize("shell", SHELLS)
def test_render_basic(shell: list[str], tmp_path: Path) -> None:
    proc, out = render(shell, tmp_path, BASE_ENV)
    assert proc.returncode == 0, proc.stderr
    cfg = tomllib.loads(out.read_text(encoding="utf-8"))
    assert cfg["data_dir"] == "/var/lib/lanscape-atlas"  # must match the init script
    assert cfg["bind_host"] == "192.0.2.50"
    assert cfg["bind_port"] == 8720
    assert cfg["scan_interface"] == "eth0"
    assert cfg["observation_retention_days"] == 3
    assert cfg["allowed_hosts"] == ["192.0.2.50:*", "atlas.example.com"]
    assert cfg["router"]["host"] == "192.0.2.1"
    assert cfg["router"]["username"] == "admin"
    assert cfg["router"]["password"] == PASSWORD
    assert cfg["router"]["use_ssl"] is True
    assert cfg["collectors"]["asusrouter"]["interval_s"] == 300
    assert re.fullmatch(r"[0-9a-f]{64}", cfg["api_token"])
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_render_loads_through_real_settings(tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, BASE_ENV)
    assert proc.returncode == 0, proc.stderr
    settings = load_settings(out, env={})
    assert settings.router is not None
    assert settings.router.password == PASSWORD
    assert settings.bind_host == "192.0.2.50"
    assert settings.api_token and len(settings.api_token) == 64
    assert settings.allowed_hosts == ("192.0.2.50:*", "atlas.example.com")
    assert settings.collectors["asusrouter"].interval_s == 300


def test_render_keeps_existing_token_and_env_overrides(tmp_path: Path) -> None:
    existing = tmp_path / "old.toml"
    existing.write_text('api_token = "' + "e" * 48 + '"\n')
    proc, out = render(["sh"], tmp_path, BASE_ENV, existing=existing)
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(out.read_text())["api_token"] == "e" * 48

    proc, out = render(["sh"], tmp_path, {**BASE_ENV, "API_TOKEN": TOKEN}, existing=existing)
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(out.read_text())["api_token"] == TOKEN


def test_render_without_router_disables_collector(tmp_path: Path) -> None:
    env = {k: v for k, v in BASE_ENV.items() if not k.startswith("ROUTER_")}
    proc, out = render(["sh"], tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    assert load_settings(out, env={}).router is None


def test_render_quoted_values_and_overrides(tmp_path: Path) -> None:
    env = {
        **BASE_ENV,
        "ROUTER_PASSWORD": "'  spaced  '",
        "BIND_PORT": "8721",
        "RETENTION_DAYS": "7",
        "ASUSROUTER_INTERVAL_S": "600",
        "ROUTER_USE_SSL": "false",
    }
    proc, out = render(["sh"], tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    cfg = tomllib.loads(out.read_text())
    assert cfg["router"]["password"] == "  spaced  "
    assert cfg["bind_port"] == 8721
    assert cfg["observation_retention_days"] == 7
    assert cfg["collectors"]["asusrouter"]["interval_s"] == 600
    assert cfg["router"]["use_ssl"] is False


@pytest.mark.parametrize("shell", SHELLS)
def test_render_with_home_assistant(shell: list[str], tmp_path: Path) -> None:
    proc, out = render(shell, tmp_path, {**BASE_ENV, **HA_ENV})
    assert proc.returncode == 0, proc.stderr
    cfg = tomllib.loads(out.read_text(encoding="utf-8"))
    assert cfg["home_assistant"] == {
        "url": "http://192.0.2.10:8123",
        "token": HA_TOKEN,
        "verify_tls": True,
    }
    assert cfg["bluetooth"]["retention_days"] == 14  # the rest of the example is intact
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    settings = load_settings(out, env={})  # the service has no LANSCAPE_HA_TOKEN
    assert settings.home_assistant is not None
    assert settings.home_assistant.url == "http://192.0.2.10:8123"
    assert settings.home_assistant.token == HA_TOKEN


def test_render_home_assistant_verify_tls_false(tmp_path: Path) -> None:
    env = {**BASE_ENV, **HA_ENV, "HA_URL": "https://ha.example:8123", "HA_VERIFY_TLS": "false"}
    proc, out = render(["sh"], tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    ha = load_settings(out, env={}).home_assistant
    assert ha is not None and ha.url == "https://ha.example:8123" and ha.verify_tls is False


def test_render_without_home_assistant_leaves_it_off(tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, BASE_ENV)
    assert proc.returncode == 0, proc.stderr
    assert "home_assistant" not in tomllib.loads(out.read_text())
    assert load_settings(out, env={}).home_assistant is None


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("value", ["-70", "-127", "0", "-0", "-090"])
def test_render_ble_candidate_min_rssi(shell: list[str], value: str, tmp_path: Path) -> None:
    env = {**BASE_ENV, **HA_ENV, "BLE_CANDIDATE_MIN_RSSI": value}
    proc, out = render(shell, tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    cfg = tomllib.loads(out.read_text(encoding="utf-8"))
    assert cfg["bluetooth"]["candidate_min_rssi"] == int(value)
    assert cfg["bluetooth"]["retention_days"] == 14  # the rest of [bluetooth] is intact
    assert load_settings(out, env={}).bluetooth.candidate_min_rssi == int(value)


def test_render_without_ble_candidate_min_rssi_keeps_the_default(tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, BASE_ENV)
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(out.read_text())["bluetooth"]["candidate_min_rssi"] == -80
    proc, out = render(["sh"], tmp_path, {**BASE_ENV, "BLE_CANDIDATE_MIN_RSSI": ""})
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(out.read_text())["bluetooth"]["candidate_min_rssi"] == -80


def test_setup_env_example_documents_ble_candidate_min_rssi() -> None:
    text = (ROOT / "deploy" / "setup.env.example").read_text()
    assert re.search(r"^# BLE_CANDIDATE_MIN_RSSI=-80$", text, re.M)
    block = text[: text.index("# BLE_CANDIDATE_MIN_RSSI=")].rsplit("\n\n", 1)[-1]
    assert "-80" in block and "-127" in block and "0" in block


@pytest.mark.parametrize("shell", SHELLS)
def test_render_with_notify_webhook(shell: list[str], tmp_path: Path) -> None:
    env = {
        **BASE_ENV,
        "NOTIFY_URL": NOTIFY_URL,
        "NOTIFY_KIND": "webhook",
        "NOTIFY_SECRET": NOTIFY_SECRET,
        "NOTIFY_EVENTS": "new_device",
        "NOTIFY_RANDOM_MACS": "false",
        "NOTIFY_QUIET_HOURS": "22:00-07:00",
    }
    proc, out = render(shell, tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    cfg = tomllib.loads(out.read_text(encoding="utf-8"))
    assert cfg["notify"] == {
        "url": NOTIFY_URL,
        "kind": "webhook",
        "secret": NOTIFY_SECRET,
        "events": ["new_device"],
        "random_macs": False,
        "quiet_hours": "22:00-07:00",
    }
    assert cfg["bluetooth"]["retention_days"] == 14  # the rest of the example is intact
    notify = load_settings(out, env={}).notify  # the service has no LANSCAPE_NOTIFY_SECRET
    assert notify is not None
    assert notify.url == NOTIFY_URL and notify.kind == "webhook"
    assert notify.secret == NOTIFY_SECRET
    assert notify.events == ("new_device",)
    assert notify.hold_min == 5  # keys setup.env does not set keep the app's defaults


def test_render_notify_url_only_takes_the_app_defaults(tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, {**BASE_ENV, "NOTIFY_URL": NOTIFY_URL})
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(out.read_text())["notify"] == {"url": NOTIFY_URL, "kind": "webhook"}
    notify = load_settings(out, env={}).notify
    assert notify is not None
    assert notify.events == ("new_device", "online", "offline")
    assert notify.random_macs is False and notify.quiet_hours is None and notify.secret is None


def test_render_notify_ntfy_and_event_list(tmp_path: Path) -> None:
    env = {
        **BASE_ENV,
        "NOTIFY_URL": "https://ntfy.example.com/atlas",
        "NOTIFY_KIND": "ntfy",
        "NOTIFY_EVENTS": " new_device , offline,new_device",
        "NOTIFY_RANDOM_MACS": "true",
    }
    proc, out = render(["sh"], tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    nt = tomllib.loads(out.read_text())["notify"]
    assert nt["kind"] == "ntfy"
    assert nt["events"] == ["new_device", "offline"]
    assert nt["random_macs"] is True
    notify = load_settings(out, env={}).notify
    assert notify is not None and notify.events == ("new_device", "offline")


def test_render_without_notify_leaves_it_off(tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, BASE_ENV)
    assert proc.returncode == 0, proc.stderr
    assert "notify" not in tomllib.loads(out.read_text())
    assert load_settings(out, env={}).notify is None


def test_setup_env_example_documents_notify() -> None:
    text = (ROOT / "deploy" / "setup.env.example").read_text()
    for key in (
        "NOTIFY_URL",
        "NOTIFY_KIND",
        "NOTIFY_SECRET",
        "NOTIFY_EVENTS",
        "NOTIFY_RANDOM_MACS",
        "NOTIFY_QUIET_HOURS",
    ):
        assert re.search(rf"^#?\s*{key}=", text, re.M), key


@pytest.mark.parametrize("shell", SHELLS)
def test_render_with_hubitat(shell: list[str], tmp_path: Path) -> None:
    proc, out = render(shell, tmp_path, {**BASE_ENV, "HUBITAT_URL": HUBITAT_URL})
    assert proc.returncode == 0, proc.stderr
    cfg = tomllib.loads(out.read_text(encoding="utf-8"))
    assert cfg["hubitat"] == {"url": HUBITAT_URL}  # retention_days keeps the app's default
    assert cfg["bluetooth"]["retention_days"] == 14  # the rest of the example is intact
    settings = load_settings(out, env={})
    assert settings.hubitat is not None
    assert settings.hubitat.url == HUBITAT_URL and settings.hubitat.retention_days == 30
    assert settings.collectors["hubitat"].enabled  # [hubitat] switches the collector on


@pytest.mark.parametrize(
    ("given", "written"),
    [
        ("http://192.0.2.20/", "http://192.0.2.20"),  # trailing slash dropped, as the app does
        ("https://hub.example.com:8443", "https://hub.example.com:8443"),
        ("http://[2001:db8::20]:80", "http://[2001:db8::20]:80"),
    ],
)
def test_render_hubitat_url_forms(given: str, written: str, tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, {**BASE_ENV, "HUBITAT_URL": given})
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(out.read_text())["hubitat"] == {"url": written}
    settings = load_settings(out, env={})
    assert settings.hubitat is not None and settings.hubitat.url == written


def test_render_without_hubitat_leaves_it_off(tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, BASE_ENV)
    assert proc.returncode == 0, proc.stderr
    assert "hubitat" not in tomllib.loads(out.read_text())
    settings = load_settings(out, env={})
    assert settings.hubitat is None
    assert not settings.collectors["hubitat"].enabled


def test_setup_env_example_documents_hubitat() -> None:
    text = (ROOT / "deploy" / "setup.env.example").read_text()
    assert re.search(r"^# HUBITAT_URL=http://192\.0\.2\.20$", text, re.M)
    block = text[: text.index("# HUBITAT_URL=")].rsplit("\n\n", 1)[-1]
    assert "security" in block.lower() and "off" in block.lower()


PIN = "0f" * 32
PIN_COLONS = ":".join(["0F"] * 32)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("given", [PIN, PIN_COLONS], ids=["plain", "colons"])
def test_render_with_router_pin(shell: list[str], given: str, tmp_path: Path) -> None:
    proc, out = render(shell, tmp_path, {**BASE_ENV, "ROUTER_TLS_SHA256": given})
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(out.read_text(encoding="utf-8"))["router"]["tls_sha256"] == PIN
    settings = load_settings(out, env={})
    assert settings.router is not None and settings.router.tls_sha256 == PIN


@pytest.mark.parametrize("change", [{}, {"ROUTER_TLS_SHA256": ""}], ids=["absent", "empty"])
def test_render_without_router_pin(change: dict[str, str], tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, {**BASE_ENV, **change})
    assert proc.returncode == 0, proc.stderr
    assert "tls_sha256" not in tomllib.loads(out.read_text(encoding="utf-8"))["router"]


def test_render_router_pin_without_a_router_is_not_written(tmp_path: Path) -> None:
    env = {**BASE_ENV, "ROUTER_HOST": "", "ROUTER_TLS_SHA256": PIN}
    proc, out = render(["sh"], tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    assert "ROUTER_TLS_SHA256 is not used" in proc.stdout
    assert "tls_sha256" not in tomllib.loads(out.read_text(encoding="utf-8"))["router"]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "value",
    [PIN[:-1], PIN + "0", "zz" * 32, PIN[:2] + ":" + PIN[2:], PIN_COLONS + ":", "$(id) " + PIN],
    ids=["short", "long", "not-hex", "one-colon", "trailing-colon", "junk"],
)
def test_malformed_router_pin_is_refused_without_printing_it(
    shell: list[str], value: str, tmp_path: Path
) -> None:
    proc, out = render(shell, tmp_path, {**BASE_ENV, "ROUTER_TLS_SHA256": value})
    assert proc.returncode != 0 and not out.exists()
    assert "ROUTER_TLS_SHA256 must be" in proc.stderr
    assert value not in proc.stdout + proc.stderr


@pytest.mark.parametrize("host", ["192.0.2.1", ""], ids=["router", "no-router"])
def test_router_pin_without_ssl_is_refused(host: str, tmp_path: Path) -> None:
    env = {**BASE_ENV, "ROUTER_HOST": host, "ROUTER_USE_SSL": "false", "ROUTER_TLS_SHA256": PIN}
    proc, out = render(["sh"], tmp_path, env)
    assert proc.returncode != 0 and not out.exists()
    assert "ROUTER_TLS_SHA256 needs HTTPS" in proc.stderr
    assert PIN not in proc.stdout + proc.stderr


def test_router_pin_second_run_changes_nothing(tmp_path: Path) -> None:
    env = {**BASE_ENV, "ROUTER_TLS_SHA256": PIN_COLONS}
    conf = conf_path(tmp_path)
    for _ in range(2):
        proc = write_conf(["sh"], tmp_path, env, conf)
        assert proc.returncode == 0, proc.stderr
        assert "hand edit" not in proc.stdout + proc.stderr
    assert tomllib.loads(conf.read_text(encoding="utf-8"))["router"]["tls_sha256"] == PIN
    assert backups(conf) == []


def test_setup_env_example_documents_router_pin() -> None:
    text = (ROOT / "deploy" / "setup.env.example").read_text(encoding="utf-8")
    assert "# ROUTER_TLS_SHA256=" in text and "router-fingerprint" in text


def test_setup_env_example_documents_home_assistant() -> None:
    text = (ROOT / "deploy" / "setup.env.example").read_text()
    for key in ("HA_URL", "HA_TOKEN", "HA_VERIFY_TLS"):
        assert re.search(rf"^#?\s*{key}=", text, re.M), key


@pytest.mark.parametrize(
    ("change", "needle"),
    [
        ({"NOT_A_KEY": "x"}, "unknown key"),
        ({**HA_ENV, "HA_TOKEN": ""}, "HA_TOKEN"),
        ({"HA_TOKEN": HA_TOKEN}, "HA_URL"),
        ({**HA_ENV, "HA_URL": "192.0.2.10:8123"}, "HA_URL"),
        ({**HA_ENV, "HA_URL": "http://192.0.2.10 :8123"}, "HA_URL"),
        ({**HA_ENV, "HA_VERIFY_TLS": "yes"}, "HA_VERIFY_TLS"),
        ({"BLE_CANDIDATE_MIN_RSSI": "1"}, "BLE_CANDIDATE_MIN_RSSI"),
        ({"BLE_CANDIDATE_MIN_RSSI": "-128"}, "BLE_CANDIDATE_MIN_RSSI"),
        ({"BLE_CANDIDATE_MIN_RSSI": "80"}, "BLE_CANDIDATE_MIN_RSSI"),
        ({"BLE_CANDIDATE_MIN_RSSI": "-8O"}, "BLE_CANDIDATE_MIN_RSSI"),
        ({"BLE_CANDIDATE_MIN_RSSI": "--80"}, "BLE_CANDIDATE_MIN_RSSI"),
        ({"BLE_CANDIDATE_MIN_RSSI": "-"}, "BLE_CANDIDATE_MIN_RSSI"),
        ({"BLE_CANDIDATE_MIN_RSSI": "-80.5"}, "BLE_CANDIDATE_MIN_RSSI"),
        ({"BIND_PORT": "80x"}, "BIND_PORT"),
        ({"ASUSROUTER_INTERVAL_S": "0"}, "ASUSROUTER_INTERVAL_S"),
        ({"API_TOKEN": "short"}, "API_TOKEN"),
        ({"REF": "--upload-pack=x"}, "REF"),
        ({"REPO_URL": "file:///tmp/x"}, "REPO_URL"),
        ({"ROUTER_USE_SSL": "maybe"}, "ROUTER_USE_SSL"),
        ({"ROUTER_PASSWORD": ""}, "ROUTER_PASSWORD"),
        ({"UPDATE_OUI_WEEKLY": "no"}, "UPDATE_OUI_WEEKLY"),
        ({"NOTIFY_KIND": "webhook"}, "NOTIFY_URL"),
        ({"NOTIFY_SECRET": "abc"}, "NOTIFY_URL"),
        ({"NOTIFY_URL": "192.0.2.10:8123/api/webhook/x"}, "NOTIFY_URL"),
        ({"NOTIFY_URL": "http://192.0.2.10:8123/api/webhook/x y"}, "NOTIFY_URL"),
        ({"NOTIFY_URL": "http://user:pw@192.0.2.10/hook"}, "NOTIFY_URL"),
        ({"NOTIFY_URL": "http://192.0.2.10/hook#frag"}, "NOTIFY_URL"),
        ({"NOTIFY_URL": "http:///hook"}, "NOTIFY_URL"),
        ({"NOTIFY_URL": "https://ntfy.example.com/a.b", "NOTIFY_KIND": "ntfy"}, "NOTIFY_URL"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_KIND": "email"}, "NOTIFY_KIND"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_EVENTS": "new_device,joined"}, "NOTIFY_EVENTS"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_EVENTS": " , "}, "NOTIFY_EVENTS"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_RANDOM_MACS": "yes"}, "NOTIFY_RANDOM_MACS"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_QUIET_HOURS": "22-07"}, "NOTIFY_QUIET_HOURS"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_QUIET_HOURS": "24:00-07:00"}, "NOTIFY_QUIET_HOURS"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_QUIET_HOURS": "07:00-07:00"}, "NOTIFY_QUIET_HOURS"),
        ({"NOTIFY_URL": NOTIFY_URL, "NOTIFY_SECRET": "sécret"}, "NOTIFY_SECRET"),
        ({"HUBITAT_URL": "192.0.2.20"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "ftp://192.0.2.20"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http:///apps"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://user:pw@192.0.2.20"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://user@192.0.2.20"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://192.0.2.20/apps/api"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://192.0.2.20?access_token=x"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://192.0.2.20/?x=1"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://192.0.2.20#frag"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://192.0.2.20 :8080"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://192.0.2.20:80x"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://192.0.2.20:99999"}, "HUBITAT_URL"),
        ({"HUBITAT_URL": "http://:8080"}, "HUBITAT_URL"),
    ],
)
def test_env_validation_rejects(change: dict[str, str], needle: str, tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, {**BASE_ENV, **change})
    assert proc.returncode != 0
    assert needle in proc.stderr
    if "NOT_A_KEY" not in change:  # a key the script does not know is not a validation of it
        assert "unknown key" not in proc.stderr
    assert not out.exists()


@pytest.mark.parametrize("missing", ["REPO_URL", "SCAN_INTERFACE", "BIND_HOST"])
def test_env_requires_keys(missing: str, tmp_path: Path) -> None:
    env = {k: v for k, v in BASE_ENV.items() if k != missing}
    proc, _ = render(["sh"], tmp_path, env)
    assert proc.returncode != 0
    assert missing in proc.stderr


def test_env_file_must_be_0600(tmp_path: Path) -> None:
    out = tmp_path / "config.toml"
    env_file = write_env(tmp_path, BASE_ENV, mode=0o644)
    proc = run(["sh"], "--env", str(env_file), "--render-config", str(out))
    assert proc.returncode != 0
    assert "0600" in proc.stderr
    assert not out.exists()


@pytest.mark.parametrize("shell", SHELLS)
def test_secrets_never_printed(shell: list[str], tmp_path: Path) -> None:
    env = {
        **BASE_ENV,
        **HA_ENV,
        "API_TOKEN": TOKEN,
        "NOTIFY_URL": NOTIFY_URL,
        "NOTIFY_SECRET": NOTIFY_SECRET,
    }
    env_file = write_env(tmp_path, env)
    out = tmp_path / "config.toml"
    results = [
        run(shell, "--env", str(env_file), "--render-config", str(out)),
        run(shell, "--env", str(env_file), "--dry-run"),
        # A broken file must not echo the offending line either.
        run(shell, "--env", str(write_env(tmp_path, {**env, "BIND_PORT": PASSWORD})), "--dry-run"),
    ]
    for proc in results:
        combined = proc.stdout + proc.stderr
        assert PASSWORD not in combined
        assert TOKEN not in combined
        assert HA_TOKEN not in combined
        assert NOTIFY_SECRET not in combined


@pytest.mark.parametrize("shell", SHELLS)
def test_dry_run_changes_nothing(shell: list[str], tmp_path: Path) -> None:
    env_file = write_env(tmp_path, BASE_ENV)
    before = sorted(os.listdir(tmp_path))
    proc = run(shell, "--env", str(env_file), "--dry-run")
    # Exit 1 is expected off-Alpine or off-root: problems are reported, not fatal mid-run.
    assert proc.returncode in (0, 1), proc.stderr
    assert "dry-run" in proc.stdout
    assert "Traceback" not in proc.stdout + proc.stderr
    assert sorted(os.listdir(tmp_path)) == before


def test_dry_run_reports_missing_env_file(tmp_path: Path) -> None:
    proc = run(["sh"], "--env", str(tmp_path / "nope.env"), "--dry-run")
    assert proc.returncode == 1
    assert "env file not found" in proc.stderr


def test_help_and_unknown_flag() -> None:
    assert run(["sh"], "--help").returncode == 0
    bad = run(["sh"], "--frobnicate")
    assert bad.returncode != 0
    assert "unknown argument" in bad.stderr


def test_script_is_executable() -> None:
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


def test_shellcheck_clean() -> None:
    if not shutil.which("shellcheck"):
        # CI installs shellcheck; there a missing binary is a failure, not a skip.
        if os.environ.get("CI"):
            pytest.fail("shellcheck is not installed but CI is set")
        pytest.skip("shellcheck not installed")
    proc = subprocess.run(
        ["shellcheck", "--shell=sh", str(SCRIPT)], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stdout


def test_deploy_script_creates_floorplan_dir() -> None:
    text = SCRIPT.read_text()
    pattern = r'service_dir "\$DATA_DIR/floorplan" 0750'
    assert re.search(pattern, text)


@pytest.mark.parametrize("shell", SHELLS)
def test_dry_run_lists_floorplan_dir(shell: list[str], tmp_path: Path) -> None:
    proc = run(shell, "--env", str(write_env(tmp_path, BASE_ENV)), "--dry-run")
    assert "floorplan" in proc.stdout + proc.stderr
    assert "0750" in proc.stdout + proc.stderr


# ------------------------------------------------- hand edits, checksum and backups
#
# ``--write-config FILE`` (internal) runs the real-run config step against FILE: render,
# hand-edit check, timestamped backup and replace (no chown, no app load check).

CONF_HEADER = (
    "# Generated by deploy/setup-alpine.sh from setup.env;"
    " hand edits stop the installer (see README)."
)
OLD_HEADER = "# Generated by deploy/setup-alpine.sh from setup.env; edits are overwritten."
COVERED = "config.toml had hand edits that setup.env now covers; replaced"
BACKUP_RE = re.compile(r"config\.toml\.\d{8}-\d{6}(-\d+)?")
HAND_SECRET = "hand-typed-secret-0123456789"
HAND_HA = (
    '\n[home_assistant]\nurl = "https://ha.example:8123"\ntoken = "'
    + HAND_SECRET
    + '"\nverify_tls = true\n'
)


def conf_path(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return data / "config.toml"


def write_conf(
    shell: list[str], tmp_path: Path, data: dict[str, str], conf: Path, *extra: str
) -> subprocess.CompletedProcess[str]:
    env_file = write_env(tmp_path, data)
    return run(shell, "--env", str(env_file), "--write-config", str(conf), *extra)


def backups(conf: Path) -> list[Path]:
    return sorted(p for p in conf.parent.iterdir() if BACKUP_RE.fullmatch(p.name))


def strip_checksum(text: str) -> str:
    lines = text.split("\n")
    assert lines[1].startswith("# sha256: ")
    return "\n".join([lines[0], *lines[2:]])


def assert_no_secrets(proc: subprocess.CompletedProcess[str], *extra: str) -> None:
    combined = proc.stdout + proc.stderr
    for secret in (PASSWORD, TOKEN, HA_TOKEN, HAND_SECRET, *extra):
        assert secret not in combined


def listed(output: str, key: str, env_key: str | None) -> bool:
    hint = f"({env_key})" if env_key else "(no setup.env key: set it in overrides.toml)"
    return re.search(rf"^\s*{re.escape(key)}\s+{re.escape(hint)}$", output, re.M) is not None


@pytest.mark.parametrize("shell", SHELLS)
def test_render_writes_checksum_line(shell: list[str], tmp_path: Path) -> None:
    proc, out = render(shell, tmp_path, {**BASE_ENV, **HA_ENV})
    assert proc.returncode == 0, proc.stderr
    raw = out.read_bytes()
    header, sum_line, body = raw.split(b"\n", 2)
    assert header.decode() == CONF_HEADER
    match = re.fullmatch(rb"# sha256: ([0-9a-f]{64})", sum_line)
    assert match is not None
    assert match.group(1).decode() == hashlib.sha256(body).hexdigest()
    assert tomllib.loads(raw.decode())["home_assistant"]["token"] == HA_TOKEN


@pytest.mark.parametrize("shell", SHELLS)
def test_write_config_same_inputs_is_byte_identical_without_backup(
    shell: list[str], tmp_path: Path
) -> None:
    conf = conf_path(tmp_path)
    first = write_conf(shell, tmp_path, BASE_ENV, conf)
    assert first.returncode == 0, first.stderr
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    before = conf.read_bytes()
    second = write_conf(shell, tmp_path, BASE_ENV, conf)  # the generated token is kept
    assert second.returncode == 0, second.stderr
    assert "unchanged" in second.stdout
    assert conf.read_bytes() == before
    assert os.listdir(conf.parent) == ["config.toml"]  # no backup, no temp file left


@pytest.mark.parametrize("shell", SHELLS)
def test_write_config_follows_setup_env_changes(shell: list[str], tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    old = conf.read_bytes()
    env = {**BASE_ENV, **HA_ENV, "ROUTER_PASSWORD": "new-router-secret-42"}
    proc = write_conf(shell, tmp_path, env, conf)
    assert proc.returncode == 0, proc.stderr
    cfg = tomllib.loads(conf.read_text())
    assert cfg["home_assistant"]["token"] == HA_TOKEN
    assert cfg["router"]["password"] == "new-router-secret-42"
    assert cfg["api_token"] == tomllib.loads(old.decode())["api_token"]
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    (backup,) = backups(conf)
    assert backup.read_bytes() == old
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert_no_secrets(proc, "new-router-secret-42")


HAND_EDITS = {
    "add_home_assistant": (
        lambda t: t + HAND_HA,
        [
            ("home_assistant.url", "HA_URL"),
            ("home_assistant.token", "HA_TOKEN"),
            ("home_assistant.verify_tls", "HA_VERIFY_TLS"),
        ],
    ),
    "change_unmanaged_value": (
        lambda t: re.sub(r"(?m)^retention_days = 14$", "retention_days = 30", t),
        [("bluetooth.retention_days", None)],
    ),
    "change_router_password": (
        lambda t: re.sub(r"(?m)^password = .*$", f'password = "{HAND_SECRET}"', t),
        [("router.password", "ROUTER_PASSWORD")],
    ),
}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("edit", sorted(HAND_EDITS))
def test_write_config_stops_on_hand_edit(shell: list[str], edit: str, tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    change, expected = HAND_EDITS[edit]
    text = conf.read_text()
    conf.write_text(change(text))
    edited = conf.read_bytes()
    assert edited != text.encode()
    proc = write_conf(shell, tmp_path, BASE_ENV, conf)
    assert proc.returncode != 0
    assert "config.toml was edited by hand" in proc.stderr
    assert "--discard-config-edits" in proc.stderr
    for key, env_key in expected:
        assert listed(proc.stderr, key, env_key), proc.stderr
    assert "bind_host" not in proc.stderr  # only the keys that differ
    assert conf.read_bytes() == edited
    assert os.listdir(conf.parent) == ["config.toml"]
    assert_no_secrets(proc)


def test_comment_only_edit_is_replaced_with_a_backup(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    rendered = conf.read_bytes()
    conf.write_text(conf.read_text() + "# a note of mine\n")
    edited = conf.read_bytes()
    proc = write_conf(["sh"], tmp_path, BASE_ENV, conf)
    assert proc.returncode == 0, proc.stderr
    assert COVERED in proc.stdout
    assert conf.read_bytes() == rendered
    (backup,) = backups(conf)
    assert backup.read_bytes() == edited


@pytest.mark.parametrize("shell", SHELLS)
def test_hand_edits_that_setup_env_now_covers_are_replaced(
    shell: list[str], tmp_path: Path
) -> None:
    # The hand-added table, then the same values put in setup.env: no stop loop.
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    ha = {"HA_URL": "https://ha.example:8123", "HA_TOKEN": HAND_SECRET, "HA_VERIFY_TLS": "true"}
    conf.write_text(conf.read_text() + HAND_HA)
    edited = conf.read_bytes()
    env = {**BASE_ENV, **ha}
    early = check_conf(shell, tmp_path, env, conf)
    assert early.returncode == 0, early.stderr
    proc = write_conf(shell, tmp_path, env, conf)
    assert proc.returncode == 0, proc.stderr
    assert COVERED in proc.stdout
    cfg = tomllib.loads(conf.read_text())
    assert cfg["home_assistant"]["token"] == HAND_SECRET
    assert conf.read_text().split("\n")[1].startswith("# sha256: ")
    (backup,) = backups(conf)
    assert backup.read_bytes() == edited
    again = write_conf(shell, tmp_path, env, conf)
    assert again.returncode == 0 and "unchanged" in again.stdout
    for p in (early, proc, again):
        assert_no_secrets(p)


def test_hand_edit_that_adds_nothing_setup_env_sets_still_stops(tmp_path: Path) -> None:
    # Equal in one direction only (the render adds a key the file lacks): still a stop.
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    conf.write_text(re.sub(r"(?m)^snapshot_s = 30\n", "", conf.read_text()))
    proc = write_conf(["sh"], tmp_path, BASE_ENV, conf)
    assert proc.returncode != 0
    assert "config.toml was edited by hand" in proc.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_reworded_header_is_not_a_hand_edit(shell: list[str], tmp_path: Path) -> None:
    # A file from a script with other line-1 wording keeps a valid checksum.
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    text = conf.read_text()
    old = text.replace(CONF_HEADER, OLD_HEADER, 1)
    assert old != text
    conf.write_text(old)
    early = check_conf(shell, tmp_path, BASE_ENV, conf)
    assert early.returncode == 0 and "no hand edits" in early.stdout, early.stderr
    proc = write_conf(shell, tmp_path, BASE_ENV, conf)
    assert proc.returncode == 0, proc.stderr
    assert COVERED not in proc.stdout
    assert conf.read_text() == text


@pytest.mark.parametrize("shell", SHELLS)
def test_legacy_config_with_hand_added_home_assistant_stops(
    shell: list[str], tmp_path: Path
) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    conf.write_text(strip_checksum(conf.read_text()) + HAND_HA)
    edited = conf.read_bytes()
    proc = write_conf(shell, tmp_path, BASE_ENV, conf)  # HA_URL empty
    assert proc.returncode != 0
    assert "config.toml was edited by hand" in proc.stderr
    assert listed(proc.stderr, "home_assistant.url", "HA_URL"), proc.stderr
    assert listed(proc.stderr, "home_assistant.token", "HA_TOKEN"), proc.stderr
    assert conf.read_bytes() == edited
    assert os.listdir(conf.parent) == ["config.toml"]
    assert_no_secrets(proc)


def test_legacy_config_with_hand_added_notify_stops(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    hand = f'\n[notify]\nurl = "{NOTIFY_URL}"\nkind = "webhook"\nsecret = "{HAND_SECRET}"\n'
    conf.write_text(strip_checksum(conf.read_text()) + hand)
    edited = conf.read_bytes()
    proc = write_conf(["sh"], tmp_path, BASE_ENV, conf)  # NOTIFY_URL empty
    assert proc.returncode != 0
    assert "config.toml was edited by hand" in proc.stderr
    assert listed(proc.stderr, "notify.url", "NOTIFY_URL"), proc.stderr
    assert listed(proc.stderr, "notify.secret", "NOTIFY_SECRET"), proc.stderr
    assert conf.read_bytes() == edited
    assert_no_secrets(proc)

    # The same settings moved into setup.env replace the hand edit.
    env = {**BASE_ENV, "NOTIFY_URL": NOTIFY_URL, "NOTIFY_SECRET": HAND_SECRET}
    proc = write_conf(["sh"], tmp_path, env, conf)
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(conf.read_text())["notify"]["secret"] == HAND_SECRET


def test_legacy_config_with_hand_added_hubitat_stops(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    hand = f'\n[hubitat]\nurl = "{HUBITAT_URL}"\n'
    conf.write_text(strip_checksum(conf.read_text()) + hand)
    edited = conf.read_bytes()
    proc = write_conf(["sh"], tmp_path, BASE_ENV, conf)  # HUBITAT_URL empty
    assert proc.returncode != 0
    assert "config.toml was edited by hand" in proc.stderr
    assert listed(proc.stderr, "hubitat.url", "HUBITAT_URL"), proc.stderr
    assert conf.read_bytes() == edited
    assert os.listdir(conf.parent) == ["config.toml"]

    # The same setting moved into setup.env replaces the hand edit.
    proc = write_conf(["sh"], tmp_path, {**BASE_ENV, "HUBITAT_URL": HUBITAT_URL}, conf)
    assert proc.returncode == 0, proc.stderr
    assert tomllib.loads(conf.read_text())["hubitat"] == {"url": HUBITAT_URL}


def test_legacy_check_through_render_hook(tmp_path: Path) -> None:
    proc, out = render(["sh"], tmp_path, BASE_ENV)
    assert proc.returncode == 0, proc.stderr
    existing = tmp_path / "old.toml"
    existing.write_text(strip_checksum(out.read_text()) + HAND_HA)
    out.unlink()
    proc, out = render(["sh"], tmp_path, BASE_ENV, existing=existing)
    assert proc.returncode != 0
    assert "config.toml was edited by hand" in proc.stderr
    assert listed(proc.stderr, "home_assistant.url", "HA_URL"), proc.stderr
    assert not out.exists()
    assert_no_secrets(proc)


@pytest.mark.parametrize("shell", SHELLS)
def test_legacy_config_matching_the_render_is_replaced(shell: list[str], tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    rendered = conf.read_bytes()
    conf.write_text(strip_checksum(rendered.decode()))
    legacy = conf.read_bytes()
    proc = write_conf(shell, tmp_path, BASE_ENV, conf)
    assert proc.returncode == 0, proc.stderr
    assert conf.read_bytes() == rendered
    (backup,) = backups(conf)
    assert backup.read_bytes() == legacy


@pytest.mark.parametrize(
    ("first", "edit", "second", "stops", "key"),
    [
        # A setup.env key changed since the legacy file was rendered: not a hand edit.
        (BASE_ENV, None, {**BASE_ENV, "RETENTION_DAYS": "7"}, False, None),
        (BASE_ENV, None, {**BASE_ENV, **HA_ENV}, False, None),
        # A value setup.env does not set differs: a hand edit...
        (
            BASE_ENV,
            ("candidate_min_rssi = -80", "candidate_min_rssi = -70"),
            BASE_ENV,
            True,
            "bluetooth.candidate_min_rssi",
        ),
        # ...unless setup.env now sets that value.
        (
            BASE_ENV,
            ("candidate_min_rssi = -80", "candidate_min_rssi = -70"),
            {**BASE_ENV, "BLE_CANDIDATE_MIN_RSSI": "-70"},
            False,
            None,
        ),
        # setup.env "sets" a key only with a non-empty value: the script's default does not.
        (BASE_ENV, ("bind_port = 8720", "bind_port = 8721"), BASE_ENV, True, "bind_port"),
        (
            BASE_ENV,
            ("bind_port = 8720", "bind_port = 8721"),
            {**BASE_ENV, "BIND_PORT": "8721"},
            False,
            None,
        ),
        (
            BASE_ENV,
            ("bind_port = 8720", "bind_port = 8721"),
            {**BASE_ENV, "BIND_PORT": "8722"},
            False,
            None,
        ),
        # A key the new render would drop: a hand edit, even though setup.env controls it.
        (
            BASE_ENV,
            None,
            {k: v for k, v in BASE_ENV.items() if k != "ALLOWED_HOSTS"},
            True,
            "allowed_hosts",
        ),
    ],
)
def test_legacy_config_rule(
    first: dict[str, str],
    edit: tuple[str, str] | None,
    second: dict[str, str],
    stops: bool,
    key: str | None,
    tmp_path: Path,
) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, first, conf).returncode == 0
    legacy = strip_checksum(conf.read_text())
    if edit is not None:
        assert edit[0] in legacy
        legacy = legacy.replace(edit[0], edit[1])
    conf.write_text(legacy)
    proc = write_conf(["sh"], tmp_path, second, conf)
    if stops:
        assert proc.returncode != 0
        assert "config.toml was edited by hand" in proc.stderr
        assert key is not None and key in proc.stderr
        assert conf.read_text() == legacy
    else:
        assert proc.returncode == 0, proc.stderr
        assert conf.read_text().split("\n")[1].startswith("# sha256: ")
    assert_no_secrets(proc)


@pytest.mark.parametrize("shell", SHELLS)
def test_discard_config_edits_replaces_and_backs_up(shell: list[str], tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    conf.write_text(conf.read_text() + HAND_HA)
    edited = conf.read_bytes()
    proc = write_conf(shell, tmp_path, BASE_ENV, conf, "--discard-config-edits")
    assert proc.returncode == 0, proc.stderr
    assert "home_assistant" not in tomllib.loads(conf.read_text())
    assert "home_assistant.url" in proc.stdout  # what was discarded, by name
    (backup,) = backups(conf)
    assert backup.read_bytes() == edited
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert_no_secrets(proc)


def test_config_backups_keep_newest_five_and_leave_prev_alone(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    old = [f"config.toml.2020010{day}-000000" for day in range(1, 7)]
    for name in old:
        (conf.parent / name).write_text("old\n")
    prev = conf.parent / "config.toml.prev"
    prev.write_text("prev\n")
    proc = write_conf(["sh"], tmp_path, {**BASE_ENV, "RETENTION_DAYS": "7"}, conf)
    assert proc.returncode == 0, proc.stderr
    names = [p.name for p in backups(conf)]
    assert len(names) == 5
    assert names[:4] == old[2:]
    assert not names[4].startswith("config.toml.2020")
    assert prev.read_text() == "prev\n"


def test_config_backup_rotation_orders_suffixes_and_ignores_other_names(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    ours = [
        "config.toml.20200101-000000",
        "config.toml.20200101-000000-1",
        "config.toml.20200101-000000-2",
        "config.toml.20200101-000000-10",
        "config.toml.20200102-000000",
        "config.toml.20200103-000000",
        "config.toml.20200104-000000",
    ]
    others = [
        "config.toml.20261111-120000.orig",
        "config.toml.20200101-000000-x",
        "config.toml.20200101-000000-1-2",
        "config.toml.2020010-000000",
        "config.toml.prev",
    ]
    for name in ours + others:
        (conf.parent / name).write_text(name + "\n")
    proc = write_conf(["sh"], tmp_path, {**BASE_ENV, "RETENTION_DAYS": "7"}, conf)
    assert proc.returncode == 0, proc.stderr
    left = {p.name for p in conf.parent.iterdir()}
    # 7 old + 1 new = 8; the 3 oldest go, and "-10" is newer than "-2".
    assert left >= {
        "config.toml.20200101-000000-10",
        "config.toml.20200102-000000",
        "config.toml.20200103-000000",
        "config.toml.20200104-000000",
    }
    assert not left & set(ours[:3])
    for name in others:
        assert (conf.parent / name).read_text() == name + "\n"
    assert len([n for n in left if BACKUP_RE.fullmatch(n)]) == 5


def test_config_backup_never_writes_through_a_symlink(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    old = conf.read_bytes()
    target = tmp_path / "outside" / "stolen.toml"
    target.parent.mkdir()
    now = datetime.now(UTC)
    planted = []
    for delta in range(-1, 4):  # the second the backup is taken in, whatever it is
        stamp = (now + timedelta(seconds=delta)).strftime("%Y%m%d-%H%M%S")
        link = conf.parent / f"config.toml.{stamp}"
        link.symlink_to(target)  # dangling
        planted.append(link)
    proc = write_conf(["sh"], tmp_path, {**BASE_ENV, "RETENTION_DAYS": "7"}, conf)
    assert proc.returncode == 0, proc.stderr
    assert not target.exists()
    real = [p for p in backups(conf) if not p.is_symlink()]
    assert len(real) == 1
    assert real[0].read_bytes() == old
    assert stat.S_IMODE(real[0].stat().st_mode) == 0o600
    assert not [p for p in conf.parent.iterdir() if p.name.startswith(".config")]


def test_config_backups_in_the_same_second_are_all_kept(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    for days in ("7", "8", "9"):
        env = {**BASE_ENV, "RETENTION_DAYS": days}
        assert write_conf(["sh"], tmp_path, env, conf).returncode == 0
    contents = {p.read_text() for p in backups(conf)}
    assert len(contents) == 3


@pytest.mark.parametrize("shell", SHELLS)
def test_dry_run_reports_hand_edits_without_writing(shell: list[str], tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    conf.write_text(conf.read_text() + HAND_HA)
    edited = conf.read_bytes()
    proc = write_conf(shell, tmp_path, {**BASE_ENV, **HA_ENV}, conf, "--dry-run")
    assert proc.returncode == 1
    assert "PROBLEM" in proc.stderr
    assert "config.toml was edited by hand" in proc.stderr
    assert listed(proc.stderr, "home_assistant.token", "HA_TOKEN"), proc.stderr
    assert conf.read_bytes() == edited
    assert os.listdir(conf.parent) == ["config.toml"]
    assert_no_secrets(proc)


def test_dry_run_reports_a_pending_replace_without_writing(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    before = conf.read_bytes()
    proc = write_conf(["sh"], tmp_path, {**BASE_ENV, **HA_ENV}, conf, "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "would back up" in proc.stdout
    assert conf.read_bytes() == before
    assert os.listdir(conf.parent) == ["config.toml"]
    assert_no_secrets(proc)


def test_help_mentions_discard_config_edits() -> None:
    assert "--discard-config-edits" in run(["sh"], "--help").stdout


def test_setup_env_example_explains_home_assistant_tls() -> None:
    text = (ROOT / "deploy" / "setup.env.example").read_text()
    block = text[: text.index("# HA_URL=")].rsplit("\n\n", 1)[-1]
    assert "https://" in block
    assert "certificate" in block
    assert "Server disconnected" in block


def test_docs_document_config_hand_edits_and_backups() -> None:
    # The README summarises it (the generated header says "see README"); deploy.md has the detail.
    for name in ("README.md", "docs/deploy.md"):
        text = (ROOT / name).read_text()
        assert "--discard-config-edits" in text, name
        assert "config.toml.YYYYmmdd-HHMMSS" in text, name


# ------------------------------------- early check and restart after a hand-edit stop
#
# ``--check-config FILE`` (internal) runs the early check (before the service is stopped)
# against FILE. rc-service is faked by a script first on PATH; LANSCAPE_SETUP_STOPPED=1 is
# how the script before a re-exec hands over "I stopped the service".

RESTARTED = "service restarted with your existing config.toml; nothing was overwritten"


def check_conf(
    shell: list[str],
    tmp_path: Path,
    data: dict[str, str],
    conf: Path,
    *extra: str,
    env: dict[str, str] | None = None,
    script: Path = SCRIPT,
) -> subprocess.CompletedProcess[str]:
    env_file = write_env(tmp_path, data)
    args = ["--env", str(env_file), "--check-config", str(conf), *extra]
    return run(shell, *args, env=env, script=script)


def fake_rc_service(tmp_path: Path, status: int = 0, stopped: bool = True) -> dict[str, str]:
    """Environment with a fake rc-service first on PATH that logs its arguments."""
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    fake = fakebin / "rc-service"
    fake.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >>"$FAKE_RC_LOG"\nexit {status}\n')
    fake.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
        "FAKE_RC_LOG": str(tmp_path / "rc-service.log"),
    }
    if stopped:
        env["LANSCAPE_SETUP_STOPPED"] = "1"
    return env


def rc_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "rc-service.log"
    return log.read_text().splitlines() if log.exists() else []


def hand_edited_conf(shell: list[str], tmp_path: Path, legacy: bool = False) -> Path:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    text = conf.read_text()
    conf.write_text((strip_checksum(text) if legacy else text) + HAND_HA)
    return conf


def test_main_flow_checks_config_before_stopping_the_service() -> None:
    main = SCRIPT.read_text().split(
        "# --------------------------------------------------------------------- main", 1
    )[1]
    calls = [line.strip() for line in main.splitlines() if re.fullmatch(r"[a-z_]+", line.strip())]
    assert (
        calls.index("preflight") < calls.index("check_config_early") < calls.index("stop_service")
    )
    assert (
        calls.index("reexec_if_updated")
        < calls.index("check_config_after_checkout")
        < calls.index("install_app")
        < calls.index("backup_db")
        < calls.index("write_config")
    )


def test_main_flow_does_network_and_build_steps_before_stopping_the_service() -> None:
    main = SCRIPT.read_text().split(MAIN_MARKER, 1)[1]
    words = [line.strip() for line in main.splitlines() if re.fullmatch(r"[a-z_]+", line.strip())]
    calls = [word for word in words if word not in ("fi", "else")]
    assert calls == STEPS  # the stubbed main sequence below covers every step
    order = [
        "acquire_lock",  # before anything is installed or changed
        "install_packages",
        "ensure_repo_access",
        "select_backup",  # --restore: which archive, so which commit
        "checkout_code",  # git fetch
        "reexec_if_updated",
        "check_config_after_checkout",
        "check_restore",  # --restore: the code must be able to open the backup
        "build_wheels",  # pip downloads and builds
        "check_new_config",  # the new code loads the new config.toml
        "stop_service",
        "restore_data",  # --restore: the installed code restores, then the older is installed
        "install_app",
        "backup_db",
        "write_config",
        "migrate_db",
        "install_service_files",
        "start_service",
        "update_oui",  # IEEE download
        "smoke_test",
    ]
    assert [name for name in calls if name in order] == order


def function_body(name: str) -> str:
    text = SCRIPT.read_text()
    body = text[text.index(f"\n{name}() {{\n") :]
    return body[: body.index("\n}\n")]


def test_pip_touches_the_network_only_before_the_stop() -> None:
    wheels = function_body("build_wheels")
    assert '/bin/pip" wheel ' in wheels
    assert "--upgrade" not in wheels
    install = function_body("install_app")
    commands = install.split('"$VENV/bin/pip" install')[1:]
    assert len(commands) == 2
    for command in commands:
        assert "--no-index" in command
        assert "--upgrade" not in command
        assert '"$SRC"' not in command  # a source tree would need build tools from PyPI
    assert "--find-links" in commands[0]
    assert "--force-reinstall --no-deps" in commands[1]


def test_update_oui_runs_after_start_and_is_never_fatal() -> None:
    migrate = function_body("migrate_db")
    assert "update-oui" not in migrate
    # Before the start only when there is no vendor list at all (first install).
    first_install = r'if \[ ! -f "\$DATA_DIR/oui\.csv" \]; then\n(\t\t#.*\n)*\t\tfetch_oui'
    assert re.search(first_install, migrate)
    assert migrate.count("fetch_oui") == 1
    fetch = function_body("fetch_oui")
    assert "if run_as_service_user update-oui >/dev/null 2>&1; then" in fetch
    assert "die" not in fetch and "exit" not in fetch
    assert "fetch_oui" in function_body("update_oui")


@pytest.mark.parametrize("shell", SHELLS)
def test_early_check_stops_on_hand_edited_checksummed_config(
    shell: list[str], tmp_path: Path
) -> None:
    conf = hand_edited_conf(shell, tmp_path)
    edited = conf.read_bytes()
    proc = check_conf(shell, tmp_path, BASE_ENV, conf)
    assert proc.returncode != 0
    assert "config.toml was edited by hand" in proc.stderr
    assert listed(proc.stderr, "home_assistant.url", "HA_URL"), proc.stderr
    assert conf.read_bytes() == edited
    assert os.listdir(conf.parent) == ["config.toml"]
    assert_no_secrets(proc)


@pytest.mark.parametrize("kind", ["clean", "legacy_hand_edited", "absent"])
def test_early_check_passes_what_it_cannot_or_need_not_stop(kind: str, tmp_path: Path) -> None:
    if kind == "legacy_hand_edited":  # needs the new render: write_config checks it later
        conf = hand_edited_conf(["sh"], tmp_path, legacy=True)
    else:
        conf = conf_path(tmp_path)
        if kind == "clean":
            assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    before = conf.read_bytes() if conf.exists() else None
    proc = check_conf(["sh"], tmp_path, BASE_ENV, conf)
    assert proc.returncode == 0, proc.stderr
    assert (conf.read_bytes() if conf.exists() else None) == before


def test_early_check_with_discard_does_not_stop(tmp_path: Path) -> None:
    conf = hand_edited_conf(["sh"], tmp_path)
    proc = check_conf(["sh"], tmp_path, BASE_ENV, conf, "--discard-config-edits")
    assert proc.returncode == 0, proc.stderr
    assert_no_secrets(proc)


def test_early_check_without_an_example_stops_without_names(tmp_path: Path) -> None:
    conf = hand_edited_conf(["sh"], tmp_path)
    bare = tmp_path / "bare" / "deploy"
    bare.mkdir(parents=True)
    script = bare / "setup-alpine.sh"
    shutil.copy(SCRIPT, script)  # no ../config.example.toml next to this copy
    proc = check_conf(["sh"], tmp_path, BASE_ENV, conf, script=script)
    assert proc.returncode != 0
    assert "settings changed by hand" in proc.stderr
    assert "config.toml was edited by hand" in proc.stderr
    assert "home_assistant" not in proc.stderr
    assert_no_secrets(proc)


def test_early_check_dry_run_reports_without_writing(tmp_path: Path) -> None:
    conf = hand_edited_conf(["sh"], tmp_path)
    edited = conf.read_bytes()
    proc = check_conf(["sh"], tmp_path, BASE_ENV, conf, "--dry-run")
    assert proc.returncode == 1
    assert "PROBLEM" in proc.stderr and "config.toml was edited by hand" in proc.stderr
    assert conf.read_bytes() == edited


TAMPERINGS = {
    "clean": lambda t: t,
    "comment_added": lambda t: t + "# mine\n",
    "value_changed": lambda t: t.replace("bind_port = 8720", "bind_port = 8721"),
    "sum_line_tampered": lambda t: t.replace("# sha256: ", "# sha256: 0", 1),
    "header_reworded": lambda t: t.replace(CONF_HEADER, OLD_HEADER, 1),
    "header_foreign": lambda t: t.replace(CONF_HEADER, "# written by me", 1),
    "no_final_newline": lambda t: t.rstrip("\n"),
    "crlf": lambda t: t.replace("\n", "\r\n"),
}


@pytest.mark.parametrize("tamper", sorted(TAMPERINGS))
def test_early_and_late_checks_agree(tamper: str, tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    conf.write_bytes(TAMPERINGS[tamper](conf.read_text()).encode())
    early = check_conf(["sh"], tmp_path, BASE_ENV, conf)
    late, _ = render(["sh"], tmp_path, BASE_ENV, existing=conf)
    # Same checksum verdict (shell vs python)...
    early_ok = "config.toml has no hand edits" in early.stdout
    late_ok = early.returncode == 0 and COVERED not in late.stdout
    assert early_ok == late_ok == (tamper in ("clean", "header_reworded")), (early, late)
    # ...and the same stop verdict: only a setting that changes stops the run.
    assert (early.returncode == 0) == (late.returncode == 0), (early.stderr, late.stderr)
    assert (early.returncode != 0) == (tamper == "value_changed")


@pytest.mark.parametrize("shell", SHELLS)
def test_early_stop_restarts_a_service_stopped_before_the_reexec(
    shell: list[str], tmp_path: Path
) -> None:
    conf = hand_edited_conf(shell, tmp_path)
    edited = conf.read_bytes()
    proc = check_conf(shell, tmp_path, BASE_ENV, conf, env=fake_rc_service(tmp_path))
    assert proc.returncode != 0
    assert rc_calls(tmp_path) == ["lanscape-atlas start"]
    assert RESTARTED in proc.stdout + proc.stderr
    assert "config.toml was edited by hand" in proc.stderr
    assert "NOT restarted" not in proc.stderr
    assert conf.read_bytes() == edited
    assert_no_secrets(proc)


@pytest.mark.parametrize("shell", SHELLS)
def test_late_stop_restarts_the_stopped_service(shell: list[str], tmp_path: Path) -> None:
    conf = hand_edited_conf(shell, tmp_path, legacy=True)
    edited = conf.read_bytes()
    proc = write_conf(shell, tmp_path, BASE_ENV, conf)
    assert proc.returncode != 0  # without the fake: nothing to restart
    proc = run(
        shell,
        "--env",
        str(tmp_path / "setup.env"),
        "--write-config",
        str(conf),
        env=fake_rc_service(tmp_path),
    )
    assert proc.returncode != 0
    assert rc_calls(tmp_path) == ["lanscape-atlas start"]
    assert RESTARTED in proc.stdout + proc.stderr
    assert conf.read_bytes() == edited
    assert os.listdir(conf.parent) == ["config.toml"]
    assert_no_secrets(proc)


def test_failed_restart_says_how_to_start_it(tmp_path: Path) -> None:
    conf = hand_edited_conf(["sh"], tmp_path)
    proc = check_conf(["sh"], tmp_path, BASE_ENV, conf, env=fake_rc_service(tmp_path, status=1))
    assert proc.returncode != 0
    assert rc_calls(tmp_path) == ["lanscape-atlas start"]
    combined = proc.stdout + proc.stderr
    assert RESTARTED not in combined
    assert "could not restart" in combined
    assert "rc-service lanscape-atlas start" in combined
    assert "config.toml was edited by hand" in proc.stderr


@pytest.mark.parametrize(
    ("extra", "stopped"),
    [(("--dry-run",), True), ((), False), (("--discard-config-edits",), True)],
    ids=["dry-run", "not-stopped", "discard"],
)
def test_no_restart_when_not_needed(extra: tuple[str, ...], stopped: bool, tmp_path: Path) -> None:
    conf = hand_edited_conf(["sh"], tmp_path)
    env = fake_rc_service(tmp_path, stopped=stopped)
    early = check_conf(["sh"], tmp_path, BASE_ENV, conf, *extra, env=env)
    late = run(
        ["sh"], "--env", str(tmp_path / "setup.env"), "--write-config", str(conf), *extra, env=env
    )
    assert rc_calls(tmp_path) == []
    for proc in (early, late):
        assert RESTARTED not in proc.stdout + proc.stderr


def test_reexec_keeps_discard_config_edits() -> None:
    text = SCRIPT.read_text()
    body = text[text.index("reexec_if_updated() {") :]
    body = body[: body.index("\n}\n")]
    assert "--discard-config-edits" in body
    assert re.search(r'exec sh "\$new_script" "\$@"', body)


# ------------------------------------------------------ the main sequence, stubbed
#
# The real main sequence (the script's own text after the "main" marker) with every step
# replaced by a stub that prints "STEP <name>", except the steps under test. The stubbed
# stop_service records a stop as the real one does; install_app marks the code installed.

MAIN_MARKER = "# --------------------------------------------------------------------- main"
STEPS = [
    "preflight",
    "check_config_early",
    "acquire_lock",
    "install_packages",
    "ensure_user",
    "ensure_repo_access",
    "select_backup",
    "checkout_code",
    "reexec_if_updated",
    "check_config_after_checkout",
    "check_restore",
    "build_wheels",
    "check_new_config",
    "stop_service",
    "restore_data",
    "install_app",
    "backup_db",
    "write_config",
    "migrate_db",
    "install_service_files",
    "start_service",
    "update_oui",
    "smoke_test",
]
STUB_EXTRA = {
    "stop_service": "STOPPED=1",
    "install_app": "CODE_INSTALLED=1; NEW_COMMIT=abc1234",
}


def run_main(
    tmp_path: Path,
    data: dict[str, str],
    conf: Path,
    real: set[str],
    *args: str,
    stub_extra: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    overrides: tuple[str, ...] = (),
    shell: tuple[str, ...] = ("sh",),
) -> subprocess.CompletedProcess[str]:
    text = SCRIPT.read_text()
    head, main = text.split(MAIN_MARKER, 1)
    extras = {**STUB_EXTRA, **(stub_extra or {})}
    stubs = []
    for name in STEPS:
        if name not in real:
            extra = extras.get(name, ":")
            stubs.append(f'{name}() {{ echo "STEP {name}"; {extra}; }}')
    settings = [f"CONF='{conf}'", "CONF_CHOWN=0", f"SRC='{tmp_path / 'no-src'}'", *overrides]
    harness_dir = tmp_path / "harness" / "deploy"
    harness_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "config.example.toml", harness_dir.parent / "config.example.toml")
    harness = harness_dir / "setup-alpine.sh"
    harness.write_text(head + "\n".join(stubs + settings) + "\n" + MAIN_MARKER + main)
    env_file = write_env(tmp_path, data)
    if env is None:
        env = fake_rc_service(tmp_path, stopped=False)
    return run(list(shell), "--env", str(env_file), *args, env=env, script=harness)


def test_main_sequence_runs_every_step_on_a_clean_config(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    proc = run_main(tmp_path, BASE_ENV, conf, {"check_config_early", "check_config_after_checkout"})
    assert proc.returncode == 0, proc.stderr
    ran = re.findall(r"^STEP (\w+)$", proc.stdout, re.M)
    assert ran == [s for s in STEPS if not s.startswith("check_config")]
    assert rc_calls(tmp_path) == []


def test_legacy_hand_edit_stops_before_the_service_is_stopped(tmp_path: Path) -> None:
    # The check against the new config.example.toml runs after the checkout, and the
    # checkout runs before the stop: the old install is never stopped.
    conf = hand_edited_conf(["sh"], tmp_path, legacy=True)
    edited = conf.read_bytes()
    proc = run_main(tmp_path, BASE_ENV, conf, {"check_config_early", "check_config_after_checkout"})
    assert proc.returncode != 0
    ran = re.findall(r"^STEP (\w+)$", proc.stdout, re.M)
    assert ran[-3:] == ["select_backup", "checkout_code", "reexec_if_updated"]
    for name in ("build_wheels", "stop_service", "install_app", "backup_db", "write_config"):
        assert name not in ran
    assert rc_calls(tmp_path) == []
    assert RESTARTED not in proc.stderr
    assert "config.toml was edited by hand" in proc.stderr
    assert conf.read_bytes() == edited
    assert_no_secrets(proc)


def test_legacy_hand_edit_restarts_a_service_an_older_script_stopped(tmp_path: Path) -> None:
    # Scripts before this one stopped the service, then re-executed the new script.
    conf = hand_edited_conf(["sh"], tmp_path, legacy=True)
    edited = conf.read_bytes()
    proc = run_main(
        tmp_path,
        BASE_ENV,
        conf,
        {"check_config_early", "check_config_after_checkout"},
        env=fake_rc_service(tmp_path, stopped=True),
    )
    assert proc.returncode != 0
    assert rc_calls(tmp_path) == ["lanscape-atlas start"]  # once: the EXIT trap adds none
    assert RESTARTED in proc.stderr
    assert FAILED not in proc.stderr
    assert conf.read_bytes() == edited


def test_checksummed_hand_edit_stops_before_the_service_is_stopped(tmp_path: Path) -> None:
    conf = hand_edited_conf(["sh"], tmp_path)
    proc = run_main(tmp_path, BASE_ENV, conf, {"check_config_early", "check_config_after_checkout"})
    assert proc.returncode != 0
    assert re.findall(r"^STEP (\w+)$", proc.stdout, re.M) == ["preflight"]
    assert rc_calls(tmp_path) == []
    assert "config.toml was edited by hand" in proc.stderr


def test_defensive_late_stop_says_the_new_code_is_running(tmp_path: Path) -> None:
    # If the late check in write_config ever fires, the restart message must not claim
    # the install is untouched.
    conf = hand_edited_conf(["sh"], tmp_path, legacy=True)
    edited = conf.read_bytes()
    proc = run_main(tmp_path, BASE_ENV, conf, {"write_config"})
    assert proc.returncode != 0
    assert rc_calls(tmp_path) == ["lanscape-atlas start"]
    assert RESTARTED not in proc.stderr
    assert "newly installed code" in proc.stderr
    assert "config.toml was not overwritten" in proc.stderr
    assert FAILED not in proc.stderr  # reported by the hand-edit stop, not again by the trap
    assert conf.read_bytes() == edited


# ------------------------------------------------ a run that fails after the stop
#
# The real stop_service and EXIT trap against an rc-service fake that keeps state: "status"
# succeeds while the state file exists, "stop" removes it, "start" creates it.

RC = "lanscape-atlas"
FAILED = "the run failed during step"
STARTED_AGAIN = "was started again and rc-service reports it running"
NOT_STARTED = "could NOT be started again"
FAIL_INSTALL = {"install_app": 'step "Virtualenv and package"; die "boom"'}


def stateful_rc_service(
    tmp_path: Path, running: bool = True, start_fails: bool = False, crashed: bool = False
) -> dict[str, str]:
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    fake = fakebin / "rc-service"
    fake.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >>"$FAKE_RC_LOG"\n'
        "case $2 in\n"
        "status)\n"
        '\t[ -f "$FAKE_RC_STATE" ] || exit 3\n'
        '\tif grep -q crashed "$FAKE_RC_STATE"; then\n'
        "\t\techo ' * status: crashed'\n"
        "\t\texit 32\n"
        "\tfi\n"
        "\t;;\n"
        'stop | zap) rm -f "$FAKE_RC_STATE" ;;\n'
        "start)\n"
        '\t[ -z "${FAKE_RC_START_FAILS:-}" ] || exit 1\n'
        "\t# OpenRC: a crashed service counts as started, so start does nothing.\n"
        '\t! grep -qs crashed "$FAKE_RC_STATE" || exit 0\n'
        '\t: >"$FAKE_RC_STATE"\n'
        "\t;;\n"
        "esac\n"
    )
    fake.chmod(0o755)
    state = tmp_path / "rc-service.running"
    if crashed:
        state.write_text("crashed\n")
    elif running:
        state.touch()
    env = {
        **os.environ,
        "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
        "FAKE_RC_LOG": str(tmp_path / "rc-service.log"),
        "FAKE_RC_STATE": str(state),
    }
    if start_fails:
        env["FAKE_RC_START_FAILS"] = "1"
    return env


def run_upgrade(
    tmp_path: Path,
    *args: str,
    env: dict[str, str],
    stub_extra: dict[str, str] | None = None,
    real: tuple[str, ...] = (),
    overrides: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    init = tmp_path / "init.d-lanscape-atlas"
    init.write_text("#!/bin/sh\n")
    init.chmod(0o755)
    return run_main(
        tmp_path,
        BASE_ENV,
        conf_path(tmp_path),
        {"stop_service", *real},
        *args,
        stub_extra={"start_service": "STOPPED=0", **(stub_extra or {})},
        env=env,
        overrides=(f"INIT_FILE='{init}'", *overrides),
    )


def is_running(tmp_path: Path) -> bool:
    state = tmp_path / "rc-service.running"
    return state.exists() and "crashed" not in state.read_text()


def test_successful_run_stops_once_and_the_trap_starts_nothing(tmp_path: Path) -> None:
    proc = run_upgrade(tmp_path, env=stateful_rc_service(tmp_path))
    assert proc.returncode == 0, proc.stderr
    ran = re.findall(r"^STEP (\w+)$", proc.stdout, re.M)
    assert ran == [s for s in STEPS if s != "stop_service"]
    assert rc_calls(tmp_path) == [f"{RC} status", f"{RC} stop"]  # start_service is a stub
    assert FAILED not in proc.stderr


@pytest.mark.parametrize("failing", ["install_app", "backup_db", "write_config"])
def test_failure_after_the_stop_starts_the_service_again(failing: str, tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        stub_extra={failing: 'step "Some step"; die "boom"'},
    )
    assert proc.returncode == 1
    assert rc_calls(tmp_path) == [f"{RC} status", f"{RC} stop", f"{RC} start", f"{RC} status"]
    assert is_running(tmp_path)
    assert f"{FAILED} 'Some step' (exit status 1)" in proc.stderr
    assert STARTED_AGAIN in proc.stderr
    assert NOT_STARTED not in proc.stderr
    assert "STEP start_service" not in proc.stdout


def test_failure_before_install_says_the_previous_version_was_restarted(tmp_path: Path) -> None:
    proc = run_upgrade(tmp_path, env=stateful_rc_service(tmp_path), stub_extra=FAIL_INSTALL)
    assert proc.returncode == 1
    assert f"{FAILED} 'Virtualenv and package'" in proc.stderr
    assert "the previously installed version (the virtualenv was not changed)" in proc.stderr
    assert "database migration had started" not in proc.stderr


def test_failure_during_install_says_the_virtualenv_may_be_incomplete(tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        stub_extra={"install_app": 'CODE_INSTALLED=1; die "boom"'},
    )
    assert proc.returncode == 1
    assert "may be incomplete" in proc.stderr
    assert "previously installed version" not in proc.stderr
    assert STARTED_AGAIN in proc.stderr


def test_failure_after_migrate_warns_about_the_database(tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        stub_extra={
            "install_app": "CODE_INSTALLED=1; INSTALL_DONE=1; NEW_COMMIT=abc1234",
            "migrate_db": 'step "Database migration"; MIGRATE_STARTED=1; die "boom"',
        },
    )
    assert proc.returncode == 1
    assert rc_calls(tmp_path)[-2:] == [f"{RC} start", f"{RC} status"]
    assert f"{FAILED} 'Database migration'" in proc.stderr
    assert "the database migration had started" in proc.stderr
    assert "the NEWLY installed code (abc1234)" in proc.stderr
    assert "previously installed version" not in proc.stderr
    assert STARTED_AGAIN in proc.stderr


def test_real_steps_record_how_far_the_install_and_migration_got() -> None:
    install = function_body("install_app")
    assert install.index("CODE_INSTALLED=1") < install.index("python3 -m venv")
    assert install.rstrip().endswith("INSTALL_DONE=1")
    migrate = function_body("migrate_db")
    assert migrate.index("MIGRATE_STARTED=1") < migrate.index("run_as_service_user migrate")


def test_failed_restart_after_a_failure_is_reported_as_down(tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path, env=stateful_rc_service(tmp_path, start_fails=True), stub_extra=FAIL_INSTALL
    )
    assert proc.returncode == 1
    assert f"{RC} start" in rc_calls(tmp_path)
    assert not is_running(tmp_path)
    assert NOT_STARTED in proc.stderr and "is DOWN" in proc.stderr
    assert STARTED_AGAIN not in proc.stderr
    assert f"rc-service {RC} start" in proc.stderr


def test_restart_is_not_claimed_when_status_disagrees(tmp_path: Path) -> None:
    # "start" exits 0 but the service is not running afterwards: never reported as started.
    env = stateful_rc_service(tmp_path)
    fake = tmp_path / "fakebin" / "rc-service"
    fake.write_text(fake.read_text().replace(': >"$FAKE_RC_STATE"', ":"))
    proc = run_upgrade(tmp_path, env=env, stub_extra=FAIL_INSTALL)
    assert proc.returncode == 1
    assert rc_calls(tmp_path)[-2:] == [f"{RC} start", f"{RC} status"]
    assert NOT_STARTED in proc.stderr
    assert STARTED_AGAIN not in proc.stderr


@pytest.mark.parametrize("failing", ["checkout_code", "reexec_if_updated", "build_wheels"])
def test_failure_before_the_stop_never_stops_the_service(failing: str, tmp_path: Path) -> None:
    # A GitHub or PyPI outage: the installed version keeps running.
    proc = run_upgrade(
        tmp_path, env=stateful_rc_service(tmp_path), stub_extra={failing: 'die "no network"'}
    )
    assert proc.returncode == 1
    assert rc_calls(tmp_path) == []
    assert is_running(tmp_path)
    assert FAILED not in proc.stderr
    assert "Stop service" not in proc.stdout


def test_service_that_was_not_running_is_not_started_by_the_trap(tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path, env=stateful_rc_service(tmp_path, running=False), stub_extra=FAIL_INSTALL
    )
    assert proc.returncode == 1
    assert rc_calls(tmp_path) == [f"{RC} status"]
    assert not is_running(tmp_path)
    assert FAILED not in proc.stderr


def test_dry_run_failure_stops_and_starts_nothing(tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path)
    env["LANSCAPE_SETUP_STOPPED"] = "1"  # even if handed over as stopped
    proc = run_upgrade(tmp_path, "--dry-run", env=env, stub_extra=FAIL_INSTALL)
    assert proc.returncode == 1
    assert rc_calls(tmp_path) == [f"{RC} status"]
    assert is_running(tmp_path)
    assert "(dry-run) would: rc-service lanscape-atlas stop" in proc.stdout
    assert FAILED not in proc.stderr


def test_single_step_mode_never_restarts_from_the_trap(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    bare = tmp_path / "bare" / "deploy"
    bare.mkdir(parents=True)
    script = bare / "setup-alpine.sh"
    shutil.copy(SCRIPT, script)
    (bare.parent / "config.example.toml").write_text("not = 'the example'\n")  # cannot render
    env = stateful_rc_service(tmp_path, running=False)
    env["LANSCAPE_SETUP_STOPPED"] = "1"
    env_file = write_env(tmp_path, BASE_ENV)
    proc = run(["sh"], "--env", str(env_file), "--write-config", str(conf), env=env, script=script)
    assert proc.returncode == 1
    assert "could not be rendered" in proc.stderr
    assert rc_calls(tmp_path) == []
    assert FAILED not in proc.stderr


def test_service_stopped_before_a_reexec_is_started_again_on_a_later_failure(
    tmp_path: Path,
) -> None:
    # Handed over by a script that stopped the service and then re-executed this one.
    env = stateful_rc_service(tmp_path, running=False)
    env["LANSCAPE_SETUP_STOPPED"] = "1"
    proc = run_upgrade(tmp_path, env=env, stub_extra={"build_wheels": 'die "no network"'})
    assert proc.returncode == 1
    assert rc_calls(tmp_path) == [f"{RC} start", f"{RC} status"]
    assert is_running(tmp_path)
    assert STARTED_AGAIN in proc.stderr


@pytest.mark.parametrize("stopped", ["1", "0"])
def test_reexec_hands_over_whether_the_service_was_stopped(stopped: str, tmp_path: Path) -> None:
    new_script = tmp_path / "no-src" / "deploy" / "setup-alpine.sh"
    new_script.parent.mkdir(parents=True)
    new_script.write_text(
        "#!/bin/sh\n"
        'echo "NEW SCRIPT stopped=$LANSCAPE_SETUP_STOPPED reexec=$LANSCAPE_SETUP_REEXEC args=$*"\n'
    )
    env = stateful_rc_service(tmp_path, running=False)
    if stopped == "1":
        env["LANSCAPE_SETUP_STOPPED"] = "1"
    proc = run_upgrade(tmp_path, env=env, real=("reexec_if_updated",))
    assert proc.returncode == 0, proc.stderr
    assert f"NEW SCRIPT stopped={stopped} reexec=1 args=--env " in proc.stdout
    assert "STEP check_config_after_checkout" not in proc.stdout  # the old script is gone
    assert rc_calls(tmp_path) == []  # exec runs no EXIT trap: the new script owns the restart


def test_a_run_from_the_checkout_hands_over_to_the_script_it_checked_out(tmp_path: Path) -> None:
    """docs/deploy.md says to run the script from the checkout, which the checkout replaces.

    Comparing the file at ``$0`` after that would compare the new script with itself, and the
    old script would carry on installing the new code.
    """
    src = tmp_path / "harness"  # run_main puts the script that runs in here
    script = src / "deploy" / "setup-alpine.sh"
    new_script = tmp_path / "new-setup-alpine.sh"
    new_script.write_text('#!/bin/sh\necho "NEW SCRIPT $*"\n')
    # git replaces a changed file the same way: a new file under the old name.
    checkout = f"cp '{new_script}' '{script}.new'; mv '{script}.new' '{script}'"
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        real=("reexec_if_updated",),
        stub_extra={"checkout_code": checkout},
        overrides=(f"SRC='{src}'",),
    )
    assert proc.returncode == 0, proc.stderr
    assert "NEW SCRIPT --env " in proc.stdout
    assert "STEP check_config_after_checkout" not in proc.stdout  # the old script is gone


def test_a_run_from_an_unchanged_checkout_carries_on(tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        real=("reexec_if_updated",),
        overrides=(f"SRC='{tmp_path / 'harness'}'",),
    )
    assert proc.returncode == 0, proc.stderr
    assert "setup script updated" not in proc.stdout
    assert "STEP check_config_after_checkout" in proc.stdout


def test_signal_after_the_stop_starts_the_service_again(tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        stub_extra={"install_app": 'step "Virtualenv and package"; kill -TERM $$; sleep 5'},
    )
    assert proc.returncode == 143
    assert rc_calls(tmp_path)[-2:] == [f"{RC} start", f"{RC} status"]
    assert is_running(tmp_path)
    assert STARTED_AGAIN in proc.stderr


def test_script_traps_the_signals_that_would_skip_the_exit_trap() -> None:
    text = SCRIPT.read_text()
    for sig, status in (("HUP", 129), ("INT", 130), ("TERM", 143)):
        assert re.search(rf"^trap 'exit {status}' {sig}$", text, re.M)


# ------------------------------------------- wheels before the stop, install without network
#
# The real build_wheels, stop_service and install_app with "python3 -m venv" and pip faked.
# The fakes log to the rc-service log, so one file gives the order of everything.


def fake_python_and_pip(
    tmp_path: Path, env: dict[str, str], wheel_fails: bool = False, constraints: bool = True
) -> None:
    src = tmp_path / "no-src"  # the checkout the run installs from
    src.mkdir(exist_ok=True)
    if constraints:
        (src / "constraints.txt").write_text("example-dep==1.0\n")
    pip = tmp_path / "fake-pip"
    pip.write_text(
        "#!/bin/sh\n"
        'printf \'pip %s\\n\' "$*" >>"$FAKE_RC_LOG"\n'
        '[ "$1" = wheel ] || exit 0\n'
        'if [ -n "${FAKE_PIP_WHEEL_FAILS:-}" ]; then\n'
        "\techo 'ERROR: No matching distribution found for example'\n"
        "\texit 1\n"
        "fi\n"
        "while [ $# -gt 1 ]; do\n"
        '\t[ "$1" != --wheel-dir ] || dir=$2\n'
        "\tshift\n"
        "done\n"
        'mkdir -p "$dir"\n'
        ': >"$dir/lanscape_atlas-0.1.0-py3-none-any.whl"\n'
        ': >"$dir/example_dep-1.0-py3-none-any.whl"\n'
    )
    pip.chmod(0o755)
    python = tmp_path / "fakebin" / "python3"
    python.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = -m ] && [ "$2" = venv ]; then\n'
        '\tprintf \'venv %s\\n\' "$3" >>"$FAKE_RC_LOG"\n'
        '\tmkdir -p "$3/bin"\n'
        '\tcp "$FAKE_PIP" "$3/bin/pip"\n'
        "\tprintf '#!/bin/sh\\nexit 0\\n' >\"$3/bin/python\"\n"
        '\tchmod 0755 "$3/bin/python"\n'
        "\texit 0\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n'
    )
    python.chmod(0o755)
    env["FAKE_PIP"] = str(pip)
    if wheel_fails:
        env["FAKE_PIP_WHEEL_FAILS"] = "1"


def run_install(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    prefix = tmp_path / "opt"
    prefix.mkdir()
    return run_upgrade(
        tmp_path,
        env=env,
        real=("build_wheels", "install_app"),
        stub_extra={"checkout_code": "NEW_FULL=abc1234abc1234; NEW_COMMIT=abc1234"},
        overrides=(f"PREFIX='{prefix}'", f"VENV='{prefix}/venv'", f"STAMP='{prefix}/.stamp'"),
    )


def test_wheels_are_built_before_the_stop_and_installed_without_network(tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path)
    fake_python_and_pip(tmp_path, env)
    stale = tmp_path / "opt" / ".build.stale" / "wheels"  # left by a killed run
    stale.mkdir(parents=True)
    prefix = stale.parents[1]
    proc = run_upgrade(
        tmp_path,
        env=env,
        real=("build_wheels", "install_app"),
        stub_extra={"checkout_code": "NEW_FULL=abc1234abc1234; NEW_COMMIT=abc1234"},
        overrides=(f"PREFIX='{prefix}'", f"VENV='{prefix}/venv'", f"STAMP='{prefix}/.stamp'"),
    )
    assert proc.returncode == 0, proc.stderr
    log = rc_calls(tmp_path)
    kinds = [" ".join(c.split()[:2]) for c in log if not c.startswith("venv ")]
    assert kinds == ["pip wheel", f"{RC} status", f"{RC} stop", "pip install", "pip install"]
    wheel = next(c for c in log if c.startswith("pip wheel"))
    assert wheel.endswith(f" {tmp_path / 'no-src'}") and "--upgrade" not in wheel
    pins = f"-c {tmp_path / 'no-src' / 'constraints.txt'} "
    assert pins in wheel  # the tested versions are what gets built
    installs = [c for c in log if c.startswith("pip install")]
    for command in installs:
        assert "--no-index" in command and "--upgrade" not in command
        assert pins in command  # an upgrade moves dependencies to the tested set
        assert re.search(r"/\.build\.\w+/wheels/lanscape_atlas-0\.1\.0-py3-none-any\.whl$", command)
    assert re.search(r"--find-links \S+/\.build\.\w+/wheels ", installs[0])
    assert "--force-reinstall --no-deps" in installs[1]
    # The wheels are made by a throwaway virtualenv, before the real one is touched.
    venvs = [c.split(" ", 1)[1] for c in log if c.startswith("venv ")]
    assert len(venvs) == 2 and re.fullmatch(rf"{prefix}/\.build\.\w+/venv", venvs[0])
    assert venvs[1] == f"{prefix}/venv"
    assert log.index(f"venv {venvs[1]}") > log.index(f"{RC} stop")
    assert sorted(p.name for p in prefix.iterdir()) == ["venv"]  # build dirs are removed


def test_pip_wheel_failure_leaves_the_service_running_and_the_venv_alone(tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path)
    fake_python_and_pip(tmp_path, env, wheel_fails=True)
    proc = run_install(tmp_path, env)
    assert proc.returncode == 1
    assert "pip wheel failed" in proc.stderr
    assert "No matching distribution found" in proc.stderr  # pip's own output is shown
    log = rc_calls(tmp_path)
    assert not [c for c in log if c.startswith((RC, "pip install"))]
    assert is_running(tmp_path)
    assert list((tmp_path / "opt").iterdir()) == []  # no venv, and the build dir is removed
    assert FAILED not in proc.stderr


def test_missing_constraints_file_stops_the_run_before_any_pip_or_stop(tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path)
    fake_python_and_pip(tmp_path, env, constraints=False)
    proc = run_install(tmp_path, env)
    assert proc.returncode == 1
    assert "constraints.txt is missing" in proc.stderr
    log = rc_calls(tmp_path)
    assert not [c for c in log if c.startswith((RC, "pip", "venv"))]
    assert is_running(tmp_path)


def test_installer_pins_every_pip_command_to_the_constraints_file() -> None:
    wheels = function_body("build_wheels")
    assert '-c "$SRC/constraints.txt"' in wheels
    install = function_body("install_app")
    commands = install.split('"$VENV/bin/pip" install')[1:]
    assert len(commands) == 2
    for command in commands:
        assert '-c "$SRC/constraints.txt"' in command


def test_deploy_doc_documents_the_upgrade_order_and_the_restart_after_a_failure() -> None:
    text = " ".join((ROOT / "docs" / "deploy.md").read_text().split())
    section = text[text.index("## Scripted install and upgrade") :]
    assert section.index("pip wheel") < section.index("Only then does it stop the service")
    assert "starts the service again" in section
    assert "rc-service lanscape-atlas status" in section


# ------------------------------------------- a virtualenv made by another Python version
#
# The real install_app against a virtualenv left by an earlier Python minor version: its
# python still runs, but its pip and packages belong to the old version.

PY_MINOR = f"{sys.version_info.major}.{sys.version_info.minor}"


def old_venv(tmp_path: Path, version: str, pip_works: bool = True) -> Path:
    venv = tmp_path / "opt" / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(
        f"home = /usr/bin\ninclude-system-site-packages = false\nversion = {version}\n"
    )
    python = venv / "bin" / "python"
    pip_check = "" if pip_works else '[ "$1 $2" != "-m pip" ] || exit 1\n'
    python.write_text(f"#!/bin/sh\n{pip_check}exit 0\n")
    python.chmod(0o755)
    (venv / "OLD").touch()
    return venv


@pytest.mark.parametrize(
    ("version", "pip_works", "rebuilt"),
    [
        ("3.1.0", True, True),  # another minor version: site-packages orphaned
        (f"{PY_MINOR}.0", False, True),  # same version, but pip is gone
        (f"{PY_MINOR}.99", True, False),  # a patch release: kept
    ],
    ids=["other-minor", "no-pip", "same-minor"],
)
def test_install_rebuilds_a_virtualenv_from_another_python(
    version: str, pip_works: bool, rebuilt: bool, tmp_path: Path
) -> None:
    env = stateful_rc_service(tmp_path)
    fake_python_and_pip(tmp_path, env)
    venv = old_venv(tmp_path, version, pip_works)
    shutil.copy(env["FAKE_PIP"], venv / "bin" / "pip")
    proc = install_into_existing_venv(tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    made = [c for c in rc_calls(tmp_path) if c == f"venv {venv}"]
    assert bool(made) == rebuilt
    assert (venv / "OLD").exists() != rebuilt
    assert ("rebuilding virtualenv" in proc.stdout) == rebuilt
    assert [c for c in rc_calls(tmp_path) if c.startswith("pip install")]


def install_into_existing_venv(
    tmp_path: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    prefix = tmp_path / "opt"
    return run_upgrade(
        tmp_path,
        env=env,
        real=("build_wheels", "install_app"),
        stub_extra={"checkout_code": "NEW_FULL=abc1234abc1234; NEW_COMMIT=abc1234"},
        overrides=(f"PREFIX='{prefix}'", f"VENV='{prefix}/venv'", f"STAMP='{prefix}/.stamp'"),
    )


def test_venv_check_compares_pyvenv_cfg_and_runs_pip() -> None:
    check = function_body("venv_matches_python")
    assert "pyvenv.cfg" in check
    assert '"$VENV/bin/python" -m pip --version' in check
    assert "venv_matches_python" in function_body("install_app")
    assert "venv_matches_python" in function_body("venv_ok")  # build_wheels' skip, too


# ------------------------------------------------------------------- a crashed service


def test_crashed_service_is_zapped_and_then_really_started(tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path, crashed=True)
    port = free_port()
    proc = run_upgrade(
        tmp_path,
        env=env,
        real=("start_service",),
        overrides=("BIND_HOST=127.0.0.1", f"BIND_PORT={port}"),
    )
    assert proc.returncode == 0, proc.stderr
    assert rc_calls(tmp_path) == [f"{RC} status", f"{RC} zap", f"{RC} status", f"{RC} start"]
    assert is_running(tmp_path)
    assert "has crashed" in proc.stderr


def test_start_without_the_zap_would_do_nothing(tmp_path: Path) -> None:
    # The fake models OpenRC: start on a crashed service is a no-op.
    env = stateful_rc_service(tmp_path, crashed=True)
    subprocess.run(["rc-service", RC, "start"], env=env, check=True)
    assert not is_running(tmp_path)


def test_crashed_service_is_started_again_after_a_failure(tmp_path: Path) -> None:
    proc = run_upgrade(
        tmp_path, env=stateful_rc_service(tmp_path, crashed=True), stub_extra=FAIL_INSTALL
    )
    assert proc.returncode == 1
    assert rc_calls(tmp_path) == [f"{RC} status", f"{RC} zap", f"{RC} start", f"{RC} status"]
    assert is_running(tmp_path)
    assert STARTED_AGAIN in proc.stderr


def test_dry_run_reports_a_crashed_service_without_zapping_it(tmp_path: Path) -> None:
    proc = run_upgrade(tmp_path, "--dry-run", env=stateful_rc_service(tmp_path, crashed=True))
    assert "(dry-run) would: rc-service lanscape-atlas zap" in proc.stdout
    assert rc_calls(tmp_path) == [f"{RC} status"]


# ------------------------------------------------------------------- REPO_URL changes

OLD_URL = "https://old.example/lanscape-atlas.git"


def git_checkout(tmp_path: Path, origin: str | None) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    (src / "README").write_text("x\n")
    subprocess.run([*git, "add", "README"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)
    if origin is not None:
        subprocess.run([*git, "remote", "add", "origin", origin], check=True)
    return src


def origin_of(src: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(src), "config", "--get", "remote.origin.url"],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


@pytest.mark.parametrize(
    "origin", [OLD_URL, BASE_ENV["REPO_URL"], None], ids=["old", "same", "none"]
)
def test_checkout_points_origin_at_repo_url(origin: str | None, tmp_path: Path) -> None:
    src = git_checkout(tmp_path, origin)
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        real=("checkout_code",),
        overrides=(f"SRC='{src}'", 'git_run() { echo "git_run $*"; }'),
    )
    assert proc.returncode == 0, proc.stderr
    assert origin_of(src) == BASE_ENV["REPO_URL"]
    assert "git_run -C" in proc.stdout and "fetch" in proc.stdout
    changed = "pointing origin at REPO_URL" in proc.stdout
    assert changed == (origin != BASE_ENV["REPO_URL"])
    assert OLD_URL not in proc.stdout + proc.stderr  # URLs can carry tokens


def test_dry_run_reports_a_changed_repo_url_without_changing_it(tmp_path: Path) -> None:
    src = git_checkout(tmp_path, OLD_URL)
    proc = run_upgrade(
        tmp_path,
        "--dry-run",
        env=stateful_rc_service(tmp_path),
        real=("checkout_code",),
        overrides=(f"SRC='{src}'",),
    )
    assert "(dry-run) would: point the checkout's origin at REPO_URL" in proc.stdout
    assert origin_of(src) == OLD_URL


# ------------------------------------------------------------------------- the lock


def run_locked(
    tmp_path: Path, *args: str, stub_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    held = '[ ! -d "$LOCK_DIR" ] || echo "LOCK HELD $(cat "$LOCK_DIR/pid") self=$$"'
    return run_upgrade(
        tmp_path,
        *args,
        env=stateful_rc_service(tmp_path),
        real=("acquire_lock",),
        stub_extra={"install_packages": held, **(stub_extra or {})},
        overrides=(f"LOCK_DIR='{tmp_path / 'setup.lock'}'",),
    )


def dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def test_lock_is_held_during_the_run_and_removed_after(tmp_path: Path) -> None:
    proc = run_locked(tmp_path)
    assert proc.returncode == 0, proc.stderr
    held = re.search(r"^LOCK HELD (\d+) self=(\d+)$", proc.stdout, re.M)
    assert held and held.group(1) == held.group(2)
    assert not (tmp_path / "setup.lock").exists()


def test_a_second_run_stops_while_the_first_holds_the_lock(tmp_path: Path) -> None:
    lock = tmp_path / "setup.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")  # a live process
    proc = run_locked(tmp_path)
    assert proc.returncode == 1
    assert f"another setup run (PID {os.getpid()}) is in progress" in proc.stderr
    assert "STEP install_packages" not in proc.stdout
    assert rc_calls(tmp_path) == []
    assert (lock / "pid").read_text() == f"{os.getpid()}\n"  # never removed by the loser


def test_a_stale_lock_is_taken_over(tmp_path: Path) -> None:
    lock = tmp_path / "setup.lock"
    lock.mkdir()
    pid = dead_pid()
    (lock / "pid").write_text(f"{pid}\n")
    proc = run_locked(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert f"removing the stale lock {lock} (PID {pid} is not running)" in proc.stderr
    assert "LOCK HELD" in proc.stdout
    assert not lock.exists()


@pytest.mark.parametrize("age_s", [0, 300])
def test_a_lock_without_a_pid_is_stale_only_when_old(age_s: int, tmp_path: Path) -> None:
    lock = tmp_path / "setup.lock"
    lock.mkdir()
    then = datetime.now().timestamp() - age_s
    os.utime(lock, (then, then))
    proc = run_locked(tmp_path)
    if age_s:
        assert proc.returncode == 0, proc.stderr
        assert "removing the stale lock" in proc.stderr
    else:
        assert proc.returncode == 1
        assert "another setup run is starting" in proc.stderr
        assert lock.exists()


def test_the_reexecuted_script_keeps_its_own_lock(tmp_path: Path) -> None:
    # exec keeps the PID: the lock the old script took is this run's own.
    take = 'mkdir "$LOCK_DIR"; echo $$ >"$LOCK_DIR/pid"'
    proc = run_locked(tmp_path, stub_extra={"check_config_early": take})
    assert proc.returncode == 0, proc.stderr
    assert "stale" not in proc.stderr and "LOCK HELD" in proc.stdout
    assert not (tmp_path / "setup.lock").exists()


def test_a_failed_run_restarts_the_service_and_releases_the_lock(tmp_path: Path) -> None:
    proc = run_locked(tmp_path, stub_extra=FAIL_INSTALL)
    assert proc.returncode == 1
    assert STARTED_AGAIN in proc.stderr
    assert not (tmp_path / "setup.lock").exists()


def test_dry_run_takes_no_lock_and_names_a_holder(tmp_path: Path) -> None:
    proc = run_locked(tmp_path, "--dry-run")
    assert "LOCK HELD" not in proc.stdout
    shutil.rmtree(tmp_path / "harness")
    lock = tmp_path / "setup.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    proc = run_locked(tmp_path, "--dry-run")
    assert f"another setup run (PID {os.getpid()}) is in progress" in proc.stderr
    assert (lock / "pid").exists()


def test_the_lock_is_taken_before_anything_is_installed() -> None:
    main = SCRIPT.read_text().split(MAIN_MARKER, 1)[1]
    assert main.index("acquire_lock") < main.index("install_packages")
    assert "LOCK_DIR=/run/$APP-setup.lock" in SCRIPT.read_text()
    assert "release_lock" in function_body("on_exit")


# ------------------------------------------------------------------- temporary files


def logging_mktemp(tmp_path: Path, env: dict[str, str], stub: bool = True) -> Path:
    """A mktemp first on PATH that logs its arguments; TMPDIR is a fresh directory."""
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env["TMPDIR"] = str(tmpdir)
    env["FAKE_MKTEMP_LOG"] = str(tmp_path / "mktemp.log")
    if not stub:
        return tmpdir
    real = shutil.which("mktemp")
    assert real
    fake = tmp_path / "fakebin" / "mktemp"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >>"$FAKE_MKTEMP_LOG"\nexec "{real}" "$@"\n')
    fake.chmod(0o755)
    if not env["PATH"].startswith(str(fake.parent)):
        env["PATH"] = f"{fake.parent}{os.pathsep}{env['PATH']}"
    return tmpdir


def mktemp_logging_script(tmp_path: Path) -> Path:
    """The script with a logging mktemp *function* defined first.

    A stub first on PATH is not enough: busybox ash (Alpine) runs its own mktemp applet
    without a PATH lookup. A shell function comes before applets and PATH in every shell.
    """
    harness = tmp_path / "logging" / "deploy" / "setup-alpine.sh"
    harness.parent.mkdir(parents=True)
    shutil.copy(ROOT / "config.example.toml", harness.parent.parent / "config.example.toml")
    shebang, rest = SCRIPT.read_text().split("\n", 1)
    log = 'mktemp() {\n\tprintf \'%s\\n\' "$*" >>"$FAKE_MKTEMP_LOG"\n\tcommand mktemp "$@"\n}\n'
    harness.write_text(f"{shebang}\n{log}{rest}")
    return harness


def mktemp_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "mktemp.log"
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("shell", SHELLS)
def test_checks_never_write_the_rendered_config_to_a_temp_file(
    shell: list[str], tmp_path: Path
) -> None:
    conf = hand_edited_conf(shell, tmp_path)
    env = fake_rc_service(tmp_path, stopped=False)
    tmpdir = logging_mktemp(tmp_path, env, stub=False)
    script = mktemp_logging_script(tmp_path)
    early = check_conf(shell, tmp_path, BASE_ENV, conf, env=env, script=script)
    assert early.returncode != 0 and "config.toml was edited by hand" in early.stderr
    env_file = str(write_env(tmp_path, BASE_ENV))
    dry = run(shell, "--env", env_file, "--dry-run", env=env, script=script)
    assert "dry-run" in dry.stdout
    # Only this run's own directory; the renders stayed in python's memory.
    assert mktemp_calls(tmp_path) == ["-d", "-d"]
    assert list(tmpdir.iterdir()) == []


def test_dry_run_still_says_whether_config_toml_would_change(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    same = write_conf(["sh"], tmp_path, BASE_ENV, conf, "--dry-run")
    assert "is unchanged" in same.stdout, same.stderr
    other = write_conf(["sh"], tmp_path, {**BASE_ENV, "BIND_PORT": "8721"}, conf, "--dry-run")
    assert "would back up and replace" in other.stdout, other.stderr
    assert os.listdir(conf.parent) == ["config.toml"]


@pytest.mark.parametrize("failing", [None, "install_app", "smoke_test"])
def test_every_temp_file_is_removed_on_exit(failing: str | None, tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path)
    tmpdir = logging_mktemp(tmp_path, env)
    extra = {failing: 'step "x"; : >"$RUN_TMP/scratch"; die "boom"'} if failing else {}
    proc = run_upgrade(tmp_path, env=env, stub_extra=extra)
    assert proc.returncode == (1 if failing else 0), proc.stderr
    assert list(tmpdir.iterdir()) == []


def test_write_config_failure_leaves_no_temp_file_next_to_config(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    proc = run_main(
        tmp_path,
        {**BASE_ENV, "BIND_PORT": "8721"},
        conf,
        {"write_config"},
        # Fail once the temp file is written, before it is renamed over config.toml.
        overrides=('mv() { case " $* " in *" $CONF_TMP "*) exit 1 ;; esac; command mv "$@"; }',),
    )
    assert proc.returncode != 0
    assert sorted(p.name for p in conf.parent.iterdir() if not BACKUP_RE.fullmatch(p.name)) == [
        "config.toml"
    ]


def test_scripts_temp_files_all_live_in_the_run_directory() -> None:
    text = SCRIPT.read_text()
    assert text.count("$(mktemp") == 4
    made = re.findall(r"^\s*(\w+)=\$\(mktemp\b", text, re.M)
    assert sorted(made) == ["BACKUP_TMP", "CONF_TMP", "RUN_TMP", "WORK_DIR"]
    exit_body = function_body("on_exit")
    for var in ("WORK_DIR", "RUN_TMP", "CONF_TMP", "BACKUP_TMP"):
        assert f'"${var}"' in exit_body


def test_reexec_removes_its_temp_directory_before_exec() -> None:
    body = function_body("reexec_if_updated")
    assert body.index('rm -rf "$RUN_TMP"') < body.index("exec sh")


# ----------------------------------------------------- smoke test: a run after this start

STARTED_AT = "2026-11-26T10:00:00Z"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


FAKE_DEVICES = [{"id": 1, "online": True}, {"id": 2, "online": False}, {"id": 3, "online": True}]
FAKE_PAGE = 2  # smaller than the smoke test's limit, so it has to follow next_offset


def fake_api(
    last_ok: str | None, token: str, healthz: int = 200, *, bare_devices: bool = False
) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":  # no token, like the real one
                self.send_response(healthz)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            if self.headers.get("Authorization") != f"Bearer {token}":
                self.send_response(401)
                self.end_headers()
                return
            if self.path.startswith("/api/v1/collectors"):
                body: object = [
                    {
                        "name": "arp_scan",
                        "last_ok": last_ok,
                        "last_error": None,
                        "consecutive_failures": 0,
                    }
                ]
            elif self.path.startswith("/api/v1/devices") and bare_devices:
                body = FAKE_DEVICES  # an older version: a bare list, no paging envelope
            elif self.path.startswith("/api/v1/devices"):
                query = parse_qs(urlsplit(self.path).query)
                offset = int(query.get("offset", ["0"])[0])
                limit = min(int(query.get("limit", ["1000"])[0]), FAKE_PAGE)
                items = FAKE_DEVICES[offset : offset + limit]
                more = offset + limit < len(FAKE_DEVICES)
                body = {
                    "items": items,
                    "total": len(FAKE_DEVICES),
                    "limit": limit,
                    "offset": offset,
                    "next_offset": offset + limit if more else None,
                }
            else:
                body = []
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1])


@pytest.mark.parametrize(
    ("last_ok", "running", "rc"),
    [
        ("2026-11-26T10:00:07Z", True, 0),  # a run after this start
        ("2026-11-26T09:59:59Z", True, 2),  # persisted from before the start
        (None, True, 2),
        ("2026-11-26T09:00:00Z", False, 2),
    ],
    ids=["fresh", "stale", "never", "stale-and-down"],
)
@pytest.mark.parametrize("bare", [False, True], ids=["paged", "bare-list"])
def test_smoke_test_needs_a_run_newer_than_this_start(
    last_ok: str | None, running: bool, rc: int, bare: bool, tmp_path: Path
) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, {**BASE_ENV, "API_TOKEN": TOKEN}, conf).returncode == 0
    server, port = fake_api(last_ok, TOKEN, bare_devices=bare)
    try:
        proc = run_upgrade(
            tmp_path,
            env=stateful_rc_service(tmp_path, running=running),
            real=("smoke_test",),
            # The real stop_service stops it; the stubbed start starts it again, or not.
            stub_extra={
                "start_service": 'STOPPED=0; rc-service "$APP" start' if running else "STOPPED=0"
            },
            overrides=(
                "BIND_HOST=127.0.0.1",
                f"BIND_PORT={port}",
                f"SVC_STARTED_AT={STARTED_AT}",
                "SMOKE_RUN_WAIT_S=0",
                f"LOG_FILE='{tmp_path / 'service.log'}'",
            ),
        )
    finally:
        server.shutdown()
        server.server_close()
    assert proc.returncode == rc, proc.stdout + proc.stderr
    assert "API is up" in proc.stdout
    # Every device is counted across pages (the API pages by next_offset since #40), and an
    # older version's bare list still works (a --restore runs this check against one).
    assert "devices: 3 (2 online)" in proc.stdout, proc.stdout
    if rc:
        assert f"no collector completed a run since the start ({STARTED_AT})" in proc.stdout
        if running:
            assert "rc-service reports lanscape-atlas running" in proc.stderr
        else:
            assert "lanscape-atlas is NOT running (rc-service status: stopped)" in proc.stderr
    assert TOKEN not in proc.stdout + proc.stderr


def test_smoke_test_fails_while_healthz_is_not_200(tmp_path: Path) -> None:
    """The API answers with its token, but /healthz says 503: the smoke test is not satisfied."""
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, {**BASE_ENV, "API_TOKEN": TOKEN}, conf).returncode == 0
    server, port = fake_api("2026-11-26T10:00:07Z", TOKEN, healthz=503)
    try:
        proc = run_upgrade(
            tmp_path,
            env=stateful_rc_service(tmp_path, running=True),
            real=("smoke_test",),
            stub_extra={"start_service": 'STOPPED=0; rc-service "$APP" start'},
            overrides=(
                "BIND_HOST=127.0.0.1",
                f"BIND_PORT={port}",
                f"SVC_STARTED_AT={STARTED_AT}",
                "SMOKE_RUN_WAIT_S=0",
                "SMOKE_API_WAIT_S=1",
                f"LOG_FILE='{tmp_path / 'service.log'}'",
            ),
        )
    finally:
        server.shutdown()
        server.server_close()
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "/healthz did not answer 200 within 1 s" in proc.stdout
    assert "API is up" not in proc.stdout


def test_start_records_the_time_before_starting() -> None:
    start = function_body("start_service")
    assert start.index("SVC_STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)") < start.index(
        'rc-service "$APP" start'
    )


# ----------------------------------------------------------- weekly update-oui job


def service_files_env(tmp_path: Path, crond: bool = True, crontab: str | None = None) -> dict:
    env = stateful_rc_service(tmp_path)
    rc_update = tmp_path / "fakebin" / "rc-update"
    listed_services = "lanscape-atlas" + (" crond" if crond else "")
    rc_update.write_text(
        "#!/bin/sh\n"
        f'[ "$1" != show ] || for s in {listed_services}; do echo " $s | default"; done\n'
    )
    rc_update.chmod(0o755)
    tab = tmp_path / "crontab"
    tab.write_text(
        crontab
        if crontab is not None
        else "0 3 * * 6 run-parts /etc/periodic/weekly\n0 2 * * * run-parts /etc/periodic/daily\n"
    )
    return env


def run_service_files(
    tmp_path: Path, env: dict, data: dict[str, str] = BASE_ENV, *args: str
) -> subprocess.CompletedProcess[str]:
    src = tmp_path / "src"
    for rel in ("deploy/openrc/lanscape-atlas", "deploy/logrotate/lanscape-atlas"):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, src / rel)
    etc = tmp_path / "etc"
    return run_main(
        tmp_path,
        data,
        conf_path(tmp_path),
        {"install_service_files"},
        *args,
        env=env,
        overrides=(
            f"SRC='{src}'",
            f"INIT_FILE='{etc}/init.d/lanscape-atlas'",
            f"LOGROTATE_FILE='{etc}/logrotate.d/lanscape-atlas'",
            f"PERIODIC_FILE='{etc}/periodic/weekly/lanscape-atlas-update-oui'",
            f"CRONTAB='{tmp_path / 'crontab'}'",
        ),
    )


def periodic(tmp_path: Path) -> Path:
    return tmp_path / "etc" / "periodic" / "weekly" / "lanscape-atlas-update-oui"


def test_weekly_update_oui_job_is_installed(tmp_path: Path) -> None:
    (tmp_path / "etc" / "init.d").mkdir(parents=True)
    env = service_files_env(tmp_path)
    proc = run_service_files(tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    job = periodic(tmp_path)
    assert stat.S_IMODE(job.stat().st_mode) == 0o755
    text = job.read_text()
    assert "cmd='/opt/lanscape-atlas/venv/bin/lanscape-atlas update-oui'" in text
    current = "/opt/lanscape-atlas/current/venv/bin/python -m lanscape_atlas update-oui"
    assert f"[ ! -e /opt/lanscape-atlas/current ] || cmd='{current}'" in text
    assert 'su -s /bin/sh lanscape -c "$cmd" >>/var/log/lanscape-atlas.log 2>&1' in text
    assert "UPDATE_OUI_WEEKLY=false" in text  # says how to opt out
    assert subprocess.run(["sh", "-n", str(job)]).returncode == 0
    assert "weekly update-oui will not run" not in proc.stderr


def test_weekly_job_rerun_is_up_to_date(tmp_path: Path) -> None:
    (tmp_path / "etc" / "init.d").mkdir(parents=True)
    env = service_files_env(tmp_path)
    assert run_service_files(tmp_path, env).returncode == 0
    shutil.rmtree(tmp_path / "harness")
    proc = run_service_files(tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    assert f"{periodic(tmp_path)} up to date" in proc.stdout


def test_update_oui_weekly_false_removes_the_job(tmp_path: Path) -> None:
    (tmp_path / "etc" / "init.d").mkdir(parents=True)
    env = service_files_env(tmp_path)
    assert run_service_files(tmp_path, env).returncode == 0
    assert periodic(tmp_path).exists()
    shutil.rmtree(tmp_path / "harness")
    proc = run_service_files(tmp_path, env, {**BASE_ENV, "UPDATE_OUI_WEEKLY": "false"})
    assert proc.returncode == 0, proc.stderr
    assert not periodic(tmp_path).exists()
    assert "UPDATE_OUI_WEEKLY=false" in proc.stdout


def test_existing_crontab_line_is_not_doubled(tmp_path: Path) -> None:
    (tmp_path / "etc" / "init.d").mkdir(parents=True)
    cmd = "/opt/lanscape-atlas/venv/bin/lanscape-atlas update-oui"
    line = f"17 4 * * 0 su -s /bin/sh lanscape -c '{cmd}'\n"
    env = service_files_env(tmp_path, crontab=line)
    proc = run_service_files(tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    assert not periodic(tmp_path).exists()
    assert "already in" in proc.stdout


def test_weekly_job_warns_when_crond_would_not_run_it(tmp_path: Path) -> None:
    (tmp_path / "etc" / "init.d").mkdir(parents=True)
    env = service_files_env(tmp_path, crond=False, crontab="")
    proc = run_service_files(tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    assert "crond is not in the default runlevel" in proc.stderr
    assert "does not run /etc/periodic/weekly" in proc.stderr


def test_dry_run_reports_the_weekly_job_without_writing(tmp_path: Path) -> None:
    env = service_files_env(tmp_path)
    proc = run_service_files(tmp_path, env, BASE_ENV, "--dry-run")
    assert "(dry-run) would: install " in proc.stdout
    assert "lanscape-atlas-update-oui" in proc.stdout
    assert not (tmp_path / "etc").exists()


def test_setup_env_example_documents_update_oui_weekly() -> None:
    text = (ROOT / "deploy" / "setup.env.example").read_text()
    assert re.search(r"^# UPDATE_OUI_WEEKLY=true$", text, re.M)


def test_deploy_doc_documents_the_installer_robustness() -> None:
    text = " ".join((ROOT / "docs" / "deploy.md").read_text().split())
    section = text[text.index("## Scripted install and upgrade") :]
    for needle in (
        "UPDATE_OUI_WEEKLY=false",
        "/etc/periodic/weekly/lanscape-atlas-update-oui",
        "/run/lanscape-atlas-setup.lock",
        "rc-service lanscape-atlas zap",
        "git remote set-url",
        "pyvenv.cfg",
    ):
        assert needle in section, needle


# ------------------------------------------- symbolic links in the service user's directory
#
# The service user owns the data directory and can put a link (or a hard link) anywhere
# in it. The script runs as root, so it must refuse to create, chown, chmod or write
# through one. The tests run as an ordinary user: SVC_USER and SVC_GROUP are the current
# user and group, so the chown the script does is one to the owner the file already has.

ME = pwd.getpwuid(os.getuid()).pw_name
MY_GROUP = grp.getgrgid(os.getgid()).gr_name
LINK_REFUSED = "it is a symbolic link. The "


def data_dirs_run(
    shell: list[str], tmp_path: Path, data_dir: Path, *args: str, overrides: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    """The real make_data_dirs (called by the stubbed ensure_user) against DATA_DIR."""
    return run_main(
        tmp_path,
        BASE_ENV,
        conf_path(tmp_path),
        set(),
        *args,
        stub_extra={"ensure_user": "make_data_dirs"},
        overrides=(
            f"DATA_DIR='{data_dir}'",
            f"SVC_USER='{ME}'",
            f"SVC_GROUP='{MY_GROUP}'",
            *overrides,
        ),
        shell=tuple(shell),
    )


def outside_dir(tmp_path: Path) -> Path:
    """A directory the script must not change (mode 0755, empty)."""
    target = tmp_path / "outside"
    target.mkdir()
    target.chmod(0o755)
    return target


@pytest.mark.parametrize("shell", SHELLS)
def test_data_dirs_are_created_with_their_modes(shell: list[str], tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    proc = data_dirs_run(shell, tmp_path, data)
    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert stat.S_IMODE((data / "floorplan").stat().st_mode) == 0o750
    data.chmod(0o755)
    (data / "floorplan").chmod(0o777)
    shutil.rmtree(tmp_path / "harness")
    assert data_dirs_run(shell, tmp_path, data).returncode == 0  # an existing one is fixed
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert stat.S_IMODE((data / "floorplan").stat().st_mode) == 0o750


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("which", ["floorplan", "data_dir"])
def test_a_linked_data_dir_is_refused(shell: list[str], which: str, tmp_path: Path) -> None:
    target = outside_dir(tmp_path)
    data = tmp_path / "var-lib"
    if which == "floorplan":
        data.mkdir()
        (data / "floorplan").symlink_to(target)
        link = data / "floorplan"
    else:
        data.symlink_to(target)
        link = data
    proc = data_dirs_run(shell, tmp_path, data)
    assert proc.returncode == 1
    assert f"refusing to create or chown {link}: {LINK_REFUSED}" in proc.stderr
    assert link.is_symlink()
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("shell", SHELLS)
def test_dry_run_reports_a_linked_floorplan_dir(shell: list[str], tmp_path: Path) -> None:
    target = outside_dir(tmp_path)
    data = tmp_path / "var-lib"
    data.mkdir()
    (data / "floorplan").symlink_to(target)
    proc = data_dirs_run(shell, tmp_path, data, "--dry-run")
    assert proc.returncode == 1
    assert f"PROBLEM: refusing to create or chown {data / 'floorplan'}" in proc.stderr


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_a_link_planted_after_the_check_is_not_followed(
    shell: list[str], kind: str, tmp_path: Path
) -> None:
    # refuse_link is switched off, as if the link appeared just after it looked.
    target = outside_dir(tmp_path)
    data = tmp_path / "var-lib"
    data.mkdir()
    if kind == "symlink":
        (data / "floorplan").symlink_to(target)
    else:
        (data / "floorplan").write_text("not a directory\n")
    proc = data_dirs_run(shell, tmp_path, data, overrides=("refuse_link() { :; }",))
    assert proc.returncode == 1
    assert f"ERROR: refusing to chown {data / 'floorplan'}" in proc.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("hook", ["--write-config", "--check-config"])
def test_a_linked_config_toml_is_refused(shell: list[str], hook: str, tmp_path: Path) -> None:
    target = tmp_path / "outside.toml"
    target.write_text("keep = true\n")
    target.chmod(0o644)
    conf = conf_path(tmp_path)
    conf.symlink_to(target)
    env_file = write_env(tmp_path, BASE_ENV)
    proc = run(shell, "--env", str(env_file), hook, str(conf))
    assert proc.returncode == 1
    assert f"refusing to read or replace {conf}: {LINK_REFUSED}" in proc.stderr
    assert conf.is_symlink()
    assert target.read_text() == "keep = true\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    dry = run(shell, "--env", str(env_file), hook, str(conf), "--dry-run")
    assert dry.returncode == 1
    assert f"PROBLEM: refusing to read or replace {conf}" in dry.stderr


def swapping_script(tmp_path: Path, pattern: str, how: str) -> Path:
    """The script with a mktemp *function* that replaces the temp file whose name matches
    PATTERN by a link to $SWAP_TARGET, as the service user could right after mktemp.

    A function, not a stub on PATH: busybox ash runs its mktemp and ln applets without
    a PATH lookup.
    """
    ln = "ln -s" if how == "symlink" else "ln"
    harness = tmp_path / "swapping" / "deploy" / "setup-alpine.sh"
    harness.parent.mkdir(parents=True)
    shutil.copy(ROOT / "config.example.toml", harness.parent.parent / "config.example.toml")
    shebang, rest = SCRIPT.read_text().split("\n", 1)
    swap = (
        "mktemp() {\n"
        '\t_made=$(command mktemp "$@") || return 1\n'
        f'\tcase $_made in */{pattern}*) rm -f "$_made"; {ln} "$SWAP_TARGET" "$_made" ;; esac\n'
        "\tprintf '%s\\n' \"$_made\"\n"
        "}\n"
    )
    harness.write_text(f"{shebang}\n{swap}{rest}")
    return harness


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("how", ["symlink", "hardlink"])
@pytest.mark.parametrize("which", [".config.", ".config-backup."])
def test_a_swapped_temp_file_is_not_written_through(
    shell: list[str], how: str, which: str, tmp_path: Path
) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(shell, tmp_path, BASE_ENV, conf).returncode == 0
    before = conf.read_bytes()
    target = tmp_path / "victim"
    target.write_text("victim\n")
    target.chmod(0o644)
    env = {**os.environ, "SWAP_TARGET": str(target)}
    script = swapping_script(tmp_path, which, how)
    env_file = write_env(tmp_path, {**BASE_ENV, "RETENTION_DAYS": "7"})  # a change: backup
    proc = run(shell, "--env", str(env_file), "--write-config", str(conf), env=env, script=script)
    assert proc.returncode == 1
    assert "ERROR: refusing to write" in proc.stderr or "ERROR: refusing to back up" in proc.stderr
    assert target.read_text() == "victim\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert conf.read_bytes() == before and not conf.is_symlink()
    assert backups(conf) == []
    left = [p.name for p in conf.parent.iterdir() if p.name.startswith(".config")]
    assert left == []  # the EXIT trap removed the swapped name (not its target)


BACKUP_STUBS = {"install_app": "CODE_INSTALLED=1; NEW_COMMIT=abc1234; OLD_COMMIT=0ld0000"}
COMMIT_A = "a1" * 20
COMMIT_B = "b2" * 20
PLAN = "ab" * 32 + ".png"


def service_user_overrides(data: Path) -> tuple[str, ...]:
    """The service user is this user, and `lanscape-atlas` is this checkout's own CLI."""
    return (
        f"DATA_DIR='{data}'",
        f"BACKUP_DIR='{data}/backups'",
        f"SVC_USER='{ME}'",
        f"SVC_GROUP='{MY_GROUP}'",
        'as_service_user() { echo "AS $SVC_USER" >&2; sh -c "$1"; }',
        "run_as_service_user() { as_service_user "
        f"\"LANSCAPE_DATA_DIR='{data}' '{sys.executable}' -m lanscape_atlas.cli $1\"; }}",
    )


def backup_run(
    shell: list[str],
    tmp_path: Path,
    data: Path,
    overrides: tuple[str, ...] = (),
    *args: str,
    stubs: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """The real backup_db, which runs the real `lanscape-atlas backup`."""
    return run_main(
        tmp_path,
        BASE_ENV,
        conf_path(tmp_path),
        {"backup_db"},
        *args,
        stub_extra=stubs or BACKUP_STUBS,
        overrides=(*service_user_overrides(data), *overrides),
        shell=tuple(shell),
    )


def make_db(data: Path) -> None:
    data.mkdir(exist_ok=True)
    con = sqlite3.connect(data / "atlas.db")
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (42)")
    con.commit()
    con.close()


def archive_members(archive: Path) -> dict[str, bytes]:
    with tarfile.open(archive) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}  # type: ignore[union-attr]


@pytest.mark.parametrize("shell", SHELLS)
def test_upgrade_backup_holds_the_database_and_floor_plans_named_after_the_commit(
    shell: list[str], tmp_path: Path
) -> None:
    data = tmp_path / "var-lib"
    make_db(data)
    (data / "floorplan").mkdir()
    (data / "floorplan" / PLAN).write_bytes(b"png bytes")
    stamp = tmp_path / "stamp"
    stamp.write_text(COMMIT_A + "\n")  # what the previous run recorded after its migration
    backups_dir = data / "backups"
    backups_dir.mkdir()
    for i in range(4):  # older upgrade backups: two of them go (3 kept with the new one)
        (backups_dir / f"atlas-backup-2020010{i}-000000-{COMMIT_B}.tar.gz").write_text("")
    mine = [
        backups_dir / "atlas-backup-20200105-000000.tar.gz",  # made by hand: never pruned
        backups_dir / "atlas-20200101-000000-aaaaaaa.db",  # made by an older script
    ]
    for f in mine:
        f.write_text("")
    proc = backup_run(shell, tmp_path, data, (f"STAMP='{stamp}'",))
    assert proc.returncode == 0, proc.stderr
    assert f"AS {ME}" in proc.stderr
    made = [p for p in backups_dir.iterdir() if p.name.endswith(f"-{COMMIT_A}.tar.gz")]
    assert len(made) == 1 and f"backed up to {made[0]}" in proc.stdout
    assert re.fullmatch(rf"atlas-backup-\d{{8}}-\d{{6}}-{COMMIT_A}\.tar\.gz", made[0].name)
    assert stat.S_IMODE(made[0].stat().st_mode) == 0o600
    members = archive_members(made[0])
    assert sorted(members) == sorted(["manifest.json", "atlas.db", f"floorplan/{PLAN}"])
    assert members[f"floorplan/{PLAN}"] == b"png bytes"
    snap = tmp_path / "snap.db"
    snap.write_bytes(members["atlas.db"])
    assert sqlite3.connect(snap).execute("SELECT x FROM t").fetchone() == (42,)
    assert sorted(p.name for p in backups_dir.iterdir()) == sorted(
        [
            made[0].name,
            f"atlas-backup-20200103-000000-{COMMIT_B}.tar.gz",
            f"atlas-backup-20200102-000000-{COMMIT_B}.tar.gz",
            *(f.name for f in mine),
        ]
    )


@pytest.mark.parametrize("shell", SHELLS)
def test_upgrade_backup_creates_its_directory_0700_and_says_unknown_without_a_commit(
    shell: list[str], tmp_path: Path
) -> None:
    data = tmp_path / "var-lib"
    make_db(data)
    proc = backup_run(shell, tmp_path, data, (f"STAMP='{tmp_path / 'no-stamp'}'",))
    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE((data / "backups").stat().st_mode) == 0o700
    assert [p.name for p in (data / "backups").iterdir()][0].endswith("-unknown.tar.gz")


def test_upgrade_backup_falls_back_to_the_checkout_head_before_this_run(tmp_path: Path) -> None:
    # No stamp file (an install from before it existed): the checkout's HEAD from before
    # the run, which checkout_code recorded as OLD_COMMIT, is the commit that was deployed.
    data = tmp_path / "var-lib"
    make_db(data)
    src = git_checkout(tmp_path, None)
    head = subprocess.run(
        ["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    stubs = {"install_app": f"CODE_INSTALLED=1; NEW_COMMIT=abc1234; OLD_COMMIT={head[:7]}"}
    proc = backup_run(
        ["sh"], tmp_path, data, (f"STAMP='{tmp_path / 'no-stamp'}'", f"SRC='{src}'"), stubs=stubs
    )
    assert proc.returncode == 0, proc.stderr
    assert [p.name for p in (data / "backups").iterdir()][0].endswith(f"-{head}.tar.gz")


def test_upgrade_backup_is_skipped_when_the_code_did_not_change(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    make_db(data)
    proc = backup_run(["sh"], tmp_path, data, ("NEED_INSTALL=0",))
    assert proc.returncode == 0, proc.stderr
    assert "code unchanged; no backup needed" in proc.stdout
    assert not (data / "backups").exists()


def test_upgrade_backup_dry_run_changes_nothing(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    make_db(data)
    proc = backup_run(["sh"], tmp_path, data, (), "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert f"(dry-run) would: {RC} backup (database and floor plans) to {data}/backups" in (
        proc.stdout
    )
    assert not (data / "backups").exists()


def test_upgrade_without_a_database_takes_no_backup(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    data.mkdir()
    proc = backup_run(["sh"], tmp_path, data)
    assert proc.returncode == 0, proc.stderr
    assert "no database yet" in proc.stdout and not (data / "backups").exists()


def test_a_failed_backup_stops_the_run_before_the_migration(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    make_db(data)
    proc = backup_run(["sh"], tmp_path, data, ("run_as_service_user() { return 1; }",))
    assert proc.returncode == 1
    assert "the backup (as " in proc.stderr and "nothing was migrated" in proc.stderr
    assert "STEP migrate_db" not in proc.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_a_linked_backup_dir_is_refused(shell: list[str], tmp_path: Path) -> None:
    target = outside_dir(tmp_path)
    data = tmp_path / "var-lib"
    make_db(data)
    (data / "backups").symlink_to(target)
    proc = backup_run(shell, tmp_path, data)
    assert proc.returncode == 1
    link = data / "backups"
    assert f"refusing to write database backups into {link}: {LINK_REFUSED}" in proc.stderr
    assert "AS " not in proc.stderr
    assert list(target.iterdir()) == []
    assert STARTED_AGAIN in proc.stderr or NOT_STARTED in proc.stderr  # the trap restarts it


def test_root_never_changes_ownership_by_name_in_the_data_dir() -> None:
    text = SCRIPT.read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"\bchown\s+[\"'$-]", code)  # only os.fchown, on an O_NOFOLLOW descriptor
    assert not re.search(r"install -d[^\n]*-o ", code)
    assert "cp -p" not in code
    backup = function_body("backup_db")
    assert "as_service_user" in backup and "chmod 0600" not in backup


def test_deploy_doc_documents_the_symlink_rules_and_the_capabilities() -> None:
    text = " ".join((ROOT / "docs" / "deploy.md").read_text().split())
    section = text[text.index("## Installer and service-account hardening") :]
    for needle in ("symbolic link", "file capabilities", "not tested as root", "unprivileged LXC"):
        assert needle in section, needle


# ------------------------------------------------------------------ --restore (rollback)
#
# The real select_backup, check_restore and restore_data, with the real `lanscape-atlas
# backup` and `restore` (this checkout's CLI, run by "the service user" = this user), and
# the rest of the sequence stubbed or faked as above.


def make_archive(data: Path, name: str, version: int | None = None) -> Path:
    """A real backup archive of the data directory, as `lanscape-atlas backup` writes it."""
    settings = load_settings(env={"LANSCAPE_DATA_DIR": str(data)})
    if version is not None:
        con = sqlite3.connect(data / "atlas.db")
        con.execute(f"PRAGMA user_version = {version}")
        con.commit()
        con.close()
    return create_backup(settings, data / "backups" / name, keep=0)


def restore_main(
    tmp_path: Path,
    data: Path,
    *args: str,
    real: tuple[str, ...] = ("select_backup",),
    stub_extra: dict[str, str] | None = None,
    overrides: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return run_upgrade(
        tmp_path,
        "--restore",
        *args,
        env=env or stateful_rc_service(tmp_path),
        real=real,
        stub_extra={"checkout_code": 'echo "REF=$REF"', **(stub_extra or {})},
        overrides=(*service_user_overrides(data), f"VENV='{fake_venv(tmp_path)}'", *overrides),
    )


def two_archives(tmp_path: Path) -> tuple[Path, Path, Path]:
    data = tmp_path / "var-lib"
    make_db(data)
    (data / "backups").mkdir()
    old = make_archive(data, f"atlas-backup-20261101-000000-{COMMIT_A}.tar.gz")
    new = make_archive(data, f"atlas-backup-20261102-000000-{COMMIT_B}.tar.gz")
    return data, old, new


def test_restore_defaults_to_the_newest_upgrade_backup_and_its_commit(tmp_path: Path) -> None:
    data, _, new = two_archives(tmp_path)
    make_archive(data, "atlas-backup-20261103-000000.tar.gz")  # newer, made by hand: no commit
    proc = restore_main(tmp_path, data)
    assert proc.returncode == 0, proc.stderr
    assert f"backup: {new}" in proc.stdout
    assert f"REF={COMMIT_B}" in proc.stdout
    assert "deploying the commit it was made from" in proc.stdout


def test_restore_takes_a_name_in_the_backup_directory_or_a_path(tmp_path: Path) -> None:
    data, old, _ = two_archives(tmp_path)
    proc = restore_main(tmp_path, data, old.name)
    assert proc.returncode == 0, proc.stderr
    assert f"backup: {old}" in proc.stdout and f"REF={COMMIT_A}" in proc.stdout
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.copy(old, elsewhere / old.name)
    proc = restore_main(tmp_path, data, str(elsewhere / old.name))
    assert proc.returncode == 0, proc.stderr
    assert f"backup: {elsewhere / old.name}" in proc.stdout and f"REF={COMMIT_A}" in proc.stdout


def test_restore_option_without_a_file_may_be_followed_by_another_option(tmp_path: Path) -> None:
    data, _, new = two_archives(tmp_path)
    proc = restore_main(tmp_path, data, "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert f"backup: {new}" in proc.stdout


def test_restore_ref_replaces_the_commit_in_the_name(tmp_path: Path) -> None:
    data, old, _ = two_archives(tmp_path)
    proc = restore_main(tmp_path, data, old.name, "--ref", "v0.9.0")
    assert proc.returncode == 0, proc.stderr
    assert "REF=v0.9.0" in proc.stdout and "deploying v0.9.0 (--ref)" in proc.stdout


def test_restore_of_an_archive_without_a_commit_needs_ref(tmp_path: Path) -> None:
    data, _, _ = two_archives(tmp_path)
    plain = make_archive(data, "atlas-backup-20261103-000000.tar.gz")
    proc = restore_main(tmp_path, data, plain.name)
    assert proc.returncode == 1
    assert "has no commit" in proc.stderr and "--ref REF" in proc.stderr
    assert "STEP checkout_code" not in proc.stdout and "STEP stop_service" not in proc.stdout
    assert is_running(tmp_path)
    proc = restore_main(tmp_path, data, plain.name, "--ref", COMMIT_A)
    assert proc.returncode == 0, proc.stderr
    assert f"REF={COMMIT_A}" in proc.stdout


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("atlas-backup-nothing.tar.gz", "is not a readable file"),
        ("it's.tar.gz", "single quote"),
    ],
)
def test_restore_refuses_a_missing_file_or_a_quote_in_the_path(
    name: str, message: str, tmp_path: Path
) -> None:
    data, _, _ = two_archives(tmp_path)
    proc = restore_main(tmp_path, data, name)
    assert proc.returncode == 1 and message in proc.stderr
    assert "STEP checkout_code" not in proc.stdout


def test_restore_without_any_upgrade_backup_says_how_to_name_one(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    make_db(data)
    make_archive(data, "atlas-backup-20261103-000000.tar.gz")  # no commit in the name
    proc = restore_main(tmp_path, data)
    assert proc.returncode == 1
    assert f"no backup from an upgrade in {data}/backups" in proc.stderr
    assert "--restore FILE [--ref REF]" in proc.stderr
    assert "STEP stop_service" not in proc.stdout


def test_restore_dry_run_reports_and_changes_nothing(tmp_path: Path) -> None:
    data, _, new = two_archives(tmp_path)
    before = (data / "atlas.db").read_bytes()
    proc = restore_main(tmp_path, data, "--dry-run", real=("select_backup", "restore_data"))
    assert proc.returncode == 0, proc.stderr
    assert f"(dry-run) would: {RC} restore {new} (as {ME})" in proc.stdout
    assert (data / "atlas.db").read_bytes() == before
    assert not list(data.glob("replaced-*"))
    assert rc_calls(tmp_path) == [f"{RC} status"]  # stop_service only looks, on a dry run


def test_restore_dry_run_with_no_backup_is_a_problem_not_a_stop(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    data.mkdir()
    proc = restore_main(tmp_path, data, "--dry-run")
    assert proc.returncode == 1
    assert "PROBLEM: no backup from an upgrade" in proc.stderr
    assert "STEP checkout_code" in proc.stdout  # a dry run carries on and reports the rest


def test_restore_puts_the_backup_data_back_and_keeps_what_it_replaced(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    make_db(data)
    (data / "floorplan").mkdir()
    (data / "floorplan" / PLAN).write_bytes(b"old plan")
    (data / "backups").mkdir()
    make_archive(data, f"atlas-backup-20261101-000000-{COMMIT_A}.tar.gz")
    # The upgrade that followed: a newer layout and a different plan.
    con = sqlite3.connect(data / "atlas.db")
    con.execute("UPDATE t SET x = 43")
    con.execute("PRAGMA user_version = 99")
    con.commit()
    con.close()
    (data / "floorplan" / PLAN).write_bytes(b"new plan")
    proc = restore_main(tmp_path, data, real=("select_backup", "restore_data", "stop_service"))
    assert proc.returncode == 0, proc.stderr
    con = sqlite3.connect(data / "atlas.db")
    assert con.execute("SELECT x FROM t").fetchone() == (42,)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 0
    con.close()
    assert (data / "floorplan" / PLAN).read_bytes() == b"old plan"
    (replaced,) = data.glob("replaced-*")
    assert (replaced / "floorplan" / PLAN).read_bytes() == b"new plan"
    assert sqlite3.connect(replaced / "atlas.db").execute("SELECT x FROM t").fetchone() == (43,)
    assert f"{RC} stop" in rc_calls(tmp_path)
    assert f"the previous data was kept in {replaced}" in proc.stdout
    assert f"floor plan dir {data}/floorplan (0750, {ME})" in proc.stdout  # as at install
    assert stat.S_IMODE((data / "floorplan").stat().st_mode) == 0o750
    assert f"restored {data / 'backups'}" in proc.stdout
    assert "set REF=" in proc.stdout and "replaced-*" in proc.stdout  # the way forward again


def test_restore_runs_before_the_older_code_is_installed(tmp_path: Path) -> None:
    data, _, _ = two_archives(tmp_path)
    proc = restore_main(
        tmp_path,
        data,
        real=("select_backup", "restore_data", "stop_service"),
        stub_extra={"install_app": 'echo "STEP install_app"; echo "restored=$DATA_RESTORED"'},
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.index("restored ") < proc.stdout.index("STEP install_app")
    assert "restored=1" in proc.stdout


def test_failed_run_after_the_restore_says_the_data_was_already_restored(tmp_path: Path) -> None:
    data, _, new = two_archives(tmp_path)
    proc = restore_main(
        tmp_path,
        data,
        real=("select_backup", "restore_data", "stop_service"),
        stub_extra=FAIL_INSTALL,
    )
    assert proc.returncode == 1
    assert f"the data had already been restored from {new}" in proc.stderr
    assert "replaced-*" in proc.stderr
    assert STARTED_AGAIN in proc.stderr or NOT_STARTED in proc.stderr
    assert list(data.glob("replaced-*"))  # nothing was thrown away


def test_restore_of_a_damaged_archive_changes_nothing(tmp_path: Path) -> None:
    data, _, new = two_archives(tmp_path)
    new.write_bytes(b"not an archive")
    before = (data / "atlas.db").read_bytes()
    proc = restore_main(
        tmp_path, data, new.name, "--ref", COMMIT_A, real=("select_backup", "restore_data")
    )
    assert proc.returncode == 1
    assert "is not a readable backup archive" in proc.stderr
    assert (data / "atlas.db").read_bytes() == before
    assert not list(data.glob("replaced-*"))
    assert "STEP install_app" not in proc.stdout


def test_restore_without_an_installed_app_says_so(tmp_path: Path) -> None:
    data, _, _ = two_archives(tmp_path)
    proc = restore_main(
        tmp_path,
        data,
        real=("select_backup", "restore_data", "stop_service"),
        overrides=(f"VENV='{tmp_path / 'no-venv'}'", "run_as_service_user() { return 1; }"),
    )
    assert proc.returncode == 1
    assert "to restore with; run this script without --restore first" in proc.stderr


def test_restore_never_takes_a_new_backup_or_renders_config(tmp_path: Path) -> None:
    data, _, _ = two_archives(tmp_path)
    before = sorted(p.name for p in (data / "backups").iterdir())
    proc = restore_main(
        tmp_path,
        data,
        real=("select_backup", "backup_db", "write_config"),
        overrides=(
            'update_config() { echo "UPDATE_CONFIG"; }',
            f"VENV='{fake_venv(tmp_path)}'",
        ),
    )
    assert proc.returncode == 0, proc.stderr
    assert "Database backup" not in proc.stdout
    assert sorted(p.name for p in (data / "backups").iterdir()) == before
    assert "config.toml is left as it is" in proc.stdout
    assert "UPDATE_CONFIG" not in proc.stdout
    assert "app loads it: bind 127.0.0.1:8720" in proc.stdout  # still checked: by the old code


def fake_venv(tmp_path: Path) -> Path:
    """A virtualenv whose python is the test interpreter (the config check runs it)."""
    venv = tmp_path / "fake-venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    python = venv / "bin" / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    app = venv / "bin" / RC
    app.write_text("#!/bin/sh\n")  # only has to exist: the tests run this checkout's CLI instead
    app.chmod(0o755)
    return venv


def test_an_upgrade_still_renders_config(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    data.mkdir()
    proc = run_upgrade(
        tmp_path,
        env=stateful_rc_service(tmp_path),
        real=("write_config",),
        overrides=(
            *service_user_overrides(data),
            'update_config() { echo "UPDATE_CONFIG"; }',
            f"VENV='{fake_venv(tmp_path)}'",
        ),
    )
    assert proc.returncode == 0, proc.stderr
    assert "UPDATE_CONFIG" in proc.stdout and "left as it is" not in proc.stdout


def test_config_check_script_copes_with_an_older_settings_class(tmp_path: Path) -> None:
    body = function_body("app_loads")
    assert 'getattr(s, "observation_retention_days"' in body


# Archive schema against the commit's SCHEMA_VERSION, before the service is stopped.


def check_restore_run(
    tmp_path: Path, version: int, db_py: str | None
) -> subprocess.CompletedProcess[str]:
    data = tmp_path / "var-lib"
    make_db(data)
    (data / "backups").mkdir()
    archive = make_archive(data, f"atlas-backup-20261101-000000-{COMMIT_A}.tar.gz", version)
    src = tmp_path / "no-src"
    if db_py is not None:
        (src / "src" / "lanscape_atlas" / "store").mkdir(parents=True)
        (src / "src" / "lanscape_atlas" / "store" / "db.py").write_text(db_py)
    return restore_main(
        tmp_path,
        data,
        str(archive),
        real=("check_restore",),
        stub_extra={"checkout_code": "NEW_COMMIT=abc1234"},
        overrides=(f"RESTORE_FILE='{archive}'",),
    )


def test_restore_stops_before_the_service_when_the_code_is_older_than_the_backup(
    tmp_path: Path,
) -> None:
    proc = check_restore_run(tmp_path, 9, "SCHEMA_VERSION = 7\n")
    assert proc.returncode == 1
    assert "schema version 9, but abc1234 supports only 7" in proc.stderr
    assert "--ref" in proc.stderr and "nothing was changed" in proc.stderr
    assert "STEP stop_service" not in proc.stdout
    assert is_running(tmp_path)


@pytest.mark.parametrize(("version", "text"), [(9, "up to 9"), (6, "up to 9")])
def test_restore_goes_ahead_when_the_code_supports_the_backup(
    version: int, text: str, tmp_path: Path
) -> None:
    proc = check_restore_run(tmp_path, version, "SCHEMA_VERSION = 9\n")
    assert proc.returncode == 0, proc.stderr
    assert f"the backup has schema version {version}; abc1234 supports {text}" in proc.stdout


def test_restore_without_a_readable_schema_version_in_the_code_goes_ahead(tmp_path: Path) -> None:
    proc = check_restore_run(tmp_path, 9, None)
    assert proc.returncode == 0, proc.stderr
    assert "could not be read, so it is not compared" in proc.stdout


def test_restore_check_rejects_a_file_that_is_not_a_backup(tmp_path: Path) -> None:
    data = tmp_path / "var-lib"
    data.mkdir()
    bad = data / "bad.tar.gz"
    bad.write_bytes(b"nope")
    proc = restore_main(
        tmp_path,
        data,
        real=("check_restore",),
        stub_extra={"checkout_code": "NEW_COMMIT=abc1234"},
        overrides=(f"RESTORE_FILE='{bad}'",),
    )
    assert proc.returncode == 1 and "is not a readable lanscape-atlas backup" in proc.stderr


# The older commit's own script and (maybe) no constraints.txt.


def test_restore_carries_on_with_this_script_not_the_older_commits(tmp_path: Path) -> None:
    older = tmp_path / "no-src" / "deploy" / "setup-alpine.sh"
    older.parent.mkdir(parents=True)
    older.write_text('#!/bin/sh\necho "OLD SCRIPT $*"\n')
    data, _, _ = two_archives(tmp_path)
    proc = restore_main(tmp_path, data, real=("select_backup", "reexec_if_updated"))
    assert proc.returncode == 0, proc.stderr
    assert "OLD SCRIPT" not in proc.stdout and "STEP check_config_after_checkout" in proc.stdout
    # The same checkout in an upgrade does hand over to it.
    proc = run_upgrade(tmp_path, env=stateful_rc_service(tmp_path), real=("reexec_if_updated",))
    assert "OLD SCRIPT --env " in proc.stdout


def run_restore_install(
    tmp_path: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    prefix = tmp_path / "opt"
    prefix.mkdir()
    return run_upgrade(
        tmp_path,
        *args,
        env=env,
        real=("build_wheels", "install_app"),
        stub_extra={"checkout_code": "NEW_FULL=abc1234abc1234; NEW_COMMIT=abc1234"},
        overrides=(f"PREFIX='{prefix}'", f"VENV='{prefix}/venv'", f"STAMP='{prefix}/.stamp'"),
    )


def test_restore_to_a_commit_without_constraints_installs_unpinned_and_says_so(
    tmp_path: Path,
) -> None:
    env = stateful_rc_service(tmp_path)
    fake_python_and_pip(tmp_path, env, constraints=False)
    proc = run_restore_install(tmp_path, env, "--restore")
    assert proc.returncode == 0, proc.stderr
    assert "has no constraints.txt (it is older than the pinned dependencies)" in proc.stderr
    assert "unpinned" in proc.stderr
    log = rc_calls(tmp_path)
    pips = [c for c in log if c.startswith("pip ")]
    assert [c.split()[1] for c in pips] == ["wheel", "install", "install"]
    for command in pips:
        assert " -c " not in command and "constraints" not in command
        assert "--upgrade" not in command
    wheel = next(c for c in log if c.startswith("pip wheel"))
    assert "--prefer-binary --wheel-dir " in wheel  # nothing is left in the gap


def test_restore_to_a_commit_with_constraints_still_pins(tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path)
    fake_python_and_pip(tmp_path, env)
    proc = run_restore_install(tmp_path, env, "--restore")
    assert proc.returncode == 0, proc.stderr
    assert "no constraints.txt" not in proc.stderr
    pins = f"-c {tmp_path / 'no-src' / 'constraints.txt'} "
    assert all(pins in c for c in rc_calls(tmp_path) if c.startswith("pip "))


def test_an_upgrade_without_constraints_still_refuses(tmp_path: Path) -> None:
    env = stateful_rc_service(tmp_path)
    fake_python_and_pip(tmp_path, env, constraints=False)
    proc = run_restore_install(tmp_path, env)
    assert proc.returncode == 1 and "constraints.txt is missing" in proc.stderr


def test_main_sequence_runs_the_restore_steps_in_the_right_places() -> None:
    main = SCRIPT.read_text().split(MAIN_MARKER, 1)[1]
    calls = [line.strip() for line in main.splitlines() if re.fullmatch(r"[a-z_]+", line.strip())]
    assert calls.index("select_backup") < calls.index("checkout_code")  # it names the commit
    assert calls.index("check_restore") < calls.index("stop_service")  # before anything stops
    assert calls.index("stop_service") < calls.index("restore_data") < calls.index("install_app")
    assert calls.index("install_app") < calls.index("backup_db") < calls.index("migrate_db")


def test_help_documents_restore() -> None:
    proc = run(["sh"], "--help")
    assert "--restore [FILE]" in proc.stdout and "--ref" in proc.stdout


def test_deploy_doc_documents_upgrade_and_rollback() -> None:
    text = " ".join((ROOT / "docs" / "deploy.md").read_text().split())
    section = text[text.index("## Upgrade and rollback") :]
    section = section[: section.index("## Installer and service-account hardening")]
    for needle in (
        "setup-alpine.sh --restore",
        "--restore FILE",
        "--ref",
        "atlas-backup-",
        "replaced-",
        "schema",
        "constraints.txt",
        "config.toml",
        "deploy/rehearse-upgrade.sh",
        "Still unproven",
    ):
        assert needle in section, needle


def test_weekly_job_runs_the_release_once_there_is_one(tmp_path: Path) -> None:
    """After ha-deploy adopts the app the job follows /opt/lanscape-atlas/current."""
    (tmp_path / "etc" / "init.d").mkdir(parents=True)
    assert run_service_files(tmp_path, service_files_env(tmp_path)).returncode == 0
    prefix, log = tmp_path / "opt", tmp_path / "job.log"
    text = periodic(tmp_path).read_text()
    text = text.replace("/opt/lanscape-atlas", str(prefix)).replace(
        "/var/log/lanscape-atlas.log", str(log)
    )
    text = text.replace("su -s /bin/sh lanscape -c", "echo")
    job = tmp_path / "job.sh"
    job.write_text(text)
    prefix.mkdir()
    assert subprocess.run(["sh", str(job)]).returncode == 0
    assert log.read_text() == f"{prefix}/venv/bin/lanscape-atlas update-oui\n"
    (prefix / "releases" / "a").mkdir(parents=True)
    (prefix / "current").symlink_to("releases/a")
    log.unlink()
    assert subprocess.run(["sh", str(job)]).returncode == 0
    assert log.read_text() == f"{prefix}/current/venv/bin/python -m lanscape_atlas update-oui\n"


# ------------------------------------------------- release mode (ha-deploy adopted the app)
#
# Once /opt/lanscape-atlas/current exists, ha-deploy owns the code, the init script and the
# restarts on deploys; the installer keeps packages, the user, config.toml, log rotation, the
# weekly job and the runlevel. deploy/rehearse.sh (the CI `release` job) runs it for real.

SHA_A = "a" * 40
MIGRATION = "the migration (the app migrates when it starts)"
# The steps that step aside in release mode (each runs for real in the test below).
RELEASE_SKIPS = (
    "ensure_repo_access",
    "checkout_code",
    "reexec_if_updated",
    "check_config_after_checkout",
    "build_wheels",
    "stop_service",
    "install_app",
    "backup_db",
    "migrate_db",
    "start_service",
    "smoke_test",
)


def release_prefix(tmp_path: Path) -> Path:
    """/opt/lanscape-atlas as ha-deploy leaves it: releases/<sha> and current pointing at it."""
    prefix = tmp_path / "opt"
    rel = prefix / "releases" / SHA_A
    (rel / "deploy" / "logrotate").mkdir(parents=True)
    shutil.copy(ROOT / "config.example.toml", rel / "config.example.toml")
    shutil.copy(ROOT / "deploy" / "logrotate" / "lanscape-atlas", rel / "deploy" / "logrotate")
    (prefix / "current").symlink_to(f"releases/{SHA_A}")
    return prefix


def release_overrides(prefix: Path) -> tuple[str, ...]:
    return (f"PREFIX='{prefix}'", f"VENV='{prefix}/venv'", f"STAMP='{prefix}/.stamp'")


def test_release_mode_steps_aside_for_the_code(tmp_path: Path) -> None:
    prefix = release_prefix(tmp_path)
    before = sorted(str(p) for p in prefix.rglob("*"))
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    proc = run_main(
        tmp_path,
        BASE_ENV,
        conf,
        set(RELEASE_SKIPS),
        env=stateful_rc_service(tmp_path),
        overrides=release_overrides(prefix),
    )
    assert proc.returncode == 0, proc.stderr
    ran = re.findall(r"^STEP (\w+)$", proc.stdout, re.M)
    assert ran == [s for s in STEPS if s not in RELEASE_SKIPS]
    assert rc_calls(tmp_path) == []  # nothing stopped, started or restarted
    for what in ("the checkout", "building the code", "installing the code", MIGRATION):
        assert f"{what}: ha-deploy's release mode ({prefix}/current), skipped" in proc.stdout
    assert "config.toml unchanged; ha-deploy restarts it on a deploy" in proc.stdout
    assert "not restarted, so not tested" in proc.stdout
    assert sorted(str(p) for p in prefix.rglob("*")) == before  # no venv, stamp or checkout


@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
def test_release_mode_restarts_only_for_a_changed_config(tmp_path: Path, running: bool) -> None:
    prefix = release_prefix(tmp_path)
    proc = run_main(
        tmp_path,
        BASE_ENV,
        conf_path(tmp_path),
        {"start_service"},
        stub_extra={"write_config": "CONF_CHANGED=1"},
        env=stateful_rc_service(tmp_path, running=running),
        overrides=release_overrides(prefix),
    )
    assert proc.returncode == 0, proc.stderr
    if running:
        assert rc_calls(tmp_path) == [f"{RC} status", f"{RC} restart"]
        assert "config.toml changed" in proc.stdout
    else:
        assert rc_calls(tmp_path) == [f"{RC} status"]
        assert "reads it when it next starts" in proc.stdout


@pytest.mark.parametrize(
    ("args", "needle"),
    [
        (("--restore",), "ha-deploy rolls back a failed deploy itself"),
        (("--ref", "main"), "ha-deploy deploys every green merge to main"),
    ],
    ids=["restore", "ref"],
)
def test_release_mode_refuses_restore_and_ref(
    tmp_path: Path, args: tuple[str, ...], needle: str
) -> None:
    proc = run_main(
        tmp_path,
        BASE_ENV,
        conf_path(tmp_path),
        {"preflight"},
        "--dry-run",
        *args,
        overrides=release_overrides(release_prefix(tmp_path)),
    )
    assert proc.returncode == 1
    assert f"PROBLEM: --{args[0][2:]}: {needle}" in proc.stderr
    assert "the app is deployed by ha-deploy" in proc.stdout


def test_release_mode_leaves_the_init_script_to_ha_deploy(tmp_path: Path) -> None:
    prefix = release_prefix(tmp_path)
    etc = tmp_path / "etc"
    (etc / "init.d").mkdir(parents=True)
    init = etc / "init.d" / "lanscape-atlas"
    init.write_text("#!/sbin/openrc-run\n# installed by ha-deploy\n")
    proc = run_main(
        tmp_path,
        BASE_ENV,
        conf_path(tmp_path),
        {"install_service_files"},
        env=service_files_env(tmp_path),
        overrides=(
            *release_overrides(prefix),
            f"SRC='{tmp_path / 'stale-src'}'",
            f"INIT_FILE='{init}'",
            f"LOGROTATE_FILE='{etc}/logrotate.d/lanscape-atlas'",
            f"PERIODIC_FILE='{etc}/periodic/weekly/lanscape-atlas-update-oui'",
            f"CRONTAB='{tmp_path / 'crontab'}'",
        ),
    )
    assert proc.returncode == 0, proc.stderr
    assert init.read_text() == "#!/sbin/openrc-run\n# installed by ha-deploy\n"
    logrotate = (etc / "logrotate.d" / "lanscape-atlas").read_text()
    assert logrotate == (ROOT / "deploy" / "logrotate" / "lanscape-atlas").read_text()
    assert periodic(tmp_path).exists()


def test_release_mode_runs_the_release_python() -> None:
    run_as = function_body("run_as_service_user")
    assert "'$(app_python)' -m lanscape_atlas $1" in run_as  # never the release's console script
    assert '"$PREFIX/current/venv/bin/python"' in function_body("app_python")
    assert 'app_loads "$(app_python)"' in function_body("write_config")
    assert "'$1' -I '$check_py'" in function_body("app_loads")
    assert '"$PREFIX/current/config.example.toml"' in function_body("config_example")


# ------------------------------------------------------------------ overrides.toml
#
# /etc/lanscape-atlas/overrides.toml holds the settings that have no setup.env key.
# ``--overrides FILE`` (internal) reads FILE instead; the stubbed main sequence sets
# OVERRIDES_FILE. The owner must be the user running the script, which is root on a host.

LEAK = "leak-me-918273"  # stands for a value: it must never be printed
ASUS_CRON_NOTE = "ASUSROUTER_INTERVAL_S is not used"
OVERRIDES = """\
presence_grace_min = 20
history_retention_days = 0

[bluetooth]
flush_s = 45

[notify]
hold_min = 7
timeout_s = 2.5

[hubitat]
retention_days = 9

[collectors.mdns]
enabled = false
timeout_s = 25
"""


def write_overrides(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "overrides.toml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def render_with(
    shell: list[str], tmp_path: Path, text: str | None, data: dict[str, str] = BASE_ENV
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "config.toml"
    path = tmp_path / "overrides.toml" if text is None else write_overrides(tmp_path, text)
    env_file = str(write_env(tmp_path, {"API_TOKEN": TOKEN, **data}))
    return run(shell, "--env", env_file, "--overrides", str(path), "--render-config", str(out)), out


def setup_env_keys() -> dict[str, str]:
    """SETUP_ENV_KEYS, read out of the script."""
    match = re.search(r"^SETUP_ENV_KEYS = (\{.*?^\})$", SCRIPT.read_text(), re.M | re.S)
    assert match is not None
    keys = ast.literal_eval(match.group(1))
    assert isinstance(keys, dict)
    return keys


def dotted(table: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in table.items():
        if isinstance(value, dict):
            out.update(dotted(value, f"{prefix}{key}."))
        else:
            out[f"{prefix}{key}"] = value
    return out


def example_settings() -> dict[str, Any]:
    """Every setting in config.example.toml, the commented-out ones included."""
    lines = []
    for line in (ROOT / "config.example.toml").read_text(encoding="utf-8").splitlines():
        bare = re.sub(r"^#\s*", "", line)
        try:
            tomllib.loads(bare)
        except tomllib.TOMLDecodeError:
            continue  # prose
        lines.append(bare)
    return dotted(tomllib.loads("\n".join(lines)))


def as_toml(settings: dict[str, Any]) -> str:
    # Dotted keys, so no table headers are needed; JSON writes these types as TOML does.
    return "".join(f"{key} = {json.dumps(value)}\n" for key, value in settings.items())


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("on", [False, True], ids=["tables-off", "tables-on"])
def test_overrides_render_each_kind_of_setting(shell: list[str], on: bool, tmp_path: Path) -> None:
    extra = {"NOTIFY_URL": NOTIFY_URL, "HUBITAT_URL": HUBITAT_URL} if on else {}
    proc, out = render_with(shell, tmp_path, OVERRIDES, {**BASE_ENV, **extra})
    assert proc.returncode == 0, proc.stderr
    got = dotted(tomllib.loads(out.read_text()))
    for key, value in dotted(tomllib.loads(OVERRIDES)).items():
        assert got[key] == value, key
    assert "# How long History keeps a change" in out.read_text()  # the comments survive
    settings = load_settings(out, env={})
    assert settings.presence_grace_min == 20 and settings.history_retention_days == 0
    assert settings.mobile_presence_grace_min is None  # still derived
    assert settings.bluetooth.flush_s == 45 and settings.bluetooth.snapshot_s == 30
    assert settings.collectors["mdns"].enabled is False
    assert settings.collectors["mdns"].timeout_s == 25
    assert settings.collectors["mdns"].interval_s == 60
    if on:
        assert settings.notify is not None and settings.notify.url == NOTIFY_URL
        assert settings.notify.hold_min == 7 and settings.notify.timeout_s == 2.5
        assert settings.hubitat is not None and settings.hubitat.retention_days == 9
    else:  # the setting is kept for later, and turns nothing on
        assert settings.notify is None and settings.hubitat is None


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("name", "key", "value"),
    [
        ("arp", "cron", "5 * * * *"),
        ("asusrouter", "cron", "5 * * * *"),
        ("hubitat", "cron", "5 * * * *"),
        ("nmap_light", "interval_s", 86400),
    ],
)
def test_overrides_cron_replaces_interval_and_the_reverse(
    shell: list[str], name: str, key: str, value: str | int, tmp_path: Path
) -> None:
    text = f"[collectors.{name}]\n{key} = {json.dumps(value)}\n"
    proc, out = render_with(shell, tmp_path, text, {**BASE_ENV, "HUBITAT_URL": HUBITAT_URL})
    assert proc.returncode == 0, proc.stderr
    table = tomllib.loads(out.read_text())["collectors"][name]
    other = {"cron": "interval_s", "interval_s": "cron"}[key]
    assert table[key] == value and other not in table
    collector = load_settings(out, env={}).collectors[name]
    assert getattr(collector, key) == value and getattr(collector, other) is None
    assert (ASUS_CRON_NOTE in proc.stdout) == (name == "asusrouter")


def test_every_example_setting_can_be_set_by_setup_env_or_overrides(tmp_path: Path) -> None:
    """Derived from config.example.toml and SETUP_ENV_KEYS, so a new setting cannot be missed."""
    settings = example_settings()
    controlled = setup_env_keys()
    assert controlled.keys() <= settings.keys()
    # What the app knows is in the example: otherwise the overrides file could not set it.
    known = {key for key in app_config._TOP_KEYS if key not in app_config._TABLE_KEYS}
    known -= {"collectors"}
    for table, keys in app_config._TABLE_KEYS.items():
        known |= {f"{table}.{key}" for key in keys}
    in_collectors = {key for key in settings if key.startswith("collectors.")}
    assert settings.keys() - in_collectors == known
    assert {key.split(".")[1] for key in in_collectors} == set(app_config.default_collectors())

    changed: dict[str, Any] = {}
    for key, value in settings.items():
        if key in controlled or key == "data_dir":
            continue
        if isinstance(value, bool):
            changed[key] = not value
        elif isinstance(value, int):
            changed[key] = value + 1
        else:
            assert key.endswith(".cron"), f"{key}: give this test a changed value for it"
            changed[key] = "5 4 * * *"
    assert len(changed) > 20
    proc, out = render_with(["sh"], tmp_path, as_toml(changed))
    assert proc.returncode == 0, proc.stderr
    got = dotted(tomllib.loads(out.read_text()))
    assert {key: got.get(key) for key in changed} == changed
    load_settings(out, env={})


@pytest.mark.parametrize("shell", SHELLS)
def test_overrides_refuse_every_key_that_setup_env_controls(
    shell: list[str], tmp_path: Path
) -> None:
    settings = example_settings()
    controlled = setup_env_keys()
    proc, out = render_with(shell, tmp_path, as_toml(dict.fromkeys(controlled, LEAK)))
    assert proc.returncode == 1 and not out.exists()
    for key, env_key in controlled.items():
        assert key in settings
        assert f"    {key}: set {env_key} in setup.env instead\n" in proc.stderr
    assert "overrides.toml was refused" in proc.stderr
    assert LEAK not in proc.stdout + proc.stderr


REFUSED = {
    "data_dir": (f'data_dir = "/{LEAK}"', "data_dir: fixed by this script"),
    "unknown_key": (f'presence_grace = "{LEAK}"', "presence_grace: config.example.toml has no"),
    "unknown_in_table": (f'[bluetooth]\nflush = "{LEAK}"', "bluetooth.flush: config.example"),
    "unknown_table": (f'[extra]\nkey = "{LEAK}"', "extra.key: config.example.toml has no"),
    "unknown_empty_table": ("[extra]", "extra: config.example.toml has no"),
    "unknown_collector": ("[collectors.ping]\ncron = '5 * * * *'", "collectors.ping.cron: config"),
    "cron_outside_collectors": (f'cron = "{LEAK}"', "cron: config.example.toml has no"),
    "value_for_a_table": (f'bluetooth = "{LEAK}"', "bluetooth: config.example.toml has no"),
    "table_for_a_value": (
        f'[presence_grace_min]\na = "{LEAK}"',
        "presence_grace_min.a: config.example.toml has no",
    ),
    "empty_table_for_a_value": ("presence_grace_min = {}", "presence_grace_min: no setting takes"),
    "quoted_dotted_key": ('"bluetooth.flush_s" = 918273', '"bluetooth.flush_s": config.example'),
    "date": ("presence_grace_min = 1987-06-05", "presence_grace_min: no setting takes"),
    "not_a_number": ("notify.timeout_s = nan", "notify.timeout_s: no setting takes"),
    "both_schedules": (
        "[collectors.arp]\ninterval_s = 918273\ncron = '5 * * * *'",
        "collectors.arp.cron and collectors.arp.interval_s: use one, not both",
    ),
    "not_toml": (f'presence_grace_min = 20\nhistory = "{LEAK}', "it is not valid TOML"),
    # tomllib's own message quotes the key here: only the line number may be repeated.
    "message_that_quotes": (f"\nx = {{ {LEAK} = 1, {LEAK} = 2 }}", "it is not valid TOML (line 2)"),
}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", sorted(REFUSED))
def test_overrides_refusals_name_the_key_and_never_a_value(
    shell: list[str], case: str, tmp_path: Path
) -> None:
    text, needle = REFUSED[case]
    proc, out = render_with(shell, tmp_path, text + "\n")
    assert proc.returncode == 1 and not out.exists()
    assert needle in proc.stderr
    assert "Traceback" not in proc.stderr
    for value in (LEAK, "918273", "1987", "5 * * * *"):
        assert value not in proc.stdout + proc.stderr


def test_tomllib_does_quote_the_file_in_the_case_above() -> None:
    with pytest.raises(tomllib.TOMLDecodeError, match=LEAK):
        tomllib.loads(REFUSED["message_that_quotes"][0])


def test_overrides_list_every_problem_at_once(tmp_path: Path) -> None:
    proc, _ = render_with(["sh"], tmp_path, "nope = 1\nbind_port = 1\npresence_grace_min = 20\n")
    assert "nope: " in proc.stderr and "bind_port: set BIND_PORT" in proc.stderr
    assert "presence_grace_min" not in proc.stderr


def test_overrides_that_are_not_utf8_are_refused(tmp_path: Path) -> None:
    write_overrides(tmp_path, "").write_bytes(b'x = "\xff' + LEAK.encode() + b'"\n')
    proc, out = render_with(["sh"], tmp_path, None)
    assert proc.returncode == 1 and not out.exists()
    assert "not UTF-8" in proc.stderr and LEAK not in proc.stderr


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("kind", "needle"),
    [
        ("symlink", "it is a symbolic link"),
        ("dangling", "it is a symbolic link"),
        ("directory", "it is not a regular file"),
        ("fifo", "it is not a regular file"),
        ("group", "it can be written by group or others (mode 0620)"),
        ("others", "it can be written by group or others (mode 0602)"),
    ],
)
def test_overrides_file_that_others_control_is_refused(
    shell: list[str], kind: str, needle: str, tmp_path: Path
) -> None:
    path = tmp_path / "overrides.toml"
    if kind == "symlink":
        path.symlink_to(write_overrides(tmp_path, "").rename(tmp_path / "elsewhere.toml"))
    elif kind == "dangling":
        path.symlink_to(tmp_path / "nowhere.toml")
    elif kind == "directory":
        path.mkdir(mode=0o700)
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    else:
        write_overrides(tmp_path, f'presence_grace_min = "{LEAK}"\n')
        path.chmod(0o620 if kind == "group" else 0o602)
    proc, out = render_with(shell, tmp_path, None)
    assert proc.returncode == 1 and not out.exists()
    assert needle in proc.stderr and LEAK not in proc.stderr


def test_overrides_of_another_owner_are_refused(tmp_path: Path) -> None:
    # Tests cannot chown (they do not run as root), so this copy of the script believes it
    # runs as somebody else than the owner of the file.
    script = tmp_path / "other" / "deploy" / "setup-alpine.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(ROOT / "config.example.toml", script.parent.parent)
    check = "if st.st_uid != os.geteuid():  # root"
    text = SCRIPT.read_text()
    assert text.count(check) == 1
    script.write_text(text.replace(check, "if st.st_uid != os.geteuid() + 1:  # root"))
    path = write_overrides(tmp_path, f'presence_grace_min = "{LEAK}"\n')
    args = ["--env", str(write_env(tmp_path, BASE_ENV)), "--overrides", str(path)]
    proc = run(["sh"], *args, "--render-config", str(tmp_path / "out"), script=script)
    assert proc.returncode == 1 and not (tmp_path / "out").exists()
    assert "it must be owned by root" in proc.stderr and LEAK not in proc.stderr


def test_overrides_are_checked_and_read_through_one_descriptor() -> None:
    text = SCRIPT.read_text()
    body = text[text.index("def read_overrides():") : text.index("def settings_in(")]
    assert body.count("os.open(") == 1 and "os.O_NOFOLLOW" in body
    assert "os.fstat(fd)" in body and "fh.read()" in body
    assert "os.stat(" not in body and "os.lstat(" not in body
    # Nothing in the shell looks at the file, or writes it.
    shell_uses = re.findall(r'^.*"\$OVERRIDES_FILE".*$', text, re.M)
    assert shell_uses == []


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("text", ["", "# nothing yet\n", "[bluetooth]\n[collectors.arp]\n"])
def test_an_empty_overrides_file_renders_what_no_file_renders(
    shell: list[str], text: str, tmp_path: Path
) -> None:
    proc, out = render_with(shell, tmp_path, None)
    assert proc.returncode == 0, proc.stderr
    without = out.read_bytes()
    proc, out = render_with(shell, tmp_path, text)
    assert proc.returncode == 0, proc.stderr
    assert out.read_bytes() == without


@pytest.mark.parametrize("shell", SHELLS)
def test_overrides_second_run_changes_nothing_and_removal_restores_the_defaults(
    shell: list[str], tmp_path: Path
) -> None:
    conf = conf_path(tmp_path)
    path = tmp_path / "overrides.toml"
    env = {**BASE_ENV, "API_TOKEN": TOKEN}
    args = ("--overrides", str(path))
    assert write_conf(shell, tmp_path, env, conf, *args).returncode == 0
    defaults = conf.read_bytes()

    write_overrides(tmp_path, OVERRIDES)
    before = (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
    first = write_conf(shell, tmp_path, env, conf, *args)
    assert first.returncode == 0, first.stderr
    assert tomllib.loads(conf.read_text())["presence_grace_min"] == 20
    changed = conf.read_bytes()
    second = write_conf(shell, tmp_path, env, conf, *args)
    assert second.returncode == 0 and "config.toml unchanged" in second.stdout
    assert conf.read_bytes() == changed and len(backups(conf)) == 1
    assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode) == before

    path.unlink()
    early = check_conf(shell, tmp_path, env, conf, *args)
    assert early.returncode == 0 and "no hand edits" in early.stdout
    removed = write_conf(shell, tmp_path, env, conf, *args)
    assert removed.returncode == 0, removed.stderr
    assert "hand edit" not in removed.stdout + removed.stderr
    assert conf.read_bytes() == defaults
    assert not path.exists()  # never created


LEGACY_EDITS = {
    "value": (
        lambda t: t.replace("# presence_grace_min = 10", "presence_grace_min = 25"),
        "presence_grace_min = 25\n",
        "presence_grace_min",
    ),
    "schedule": (
        lambda t: re.sub(
            r"(\[collectors\.arp\]\nenabled = true\n)interval_s = 300", r'\1cron = "5 * * * *"', t
        ),
        '[collectors.arp]\ncron = "5 * * * *"\n',
        "collectors.arp.cron",
    ),
}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("checksummed", [True, False], ids=["checksummed", "legacy"])
@pytest.mark.parametrize("edit", sorted(LEGACY_EDITS))
def test_a_hand_edit_moved_into_overrides_is_accepted(
    shell: list[str], checksummed: bool, edit: str, tmp_path: Path
) -> None:
    change, text, key = LEGACY_EDITS[edit]
    conf = conf_path(tmp_path)
    args = ("--overrides", str(tmp_path / "overrides.toml"))
    assert write_conf(shell, tmp_path, BASE_ENV, conf, *args).returncode == 0
    rendered = conf.read_text()
    edited = change(rendered)
    assert edited != rendered
    conf.write_text(edited if checksummed else strip_checksum(edited))

    stopped = write_conf(shell, tmp_path, BASE_ENV, conf, *args)
    assert stopped.returncode != 0
    assert listed(stopped.stderr, key, None), stopped.stderr
    assert "move these into setup.env or overrides.toml" in stopped.stderr

    write_overrides(tmp_path, text)
    assert check_conf(shell, tmp_path, BASE_ENV, conf, *args).returncode == 0
    proc = write_conf(shell, tmp_path, BASE_ENV, conf, *args)
    assert proc.returncode == 0, proc.stderr
    covered = "config.toml had hand edits that setup.env and overrides.toml now cover"
    assert (covered in proc.stdout) == checksummed
    assert dotted(tomllib.loads(conf.read_text())) == dotted(tomllib.loads(edited))
    assert len(backups(conf)) == 1


def test_overrides_replace_a_legacy_schedule(tmp_path: Path) -> None:
    # The old file has interval_s, the render drops it for the cron that overrides.toml sets.
    conf = conf_path(tmp_path)
    args = ("--overrides", str(tmp_path / "overrides.toml"))
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf, *args).returncode == 0
    conf.write_text(strip_checksum(conf.read_text()))
    write_overrides(tmp_path, '[collectors.arp]\ncron = "5 * * * *"\n')
    proc = write_conf(["sh"], tmp_path, BASE_ENV, conf, *args)
    assert proc.returncode == 0, proc.stderr
    assert "interval_s" not in tomllib.loads(conf.read_text())["collectors"]["arp"]


def test_a_hand_edit_that_no_file_can_hold_is_not_sent_to_overrides(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    conf.write_text(conf.read_text().replace("[router]", "made_up = 1\n[router]", 1))
    proc = write_conf(["sh"], tmp_path, BASE_ENV, conf)
    assert proc.returncode != 0
    assert re.search(r"^\s*made_up\s+\(not in config\.example\.toml", proc.stderr, re.M)


# The whole sequence, with the real app as the service's python: where a bad value is refused.

CONFIG_STEPS = {"check_config_early", "check_config_after_checkout", "check_new_config"}
BAD_VALUES = {  # refused by the app, whose message quotes most of them
    "range": ("[bluetooth]\nflush_s = -918273\n", "bluetooth.flush_s"),
    "type": (f'[collectors.arp]\ninterval_s = "{LEAK}"\n', "collectors.arp.interval_s"),
    "cron": (f'[collectors.arp]\ncron = "{LEAK} * * * *"\n', "collectors.arp.cron"),
    "timeout": ("[collectors.mdns]\ntimeout_s = -918273.5\n", "collectors.mdns.timeout_s"),
}


def overrides_main(
    shell: list[str],
    tmp_path: Path,
    text: str,
    *args: str,
    mode: str = "installed",
    real: set[str] | None = None,
    env: dict[str, str] | None = None,
    stub_extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the main sequence with overrides.toml. MODE: "installed" (plain, this commit is
    installed already), "upgrade" (plain, new wheels), or "release" (ha-deploy's)."""
    conf = conf_path(tmp_path)
    data = conf.parent
    path = write_overrides(tmp_path, text)
    init = tmp_path / "init.d-lanscape-atlas"
    init.write_text("#!/bin/sh\n")
    init.chmod(0o755)
    settings = [
        *service_user_overrides(data),
        "CONF_CHOWN=1",
        f"OVERRIDES_FILE='{path}'",
        f"INIT_FILE='{init}'",
        f"VENV='{fake_venv(tmp_path)}'",
    ]
    extra = {"start_service": "STOPPED=0", **(stub_extra or {})}
    if mode == "installed":
        settings.append("NEED_INSTALL=0")
    elif mode == "upgrade":
        # What build_wheels leaves behind; the installed python must not be the one asked.
        work = tmp_path / "work"
        shutil.copytree(fake_venv(tmp_path), work / "venv")
        pip = work / "venv" / "bin" / "pip"
        pip.write_text('#!/bin/sh\nprintf \'pip %s\\n\' "$*" >>"$FAKE_RC_LOG"\n')
        pip.chmod(0o755)
        (tmp_path / "fake-venv" / "bin" / "python").write_text("#!/bin/sh\necho OLD CODE\nexit 9\n")
        extra["build_wheels"] = (
            f"WORK_DIR='{work}'; WHEELHOUSE='{work}/wheels'; APP_WHEEL='{work}/wheels/app.whl'"
        )
    else:
        prefix = release_prefix(tmp_path)
        shutil.copytree(fake_venv(tmp_path), prefix / "current" / "venv", dirs_exist_ok=True)
        settings += release_overrides(prefix)
    steps = CONFIG_STEPS | {"stop_service", "write_config"} if real is None else real
    proc = run_main(
        tmp_path,
        {**BASE_ENV, "API_TOKEN": TOKEN},
        conf,
        steps | ({"start_service"} if mode == "release" else set()),
        *args,
        stub_extra=extra,
        env=env or stateful_rc_service(tmp_path),
        overrides=tuple(settings),
        shell=tuple(shell),
    )
    return proc, conf


def touched(tmp_path: Path) -> list[str]:
    """What was asked of rc-service, other than its status."""
    return [c for c in rc_calls(tmp_path) if c.startswith(RC) and not c.endswith(" status")]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("mode", ["installed", "upgrade", "release"])
@pytest.mark.parametrize("bad", sorted(BAD_VALUES))
def test_a_value_the_app_refuses_ends_the_run_before_the_service_is_touched(
    shell: list[str], mode: str, bad: str, tmp_path: Path
) -> None:
    text, key = BAD_VALUES[bad]
    conf = conf_path(tmp_path)
    before_run = write_conf(shell, tmp_path, {**BASE_ENV, "API_TOKEN": TOKEN}, conf)
    assert before_run.returncode == 0
    before = conf.read_bytes()
    proc, _ = overrides_main(shell, tmp_path, text, mode=mode)
    assert proc.returncode == 1
    assert f"the app refuses the value of {key};" in proc.stderr
    assert "config.toml was not changed" in proc.stderr
    assert touched(tmp_path) == [] and is_running(tmp_path)
    assert "Settings check" in proc.stdout and "Stop service" not in proc.stdout
    assert "STEP install_app" not in proc.stdout and FAILED not in proc.stderr
    assert conf.read_bytes() == before
    assert os.listdir(conf.parent) == ["config.toml"]  # no backup, no temporary file
    assert_no_secrets(proc, LEAK, "918273")
    assert "OLD CODE" not in proc.stdout + proc.stderr


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("mode", ["installed", "upgrade", "release"])
def test_a_refused_overrides_file_ends_the_run_before_the_service_is_touched(
    shell: list[str], mode: str, tmp_path: Path
) -> None:
    proc, conf = overrides_main(shell, tmp_path, f'made_up = "{LEAK}"\n', mode=mode)
    assert proc.returncode == 1
    assert "made_up: config.example.toml has no such setting" in proc.stderr
    assert touched(tmp_path) == [] and is_running(tmp_path)
    if mode != "release":  # found before the wheels are built, too
        assert "STEP build_wheels" not in proc.stdout
    assert os.listdir(conf.parent) == []
    assert_no_secrets(proc, LEAK)


@pytest.mark.parametrize("mode", ["installed", "release"])
def test_overrides_reach_config_toml_through_the_main_sequence(mode: str, tmp_path: Path) -> None:
    proc, conf = overrides_main(["sh"], tmp_path, OVERRIDES, mode=mode)
    assert proc.returncode == 0, proc.stderr
    assert load_settings(conf, env={}).presence_grace_min == 20
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    assert touched(tmp_path) == [f"{RC} restart" if mode == "release" else f"{RC} stop"]
    assert os.listdir(conf.parent) == ["config.toml"]


def test_the_new_code_is_installed_offline_in_a_temporary_virtualenv(tmp_path: Path) -> None:
    proc, _ = overrides_main(
        ["sh"], tmp_path, OVERRIDES, mode="upgrade", real=CONFIG_STEPS | {"stop_service"}
    )
    assert proc.returncode == 0, proc.stderr
    log = rc_calls(tmp_path)
    assert log[0].startswith("pip install ") and "--no-index" in log[0]
    assert f"-c {tmp_path / 'no-src' / 'constraints.txt'} " in log[0]
    assert log[1:] == [f"{RC} status", f"{RC} stop"]
    assert "the app loads the new config.toml" in proc.stdout


def test_a_value_that_turns_bad_after_the_check_leaves_config_toml_alone(tmp_path: Path) -> None:
    # overrides.toml is edited while the service is stopped: the old file stays in place, and
    # the EXIT trap starts the service with it.
    conf = conf_path(tmp_path)
    env = {**BASE_ENV, "API_TOKEN": TOKEN}
    assert write_conf(["sh"], tmp_path, env, conf).returncode == 0
    before = conf.read_bytes()
    path = tmp_path / "overrides.toml"
    proc, _ = overrides_main(
        ["sh"],
        tmp_path,
        OVERRIDES,
        stub_extra={"backup_db": f"echo 'presence_grace_min = -918273' >'{path}'"},
    )
    assert proc.returncode == 1
    assert "the app refuses the value of presence_grace_min;" in proc.stderr
    assert touched(tmp_path) == [f"{RC} stop", f"{RC} start"] and is_running(tmp_path)
    assert conf.read_bytes() == before and "918273" not in proc.stderr


def test_a_hand_edit_with_overrides_only_the_new_example_knows_is_not_stopped_early(
    tmp_path: Path,
) -> None:
    conf = hand_edited_conf(["sh"], tmp_path)
    path = write_overrides(tmp_path, f'made_up = "{LEAK}"\n')
    proc = check_conf(["sh"], tmp_path, BASE_ENV, conf, "--overrides", str(path))
    assert proc.returncode == 0, proc.stderr
    assert "cannot be applied yet" in proc.stdout
    late = write_conf(["sh"], tmp_path, BASE_ENV, conf, "--overrides", str(path))
    assert late.returncode == 1 and "made_up: " in late.stderr
    assert_no_secrets(proc, LEAK)


def test_dry_run_reads_overrides_and_changes_nothing(tmp_path: Path) -> None:
    proc, conf = overrides_main(["sh"], tmp_path, OVERRIDES, "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "would write" in proc.stdout and "checks the values" in proc.stdout
    bad, conf = overrides_main(["sh"], tmp_path, f'made_up = "{LEAK}"\n', "--dry-run")
    assert bad.returncode == 1
    assert "PROBLEM: " in bad.stderr and "made_up: " in bad.stderr
    assert "accepted once that version is checked out" in bad.stdout
    assert os.listdir(conf.parent) == [] and touched(tmp_path) == []
    assert_no_secrets(bad, LEAK)


def test_restore_does_not_read_overrides(tmp_path: Path) -> None:
    conf = conf_path(tmp_path)
    assert write_conf(["sh"], tmp_path, BASE_ENV, conf).returncode == 0
    before = conf.read_bytes()
    proc, _ = overrides_main(["sh"], tmp_path, "this is not TOML\n", "--restore")
    assert proc.returncode == 0, proc.stderr
    assert "config.toml is left as it is" in proc.stdout
    assert "overrides.toml" not in proc.stdout + proc.stderr
    assert conf.read_bytes() == before


def test_the_script_from_the_checkout_reads_overrides_after_the_handover(tmp_path: Path) -> None:
    # The new script is this one with a line more; the old one is what run_main writes.
    new = tmp_path / "no-src" / "deploy" / "setup-alpine.sh"
    new.parent.mkdir(parents=True)
    shutil.copy(ROOT / "config.example.toml", new.parent.parent)
    harness = tmp_path / "harness" / "deploy" / "setup-alpine.sh"
    copy = f"cp '{harness}' '{new}'; echo '# newer' >>'{new}'"
    text, key = BAD_VALUES["range"]
    # A script that stopped the service before it handed over is what LANSCAPE_SETUP_STOPPED says.
    env = {**stateful_rc_service(tmp_path, running=False), "LANSCAPE_SETUP_STOPPED": "1"}
    proc, conf = overrides_main(
        ["sh"],
        tmp_path,
        text,
        real=CONFIG_STEPS | {"stop_service", "write_config", "reexec_if_updated"},
        stub_extra={"checkout_code": f"[ -f '{new}' ] || {{ {copy}; }}"},
        env=env,
    )
    assert "continuing with the new version" in proc.stdout
    assert proc.returncode == 1 and f"the app refuses the value of {key};" in proc.stderr
    assert touched(tmp_path) == [f"{RC} start"] and is_running(tmp_path)
    assert not conf.exists()


def test_overrides_example_is_commented_out_and_valid(tmp_path: Path) -> None:
    text = (ROOT / "deploy" / "overrides.example.toml").read_text(encoding="utf-8")
    assert tomllib.loads(text) == {}  # copied as it is, it changes nothing
    lines = []
    for line in text.splitlines():
        bare = re.sub(r"^#\s*", "", line)
        try:
            tomllib.loads(bare)
        except tomllib.TOMLDecodeError:
            continue
        lines.append(bare)
    examples = "\n".join(lines) + "\n"
    assert len(dotted(tomllib.loads(examples))) >= 2
    proc, out = render_with(["sh"], tmp_path, examples)
    assert proc.returncode == 0, proc.stderr
    load_settings(out, env={})


def test_docs_document_overrides() -> None:
    for name in ("README.md", "docs/deploy.md", "CLAUDE.md", "CHANGELOG.md"):
        assert "overrides.toml" in (ROOT / name).read_text(encoding="utf-8"), name
