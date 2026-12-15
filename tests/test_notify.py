"""Notifications (lanscape_atlas.notify): config, debounce, start-up quiet and delivery.

Delivery tests post to a fake HTTP server on 127.0.0.1; nothing here touches the network.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from helpers.fake_hubitat import fixture_json
from lanscape_atlas.config import NotifySettings, load_settings, parse_quiet_hours
from lanscape_atlas.events import EventBus
from lanscape_atlas.ingest import Ingestor
from lanscape_atlas.notify import (
    MAX_ATTEMPTS,
    QUEUE_SIZE,
    Notifier,
    build_notice,
    in_quiet_hours,
    ntfy_publish_url,
)
from lanscape_atlas.observation import Observation
from lanscape_atlas.service import Service
from lanscape_atlas.service.queries import DeviceSummary
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

MAC_A = "00:00:5e:00:53:0a"
MAC_B = "00:00:5e:00:53:0b"
MAC_C = "00:00:5e:00:53:0c"
MAC_RANDOM = "02:00:5e:00:53:01"
SECRET = "s3cret-token-do-not-log"


def obs(mac: str, seen_at: Any, ipv4: str | None = None, hostname: str | None = None):
    return Observation(
        source="arp",
        seen_at=seen_at,
        iface_kind="wifi",
        mac=mac,
        ipv4=ipv4,
        hostname=hostname,
        attrs={},
    )


def notify_settings(**kw: Any) -> NotifySettings:
    base: dict[str, Any] = {"url": "http://127.0.0.1:9/hook", "hold_min": 5}
    return NotifySettings(**{**base, **kw})


async def until(cond: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


class Recorder:
    """A poster that records instead of sending."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    async def __call__(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> int:
        self.calls.append((url, body, headers))
        return 200

    @property
    def events(self) -> list[tuple[str, int]]:
        return [(b["event"], b["device"]["id"]) for _, b, _ in self.calls]


class Harness:
    def __init__(self, notifier: Notifier, task: asyncio.Task[None], poster: Any) -> None:
        self.n = notifier
        self.task = task
        self.poster = poster

    async def idle(self) -> None:
        """Wait for two full passes with nothing waiting, so every event was judged."""
        start = self.n.passes
        await until(lambda: self.n.passes >= start + 2 and self.n.health().queued == 0)

    async def settle(self, clock: Any) -> None:
        """Wait for the start-up quiet period to be known, then move the clock past it."""
        await until(lambda: self.n.startup_quiet_until is not None)
        until_t = self.n.startup_quiet_until
        assert until_t is not None
        if clock.now < until_t:
            clock.now = until_t
        await self.idle()


@pytest.fixture
async def start(
    db: Any, svc: Service, events: EventBus, ing: Ingestor, clock: Any
) -> AsyncIterator[Callable[..., Any]]:
    tasks: list[asyncio.Task[None]] = []

    async def _start(
        settings: NotifySettings | None = None,
        *,
        cls: type[Notifier] = Notifier,
        poster: Any = None,
        ingestor: Ingestor | None = None,
        **kw: Any,
    ) -> Harness:
        poster = poster if poster is not None else Recorder()
        n = cls(
            settings or notify_settings(),
            svc,
            ingestor or ing,
            clock,
            tz=UTC,
            poster=poster,
            tick_s=0.005,
            retry_base_s=0.001,
            retry_cap_s=0.01,
            **kw,
        )
        n.attach(events)
        task = asyncio.create_task(n.run())
        tasks.append(task)
        await until(lambda: n.passes > 0)
        return Harness(n, task, poster)

    yield _start
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ------------------------------------------------------------------ config


def write_cfg(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(body)
    return p


def test_no_notify_table_means_off(tmp_path):
    assert load_settings(write_cfg(tmp_path, ""), env={}).notify is None
    cfg = write_cfg(tmp_path, '[notify]\nurl = ""\n')
    assert load_settings(cfg, env={}).notify is None


def test_notify_defaults_and_values(tmp_path):
    cfg = write_cfg(
        tmp_path,
        '[notify]\nurl = "https://ntfy.example.com/atlas"\nkind = "ntfy"\n'
        'events = ["new_device", "offline"]\nhold_min = 0\nquiet_hours = "22:30-07:00"\n'
        "random_macs = true\ntimeout_s = 3\n",
    )
    n = load_settings(cfg, env={}).notify
    assert n is not None
    assert (n.kind, n.events, n.hold_min, n.random_macs, n.timeout_s) == (
        "ntfy",
        ("new_device", "offline"),
        0,
        True,
        3.0,
    )
    assert n.quiet_hours == (time(22, 30), time(7, 0))
    assert n.secret is None
    d = load_settings(write_cfg(tmp_path, '[notify]\nurl = "http://192.0.2.5/hook"\n'), env={})
    assert d.notify is not None
    assert (d.notify.kind, d.notify.events, d.notify.hold_min) == (
        "webhook",
        ("new_device", "online", "offline"),
        5,
    )
    assert d.notify.quiet_hours is None and not d.notify.random_macs


def test_notify_secret_from_env_wins_and_stays_out_of_repr(tmp_path):
    cfg = write_cfg(tmp_path, '[notify]\nurl = "https://hooks.example.com/x"\nsecret = "file"\n')
    s = load_settings(cfg, env={"LANSCAPE_NOTIFY_SECRET": SECRET})
    assert s.notify is not None and s.notify.secret == SECRET
    assert SECRET not in repr(s) and "hooks.example.com" not in repr(s.notify)
    assert load_settings(cfg, env={}).notify.secret == "file"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('url = "ftp://hooks.example.com/x"', "http:// or https://"),
        ('url = "file:///etc/passwd"', "http:// or https://"),
        ('url = "https://user:pw@hooks.example.com/x"', "must not contain a user"),
        ('url = "https://hooks.example.com/x#frag"', "fragment"),
        ('url = "https://"', "no host"),
        ('url = "https://hooks.example.com:99999/x"', "not a valid URL"),
        ('url = "https://ntfy.example.com/"\nkind = "ntfy"', "ntfy topic URL"),
        ('url = "https://ntfy.example.com/a b"\nkind = "ntfy"', "ntfy topic URL"),
        ('url = "https://ntfy.example.com/t?x=1"\nkind = "ntfy"', "ntfy topic URL"),
        ('url = "https://hooks.example.com/x"\nkind = "email"', "notify.kind"),
        ('url = "https://hooks.example.com/x"\nevents = ["joined"]', "notify.events"),
        ('url = "https://hooks.example.com/x"\nhold_min = -1', "notify.hold_min"),
        ('url = "https://hooks.example.com/x"\ntimeout_s = 0', "notify.timeout_s"),
        ('url = "https://hooks.example.com/x"\nquiet_hours = "22-7"', "quiet_hours"),
        ('url = "https://hooks.example.com/x"\nquiet_hours = "07:00-07:00"', "different"),
        ('url = "https://hooks.example.com/x"\nsecret = "a\\nb"', "printable ASCII"),
    ],
)
def test_notify_config_refused(tmp_path, body, match):
    with pytest.raises(ValueError, match=match):
        load_settings(write_cfg(tmp_path, f"[notify]\n{body}\n"), env={})


def test_unknown_notify_key_warns(tmp_path, caplog):
    cfg = write_cfg(tmp_path, '[notify]\nurl = "https://hooks.example.com/x"\nurll = "x"\n')
    with caplog.at_level(logging.WARNING):
        load_settings(cfg, env={})
    assert "unknown key 'urll' in [notify]" in caplog.text


def test_quiet_hours_window():
    night = parse_quiet_hours("22:00-07:00")
    assert in_quiet_hours(time(23, 0), night) and in_quiet_hours(time(6, 59), night)
    assert in_quiet_hours(time(22, 0), night) and not in_quiet_hours(time(7, 0), night)
    assert not in_quiet_hours(time(12, 0), night)
    day = parse_quiet_hours("09:00-17:00")
    assert in_quiet_hours(time(9, 0), day) and not in_quiet_hours(time(17, 0), day)
    assert not in_quiet_hours(time(3, 0), None)
    assert parse_quiet_hours("") is None


def test_ntfy_publish_url_splits_topic():
    assert ntfy_publish_url("https://ntfy.example.com/atlas") == (
        "https://ntfy.example.com/",
        "atlas",
    )
    assert ntfy_publish_url("https://example.com/ntfy/atlas/") == (
        "https://example.com/ntfy/",
        "atlas",
    )


# ------------------------------------------------------------------ new devices


async def test_new_device_notifies_once(start, ing, clock):
    ing.ingest([obs(MAC_A, clock(), "192.0.2.10", "printer")])  # not a first start
    h = await start()
    ing.ingest([obs(MAC_B, clock(), "192.0.2.11")])
    ing.ingest([obs(MAC_B, clock() + timedelta(seconds=30), "192.0.2.11")])
    await until(lambda: len(h.poster.calls) == 1)
    await h.idle()
    url, body, _ = h.poster.calls[0]
    assert url == "http://127.0.0.1:9/hook"
    assert body["event"] == "new_device"
    assert body["device"]["macs"] == [MAC_B] and body["device"]["ipv4"] == "192.0.2.11"
    assert body["title"] == "New device on the network"
    assert MAC_B in body["message"]
    assert len(h.poster.calls) == 1


async def test_random_mac_device_is_skipped_by_default(start, ing, clock):
    ing.ingest([obs(MAC_A, clock())])
    h = await start()
    ing.ingest([obs(MAC_RANDOM, clock())])
    await h.idle()
    assert h.poster.calls == []


async def test_random_mac_device_notifies_when_enabled(start, ing, clock):
    ing.ingest([obs(MAC_A, clock())])
    h = await start(notify_settings(random_macs=True))
    ing.ingest([obs(MAC_RANDOM, clock())])
    await until(lambda: len(h.poster.calls) == 1)
    assert h.poster.events[0][0] == "new_device"


async def test_new_device_off_when_not_in_events(start, ing, clock):
    ing.ingest([obs(MAC_A, clock())])
    h = await start(notify_settings(events=("online", "offline")))
    ing.ingest([obs(MAC_B, clock())])
    await h.idle()
    assert h.poster.calls == []


async def test_first_start_inventory_is_not_announced(start, ing, clock):
    h = await start()  # empty database: what the first scans find is the inventory
    ing.ingest([obs(MAC_A, clock()), obs(MAC_B, clock())])
    await h.settle(clock)
    assert h.poster.calls == []
    ing.ingest([obs(MAC_C, clock())])  # after the quiet period a newcomer is news
    await until(lambda: len(h.poster.calls) == 1)
    assert h.poster.events[0][0] == "new_device"


def hub_poll(at: Any, *, without: tuple[int, ...] = ()) -> HubitatPoll:
    """The Hubitat fixture poll at ``at``, without the listed Hubitat device ids."""
    nodes = tuple(
        n
        for n in parse_details(fixture_json("hubitat_zwave_details.json"))
        if n.device_id not in without
    )
    rooms, room_of, driver_of = parse_rooms(fixture_json("hubitat_rooms.json"))
    return HubitatPoll(at, nodes, rooms, room_of, driver_of)


async def test_zwave_new_device_notice(start, ing, clock):
    """Spec 5.4: a Z-Wave device has no IP or MAC, so the detail is Z-Wave and its room."""
    ing.ingest_zwave(hub_poll(clock(), without=(101,)))  # the baseline, not announced
    h = await start()
    ing.ingest_zwave(hub_poll(clock() + timedelta(minutes=2)))  # Light 1 joins
    await until(lambda: len(h.poster.calls) == 1)
    await h.idle()
    (_, body, _) = h.poster.calls[0]
    assert body["event"] == "new_device"
    assert body["title"] == "New device on the network"
    assert body["message"] == "Light 1 (Z-Wave, Room A)"
    device = body["device"]
    assert device["name"] == "Light 1"
    assert device["ipv4"] is None and device["macs"] == []
    assert device["vendor"] == "Zooz Zen76 S2 Switch"  # still in the payload, not the message
    assert set(device) == {"id", "name", "type", "vendor", "ipv4", "macs", "online", "trust"}


async def test_zwave_first_seen_not_treated_as_random(start, ing, clock, events):
    """A Z-Wave first sighting has no MAC and is_random false: announced with random_macs off."""
    ing.ingest_zwave(hub_poll(clock(), without=(110,)))
    h = await start(notify_settings(random_macs=False))
    ing.ingest_zwave(hub_poll(clock() + timedelta(minutes=2)))  # Light 10, in no room
    await until(lambda: len(h.poster.calls) == 1)
    first = [e.payload for e in events.recorded if e.name == "device.first_seen"]
    assert len(first) == 1 and first[0]["mac"] is None and first[0]["is_random"] is False
    assert h.poster.calls[0][1]["message"] == "Light 10 (Z-Wave)"


def test_build_notice_detail_only_without_ip_or_mac():
    """The Z-Wave detail stands in only when the device has no IP and no MAC."""
    d = DeviceSummary(
        id=1,
        name="Light 1",
        type="switch",
        icon=None,
        online=True,
        ipv4=None,
        macs=[],
        vendor="Generic Switch",
        place=None,
        ap_node=None,
        band=None,
        service_count=0,
        last_seen="2026-01-01T00:00:00Z",
        trust="new",
    )
    at = datetime(2026, 1, 1, tzinfo=UTC)
    assert build_notice("new_device", at, d).message == "Light 1 (Generic Switch)"
    assert (
        build_notice("new_device", at, d, zwave_detail="Z-Wave, Room A").message
        == "Light 1 (Z-Wave, Room A)"
    )
    with_mac = replace(d, macs=[MAC_A])
    assert (
        build_notice("new_device", at, with_mac, zwave_detail="Z-Wave").message
        == f"Light 1 ({MAC_A}, Generic Switch)"
    )
    assert build_notice("offline", at, d, zwave_detail="Z-Wave").message == "Light 1 went offline"


# ------------------------------------------------------------------ online / offline


def _opt_in(svc: Service, *device_ids: int) -> None:
    for device_id in device_ids:
        svc.update_device("user", device_id, {"notify_presence": True})


def _seed(ing: Ingestor, clock: Any, *macs: str, opt_in: bool = True) -> list[int]:
    ing.ingest([obs(m, clock()) for m in macs])
    sql = "select device_id from interface where address = ?"
    ids = [int(ing.conn.execute(sql, (m,)).fetchone()[0]) for m in macs]
    if opt_in:
        _opt_in(ing.service, *ids)
    return ids


async def test_offline_notifies_after_it_has_held(start, ing, clock):
    (a,) = _seed(ing, clock, MAC_A)
    h = await start()
    await h.settle(clock)
    clock.now += ing.grace + timedelta(minutes=1)
    ing.refresh_presence()  # A goes offline
    await h.idle()
    assert h.poster.calls == []  # not yet held for hold_min
    clock.now += timedelta(minutes=5)
    await until(lambda: len(h.poster.calls) == 1)
    assert h.poster.events == [("offline", a)]
    assert h.poster.calls[0][1]["message"].endswith("went offline")
    ing.refresh_presence()
    clock.now += timedelta(minutes=10)
    await h.idle()
    assert len(h.poster.calls) == 1  # still offline: nothing more
    ing.ingest([obs(MAC_A, clock())])  # back
    clock.now += timedelta(minutes=5)
    await until(lambda: len(h.poster.calls) == 2)
    assert h.poster.events[1] == ("online", a)


async def test_flap_within_hold_sends_nothing(start, ing, clock):
    _seed(ing, clock, MAC_A)
    h = await start()
    await h.settle(clock)
    clock.now += ing.grace + timedelta(minutes=1)
    ing.refresh_presence()  # offline
    await h.idle()
    clock.now += timedelta(minutes=2)
    ing.ingest([obs(MAC_A, clock())])  # back after 2 of the 5 minutes
    await h.idle()
    clock.now += timedelta(minutes=30)
    ing.ingest([obs(MAC_A, clock())])
    await h.idle()
    assert h.poster.calls == []


async def test_hold_zero_sends_at_once(start, ing, clock):
    _seed(ing, clock, MAC_A)
    h = await start(notify_settings(hold_min=0))
    await h.settle(clock)
    clock.now += ing.grace + timedelta(minutes=1)
    ing.refresh_presence()
    await until(lambda: len(h.poster.calls) == 1)
    assert h.poster.events[0][0] == "offline"


async def test_presence_needs_the_device_opt_in(start, ing, clock):
    _seed(ing, clock, MAC_A, opt_in=False)
    h = await start()
    await h.settle(clock)
    clock.now += ing.grace + timedelta(minutes=1)
    ing.refresh_presence()
    clock.now += timedelta(minutes=6)
    await h.idle()
    assert h.poster.calls == []


async def test_only_listed_presence_events_are_sent(start, ing, clock):
    _seed(ing, clock, MAC_A)
    h = await start(notify_settings(events=("new_device", "offline")))
    await h.settle(clock)
    clock.now += ing.grace + timedelta(minutes=1)
    ing.refresh_presence()
    clock.now += timedelta(minutes=6)
    await until(lambda: len(h.poster.calls) == 1)
    ing.ingest([obs(MAC_A, clock())])
    clock.now += timedelta(minutes=6)
    await h.idle()
    await h.idle()
    assert [e for e, _ in h.poster.events] == ["offline"]


async def test_quiet_hours_suppress_and_count(start, ing, clock):
    ing.ingest([obs(MAC_A, clock())])
    # The clock reads 00:00 UTC and the notifier's zone is UTC.
    h = await start(notify_settings(quiet_hours=(time(23, 0), time(6, 0))))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: h.n.health().quiet == 1)
    await h.idle()
    assert h.poster.calls == []


async def test_nothing_sent_on_restart(db, svc, events, oui, start, clock):
    """Restart after downtime: devices back, gone and returning are the baseline, not news."""
    first = Ingestor(db, svc, EventBus(), oui, clock)
    first.ingest([obs(MAC_A, clock()), obs(MAC_B, clock()), obs(MAC_C, clock())])
    clock.now += first.grace + timedelta(minutes=1)
    first.ingest([obs(MAC_A, clock()), obs(MAC_B, clock())])
    first.refresh_presence()  # C offline before the shutdown
    _opt_in(svc, *(int(r[0]) for r in db.execute("select id from device")))
    # Down for an hour, then a fresh process on the same database.
    clock.now += timedelta(hours=1)
    ing = Ingestor(db, svc, events, oui, clock)
    ing.hold_offline_sweep(["arp"])
    h = await start(ingestor=ing)
    ing.ingest([obs(MAC_A, clock()), obs(MAC_C, clock())])  # A still here, C came back
    ing.note_collector_run("arp")
    ing.refresh_presence()  # sweep released: B, gone during the downtime, goes offline
    assert {e.name for e in events.recorded} >= {"device.online", "device.offline"}
    await h.settle(clock)
    clock.now += timedelta(minutes=30)
    ing.ingest([obs(MAC_A, clock()), obs(MAC_C, clock())])
    await h.idle()
    assert h.poster.calls == []
    # Still alive: B returning now is a real change.
    ing.ingest([obs(MAC_B, clock())])
    clock.now += timedelta(minutes=6)
    await until(lambda: len(h.poster.calls) == 1)
    assert h.poster.events[0][0] == "online"


def test_events_before_start_are_not_queued(ing, clock, svc, events):
    ing.ingest([obs(MAC_A, clock())])
    n = Notifier(notify_settings(), svc, ing, clock, poster=Recorder())
    n.attach(events)
    ing.ingest([obs(MAC_B, clock())])  # notifier not running yet
    assert n.health().queued == 0


# ------------------------------------------------------------------ delivery


class FakeTarget:
    """HTTP server on 127.0.0.1 that records requests and answers from a script."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.script: list[int | str] = []  # statuses, or "slow"/"block" to stall
        self.default = 200
        self.release = asyncio.Event()
        self.url = ""
        self._runner: web.AppRunner | None = None

    async def handler(self, request: web.Request) -> web.StreamResponse:
        body = await request.json() if request.can_read_body else None
        self.requests.append({"path": request.path, "headers": dict(request.headers), "json": body})
        action = self.script.pop(0) if self.script else self.default
        if action in ("slow", "block"):  # stall past the client's timeout, until stop()
            await self.release.wait()
            return web.Response(status=200)
        assert isinstance(action, int)
        if 300 <= action < 400:
            return web.Response(status=action, headers={"Location": "/elsewhere"})
        return web.Response(status=action)

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handler)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = self._runner.addresses[0][1]
        self.url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        self.release.set()
        if self._runner is not None:
            await self._runner.cleanup()


@pytest.fixture
async def target() -> AsyncIterator[FakeTarget]:
    t = FakeTarget()
    await t.start()
    yield t
    await t.stop()


def _http(target: FakeTarget, **kw: Any) -> NotifySettings:
    base: dict[str, Any] = {"url": f"{target.url}/hook", "secret": SECRET, "timeout_s": 0.3}
    return notify_settings(**{**base, **kw})


@pytest.fixture
async def real(db, svc, events, ing, clock) -> AsyncIterator[Callable[..., Any]]:
    tasks: list[asyncio.Task[None]] = []

    async def _go(settings: NotifySettings, cls: type[Notifier] = Notifier) -> Notifier:
        ing.ingest([obs(MAC_A, clock())])
        n = cls(
            settings,
            svc,
            ing,
            clock,
            tz=UTC,
            tick_s=0.005,
            retry_base_s=0.001,
            retry_cap_s=0.01,
        )
        n.attach(events)
        tasks.append(asyncio.create_task(n.run()))
        await until(lambda: n.passes > 0)
        return n

    yield _go
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_webhook_delivery(real, ing, clock, target):
    n = await real(_http(target))
    ing.ingest([obs(MAC_B, clock(), "192.0.2.11")])
    await until(lambda: n.health().sent == 1)
    (req,) = target.requests
    assert req["path"] == "/hook"
    assert req["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert req["headers"]["Content-Type"].startswith("application/json")
    assert req["json"]["event"] == "new_device"
    assert req["json"]["device"]["macs"] == [MAC_B]
    assert req["json"]["at"].endswith("Z")
    health = n.health()
    assert (health.failed, health.consecutive_failures, health.last_error) == (0, 0, None)
    assert health.last_ok is not None
    assert health.target == f"webhook {target.url}"


async def test_ntfy_delivery_posts_json_to_the_server_root(real, ing, clock, target):
    n = await real(_http(target, url=f"{target.url}/atlas-topic", kind="ntfy", secret=None))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: n.health().sent == 1)
    (req,) = target.requests
    assert req["path"] == "/"
    assert "Authorization" not in req["headers"]
    body = req["json"]
    assert body["topic"] == "atlas-topic"
    assert body["title"] == "New device on the network"
    assert MAC_B in body["message"]
    assert "atlas-topic" not in n.health().target


async def test_retry_with_backoff_then_success(real, ing, clock, target):
    target.script = [500, 503, 429]
    n = await real(_http(target))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: n.health().sent == 1)
    assert len(target.requests) == 4
    assert n.health().failed == 0


async def test_gives_up_after_max_attempts(real, ing, clock, target, caplog):
    target.default = 502
    n = await real(_http(target))
    with caplog.at_level(logging.WARNING, logger="lanscape_atlas.notify"):
        ing.ingest([obs(MAC_B, clock())])
        await until(lambda: n.health().failed == 1)
    assert len(target.requests) == MAX_ATTEMPTS
    h = n.health()
    assert (h.sent, h.consecutive_failures, h.last_error) == (0, 1, "HTTP 502")
    assert "failed after 5 attempt(s): HTTP 502" in caplog.text


async def test_client_error_is_not_retried(real, ing, clock, target):
    target.default = 404
    n = await real(_http(target))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: n.health().failed == 1)
    assert len(target.requests) == 1


async def test_redirect_is_not_followed(real, ing, clock, target):
    target.script = [302]
    n = await real(_http(target))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: n.health().failed == 1)
    assert [r["path"] for r in target.requests] == ["/hook"]
    assert "redirects are not followed" in (n.health().last_error or "")


async def test_timeout_is_retried(real, ing, clock, target):
    target.script = ["slow"]
    n = await real(_http(target, timeout_s=0.2))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: n.health().sent == 1)
    assert len(target.requests) == 2


async def test_unreachable_target_fails_without_blocking_ingest(real, ing, clock, target):
    url = f"{target.url}/hook"
    await target.stop()  # nothing listens on that port any more
    n = await real(_http(target, url=url))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: n.health().failed == 1)
    assert n.health().last_error in ("ClientConnectorError", "ClientOSError")


async def test_queue_overflow_drops_oldest_with_a_counted_warning(
    real, ing, clock, target, caplog, events
):
    target.script = ["block"]
    n = await real(_http(target, timeout_s=30))
    ing.ingest([obs(MAC_B, clock())])
    await until(lambda: len(target.requests) == 1)  # the task is stuck delivering
    extra = 30
    published = len(events.recorded)
    with caplog.at_level(logging.WARNING, logger="lanscape_atlas.notify"):
        for i in range(QUEUE_SIZE + extra):  # ingest runs on this thread: the task cannot drain
            ing.ingest([obs(f"00:00:5e:00:53:{0x10 + i:02x}", clock())])
    published = len(events.recorded) - published  # a new device: first_seen and online
    assert published >= QUEUE_SIZE + extra
    assert n.health().dropped == published - QUEUE_SIZE
    assert n.health().queued == QUEUE_SIZE
    warnings = [r for r in caplog.records if "queue full" in r.getMessage()]
    assert len(warnings) == 1  # rate-limited
    assert "dropped so far" in warnings[0].getMessage()
    target.release.set()


async def test_secret_never_logged(real, ing, clock, target, caplog):
    target.script = [500, 302]
    n = await real(_http(target))
    with caplog.at_level(logging.DEBUG):
        ing.ingest([obs(MAC_B, clock())])
        await until(lambda: n.health().failed == 1)
        await target.stop()
        ing.ingest([obs(MAC_C, clock())])
        await until(lambda: n.health().failed == 2)
    assert target.requests[0]["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert "retrying" in caplog.text and "failed after" in caplog.text
    assert SECRET not in caplog.text
    assert SECRET not in repr(n.health())
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("lanscape"))
    assert "/hook" not in ours  # nor the path (for ntfy, the topic is itself a secret)


async def test_ingest_is_not_blocked_by_a_hung_target(real, ing, clock, target):
    target.default = "block"
    n = await real(_http(target, timeout_s=30))
    loop = asyncio.get_running_loop()
    t = loop.time()
    for i in range(20):
        ing.ingest([obs(f"00:00:5e:00:53:{0x40 + i:02x}", clock())])
    assert loop.time() - t < 2.0
    assert n.health().queued > 0
    target.release.set()


# ------------------------------------------------------------------ app and Status page


def _app(tmp_path: Path, db: Any, clock: Any, notify: NotifySettings | None) -> Any:
    from lanscape_atlas.config import Settings
    from lanscape_atlas.web.app import create_app

    settings = Settings(data_dir=tmp_path, allowed_hosts=("testserver",), notify=notify)
    return create_app(settings, conn=db, clock=clock, start_background=False)


def test_status_page_shows_delivery_health(tmp_path, db, clock):
    from fastapi.testclient import TestClient

    url = "https://ntfy.example.com/private-topic"
    app = _app(tmp_path, db, clock, notify_settings(url=url, kind="ntfy", secret=SECRET))
    assert isinstance(app.state.notifier, Notifier)
    with TestClient(app) as c:
        html = c.get("/status").text
    assert 'id="notify-health"' in html
    assert "ntfy https://ntfy.example.com" in html
    assert "private-topic" not in html and SECRET not in html


def test_status_page_without_notify(tmp_path, db, clock):
    from fastapi.testclient import TestClient

    app = _app(tmp_path, db, clock, None)
    assert app.state.notifier is None
    with TestClient(app) as c:
        assert 'id="notify-health"' not in c.get("/status").text


def test_example_config_notify_block_loads_when_uncommented(tmp_path, caplog):
    root = Path(__file__).parent.parent
    lines = (root / "config.example.toml").read_text().splitlines()
    start = lines.index("# [notify]")
    block = []
    for line in lines[start:]:
        if not line.startswith("# "):
            break
        block.append(line[2:])
    with caplog.at_level(logging.WARNING, logger="lanscape_atlas.config"):
        s = load_settings(write_cfg(tmp_path, "\n".join(block) + "\n"), env={})
    assert caplog.records == []
    assert s.notify is not None and s.notify.kind == "ntfy"
    assert s.notify.quiet_hours == (time(22, 0), time(7, 0))


async def test_hold_placed_after_the_first_pass_restarts_the_quiet_period(
    db, svc, events, oui, start, clock
):
    """The scheduler places the startup hold after the notifier's first pass."""
    first = Ingestor(db, svc, EventBus(), oui, clock)
    first.ingest([obs(MAC_A, clock()), obs(MAC_B, clock())])
    clock.now += timedelta(hours=1)
    ing = Ingestor(db, svc, events, oui, clock)
    h = await start(ingestor=ing)
    await until(lambda: h.n.startup_quiet_until is not None)  # no hold yet: looks ready
    ing.hold_offline_sweep(["arp"])
    await until(lambda: h.n.startup_quiet_until is None)
    clock.now += timedelta(minutes=8)  # past the first quiet period, still inside the hold
    ing.ingest([obs(MAC_A, clock())])
    clock.now += ing.grace  # the hold times out without arp: B is swept offline
    ing.refresh_presence()
    assert "device.offline" in {e.name for e in events.recorded}
    await h.settle(clock)
    clock.now += timedelta(minutes=10)
    await h.idle()
    assert h.poster.calls == []


def test_lifespan_starts_and_stops_the_notifier(tmp_path, db, clock, monkeypatch):
    import time as systime

    from fastapi.testclient import TestClient

    import lanscape_atlas.web.app as app_mod

    async def fake_start(*args: Any, **kw: Any) -> object:
        return object()

    async def fake_stop(*args: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(app_mod, "start_scheduler", fake_start)
    monkeypatch.setattr(app_mod, "stop_scheduler", fake_stop)
    settings = app_mod.Settings(
        data_dir=tmp_path, allowed_hosts=("testserver",), notify=notify_settings()
    )
    app = app_mod.create_app(settings, conn=db, clock=clock)
    n = app.state.notifier
    with TestClient(app):
        deadline = systime.monotonic() + 5
        while n.passes == 0 and systime.monotonic() < deadline:
            systime.sleep(0.01)
        assert n.passes > 0
    assert n._loop is None  # the task ended with the app


# ------------------------------------------------------------------ the opt-in field


def test_notify_presence_field_defaults_off_and_is_undoable(svc, ing, clock, db):
    (a,) = _seed(ing, clock, MAC_A, opt_in=False)
    assert db.execute("select notify_presence from device").fetchone()[0] == 0
    batch = svc.update_device("user", a, {"notify_presence": True})
    assert db.execute("select notify_presence from device").fetchone()[0] == 1
    assert svc.update_device("user", a, {"notify_presence": True}) == 0  # unchanged
    svc.undo("user", batch)
    assert db.execute("select notify_presence from device").fetchone()[0] == 0


@pytest.mark.parametrize("value", ["on", 1, None, "true"])
def test_notify_presence_field_must_be_a_bool(svc, ing, clock, value):
    (a,) = _seed(ing, clock, MAC_A, opt_in=False)
    with pytest.raises(ValueError, match="notify_presence must be true or false"):
        svc.update_device("user", a, {"notify_presence": value})


def test_forget_and_undo_keeps_the_opt_in(svc, ing, clock, db):
    (a,) = _seed(ing, clock, MAC_A)
    batch = svc.forget_device("user", a)
    svc.undo("user", batch)
    assert db.execute("select notify_presence from device").fetchone()[0] == 1


def test_device_page_toggles_alerts(tmp_path, db, clock, ing):
    from fastapi.testclient import TestClient

    (a,) = _seed(ing, clock, MAC_A, opt_in=False)
    with TestClient(_app(tmp_path, db, clock, None)) as c:
        html = c.get(f"/devices/{a}").text
        assert 'name="notify_presence"' in html
        csrf = c.cookies.get("atlas_csrf")
        r = c.post(
            f"/devices/{a}",
            data={"csrf": csrf, "notify_presence": "on", "orig_notify_presence": "off"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert db.execute("select notify_presence from device").fetchone()[0] == 1
        bad = c.post(
            f"/devices/{a}",
            data={"csrf": csrf, "notify_presence": "maybe", "orig_notify_presence": "on"},
        )
        assert bad.status_code == 422
        assert "notify_presence must be true or false" in bad.text


def test_api_patch_and_get_notify_presence(tmp_path, db, clock, ing):
    from fastapi.testclient import TestClient

    (a,) = _seed(ing, clock, MAC_A, opt_in=False)
    with TestClient(_app(tmp_path, db, clock, None)) as c:
        assert c.get(f"/api/v1/devices/{a}").json()["notify_presence"] is False
        r = c.patch(f"/api/v1/devices/{a}", json={"fields": {"notify_presence": True}})
        assert r.status_code == 200 and r.json()["batch_id"] > 0
        assert c.get(f"/api/v1/devices/{a}").json()["notify_presence"] is True
        r = c.patch(f"/api/v1/devices/{a}", json={"fields": {"notify_presence": "yes"}})
        assert r.status_code == 422
