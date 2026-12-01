"""Playwright pass over the live-update stream on the Devices and Find pages."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from typing import Any, NamedTuple

import pytest

from conftest import FixedClock
from lanscape_atlas.config import Settings
from lanscape_atlas.service import Service
from lanscape_atlas.web.app import create_app
from lanscape_atlas.web.events_stream import LiveHub

pytest.importorskip("playwright.sync_api")


class House(NamedTuple):
    base: str
    svc: Service
    device: int
    hub: LiveHub


@pytest.fixture
def house(tmp_path: Any, clock: FixedClock) -> Iterator[House]:
    uvicorn = pytest.importorskip("uvicorn")
    from lanscape_atlas.store.db import migrate, open_db

    conn = open_db(tmp_path / "live.db")
    migrate(conn)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings = Settings(data_dir=tmp_path, allowed_hosts=(f"127.0.0.1:{port}",))
    app = create_app(settings, conn=conn, clock=clock, start_background=False)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            timeout_graceful_shutdown=1,  # an open /events stream must not hold the stop
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    svc: Service = app.state.service
    with svc.lock, conn:
        cur = conn.execute(
            "INSERT INTO device(name, first_seen, last_seen, trust, online)"
            " VALUES ('Lamp', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'new', 1)"
        )
    assert cur.lastrowid is not None
    yield House(f"http://127.0.0.1:{port}", svc, cur.lastrowid, app.state.live)
    server.should_exit = True
    thread.join(timeout=5)
    conn.close()


def _live(page: Any) -> None:
    page.wait_for_function("window.Atlas && window.Atlas.live.state() === 'open'")


def test_devices_list_refreshes_on_an_event_and_keeps_its_query(page: Any, house: House) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if "/partials/devices" in r.url else None)
    page.goto(f"{house.base}/?q=Lam")
    _live(page)
    assert requests == []  # nothing polls at once: the slow poll is a minute away
    house.svc.update_device("user", house.device, {"name": "Lampshade"})
    page.wait_for_selector("table.devices td a:has-text('Lampshade')", timeout=5000)
    assert requests and all("q=Lam" in u for u in requests)  # the filter in the URL survives
    assert not errors


def test_find_results_refresh_on_an_event(page: Any, house: House) -> None:
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if "/partials/find" in r.url else None)
    page.goto(f"{house.base}/find")
    _live(page)
    assert requests == []
    with page.expect_request(lambda r: "/partials/find" in r.url, timeout=5000):
        house.svc.update_device("user", house.device, {"name": "Lampshade"})


def test_a_burst_of_changes_is_one_refresh(page: Any, house: House) -> None:
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if "/partials/devices" in r.url else None)
    page.goto(f"{house.base}/")
    _live(page)
    for n in range(10):
        house.svc.update_device("user", house.device, {"name": f"Lamp {n}"})
    page.wait_for_selector("table.devices td a:has-text('Lamp 9')", timeout=5000)
    page.wait_for_timeout(600)
    assert 1 <= len(requests) <= 2


def test_the_stream_closes_when_the_page_goes(page: Any, house: House) -> None:
    page.goto(f"{house.base}/")
    _live(page)
    assert house.hub.clients == 1
    page.goto("about:blank")
    deadline = time.monotonic() + 5
    while house.hub.clients and time.monotonic() < deadline:
        time.sleep(0.05)
    assert house.hub.clients == 0
