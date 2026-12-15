from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.helpers.fake_hubitat import (
    DETAILS_PATH,
    ROOMS_PATH,
    FakeHubitat,
    serve,
)

from lanscape_atlas.collectors import build_collectors
from lanscape_atlas.collectors.base import Collector, CollectorError
from lanscape_atlas.collectors.hubitat import HubitatCollector
from lanscape_atlas.config import HubitatSettings, Settings
from lanscape_atlas.zwave.parse import HubitatPoll, PayloadError

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def collector(hub: FakeHubitat, *, timeout_s: float = 5) -> HubitatCollector:
    return HubitatCollector(HubitatSettings(url=hub.url), timeout_s=timeout_s, clock=lambda: NOW)


async def test_collect_returns_poll() -> None:
    hub = FakeHubitat()
    async with serve(hub):
        poll = await collector(hub).collect()
    assert isinstance(poll, HubitatPoll)
    assert poll.polled_at == NOW
    details = hub.details()
    assert len(poll.nodes) == len(details["nodes"])
    assert len(poll.rooms) == len(hub.bodies[ROOMS_PATH]["roomNodes"])
    assert poll.room_of and poll.driver_of
    # Read-only: exactly the two GETs, nothing else.
    assert hub.requests == [("GET", DETAILS_PATH), ("GET", ROOMS_PATH)]


async def test_polled_at_is_read_after_both_responses() -> None:
    hub = FakeHubitat()
    seen: list[str] = []

    def clock() -> datetime:
        seen.append("clock")
        return NOW

    async with serve(hub):
        c = HubitatCollector(HubitatSettings(url=hub.url), timeout_s=5, clock=clock)
        await c.collect()
        assert len(hub.requests) == 2
    assert seen == ["clock"]


async def test_trailing_slash_in_url_is_fine() -> None:
    hub = FakeHubitat()
    async with serve(hub):
        c = HubitatCollector(HubitatSettings(url=hub.url + "/"), timeout_s=5, clock=lambda: NOW)
        assert isinstance(await c.collect(), HubitatPoll)


@pytest.mark.parametrize("path", [DETAILS_PATH, ROOMS_PATH])
async def test_non_200_is_error(path: str) -> None:
    hub = FakeHubitat()
    hub.status[path] = 500
    async with serve(hub):
        with pytest.raises(CollectorError) as ei:
            await collector(hub).collect()
    assert str(ei.value) == f"hubitat: HTTP 500 from {path}"
    assert "hub security" not in str(ei.value)


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_status_mentions_hub_security(status: int) -> None:
    hub = FakeHubitat()
    hub.fail_all(status)
    async with serve(hub):
        with pytest.raises(CollectorError) as ei:
            await collector(hub).collect()
    msg = str(ei.value)
    assert msg.startswith(f"hubitat: HTTP {status} from {DETAILS_PATH}")
    assert "hub security is on; turn it off to let Atlas read the Z-Wave details" in msg


async def test_redirect_not_followed() -> None:
    hub = FakeHubitat()
    hub.redirect_to = "/login"
    async with serve(hub):
        with pytest.raises(CollectorError, match=r"HTTP 302 from /hub/zwaveDetails/json"):
            await collector(hub).collect()
        # The redirect target was never requested.
        assert [p for _, p in hub.requests] == [DETAILS_PATH]


async def test_timeout_is_error() -> None:
    hub = FakeHubitat()
    hub.delay_s = 1.0
    async with serve(hub):
        with pytest.raises(CollectorError, match="timed out"):
            await collector(hub, timeout_s=0.1).collect()


async def test_unreachable_hub_is_error() -> None:
    hub = FakeHubitat()
    async with serve(hub):
        c = collector(hub)
    # The server is closed now: connection refused.
    with pytest.raises(CollectorError, match="could not reach the hub"):
        await c.collect()


@pytest.mark.parametrize("path", [DETAILS_PATH, ROOMS_PATH])
@pytest.mark.parametrize("body", [b"<html>not json</html>", b"", b"\xff\xfe"])
async def test_non_json_is_error(path: str, body: bytes) -> None:
    hub = FakeHubitat()
    hub.bodies[path] = body
    async with serve(hub):
        with pytest.raises(CollectorError, match=f"from {path} is not JSON"):
            await collector(hub).collect()


async def test_payload_error_propagates() -> None:
    hub = FakeHubitat()
    details = hub.details()
    details["healthy"] = False
    hub.bodies[DETAILS_PATH] = details
    async with serve(hub):
        with pytest.raises(PayloadError, match="not healthy"):
            await collector(hub).collect()


async def test_rooms_payload_error_propagates() -> None:
    hub = FakeHubitat()
    hub.bodies[ROOMS_PATH] = {"roomNodes": "nope"}
    async with serve(hub):
        with pytest.raises(PayloadError):
            await collector(hub).collect()


def test_collector_shape() -> None:
    c = HubitatCollector(HubitatSettings(url="http://192.0.2.20"), timeout_s=15)
    assert c.name == "hubitat" and c.timeout_s == 15
    _: Collector = c  # satisfies the protocol (checked by mypy)


def test_build_collectors_includes_hubitat_only_with_settings(tmp_path: Path, svc: Any) -> None:
    plain = Settings(data_dir=tmp_path)
    assert "hubitat" not in [c.name for c in build_collectors(plain, svc)]

    # Enabled by config but no [hubitat] table: no collector (as asusrouter without [router]).
    cols = dict(plain.collectors)
    cols["hubitat"] = replace(cols["hubitat"], enabled=True)
    assert "hubitat" not in [c.name for c in build_collectors(replace(plain, collectors=cols), svc)]

    s = replace(
        plain,
        hubitat=HubitatSettings(url="http://192.0.2.20"),
        collectors=cols,
    )
    built = {c.name: c for c in build_collectors(s, svc)}
    assert isinstance(built["hubitat"], HubitatCollector)
    assert built["hubitat"].timeout_s == cols["hubitat"].timeout_s == 15

    # [hubitat] present but the collector switched off: not built.
    cols["hubitat"] = replace(cols["hubitat"], enabled=False)
    assert "hubitat" not in [c.name for c in build_collectors(replace(s, collectors=cols), svc)]
