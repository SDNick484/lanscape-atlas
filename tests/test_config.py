from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest

from lanscape_atlas.config import CollectorSettings, HubitatSettings, load_settings
from lanscape_atlas.presence import PRESENCE_COLLECTORS, presence_timing

ROOT = Path(__file__).resolve().parent.parent


def test_defaults_without_file(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "missing.toml", env={})
    assert s.data_dir == Path("/var/lib/lanscape-atlas")
    assert (s.bind_host, s.bind_port, s.scan_interface) == ("127.0.0.1", 8720, "eth0")
    assert s.api_token is None and s.router is None
    assert (s.observation_retention_days, s.ip_match_window_min) == (3, 10)
    assert s.collectors["asusrouter"].enabled is False
    assert s.collectors["arp"].interval_s == 300 and s.collectors["arp"].enabled
    assert s.collectors["nmap_light"].cron == "17 3 * * *"
    assert s.collectors["nmap_light"].interval_s is None
    assert s.collectors["nmap_light"].timeout_s == 1800


def test_data_dir_env_sets_default_and_config_path(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("bind_port = 9000\n")
    s = load_settings(env={"LANSCAPE_DATA_DIR": str(tmp_path)})
    assert s.data_dir == tmp_path and s.bind_port == 9000


def test_env_overrides_password_and_token(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text(
        'api_token = "file"\n[router]\nhost = "192.0.2.1"\nusername = "u"\npassword = "x"\n'
    )
    s = load_settings(p, env={"LANSCAPE_ROUTER_PASSWORD": "envpw", "LANSCAPE_API_TOKEN": "tok"})
    assert s.router is not None and s.router.password == "envpw" and s.router.use_ssl is True
    assert s.api_token == "tok"
    assert s.collectors["asusrouter"].enabled is True


def test_empty_token_is_none_and_empty_router_host_disables(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text('api_token = ""\n[router]\nhost = ""\n[collectors.asusrouter]\nenabled = true\n')
    s = load_settings(p, env={})
    assert s.api_token is None and s.router is None
    assert s.collectors["asusrouter"].enabled is False


def test_collector_override(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text("[collectors.arp]\nenabled = false\ninterval_s = 60\n")
    s = load_settings(p, env={})
    assert s.collectors["arp"].enabled is False and s.collectors["arp"].interval_s == 60
    assert s.collectors["arp"].timeout_s == 60


@pytest.mark.parametrize(
    "text,key",
    [
        ('bind_port = "80"\n', "bind_port"),
        ("bind_port = true\n", "bind_port"),
        ('[router]\nhost = "h"\nuse_ssl = "yes"\n', "use_ssl"),
        ("[collectors.arp]\ninterval_s = 1.5\n", "interval_s"),
        ("[collectors.bogus]\nenabled = true\n", "bogus"),
        ('[collectors.arp]\ntimeout_s = "x"\n', "timeout_s"),
    ],
)
def test_bad_types_name_key(tmp_path: Path, text: str, key: str) -> None:
    p = tmp_path / "c.toml"
    p.write_text(text)
    with pytest.raises(ValueError, match=key):
        load_settings(p, env={})


def test_settings_frozen(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "x.toml", env={})
    with pytest.raises(AttributeError):
        s.bind_port = 1  # type: ignore[misc]


def test_example_config_parses() -> None:
    s = load_settings(ROOT / "config.example.toml", env={})
    assert s.router is not None and s.router.host == "192.0.2.1" and s.router.password == ""
    assert s.api_token is None
    assert s.collectors["asusrouter"].enabled is True
    assert s.collectors["mdns"].interval_s == 60 and s.collectors["ssdp"].timeout_s == 10


def test_secrets_not_in_repr(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text('[router]\nhost = "192.0.2.1"\n')
    s = load_settings(
        p, env={"LANSCAPE_ROUTER_PASSWORD": "s3cret-test", "LANSCAPE_API_TOKEN": "s3cret-test"}
    )
    assert s.router is not None and s.api_token == "s3cret-test"
    assert "s3cret-test" not in repr(s)
    assert "s3cret-test" not in repr(s.router)


def test_allowed_hosts_setting(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "missing.toml", env={}).allowed_hosts == ()
    p = tmp_path / "c.toml"
    p.write_text('allowed_hosts = ["atlas.example.com", "atlas.lan:*"]\n')
    s = load_settings(p, env={})
    assert s.allowed_hosts == ("atlas.example.com", "atlas.lan:*")
    for bad in ('allowed_hosts = "atlas.example.com"\n', "allowed_hosts = [1]\n"):
        p.write_text(bad)
        with pytest.raises(ValueError, match="allowed_hosts"):
            load_settings(p, env={})


def _ha(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "c.toml"
    p.write_text(body)
    return p


def test_home_assistant_absent_is_none(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "missing.toml", env={}).home_assistant is None
    p = _ha(tmp_path, '[home_assistant]\nurl = ""\n')
    assert load_settings(p, env={}).home_assistant is None


def test_home_assistant_loaded(tmp_path: Path) -> None:
    p = _ha(
        tmp_path,
        '[home_assistant]\nurl = "http://192.0.2.10:8123/"\ntoken = "tok"\nverify_tls = false\n',
    )
    ha = load_settings(p, env={}).home_assistant
    assert ha is not None
    assert (ha.url, ha.token, ha.verify_tls) == ("http://192.0.2.10:8123", "tok", False)


def test_ha_token_env_overrides_file(tmp_path: Path) -> None:
    p = _ha(tmp_path, '[home_assistant]\nurl = "https://192.0.2.10:8123"\ntoken = "file"\n')
    ha = load_settings(p, env={"LANSCAPE_HA_TOKEN": "envtok"}).home_assistant
    assert ha is not None and ha.token == "envtok"


def test_ha_url_must_be_http_or_https(tmp_path: Path) -> None:
    p = _ha(tmp_path, '[home_assistant]\nurl = "ftp://192.0.2.10"\ntoken = "t"\n')
    with pytest.raises(ValueError, match="home_assistant.url"):
        load_settings(p, env={})


def test_ha_url_without_token_is_error(tmp_path: Path) -> None:
    p = _ha(tmp_path, '[home_assistant]\nurl = "http://192.0.2.10:8123"\ntoken = ""\n')
    with pytest.raises(ValueError, match="home_assistant.token"):
        load_settings(p, env={"LANSCAPE_HA_TOKEN": ""})


def test_bluetooth_defaults(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "missing.toml", env={})
    assert (s.bluetooth.retention_days, s.bluetooth.flush_s) == (14, 60)
    assert s.bluetooth.snapshot_s == 30
    assert s.bluetooth.candidate_min_rssi == -80


def test_bluetooth_candidate_min_rssi(tmp_path: Path) -> None:
    s = load_settings(_ha(tmp_path, "[bluetooth]\ncandidate_min_rssi = -72\n"), env={})
    assert s.bluetooth.candidate_min_rssi == -72
    for bad in ("1", "-128", "-70.5", '"-70"'):
        with pytest.raises(ValueError, match="candidate_min_rssi"):
            load_settings(_ha(tmp_path, f"[bluetooth]\ncandidate_min_rssi = {bad}\n"), env={})


def test_bluetooth_retention_must_be_positive(tmp_path: Path) -> None:
    for body in (
        "[bluetooth]\nretention_days = 0\n",
        "[bluetooth]\nretention_days = -3\n",
        "[bluetooth]\nflush_s = 0\n",
        '[bluetooth]\nretention_days = "7"\n',
        "[bluetooth]\nsnapshot_s = 0\n",
        "[bluetooth]\nsnapshot_s = -60\n",
        "[bluetooth]\nsnapshot_s = 1.5\n",
    ):
        with pytest.raises(ValueError, match="bluetooth"):
            load_settings(_ha(tmp_path, body), env={})
    s = load_settings(
        _ha(tmp_path, "[bluetooth]\nretention_days = 7\nflush_s = 30\nsnapshot_s = 45\n"), env={}
    )
    assert (s.bluetooth.retention_days, s.bluetooth.flush_s) == (7, 30)
    assert s.bluetooth.snapshot_s == 45


def test_example_config_documents_snapshot_s() -> None:
    text = (Path(__file__).parent.parent / "config.example.toml").read_text()
    assert "snapshot_s = 30" in text
    assert "candidate_min_rssi = -80" in text


def test_settings_repr_hides_ha_token(tmp_path: Path) -> None:
    p = _ha(tmp_path, '[home_assistant]\nurl = "http://192.0.2.10:8123"\ntoken = "s3cret-ha"\n')
    s = load_settings(p, env={})
    assert s.home_assistant is not None and s.home_assistant.token == "s3cret-ha"
    assert "s3cret-ha" not in repr(s) and "s3cret-ha" not in repr(s.home_assistant)


@pytest.mark.parametrize(
    "text,key",
    [
        ("bind_port = 0\n", "bind_port"),
        ("bind_port = 65536\n", "bind_port"),
        ("observation_retention_days = 0\n", "observation_retention_days"),
        ("observation_retention_days = -3\n", "observation_retention_days"),
        ("ip_match_window_min = 0\n", "ip_match_window_min"),
        ("uncurated_device_retention_days = -1\n", "uncurated_device_retention_days"),
        ("closed_lease_retention_days = -1\n", "closed_lease_retention_days"),
        ("service_retention_days = -1\n", "service_retention_days"),
        ("history_retention_days = -1\n", "history_retention_days"),
        ("[collectors.arp]\ninterval_s = 0\n", "collectors.arp.interval_s"),
        ("[collectors.arp]\ntimeout_s = 0\n", "collectors.arp.timeout_s"),
        ("[collectors.arp]\ntimeout_s = -1.5\n", "collectors.arp.timeout_s"),
    ],
)
def test_range_checks_name_key_and_bounds(tmp_path: Path, text: str, key: str) -> None:
    with pytest.raises(ValueError, match=rf"config key '{key}' must be"):
        load_settings(_ha(tmp_path, text), env={})


def test_range_checks_accept_bounds(tmp_path: Path) -> None:
    body = (
        "bind_port = 65535\nobservation_retention_days = 1\nip_match_window_min = 1\n"
        "[collectors.arp]\ninterval_s = 1\ntimeout_s = 0.5\n"
    )
    s = load_settings(_ha(tmp_path, body), env={})
    assert s.bind_port == 65535
    assert (s.observation_retention_days, s.ip_match_window_min) == (1, 1)
    assert s.collectors["arp"].interval_s == 1 and s.collectors["arp"].timeout_s == 0.5
    assert load_settings(_ha(tmp_path, "bind_port = 1\n"), env={}).bind_port == 1


def test_interval_on_cron_collector_clears_cron(tmp_path: Path) -> None:
    s = load_settings(_ha(tmp_path, "[collectors.nmap_light]\ninterval_s = 3600\n"), env={})
    assert s.collectors["nmap_light"].interval_s == 3600
    assert s.collectors["nmap_light"].cron is None


def test_cron_on_interval_collector_clears_interval(tmp_path: Path) -> None:
    s = load_settings(_ha(tmp_path, '[collectors.arp]\ncron = "0 4 * * *"\n'), env={})
    assert s.collectors["arp"].cron == "0 4 * * *"
    assert s.collectors["arp"].interval_s is None


def test_interval_and_cron_together_is_error(tmp_path: Path) -> None:
    body = '[collectors.arp]\ninterval_s = 60\ncron = "0 4 * * *"\n'
    with pytest.raises(ValueError, match="collectors.arp.interval_s.*collectors.arp.cron"):
        load_settings(_ha(tmp_path, body), env={})


@pytest.mark.parametrize("cron", ['""', '"60 * * * *"', '"1 2 3"', '"a b c d e"', '"*/0 * * * *"'])
def test_invalid_cron_fails_at_load(tmp_path: Path, cron: str) -> None:
    body = f"[collectors.nmap_light]\ncron = {cron}\n"
    with pytest.raises(ValueError, match="collectors.nmap_light.cron"):
        load_settings(_ha(tmp_path, body), env={})


def test_valid_cron_is_kept(tmp_path: Path) -> None:
    s = load_settings(_ha(tmp_path, '[collectors.nmap_light]\ncron = "*/15 1-5 * * 1-5"\n'), env={})
    assert s.collectors["nmap_light"].cron == "*/15 1-5 * * 1-5"
    assert s.collectors["nmap_light"].interval_s is None


def test_unknown_keys_warn_once_each_and_still_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    body = (
        "bind_prot = 9000\n"
        '[router]\nhost = "192.0.2.1"\nusrname = "u"\n'
        "[bluetooth]\nflush = 30\n"
        "[collectors.arp]\ninterval = 60\n"
        "[extra]\nfoo = 1\n"
    )
    with caplog.at_level("WARNING", logger="lanscape_atlas.config"):
        s = load_settings(_ha(tmp_path, body), env={})
    assert s.bind_port == 8720 and s.router is not None and s.router.host == "192.0.2.1"
    messages = [r.getMessage() for r in caplog.records if r.name == "lanscape_atlas.config"]
    assert len(messages) == 5
    assert any("'bind_prot'" in m and "top-level" in m for m in messages)
    assert any("'usrname'" in m and "[router]" in m for m in messages)
    assert any("'flush'" in m and "[bluetooth]" in m for m in messages)
    assert any("'interval'" in m and "[collectors.arp]" in m for m in messages)
    assert any("'extra'" in m for m in messages)


def test_known_keys_do_not_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    body = (
        'api_token = "t"\nallowed_hosts = ["atlas.example.com"]\n'
        '[router]\nhost = "192.0.2.1"\npassword = "x"\nuse_ssl = false\n'
        '[home_assistant]\nurl = "http://192.0.2.10:8123"\ntoken = "t"\nverify_tls = false\n'
        "[bluetooth]\nretention_days = 7\nflush_s = 30\nsnapshot_s = 30\n"
        "candidate_min_rssi = -70\n"
        '[collectors.nmap_light]\nenabled = true\ncron = "17 3 * * *"\ntimeout_s = 60\n'
    )
    with caplog.at_level("WARNING", logger="lanscape_atlas.config"):
        load_settings(_ha(tmp_path, body), env={})
    assert [r for r in caplog.records if r.name == "lanscape_atlas.config"] == []


def test_example_config_loads_without_warnings(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="lanscape_atlas.config"):
        load_settings(ROOT / "config.example.toml", env={})
    assert [r for r in caplog.records if r.name == "lanscape_atlas.config"] == []


def test_presence_grace_defaults_to_derived_and_loads_overrides(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "missing.toml", env={})
    assert (s.presence_grace_min, s.mobile_presence_grace_min) == (None, None)
    p = tmp_path / "c.toml"
    p.write_text("presence_grace_min = 45\nmobile_presence_grace_min = 90\n")
    s = load_settings(p, env={})
    assert (s.presence_grace_min, s.mobile_presence_grace_min) == (45, 90)


@pytest.mark.parametrize(
    "text",
    ["presence_grace_min = 0\n", 'presence_grace_min = "10"\n', "mobile_presence_grace_min = -1\n"],
)
def test_presence_grace_must_be_a_positive_integer(tmp_path: Path, text: str) -> None:
    p = tmp_path / "c.toml"
    p.write_text(text)
    with pytest.raises(ValueError, match="presence_grace_min"):
        load_settings(p, env={})


def test_presence_grace_keys_are_not_flagged_unknown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    p = tmp_path / "c.toml"
    p.write_text("presence_grace_min = 20\nmobile_presence_grace_min = 60\n")
    with caplog.at_level("WARNING", logger="lanscape_atlas.config"):
        load_settings(p, env={})
    assert [r for r in caplog.records if r.name == "lanscape_atlas.config"] == []


def test_expiry_settings_default_to_30_days(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "missing.toml", env={})
    assert (
        s.uncurated_device_retention_days,
        s.closed_lease_retention_days,
        s.service_retention_days,
    ) == (30, 30, 30)


def test_expiry_settings_accept_zero_for_never_and_other_values(tmp_path: Path) -> None:
    body = (
        "uncurated_device_retention_days = 0\nclosed_lease_retention_days = 7\n"
        "service_retention_days = 90\n"
    )
    s = load_settings(_ha(tmp_path, body), env={})
    assert s.uncurated_device_retention_days == 0
    assert (s.closed_lease_retention_days, s.service_retention_days) == (7, 90)


@pytest.mark.parametrize(
    "key",
    ["uncurated_device_retention_days", "closed_lease_retention_days", "service_retention_days"],
)
def test_expiry_settings_must_be_ints(tmp_path: Path, key: str) -> None:
    with pytest.raises(ValueError, match=rf"config key '{key}' must be int"):
        load_settings(_ha(tmp_path, f'{key} = "30"\n'), env={})


def test_example_config_documents_the_expiry_settings() -> None:
    text = (ROOT / "config.example.toml").read_text()
    s = load_settings(ROOT / "config.example.toml", env={})
    for key in (
        "uncurated_device_retention_days",
        "closed_lease_retention_days",
        "service_retention_days",
    ):
        assert f"\n{key} = 30\n" in text
        assert getattr(s, key) == 30


def test_history_retention_default_zero_and_type(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "missing.toml", env={}).history_retention_days == 365
    assert (
        load_settings(_ha(tmp_path, "history_retention_days = 0\n"), env={}).history_retention_days
        == 0
    )
    assert (
        load_settings(_ha(tmp_path, "history_retention_days = 90\n"), env={}).history_retention_days
        == 90
    )
    with pytest.raises(ValueError, match="config key 'history_retention_days' must be int"):
        load_settings(_ha(tmp_path, 'history_retention_days = "365"\n'), env={})


def test_example_config_documents_history_retention() -> None:
    text = (ROOT / "config.example.toml").read_text()
    assert "\nhistory_retention_days = 365\n" in text
    assert load_settings(ROOT / "config.example.toml", env={}).history_retention_days == 365


def test_example_config_names_every_key_and_secret_variable() -> None:
    """config.example.toml mentions each key the loader reads (commented or not) and each
    secret environment variable, so a new key cannot be left out of it unnoticed."""
    from lanscape_atlas import config

    text = (ROOT / "config.example.toml").read_text()
    top_level = config._TOP_KEYS - {
        "router",
        "home_assistant",
        "bluetooth",
        "collectors",
        "notify",
        "hubitat",
    }
    for key in sorted(top_level):
        assert re.search(rf"^#? ?{key} = ", text, re.M), key
    for table, keys in config._TABLE_KEYS.items():
        body = text.split(f"[{table}]", 1)[1].split("\n[", 1)[0]
        for key in sorted(keys):
            assert re.search(rf"^#? ?{key} = ", body, re.M), f"[{table}] {key}"
    for name in (
        "LANSCAPE_ROUTER_PASSWORD",
        "LANSCAPE_HA_TOKEN",
        "LANSCAPE_API_TOKEN",
        "LANSCAPE_NOTIFY_SECRET",
    ):
        assert name in text, name


def test_example_config_bluetooth_values_are_the_defaults() -> None:
    s = load_settings(ROOT / "config.example.toml", env={})
    assert s.bluetooth == load_settings(Path("/nonexistent/config.toml"), env={}).bluetooth
    assert "flush_s = 60" in (ROOT / "config.example.toml").read_text()


def _hubitat(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "c.toml"
    p.write_text(body)
    return p


def test_hubitat_absent_is_none_and_collector_disabled(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "missing.toml", env={})
    assert s.hubitat is None
    assert s.collectors["hubitat"] == CollectorSettings(False, 120, None, 15)
    s = load_settings(_hubitat(tmp_path, '[hubitat]\nurl = ""\n'), env={})
    assert s.hubitat is None and s.collectors["hubitat"].enabled is False
    # Without a hub there is nothing to talk to, even if the collector is switched on.
    p = _hubitat(tmp_path, "[collectors.hubitat]\nenabled = true\n")
    assert load_settings(p, env={}).collectors["hubitat"].enabled is False


def test_hubitat_loaded(tmp_path: Path) -> None:
    p = _hubitat(tmp_path, '[hubitat]\nurl = "http://192.0.2.20/"\n')
    s = load_settings(p, env={})
    assert s.hubitat == HubitatSettings(url="http://192.0.2.20", retention_days=30)
    assert s.collectors["hubitat"] == CollectorSettings(True, 120, None, 15)


def test_hubitat_url_keeps_scheme_and_port(tmp_path: Path) -> None:
    p = _hubitat(tmp_path, '[hubitat]\nurl = "https://192.0.2.20:8443"\nretention_days = 7\n')
    h = load_settings(p, env={}).hubitat
    assert h == HubitatSettings(url="https://192.0.2.20:8443", retention_days=7)


@pytest.mark.parametrize(
    "url", ["ftp://192.0.2.20", "192.0.2.20", "http://", "http://192.0.2.20:99999"]
)
def test_hubitat_url_must_be_http_or_https(tmp_path: Path, url: str) -> None:
    p = _hubitat(tmp_path, f'[hubitat]\nurl = "{url}"\n')
    with pytest.raises(ValueError, match="hubitat.url"):
        load_settings(p, env={})


@pytest.mark.parametrize(
    "url",
    [
        "http://u:p@192.0.2.20",
        "http://u@192.0.2.20",
        "http://192.0.2.20/x",
        "http://192.0.2.20?a=1",
        "http://192.0.2.20#top",
    ],
)
def test_hubitat_url_rejects_userinfo_path_query(tmp_path: Path, url: str) -> None:
    p = _hubitat(tmp_path, f'[hubitat]\nurl = "{url}"\n')
    with pytest.raises(ValueError, match="hubitat.url"):
        load_settings(p, env={})


@pytest.mark.parametrize("value", ["0", "-1"])
def test_hubitat_retention_must_be_positive(tmp_path: Path, value: str) -> None:
    p = _hubitat(tmp_path, f'[hubitat]\nurl = "http://192.0.2.20"\nretention_days = {value}\n')
    with pytest.raises(ValueError, match="hubitat.retention_days"):
        load_settings(p, env={})


@pytest.mark.parametrize("value", ['"30"', "true"])
def test_hubitat_retention_must_be_an_integer(tmp_path: Path, value: str) -> None:
    p = _hubitat(tmp_path, f'[hubitat]\nurl = "http://192.0.2.20"\nretention_days = {value}\n')
    with pytest.raises(ValueError, match="retention_days"):
        load_settings(p, env={})


def test_collectors_hubitat_enabled_false_wins(tmp_path: Path) -> None:
    p = _hubitat(
        tmp_path,
        '[hubitat]\nurl = "http://192.0.2.20"\n[collectors.hubitat]\nenabled = false\n',
    )
    s = load_settings(p, env={})
    assert s.hubitat is not None and s.collectors["hubitat"].enabled is False


def test_collectors_hubitat_overrides_interval_and_timeout(tmp_path: Path) -> None:
    p = _hubitat(
        tmp_path,
        '[hubitat]\nurl = "http://192.0.2.20"\n'
        "[collectors.hubitat]\ninterval_s = 300\ntimeout_s = 5\n",
    )
    assert load_settings(p, env={}).collectors["hubitat"] == CollectorSettings(True, 300, None, 5)


def test_hubitat_keys_are_not_flagged_unknown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    p = _hubitat(tmp_path, '[hubitat]\nurl = "http://192.0.2.20"\nretention_days = 10\n')
    with caplog.at_level("WARNING", logger="lanscape_atlas.config"):
        load_settings(p, env={})
    assert [r for r in caplog.records if r.name == "lanscape_atlas.config"] == []


def test_grace_follows_slow_hubitat_interval(tmp_path: Path) -> None:
    assert "hubitat" in PRESENCE_COLLECTORS
    p = _hubitat(
        tmp_path,
        '[hubitat]\nurl = "http://192.0.2.20"\n[collectors.hubitat]\ninterval_s = 900\n',
    )
    timing = presence_timing(load_settings(p, env={}))
    assert timing.grace == timedelta(minutes=30)
    assert timing.mobile_grace == timedelta(minutes=90)


def test_disabled_hubitat_does_not_stretch_the_grace(tmp_path: Path) -> None:
    p = _hubitat(tmp_path, "[collectors.hubitat]\ninterval_s = 900\n")
    assert presence_timing(load_settings(p, env={})).grace == timedelta(minutes=10)


def test_example_config_hubitat_is_optional_and_valid() -> None:
    text = (ROOT / "config.example.toml").read_text()
    assert "# [hubitat]" in text and "\n[hubitat]" not in text
    assert load_settings(ROOT / "config.example.toml", env={}).hubitat is None


PIN = "0f" * 32
PIN_COLONS = ":".join(["0F"] * 32)


def _router(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text("[router]\n" + body, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "value",
    [PIN, PIN.upper(), PIN_COLONS, PIN_COLONS.lower(), f"  {PIN}  "],
    ids=["plain", "upper", "colons-upper", "colons-lower", "spaces"],
)
def test_router_tls_sha256_spellings(tmp_path: Path, value: str) -> None:
    path = _router(tmp_path, f'host = "192.0.2.1"\ntls_sha256 = "{value}"\n')
    router = load_settings(path, env={}).router
    assert router is not None and router.tls_sha256 == PIN


@pytest.mark.parametrize("body", ["", 'tls_sha256 = ""\n'], ids=["absent", "empty"])
def test_router_tls_sha256_unset(tmp_path: Path, body: str) -> None:
    router = load_settings(_router(tmp_path, 'host = "192.0.2.1"\n' + body), env={}).router
    assert router is not None and router.tls_sha256 is None


@pytest.mark.parametrize(
    "value",
    [
        PIN[:-1],
        PIN + "0",
        "zz" * 32,
        PIN_COLONS.replace(":", "-"),
        PIN[:2] + ":" + PIN[2:],  # colons between every pair, or none
        PIN_COLONS + ":",
        f"SHA256={PIN}",
    ],
)
@pytest.mark.parametrize("host", ["192.0.2.1", ""], ids=["on", "off"])
def test_router_tls_sha256_malformed(tmp_path: Path, value: str, host: str) -> None:
    path = _router(tmp_path, f'host = "{host}"\ntls_sha256 = "{value}"\n')
    with pytest.raises(ValueError, match=re.escape("router.tls_sha256")) as ei:
        load_settings(path, env={})
    assert value not in str(ei.value)


def test_router_tls_sha256_needs_ssl(tmp_path: Path) -> None:
    path = _router(tmp_path, f'host = "192.0.2.1"\nuse_ssl = false\ntls_sha256 = "{PIN}"\n')
    with pytest.raises(ValueError, match=re.escape("router.tls_sha256")) as ei:
        load_settings(path, env={})
    assert "router.use_ssl" in str(ei.value)


def test_router_tls_sha256_is_a_known_key(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    load_settings(_router(tmp_path, f'host = "192.0.2.1"\ntls_sha256 = "{PIN}"\n'), env={})
    assert "unknown key" not in caplog.text
