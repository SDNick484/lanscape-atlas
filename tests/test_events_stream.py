"""``GET /events``: the server-sent-events stream that tells open pages to refetch."""

from __future__ import annotations

import asyncio
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import FixedClock
from lanscape_atlas.config import Settings
from lanscape_atlas.events import (
    EVENT_CHANGE_APPLIED,
    EVENT_FIRST_SEEN,
    EVENT_OFFLINE,
    EVENT_ONLINE,
    Event,
    EventBus,
)
from lanscape_atlas.service import Service
from lanscape_atlas.web.app import create_app
from lanscape_atlas.web.events_stream import STREAMS, LiveHub, _frames, frame

# ------------------------------------------------------------------ the hub


async def test_change_batches_name_every_stream() -> None:
    bus = EventBus()
    hub = LiveHub()
    hub.attach(bus)
    sub = hub.open()
    bus.publish(Event(EVENT_CHANGE_APPLIED, {"batch_id": 1, "actor": "user"}))
    items = await sub.wait(1)
    assert items is not None
    assert [name for name, _ in items] == list(STREAMS)


@pytest.mark.parametrize("name", [EVENT_FIRST_SEEN, EVENT_ONLINE, EVENT_OFFLINE])
async def test_presence_events_leave_find_alone(name: str) -> None:
    bus = EventBus()
    hub = LiveHub()
    hub.attach(bus)
    sub = hub.open()
    bus.publish(Event(name, {"device_id": 1}))
    items = await sub.wait(1)
    assert items is not None
    assert [n for n, _ in items] == ["devices", "topology", "floorplan"]


async def test_a_burst_is_one_entry_per_name() -> None:
    hub = LiveHub()
    sub = hub.open()
    ids = [hub.publish(("devices", "find")) for _ in range(500)]
    items = await sub.wait(1)
    assert items == [("devices", ids[-1]), ("find", ids[-1])]  # newest id, no backlog
    assert await sub.wait(0.01) is None


async def test_publish_from_another_thread_reaches_the_client() -> None:
    hub = LiveHub()
    sub = hub.open()
    await asyncio.to_thread(hub.publish, ("topology",))
    items = await sub.wait(1)
    assert items is not None and [n for n, _ in items] == ["topology"]


async def test_publish_with_no_clients_is_harmless() -> None:
    assert LiveHub().publish(("devices",)) == 1


async def test_frames_end_when_the_hub_closes_and_free_the_client() -> None:
    hub = LiveHub()
    frames = _frames(hub)
    first = await anext(frames)
    assert first.startswith("retry: ")
    assert hub.clients == 1
    hub.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(frames), 2)
    assert hub.clients == 0


async def test_frames_free_the_client_when_cancelled() -> None:
    hub = LiveHub(heartbeat_s=60)

    async def read() -> None:
        async for _ in _frames(hub):
            pass

    task = asyncio.create_task(read())
    for _ in range(100):
        if hub.clients:
            break
        await asyncio.sleep(0.01)
    assert hub.clients == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert hub.clients == 0


def test_frame_format() -> None:
    assert frame("devices", 7) == "id: 7\nevent: devices\ndata: 7\n\n"


# ----------------------------------------------------------- a real server


@dataclass
class Live:
    base: str
    app: FastAPI
    server: uvicorn.Server
    thread: threading.Thread
    port: int

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture
def live(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock) -> Iterator[Live]:
    # TestClient buffers a whole response, so an endless stream needs a real server.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    settings = Settings(data_dir=tmp_path, allowed_hosts=(f"127.0.0.1:{port}",))
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    box = Live(f"http://127.0.0.1:{port}", app, server, thread, port)
    yield box
    box.stop()
    sock.close()


def _read_frame(lines: Iterator[str]) -> dict[str, str]:
    """The next event (or a lone comment) as {field: value}; comments are under ``:``."""
    out: dict[str, str] = {}
    for line in lines:
        if line == "":
            if out:
                return out
            continue
        field, _, value = line.partition(":")
        out[field or ":"] = value.strip()
    raise AssertionError("stream ended")


def _stream(live: Live, **kw: object) -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(10, connect=5), **kw)  # type: ignore[arg-type]


def test_stream_headers_and_first_frame(live: Live) -> None:
    with _stream(live) as c, c.stream("GET", live.base + "/events") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert "no-cache" in r.headers["cache-control"]
        assert "no-transform" in r.headers["cache-control"]
        assert r.headers["x-accel-buffering"] == "no"
        lines = r.iter_lines()
        assert _read_frame(lines) == {"retry": "3000", ":": "connected"}


def test_an_event_follows_a_write(live: Live, make_device: Callable[..., int]) -> None:
    device = make_device(name="Lamp")
    svc: Service = live.app.state.service
    with _stream(live) as c, c.stream("GET", live.base + "/events") as r:
        lines = r.iter_lines()
        _read_frame(lines)  # subscribed once this has arrived
        svc.set_place("user", device, "Den")
        seen = [_read_frame(lines) for _ in STREAMS]
    assert [f["event"] for f in seen] == list(STREAMS)
    assert all(f["id"] == f["data"] for f in seen)  # nothing but the number
    assert len({f["id"] for f in seen}) == 1


def test_a_heartbeat_keeps_an_idle_stream_alive(live: Live) -> None:
    live.app.state.live.heartbeat_s = 0.1
    with _stream(live) as c, c.stream("GET", live.base + "/events") as r:
        lines = r.iter_lines()
        _read_frame(lines)
        assert _read_frame(lines) == {":": "keepalive"}
        assert _read_frame(lines) == {":": "keepalive"}


def test_a_disconnect_frees_the_client(live: Live) -> None:
    hub: LiveHub = live.app.state.live
    with _stream(live) as c, c.stream("GET", live.base + "/events") as r:
        lines = r.iter_lines()  # keep it: a dropped iterator closes the stream
        _read_frame(lines)
        assert hub.clients == 1
    deadline = time.monotonic() + 5
    while hub.clients and time.monotonic() < deadline:
        time.sleep(0.02)
    assert hub.clients == 0


def test_too_many_clients_get_503(live: Live) -> None:
    hub: LiveHub = live.app.state.live
    hub.max_clients = 1
    with _stream(live) as c, c.stream("GET", live.base + "/events") as first:
        lines = first.iter_lines()  # keep it: a dropped iterator closes the stream
        _read_frame(lines)
        with _stream(live) as c2:
            second = c2.get(live.base + "/events")
        assert second.status_code == 503
        assert second.headers["retry-after"]
        assert hub.clients == 1


def test_a_host_that_is_not_allowed_is_refused(live: Live) -> None:
    with _stream(live) as c:
        r = c.get(live.base + "/events", headers={"Host": "evil.example.com"})
    assert r.status_code == 421


def test_an_open_stream_does_not_hold_the_server_up(live: Live) -> None:
    with _stream(live) as c, c.stream("GET", live.base + "/events") as r:
        lines = r.iter_lines()  # keep it: a dropped iterator closes the stream
        _read_frame(lines)
        started = time.monotonic()
        live.stop()
        assert not live.thread.is_alive()
        assert time.monotonic() - started < 5


# ------------------------------------------------------------ the pages


def test_pages_load_the_script_and_listen_for_their_event(client: TestClient) -> None:
    devices = client.get("/").text
    assert 'data-events="/events"' in devices
    assert '<script src="/static/atlas-live.js" defer></script>' in devices
    assert 'hx-trigger="atlas:devices from:body, every 60s"' in devices
    find = client.get("/find").text
    assert 'hx-trigger="atlas:find from:body, every 60s"' in find
    for path in ("/", "/find", "/topology", "/floorplan"):
        html = client.get(path).text
        # No inline script or handler (a Content-Security-Policy may forbid them); the
        # floor plan's JSON data block is not executable.
        assert " onclick=" not in html and " onload=" not in html
        for tag in html.split("<script")[1:]:
            head = tag.split(">", 1)[0]
            assert "src=" in head or 'type="application/json"' in head, (path, head)
    assert client.get("/static/atlas-live.js").status_code == 200
