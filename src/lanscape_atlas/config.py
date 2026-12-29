"""Settings loaded from ``config.toml`` plus environment overrides."""

from __future__ import annotations

import logging
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from apscheduler.triggers.cron import CronTrigger  # type: ignore[import-untyped]

log = logging.getLogger(__name__)

DEFAULT_DATA_DIR = "/var/lib/lanscape-atlas"

# Keys load_settings reads. Any other key is ignored with a startup warning, so a typo does
# not quietly fall back to the default.
_TOP_KEYS = frozenset(
    {
        "api_token",
        "data_dir",
        "bind_host",
        "bind_port",
        "scan_interface",
        "observation_retention_days",
        "uncurated_device_retention_days",
        "closed_lease_retention_days",
        "service_retention_days",
        "history_retention_days",
        "ip_match_window_min",
        "allowed_hosts",
        "presence_grace_min",
        "mobile_presence_grace_min",
        "router",
        "home_assistant",
        "bluetooth",
        "collectors",
        "notify",
        "hubitat",
    }
)
_TABLE_KEYS: dict[str, frozenset[str]] = {
    "router": frozenset({"host", "username", "password", "use_ssl", "tls_sha256"}),
    "home_assistant": frozenset({"url", "token", "verify_tls"}),
    "bluetooth": frozenset({"retention_days", "flush_s", "snapshot_s", "candidate_min_rssi"}),
    "hubitat": frozenset({"url", "retention_days"}),
    "notify": frozenset(
        {"url", "kind", "secret", "events", "random_macs", "hold_min", "quiet_hours", "timeout_s"}
    ),
}
_COLLECTOR_KEYS = frozenset({"enabled", "interval_s", "cron", "timeout_s"})


@dataclass(frozen=True)
class RouterSettings:
    host: str
    username: str
    password: str = field(repr=False)
    use_ssl: bool = True
    # SHA-256 of the router's certificate, 64 lower-case hex digits; None = not checked.
    tls_sha256: str | None = None


@dataclass(frozen=True)
class HomeAssistantSettings:
    url: str
    token: str = field(repr=False)
    verify_tls: bool = True


@dataclass(frozen=True)
class BluetoothSettings:
    retention_days: int = 14
    flush_s: int = 60
    snapshot_s: int = 30  # re-subscribe interval: HA replays its advert history each time
    # Candidates whose best RSSI is below this (dBm) are listed only on request.
    candidate_min_rssi: int = -80


@dataclass(frozen=True)
class HubitatSettings:
    """The ``[hubitat]`` table; ``None`` on Settings when no ``url`` is set.

    No secret: the hub's local Z-Wave endpoints need no login.
    """

    url: str
    # Days of zwave_sample history kept, pruned nightly.
    retention_days: int = 30


NOTIFY_KINDS = ("webhook", "ntfy")
# Event names in [notify] events, mapped to the bus events in lanscape_atlas.notify.
NOTIFY_EVENTS = ("new_device", "online", "offline")
_NTFY_TOPIC = re.compile(r"[-_A-Za-z0-9]{1,64}")
_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
# A SHA-256 fingerprint: 64 hex digits, or 32 pairs joined by colons as browsers show it.
_SHA256 = re.compile(r"[0-9A-Fa-f]{64}|(?:[0-9A-Fa-f]{2}:){31}[0-9A-Fa-f]{2}")


@dataclass(frozen=True)
class NotifySettings:
    """The ``[notify]`` table; ``None`` on Settings when no ``url`` is set.

    ``url`` and ``secret`` stay out of ``repr``: an ntfy topic name is itself a secret on
    a public server.
    """

    url: str = field(repr=False)
    kind: str = "webhook"
    secret: str | None = field(default=None, repr=False)
    events: tuple[str, ...] = NOTIFY_EVENTS
    random_macs: bool = False
    hold_min: int = 5
    # Local wall-clock (start, end); the end is exclusive and may be past midnight.
    quiet_hours: tuple[time, time] | None = None
    timeout_s: float = 10.0


@dataclass(frozen=True)
class CollectorSettings:
    enabled: bool
    interval_s: int | None
    cron: str | None
    timeout_s: float


def default_collectors() -> dict[str, CollectorSettings]:
    return {
        "asusrouter": CollectorSettings(False, 120, None, 30),
        "hubitat": CollectorSettings(False, 120, None, 15),
        "arp": CollectorSettings(True, 300, None, 60),
        "mdns": CollectorSettings(True, 60, None, 10),
        "ssdp": CollectorSettings(True, 600, None, 10),
        "nmap_light": CollectorSettings(True, None, "17 3 * * *", 1800),
    }


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    bind_host: str = "127.0.0.1"
    bind_port: int = 8720
    scan_interface: str = "eth0"
    api_token: str | None = field(default=None, repr=False)
    observation_retention_days: int = 3
    # Nightly expiry, in days; 0 = never. See README "Expiry of old inventory".
    uncurated_device_retention_days: int = 30
    closed_lease_retention_days: int = 30
    service_retention_days: int = 30
    # Days of change log (History) kept, pruned nightly; 0 = keep everything.
    history_retention_days: int = 365
    ip_match_window_min: int = 10
    router: RouterSettings | None = None
    home_assistant: HomeAssistantSettings | None = None
    bluetooth: BluetoothSettings = field(default_factory=BluetoothSettings)
    collectors: dict[str, CollectorSettings] = field(default_factory=default_collectors)
    # Extra Host header values the whole app accepts, with or without api_token
    # (DNS-rebinding protection); "name:*" allows any port, "*" turns the check off.
    allowed_hosts: tuple[str, ...] = ()
    # Explicit presence grace in minutes; None derives it from the collector intervals
    # (lanscape_atlas.presence.presence_timing). The mobile one covers phones, tablets
    # and laptops.
    presence_grace_min: int | None = None
    mobile_presence_grace_min: int | None = None
    notify: NotifySettings | None = None
    hubitat: HubitatSettings | None = None


def _get(
    d: Mapping[str, Any], key: str, typ: type | tuple[type, ...], default: Any, where: str = ""
) -> Any:
    if key not in d:
        return default
    v = d[key]
    types = typ if isinstance(typ, tuple) else (typ,)
    ok = isinstance(v, types) and not (isinstance(v, bool) and bool not in types)
    if not ok:
        names = "/".join(t.__name__ for t in types)
        raise ValueError(f"config key {where}{key!r} must be {names}, got {type(v).__name__}")
    return v


def _opt_int_in(d: Mapping[str, Any], key: str, lo: int) -> int | None:
    return _int_in(d, key, lo, lo) if key in d else None


def _table(d: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    v = d.get(key, {})
    if not isinstance(v, dict):
        raise ValueError(f"config key {key!r} must be a table")
    return v


def _int_in(
    d: Mapping[str, Any], key: str, default: int, lo: int, hi: int | None = None, where: str = ""
) -> int:
    v: int = _get(d, key, int, default, where)
    if v < lo or (hi is not None and v > hi):
        bounds = f"between {lo} and {hi}" if hi is not None else f"at least {lo}"
        raise ValueError(f"config key '{where}{key}' must be {bounds}, got {v}")
    return v


def _cron_expr(expr: str, key: str) -> str:
    if not expr:
        raise ValueError(f"config key '{key}' must be a cron expression such as '17 3 * * *'")
    try:
        CronTrigger.from_crontab(expr)
    except ValueError as e:
        raise ValueError(f"config key '{key}' is not a valid cron expression: {e}") from e
    return expr


def _warn_unknown_keys(raw: Mapping[str, Any]) -> None:
    for key, val in raw.items():
        if key not in _TOP_KEYS:
            log.warning("config: unknown top-level key %r is ignored", key)
        elif key in _TABLE_KEYS and isinstance(val, Mapping):
            _warn_unknown_in(key, val, _TABLE_KEYS[key])
    for name, ct in _table(raw, "collectors").items():
        if isinstance(ct, Mapping):
            _warn_unknown_in(f"collectors.{name}", ct, _COLLECTOR_KEYS)


def _warn_unknown_in(table: str, d: Mapping[str, Any], known: frozenset[str]) -> None:
    for key in d:
        if key not in known:
            log.warning("config: unknown key %r in [%s] is ignored", key, table)


def check_notify_url(url: str, kind: str) -> None:
    """Refuse a ``[notify] url`` that is not plain ``http(s)://host/...``.

    No credentials in the URL (they would end up wherever a URL is shown; use ``secret``),
    no fragment, and for ntfy a last path segment that is a valid topic name.
    """
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError on a bad port
    except ValueError as e:
        raise ValueError(f"config key 'notify.url' is not a valid URL: {e}") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("config key 'notify.url' must start with http:// or https://")
    if not parts.hostname:
        raise ValueError("config key 'notify.url' has no host")
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            "config key 'notify.url' must not contain a user or password; "
            "put the token in notify.secret (or LANSCAPE_NOTIFY_SECRET)"
        )
    if parts.fragment:
        raise ValueError("config key 'notify.url' must not have a #fragment")
    if kind == "ntfy":
        topic = parts.path.rstrip("/").rsplit("/", 1)[-1]
        if parts.query or not _NTFY_TOPIC.fullmatch(topic):
            raise ValueError(
                "config key 'notify.url' must be an ntfy topic URL such as "
                "'https://ntfy.example.com/atlas' (topic: letters, digits, - and _; no query)"
            )


def check_hubitat_url(url: str) -> None:
    """Refuse a ``[hubitat] url`` that is not ``http(s)://host[:port]`` with nothing after it.

    The collector appends its own two paths, and the URL is shown in the UI, so it carries
    no credentials, path, query, or fragment. ``url`` has its trailing slash stripped already.
    """
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError on a bad port
    except ValueError as e:
        raise ValueError(f"config key 'hubitat.url' is not a valid URL: {e}") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("config key 'hubitat.url' must start with http:// or https://")
    if not parts.hostname:
        raise ValueError("config key 'hubitat.url' has no host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("config key 'hubitat.url' must not contain a user or password")
    if parts.path or parts.query or parts.fragment or "?" in url or "#" in url:
        raise ValueError(
            "config key 'hubitat.url' must be only the hub's address, "
            "such as 'http://192.0.2.20' (no path, query, or fragment)"
        )


def _hubitat_settings(raw: Mapping[str, Any]) -> HubitatSettings | None:
    ht = _table(raw, "hubitat")
    w = "hubitat."
    url = _get(ht, "url", str, "", w).strip().rstrip("/")
    retention = _int_in(ht, "retention_days", 30, 1, where=w)
    if not url:
        return None
    check_hubitat_url(url)
    return HubitatSettings(url=url, retention_days=retention)


def parse_quiet_hours(value: str) -> tuple[time, time] | None:
    """``"22:00-07:00"`` -> (22:00, 07:00); empty -> None. Start and end must differ."""
    if not value.strip():
        return None
    start_s, sep, end_s = value.strip().partition("-")
    start_m, end_m = _HHMM.fullmatch(start_s.strip()), _HHMM.fullmatch(end_s.strip())
    if not sep or start_m is None or end_m is None:
        raise ValueError(
            f"config key 'notify.quiet_hours' must look like '22:00-07:00', got {value!r}"
        )
    start = time(int(start_m[1]), int(start_m[2]))
    end = time(int(end_m[1]), int(end_m[2]))
    if start == end:
        raise ValueError("config key 'notify.quiet_hours' must have different start and end")
    return start, end


def _notify_settings(raw: Mapping[str, Any], env: Mapping[str, str]) -> NotifySettings | None:
    nt = _table(raw, "notify")
    w = "notify."
    url = _get(nt, "url", str, "", w).strip()
    if not url:
        return None
    kind = _get(nt, "kind", str, "webhook", w)
    if kind not in NOTIFY_KINDS:
        raise ValueError(f"config key 'notify.kind' must be one of {list(NOTIFY_KINDS)}")
    check_notify_url(url, kind)
    events = _get(nt, "events", list, list(NOTIFY_EVENTS), w)
    if not all(isinstance(e, str) and e in NOTIFY_EVENTS for e in events):
        raise ValueError(f"config key 'notify.events' must be a list drawn from {NOTIFY_EVENTS}")
    timeout = float(_get(nt, "timeout_s", (int, float), 10.0, w))
    if not 0 < timeout <= 120:
        raise ValueError(
            f"config key 'notify.timeout_s' must be above 0 and at most 120, got {timeout}"
        )
    secret = env.get("LANSCAPE_NOTIFY_SECRET") or _get(nt, "secret", str, "", w)
    if secret and not (secret.isascii() and secret.isprintable() and secret.strip() == secret):
        # It goes into an HTTP header; say which key without echoing the value.
        raise ValueError(
            "config key 'notify.secret' (or LANSCAPE_NOTIFY_SECRET) must be printable ASCII "
            "without surrounding spaces"
        )
    return NotifySettings(
        url=url,
        kind=kind,
        secret=secret or None,
        events=tuple(dict.fromkeys(events)),
        random_macs=_get(nt, "random_macs", bool, False, w),
        hold_min=_int_in(nt, "hold_min", 5, 0, 1440, w),
        quiet_hours=parse_quiet_hours(_get(nt, "quiet_hours", str, "", w)),
        timeout_s=timeout,
    )


def _router_pin(rt: Mapping[str, Any], use_ssl: bool) -> str | None:
    """``[router] tls_sha256`` normalised to lower-case hex without colons; empty -> None."""
    value: str = _get(rt, "tls_sha256", str, "", "router.").strip()
    if not value:
        return None
    if not _SHA256.fullmatch(value):
        raise ValueError(
            "config key 'router.tls_sha256' must be a SHA-256 fingerprint: 64 hex digits, "
            "with or without colons"
        )
    if not use_ssl:
        raise ValueError(
            "config key 'router.tls_sha256' needs HTTPS: remove it, or set router.use_ssl = true"
        )
    return value.replace(":", "").lower()


def load_settings(path: Path | None = None, env: Mapping[str, str] = os.environ) -> Settings:
    default_dir = Path(env.get("LANSCAPE_DATA_DIR") or DEFAULT_DATA_DIR)
    cfg_path = path if path is not None else default_dir / "config.toml"
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
    _warn_unknown_keys(raw)

    token = env.get("LANSCAPE_API_TOKEN", _get(raw, "api_token", str, ""))
    router: RouterSettings | None = None
    rt = _table(raw, "router")
    host = _get(rt, "host", str, "", "router.")
    use_ssl = _get(rt, "use_ssl", bool, True, "router.")
    tls_sha256 = _router_pin(rt, use_ssl)  # checked even while the collector is off
    if host:
        router = RouterSettings(
            host=host,
            username=_get(rt, "username", str, "admin", "router."),
            password=env.get("LANSCAPE_ROUTER_PASSWORD", _get(rt, "password", str, "", "router.")),
            use_ssl=use_ssl,
            tls_sha256=tls_sha256,
        )

    home_assistant: HomeAssistantSettings | None = None
    ha = _table(raw, "home_assistant")
    ha_url = _get(ha, "url", str, "", "home_assistant.").rstrip("/")
    if ha_url:
        if not ha_url.startswith(("http://", "https://")):
            raise ValueError("config key 'home_assistant.url' must start with http:// or https://")
        ha_token = env.get("LANSCAPE_HA_TOKEN", _get(ha, "token", str, "", "home_assistant."))
        if not ha_token:
            raise ValueError(
                "config key 'home_assistant.token' (or LANSCAPE_HA_TOKEN) is required "
                "when home_assistant.url is set"
            )
        home_assistant = HomeAssistantSettings(
            url=ha_url,
            token=ha_token,
            verify_tls=_get(ha, "verify_tls", bool, True, "home_assistant."),
        )

    bt = _table(raw, "bluetooth")
    bluetooth = BluetoothSettings(
        retention_days=_get(bt, "retention_days", int, 14, "bluetooth."),
        flush_s=_get(bt, "flush_s", int, 60, "bluetooth."),
        snapshot_s=_get(bt, "snapshot_s", int, 30, "bluetooth."),
        candidate_min_rssi=_get(bt, "candidate_min_rssi", int, -80, "bluetooth."),
    )
    if not -127 <= bluetooth.candidate_min_rssi <= 0:
        raise ValueError(
            "config key 'bluetooth.candidate_min_rssi' must be between -127 and 0 (dBm), "
            f"got {bluetooth.candidate_min_rssi}"
        )
    for key, val in (
        ("retention_days", bluetooth.retention_days),
        ("flush_s", bluetooth.flush_s),
        ("snapshot_s", bluetooth.snapshot_s),
    ):
        if val < 1:
            raise ValueError(f"config key 'bluetooth.{key}' must be a positive integer, got {val}")

    collectors = default_collectors()
    for name, ct in _table(raw, "collectors").items():
        if name not in collectors:
            raise ValueError(f"unknown collector {name!r} in [collectors]")
        if not isinstance(ct, dict):
            raise ValueError(f"config key 'collectors.{name}' must be a table")
        base = collectors[name]
        w = f"collectors.{name}."
        if "interval_s" in ct and "cron" in ct:
            raise ValueError(
                f"config keys 'collectors.{name}.interval_s' and 'collectors.{name}.cron' are "
                "both set; use one (setting one clears the collector's default for the other)"
            )
        interval, cron = base.interval_s, base.cron
        if "interval_s" in ct:
            interval = _int_in(ct, "interval_s", 1, 1, where=w)
            cron = None
        if "cron" in ct:
            cron = _cron_expr(_get(ct, "cron", str, "", w), f"collectors.{name}.cron")
            interval = None
        timeout = float(_get(ct, "timeout_s", (int, float), base.timeout_s, w))
        if timeout <= 0:
            raise ValueError(
                f"config key 'collectors.{name}.timeout_s' must be greater than 0, got {timeout}"
            )
        collectors[name] = CollectorSettings(
            enabled=_get(ct, "enabled", bool, base.enabled, w),
            interval_s=interval,
            cron=cron,
            timeout_s=timeout,
        )
    # asusrouter has nothing to talk to without a [router] section.
    if router is None:
        ar = collectors["asusrouter"]
        collectors["asusrouter"] = replace(ar, enabled=False)
    elif "asusrouter" not in _table(raw, "collectors"):
        collectors["asusrouter"] = replace(collectors["asusrouter"], enabled=True)

    # Likewise hubitat: [hubitat] switches the collector on unless [collectors.hubitat]
    # says otherwise, and without it there is no hub to poll.
    hubitat = _hubitat_settings(raw)
    if hubitat is None:
        collectors["hubitat"] = replace(collectors["hubitat"], enabled=False)
    elif "enabled" not in _table(_table(raw, "collectors"), "hubitat"):
        collectors["hubitat"] = replace(collectors["hubitat"], enabled=True)

    hosts = _get(raw, "allowed_hosts", list, [])
    if not all(isinstance(h, str) and h for h in hosts):
        raise ValueError("config key 'allowed_hosts' must be a list of non-empty strings")

    return Settings(
        data_dir=Path(_get(raw, "data_dir", str, str(default_dir))),
        bind_host=_get(raw, "bind_host", str, "127.0.0.1"),
        bind_port=_int_in(raw, "bind_port", 8720, 1, 65535),
        scan_interface=_get(raw, "scan_interface", str, "eth0"),
        api_token=token or None,
        observation_retention_days=_int_in(raw, "observation_retention_days", 3, 1),
        uncurated_device_retention_days=_int_in(raw, "uncurated_device_retention_days", 30, 0),
        closed_lease_retention_days=_int_in(raw, "closed_lease_retention_days", 30, 0),
        service_retention_days=_int_in(raw, "service_retention_days", 30, 0),
        history_retention_days=_int_in(raw, "history_retention_days", 365, 0),
        ip_match_window_min=_int_in(raw, "ip_match_window_min", 10, 1),
        router=router,
        home_assistant=home_assistant,
        bluetooth=bluetooth,
        collectors=collectors,
        allowed_hosts=tuple(hosts),
        presence_grace_min=_opt_int_in(raw, "presence_grace_min", 1),
        mobile_presence_grace_min=_opt_int_in(raw, "mobile_presence_grace_min", 1),
        notify=_notify_settings(raw, env),
        hubitat=hubitat,
    )
