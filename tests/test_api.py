"""HTTP API (/api/v1): routes, error mapping, bearer auth, deep scan and topology."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import FixedClock
from helpers.plan import SQ_POINTS
from lanscape_atlas import __version__, build_info
from lanscape_atlas.bluetooth.aggregator import BLE_MINUTE_FMT, MinuteRow
from lanscape_atlas.bluetooth.match import Identity
from lanscape_atlas.config import Settings
from lanscape_atlas.observation import Observation
from lanscape_atlas.service import NewShape, Placement, Service
from lanscape_atlas.service import ble_queries as bq
from lanscape_atlas.service import queries as q
from lanscape_atlas.web import api as web_api
from lanscape_atlas.web import ble_api
from lanscape_atlas.web.app import create_app
from test_ble_api import ADDR as BLE_ADDR
from test_ble_api import SCANNER as BLE_SCANNER
from test_ble_api import StubRuntime
from test_ble_api import candidate as ble_candidate

FIXTURE = Path(__file__).parent / "fixtures" / "fake_house.json"
TOKEN = "test-api-token-123"
# TestClient sends Host: testserver; LAN-only mode must allow it explicitly.
TEST_HOSTS = ("testserver",)


def _observations() -> list[Observation]:
    raw = json.loads(FIXTURE.read_text())
    return [Observation.from_json(json.dumps(d)) for d in raw]


def _make_app(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock, token: str | None = None
) -> FastAPI:
    settings = Settings(data_dir=tmp_path, api_token=token, allowed_hosts=TEST_HOSTS)
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    res = app.state.ingestor.ingest(_observations())
    assert res.dropped == 0
    return app


@pytest.fixture
def app(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock) -> FastAPI:
    return _make_app(tmp_path, db, clock)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _device_with_ip(client: TestClient) -> dict[str, Any]:
    devices = client.get("/api/v1/devices", params={"online": "true", "limit": 1000}).json()[
        "items"
    ]
    return next(d for d in devices if d["ipv4"])


# ---------------------------------------------------------------- devices


def test_list_devices_q_matches_ip_and_mac(client: TestClient) -> None:
    """Ruling 45: ?q= uses the find_device matcher (current IPv4, MAC, text)."""
    d = _device_with_ip(client)
    by_ip = client.get("/api/v1/devices", params={"q": d["ipv4"]}).json()["items"]
    assert [r["id"] for r in by_ip] == [d["id"]]
    mac = d["macs"][0]
    by_mac = client.get("/api/v1/devices", params={"q": mac.upper().replace(":", "-")}).json()[
        "items"
    ]
    assert d["id"] in {r["id"] for r in by_mac}
    tail = mac.replace(":", "")[-4:]
    dotted = client.get("/api/v1/devices", params={"q": tail[:2] + "." + tail[2:]}).json()["items"]
    assert d["id"] in {r["id"] for r in dotted}


def test_list_devices_filter_online(client: TestClient, db: sqlite3.Connection) -> None:
    all_ = client.get("/api/v1/devices", params={"limit": 1000}).json()["items"]
    assert len(all_) >= 40
    victim = all_[0]["id"]
    with db:
        db.execute("UPDATE device SET online = 0 WHERE id = ?", (victim,))
    online = client.get("/api/v1/devices", params={"online": "true", "limit": 1000}).json()["items"]
    offline = client.get("/api/v1/devices", params={"online": "false", "limit": 1000}).json()[
        "items"
    ]
    assert online and all(d["online"] for d in online)
    assert victim in {d["id"] for d in offline}
    assert all(not d["online"] for d in offline)
    assert len(online) + len(offline) == len(all_)
    assert {"id", "name", "ipv4", "macs", "service_count", "trust"} <= set(online[0])
    page = client.get("/api/v1/devices", params={"limit": 2, "offset": 1}).json()["items"]
    assert [d["id"] for d in page] == [d["id"] for d in all_[1:3]]


def test_get_device_and_unknown_404(client: TestClient) -> None:
    d = _device_with_ip(client)
    r = client.get(f"/api/v1/devices/{d['id']}")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == d["id"] and isinstance(body["interfaces"], list)
    assert "scan_policy" in body and "field_sources" in body


def test_get_unknown_404(client: TestClient) -> None:
    r = client.get("/api/v1/devices/999999")
    assert r.status_code == 404
    assert r.json() == {"detail": "no device with id 999999"}


def test_patch_device(client: TestClient) -> None:
    d = _device_with_ip(client)
    r = client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"name": "Hall NAS"}})
    assert r.status_code == 200
    assert r.json()["batch_id"] > 0
    view = client.get(f"/api/v1/devices/{d['id']}").json()
    assert view["name"] == "Hall NAS"
    assert view["field_sources"]["name"][0] == "user"


def test_patch_bad_field_422(client: TestClient) -> None:
    d = _device_with_ip(client)
    r = client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"online": True}})
    assert r.status_code == 422
    assert "online" in r.json()["detail"]
    r = client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"trust": "maybe"}})
    assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    assert client.patch("/api/v1/devices/999999", json={"fields": {}}).status_code == 404


def test_set_place_and_claim(client: TestClient) -> None:
    d = _device_with_ip(client)
    r = client.put(f"/api/v1/devices/{d['id']}/place", json={"name": "Office"})
    assert r.status_code == 200 and r.json()["batch_id"] > 0
    assert client.get(f"/api/v1/devices/{d['id']}").json()["place"] == "Office"
    assert client.put(f"/api/v1/devices/{d['id']}/place", json={"name": " "}).status_code == 422

    devices = client.get("/api/v1/devices", params={"q": "office-laptop"}).json()["items"]
    assert len(devices) == 2
    a, b = devices
    iface = client.get(f"/api/v1/devices/{b['id']}").json()["interfaces"][0]["id"]
    r = client.post(f"/api/v1/interfaces/{iface}/claim", json={"device_id": a["id"]})
    assert r.status_code == 200 and r.json()["batch_id"] > 0
    assert client.get(f"/api/v1/devices/{b['id']}").status_code == 404
    r = client.post("/api/v1/interfaces/999999/claim", json={"device_id": a["id"]})
    assert r.status_code == 404


def test_placeholder_device(client: TestClient) -> None:
    r = client.post("/api/v1/devices/placeholder", json={"name": "Desk switch", "type": "switch"})
    assert r.status_code == 200
    body = r.json()
    assert body["batch_id"] > 0
    view = client.get(f"/api/v1/devices/{body['device_id']}").json()
    assert view["name"] == "Desk switch" and view["type"] == "switch"
    r = client.post("/api/v1/devices/placeholder", json={"name": "", "type": "switch"})
    assert r.status_code == 422


# ------------------------------------------------------- services / changes


def test_services_and_changes(client: TestClient) -> None:
    svcs = client.get("/api/v1/services").json()
    assert svcs
    dev = svcs[0]["device_id"]
    mine = client.get("/api/v1/services", params={"device_id": dev}).json()
    assert mine and all(s["device_id"] == dev for s in mine)
    port = svcs[0]["port"]
    assert all(s["port"] == port for s in client.get(f"/api/v1/services?port={port}").json())

    d = _device_with_ip(client)
    client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"owner": "Kim"}})
    changes = client.get("/api/v1/changes", params={"actor": "user", "limit": 5}).json()["items"]
    assert changes and all(c["actor"] == "user" for c in changes)
    assert changes[0]["new_value"] == "Kim"
    assert len(client.get("/api/v1/changes", params={"limit": 1}).json()["items"]) == 1


def test_undo(client: TestClient) -> None:
    d = _device_with_ip(client)
    old = d["name"]
    b = client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"name": "X"}}).json()
    r = client.post(f"/api/v1/changes/{b['batch_id']}/undo")
    assert r.status_code == 200 and r.json()["batch_id"] > b["batch_id"]
    assert client.get(f"/api/v1/devices/{d['id']}").json()["name"] == old
    again = client.post(f"/api/v1/changes/{b['batch_id']}/undo")
    assert again.status_code == 422 and again.json() == {"detail": "already undone"}
    assert client.post("/api/v1/changes/999999/undo").status_code == 404


def test_undo_conflict_409_payload(client: TestClient) -> None:
    d = _device_with_ip(client)
    b1 = client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"name": "A"}}).json()
    b2 = client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"name": "B"}}).json()
    r = client.post(f"/api/v1/changes/{b1['batch_id']}/undo")
    assert r.status_code == 409
    assert r.json() == {"detail": "conflict", "conflicting": [b2["batch_id"]]}


# ----------------------------------------------------------------- deep scan


class FakeRunner:
    def __init__(self, port: int = 8443) -> None:
        self.port = port
        self.calls: list[list[str]] = []

    async def __call__(self, argv: list[str], timeout_s: float) -> str:
        self.calls.append(argv)
        ip = argv[-1]
        return (
            '<?xml version="1.0"?><nmaprun><host><status state="up"/>'
            f'<address addr="{ip}" addrtype="ipv4"/><ports>'
            f'<port protocol="tcp" portid="{self.port}"><state state="open"/>'
            '<service name="https" product="Fake httpd"/></port></ports></host></nmaprun>'
        )


def test_deep_scan_never_409(client: TestClient, app: FastAPI) -> None:
    runner = FakeRunner()
    app.state.deep_scan_runner = runner
    d = _device_with_ip(client)
    client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"scan_policy": "never"}})
    r = client.post(f"/api/v1/devices/{d['id']}/deep-scan")
    assert r.status_code == 409
    assert r.json() == {"detail": "scan_policy=never"}
    assert runner.calls == []
    assert client.post("/api/v1/devices/999999/deep-scan").status_code == 404


def test_deep_scan_202_then_ingests(client: TestClient, app: FastAPI) -> None:
    runner = FakeRunner(port=8443)
    app.state.deep_scan_runner = runner
    d = _device_with_ip(client)
    r = client.post(f"/api/v1/devices/{d['id']}/deep-scan")
    assert r.status_code == 202
    assert r.json() == {"status": "started"}
    deadline = time.monotonic() + 5
    ports: set[int] = set()
    while time.monotonic() < deadline:
        ports = {s["port"] for s in client.get(f"/api/v1/services?device_id={d['id']}").json()}
        if 8443 in ports:
            break
        time.sleep(0.02)
    assert 8443 in ports
    assert runner.calls and runner.calls[0][-1] == d["ipv4"]


# ---------------------------------------------------------------------- auth


def test_token_required_when_configured(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    app = _make_app(tmp_path, db, clock, token=TOKEN)

    # Routes registered after create_app are covered too.
    @app.get("/api/v1/late")
    def late() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/mcp/late")
    def mcp_late() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/page")
    def page() -> dict[str, str]:
        return {"ok": "yes"}

    good = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as c:
        for path in ("/api/v1/devices", "/api/v1/late", "/mcp/late", "/api/v1/devices/999999"):
            assert c.get(path).status_code == 401, path
            assert c.get(path, headers={"Authorization": "Bearer nope"}).status_code == 401
            assert c.get(path, headers={"Authorization": TOKEN}).status_code == 401
            assert c.get(path, headers={"Authorization": "Bearer "}).status_code == 401
        assert c.get("/api/v1/devices", headers=good).status_code == 200
        assert c.get("/api/v1/late", headers=good).status_code == 200
        assert c.get("/mcp/late", headers=good).status_code == 200
        assert c.get("/api/v1/devices/999999", headers=good).status_code == 404
        assert c.get("/page").status_code == 200
        r = c.get("/api/v1/devices")
        assert r.json() == {"detail": "unauthorized"}
        assert TOKEN not in r.text


def test_no_token_configured_is_open(client: TestClient) -> None:
    assert client.get("/api/v1/devices").status_code == 200


# ------------------------------------------------------------------ links


def test_links_add_remove(client: TestClient) -> None:
    devices = client.get("/api/v1/devices", params={"limit": 2}).json()["items"]
    a, b = devices[0]["id"], devices[1]["id"]
    r = client.post("/api/v1/links", json={"a_device_id": a, "b_device_id": b, "kind": "wired"})
    assert r.status_code == 200
    body = r.json()
    assert body["batch_id"] > 0 and body["link_id"] > 0
    edges = client.get("/api/v1/topology").json()["edges"]
    mine = [e for e in edges if e["id"] == body["link_id"]]
    assert mine == [
        {"id": body["link_id"], "source": a, "target": b, "kind": "wired", "manual": True}
    ]
    bad = client.post("/api/v1/links", json={"a_device_id": a, "b_device_id": a, "kind": "wired"})
    assert bad.status_code == 422
    r = client.delete(f"/api/v1/links/{body['link_id']}")
    assert r.status_code == 200 and r.json()["batch_id"] > body["batch_id"]
    assert client.delete(f"/api/v1/links/{body['link_id']}").status_code == 404


# --------------------------------------------------------------- topology


def test_topology_shape(client: TestClient) -> None:
    topo = client.get("/api/v1/topology").json()
    assert set(topo) == {"nodes", "edges", "places"}
    devices = client.get("/api/v1/devices", params={"limit": 1000}).json()["items"]
    assert {n["id"] for n in topo["nodes"]} == {d["id"] for d in devices}
    for n in topo["nodes"]:
        assert set(n) == {
            "id",
            "name",
            "type",
            "icon",
            "online",
            "placeholder",
            "place_id",
            "x",
            "y",
        }
        assert n["x"] is None and n["y"] is None
    # Derived AP edges exist for wifi clients of the mesh nodes.
    ap_edges = [e for e in topo["edges"] if str(e["id"]).startswith("ap-")]
    assert ap_edges
    ids = {n["id"] for n in topo["nodes"]}
    for e in ap_edges:
        assert set(e) == {"id", "source", "target", "kind", "manual"}
        assert e["manual"] is False and e["kind"] in {"wifi", "wired"}
        assert e["source"] in ids and e["target"] in ids and e["source"] != e["target"]
    assert any(e["kind"] == "wifi" for e in ap_edges)


def test_layout_round_trip(client: TestClient) -> None:
    devices = client.get("/api/v1/devices", params={"limit": 2}).json()["items"]
    a, b = devices[0]["id"], devices[1]["id"]
    r = client.put(
        "/api/v1/topology/layout", json={"positions": {str(a): [10, 20.5], str(b): [-3, 4]}}
    )
    assert r.status_code == 200
    r = client.put("/api/v1/topology/layout", json={"positions": {str(a): [11, 21]}})
    assert r.status_code == 200
    nodes = {n["id"]: n for n in client.get("/api/v1/topology").json()["nodes"]}
    assert (nodes[a]["x"], nodes[a]["y"]) == (11, 21)
    assert (nodes[b]["x"], nodes[b]["y"]) == (-3, 4)
    # Layout is a preference, not a logged change.
    assert all(
        c["entity"] != "topology_layout" for c in client.get("/api/v1/changes").json()["items"]
    )
    bad = client.put("/api/v1/topology/layout", json={"positions": {"999999": [1, 2]}})
    assert bad.status_code == 404
    assert client.put("/api/v1/topology/layout", json={"positions": {"x": [1]}}).status_code == 422


# -------------------------------------------------------------- collectors


def test_collectors_status(client: TestClient, db: sqlite3.Connection) -> None:
    assert client.get("/api/v1/collectors").json() == []
    with db:
        db.execute(
            "INSERT INTO collector_status(name, last_error, consecutive_failures)"
            " VALUES ('arp', 'boom ***', 2)"
        )
    rows = client.get("/api/v1/collectors").json()
    assert rows == [
        {
            "name": "arp",
            "last_ok": None,
            "last_error": "boom ***",
            "last_error_at": None,
            "consecutive_failures": 2,
            "next_run_at": None,
        }
    ]


# --------------------------------------------------------------- lifecycle


def test_create_app_opens_own_db(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path, allowed_hosts=TEST_HOSTS), start_background=False)
    with TestClient(app) as c:
        assert c.get("/api/v1/devices").json()["items"] == []
    assert (tmp_path / "atlas.db").exists()
    with pytest.raises(sqlite3.ProgrammingError):
        app.state.conn.execute("SELECT 1")


def test_lifespan_starts_and_stops_scheduler(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import app as app_mod

    calls: list[str] = []
    passed: list[Any] = []
    sentinel = object()

    async def fake_start(
        settings: Any, runner: Any, collectors: Any, service: Any, bluetooth: Any = None
    ) -> object:
        passed.append(bluetooth)
        calls.append("start")
        return sentinel

    async def fake_stop(
        sched: Any, collectors: Any, runner: Any = None, bluetooth: Any = None
    ) -> None:
        assert sched is sentinel and runner is not None
        passed.append(bluetooth)
        calls.append("stop")

    monkeypatch.setattr(app_mod, "start_scheduler", fake_start)
    monkeypatch.setattr(app_mod, "stop_scheduler", fake_stop)
    app = create_app(Settings(data_dir=tmp_path), conn=db, clock=clock)
    with TestClient(app):
        assert calls == ["start"]
    assert calls == ["start", "stop"]
    assert app.state.bluetooth is None and passed == [None, None]
    db.execute("SELECT 1")  # a caller-supplied connection is left open

    calls.clear()
    app = create_app(Settings(data_dir=tmp_path), conn=db, clock=clock, start_background=False)
    with TestClient(app):
        pass
    assert calls == []

    # With [home_assistant] the runtime is passed to both start and stop.
    from lanscape_atlas.config import HomeAssistantSettings

    calls.clear()
    passed.clear()
    ha = HomeAssistantSettings(url="http://192.0.2.10:8123", token="t")
    app = create_app(Settings(data_dir=tmp_path, home_assistant=ha), conn=db, clock=clock)
    assert app.state.bluetooth is not None
    with TestClient(app):
        pass
    assert calls == ["start", "stop"]
    assert passed == [app.state.bluetooth, app.state.bluetooth]


def test_shutdown_cancels_pending_deep_scans(app: FastAPI) -> None:
    import asyncio

    started: list[str] = []

    async def hanging(argv: list[str], timeout_s: float) -> str:
        started.append(argv[-1])
        await asyncio.Event().wait()
        return ""

    app.state.deep_scan_runner = hanging
    with TestClient(app) as c:
        d = _device_with_ip(c)
        assert c.post(f"/api/v1/devices/{d['id']}/deep-scan").status_code == 202
        tasks = set(app.state.deep_scan_tasks.values())
        assert len(tasks) == 1
        deadline = time.monotonic() + 5
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started
    (task,) = tasks
    assert task.cancelled()
    assert not app.state.deep_scan_tasks


# ------------------------------------------------------------ fix round 1


def test_token_required_under_root_path(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    app = _make_app(tmp_path, db, clock, token=TOKEN)

    @app.get("/mcp/late")
    def mcp_late() -> dict[str, str]:
        return {"ok": "yes"}

    good = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app, root_path="/atlas") as c:
        for path in ("/atlas/api/v1/devices", "/atlas/mcp/late"):
            assert c.get(path).status_code == 401, path
            assert c.get(path, headers=good).status_code == 200, path


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/v1/devices/{big}"),
        ("patch", "/api/v1/devices/{big}"),
        ("post", "/api/v1/devices/{big}/deep-scan"),
        ("post", "/api/v1/changes/{big}/undo"),
        ("delete", "/api/v1/links/{big}"),
        ("post", "/api/v1/interfaces/{big}/claim"),
        ("put", "/api/v1/devices/{big}/place"),
        ("get", "/api/v1/devices/0"),
    ],
)
def test_oversized_path_ids_422(client: TestClient, method: str, path: str) -> None:
    url = path.format(big=2**63)
    body: dict[str, Any] = {"fields": {}, "device_id": 1, "name": "x"}
    kwargs: dict[str, Any] = {} if method in ("get", "delete") else {"json": body}
    r = client.request(method.upper(), url, **kwargs)
    assert r.status_code == 422, (url, r.text)


def test_oversized_body_ids_422(client: TestClient) -> None:
    big = 2**63
    r = client.post("/api/v1/links", json={"a_device_id": big, "b_device_id": 1, "kind": "wired"})
    assert r.status_code == 422
    r = client.post("/api/v1/interfaces/1/claim", json={"device_id": big})
    assert r.status_code == 422
    r = client.put("/api/v1/topology/layout", json={"positions": {str(big): [1, 2]}})
    assert r.status_code == 422


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_layout_rejects_non_finite(client: TestClient, bad: str) -> None:
    d = client.get("/api/v1/devices", params={"limit": 1}).json()["items"][0]["id"]
    raw = f'{{"positions": {{"{d}": [{bad}, 1]}}}}'
    r = client.put(
        "/api/v1/topology/layout", content=raw, headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 422
    nodes = {n["id"]: n for n in client.get("/api/v1/topology").json()["nodes"]}
    assert nodes[d]["x"] is None


def test_one_deep_scan_per_device(app: FastAPI) -> None:
    import asyncio

    release: list[asyncio.Event] = []
    started: list[str] = []
    second_started = threading.Event()

    async def blocking(argv: list[str], timeout_s: float) -> str:
        ev = asyncio.Event()
        release.append(ev)
        started.append(argv[-1])
        if len(started) == 2:
            second_started.set()
        await ev.wait()
        return "<nmaprun/>"

    app.state.deep_scan_runner = blocking
    with TestClient(app) as c:
        d = _device_with_ip(c)
        url = f"/api/v1/devices/{d['id']}/deep-scan"
        assert c.post(url).status_code == 202
        r = c.post(url)
        assert r.status_code == 409
        assert r.json() == {"detail": "deep scan already running"}
        assert d["id"] in app.state.deep_scan_tasks
        deadline = time.monotonic() + 5
        while not release and time.monotonic() < deadline:
            time.sleep(0.01)
        assert release
        task = app.state.deep_scan_tasks[d["id"]]
        c.portal.call(lambda: release[0].set())  # type: ignore[union-attr]
        while not task.done() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert task.done()
        while d["id"] in app.state.deep_scan_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        assert d["id"] not in app.state.deep_scan_tasks
        # Finished: a new scan may start.
        assert c.post(url).status_code == 202
        # The scan checks the device in a worker thread before it reaches the runner;
        # leaving the client (shutdown cancels scans) before then would cancel it unstarted.
        assert second_started.wait(5)
    assert len(started) == 2


def _devices_with_ip(client: TestClient, n: int) -> list[dict[str, Any]]:
    devices = client.get("/api/v1/devices", params={"online": "true", "limit": 1000}).json()[
        "items"
    ]
    found = [d for d in devices if d["ipv4"]]
    assert len(found) >= n
    return found[:n]


@pytest.mark.parametrize("ending", ["finish", "fail", "cancel"])
def test_deep_scan_limit_refuses_third_and_frees_slots(app: FastAPI, ending: str) -> None:
    import asyncio

    async def wait_done(task: asyncio.Task[None]) -> None:
        await asyncio.wait([task])

    entered: dict[str, threading.Event] = {}
    release: dict[str, asyncio.Event] = {}

    async def blocking(argv: list[str], timeout_s: float) -> str:
        ip = argv[-1]
        release[ip] = asyncio.Event()
        entered[ip].set()
        await release[ip].wait()
        if ip == ips[0] and ending == "fail":
            raise RuntimeError("nmap fell over")
        return "<nmaprun/>"

    app.state.deep_scan_runner = blocking
    with TestClient(app) as c:
        ds = _devices_with_ip(c, 3)
        ids = [d["id"] for d in ds]
        ips = [d["ipv4"] for d in ds]
        entered.update({ip: threading.Event() for ip in ips})
        for i in (0, 1):
            assert c.post(f"/api/v1/devices/{ids[i]}/deep-scan").status_code == 202
            assert entered[ips[i]].wait(5)
        first = app.state.deep_scan_tasks[ids[0]]

        # Over the process-wide limit: refused now, not queued.
        refused = c.post(f"/api/v1/devices/{ids[2]}/deep-scan")
        assert refused.status_code == 429
        assert refused.json() == {"detail": "too many deep scans running (limit 2)"}
        assert ids[2] not in app.state.deep_scan_tasks

        # End one scan the requested way; its slot must free for the refused device.
        if ending == "cancel":
            c.portal.call(first.cancel)
        else:
            c.portal.call(release[ips[0]].set)
        c.portal.call(wait_done, first)
        assert ids[0] not in app.state.deep_scan_tasks
        assert c.post(f"/api/v1/devices/{ids[2]}/deep-scan").status_code == 202
        assert entered[ips[2]].wait(5)

        # Clean up: wait for every remaining scan to finish before leaving the client.
        rest = [app.state.deep_scan_tasks[i] for i in (ids[1], ids[2])]
        for t in rest:
            c.portal.call(t.cancel)
        for t in rest:
            c.portal.call(wait_done, t)
        assert not app.state.deep_scan_tasks


def test_openapi_under_api_and_protected(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    app = _make_app(tmp_path, db, clock, token=TOKEN)
    good = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as c:
        assert c.get("/api/openapi.json").status_code == 401
        r = c.get("/api/openapi.json", headers=good)
        assert r.status_code == 200 and "/api/v1/devices" in r.json()["paths"]
        # FastAPI's own docs page is off; the old /api/docs path is gone.
        assert c.get("/api/docs", headers=good).status_code == 404
        assert c.get("/api/redoc", headers=good).status_code == 404
        for gone in ("/openapi.json", "/redoc"):
            assert c.get(gone).status_code == 404, gone


def _page_refs(html: str) -> list[str]:
    return re.findall(r'(?:src|href)="([^"]+)"', html)


@pytest.mark.parametrize("token", [None, TOKEN])
def test_docs_page_is_local_and_open(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock, token: str | None
) -> None:
    """/docs is an ordinary page: no external host, and its assets come from /static."""
    app = _make_app(tmp_path, db, clock, token=token)
    with TestClient(app) as c:
        r = c.get("/docs")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        refs = _page_refs(r.text)
        assert "/static/swagger-ui-bundle.js" in refs and "/static/swagger-ui.css" in refs
        for ref in refs:
            assert ref.startswith("/static/") and "://" not in ref, ref
            assert c.get(ref).status_code == 200, ref
        assert "://" not in r.text
        script = c.get("/static/api-docs.js").text
        assert "://" not in script and "validatorUrl: null" in script
        assert '"/api/openapi.json"' in script


def test_docs_page_with_token_leaves_spec_protected(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    """The page itself is open, so a browser can load it; the spec still needs the token."""
    app = _make_app(tmp_path, db, clock, token=TOKEN)
    with TestClient(app) as c:
        assert c.get("/docs").status_code == 200
        assert c.get("/api/openapi.json").status_code == 401
        wrong = {"Authorization": "Bearer nope"}
        assert c.get("/api/openapi.json", headers=wrong).status_code == 401


# ------------------------------------------------------------- Ruling 44


def _mover(db: sqlite3.Connection) -> int:
    """A device whose interface moved 192.0.2.80 -> 192.0.2.81 an hour apart."""
    with db:
        cur = db.execute(
            "insert into device(trust, scan_policy, online, first_seen, last_seen)"
            " values ('known', 'normal', 1, ?, ?)",
            ("2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
        )
        dev = cur.lastrowid
        cur = db.execute(
            "insert into interface(device_id, kind, address, first_seen, last_seen)"
            " values (?, 'ethernet', '00:00:5e:00:53:80', ?, ?)",
            (dev, "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"),
        )
        for ip, seen in (("192.0.2.80", "00:00"), ("192.0.2.81", "01:00")):
            db.execute(
                "insert into ip_lease(interface_id, ipv4, first_seen, last_seen, closed)"
                " values (?, ?, ?, ?, 0)",
                (cur.lastrowid, ip, f"2026-01-01T{seen}:00Z", f"2026-01-01T{seen}:00Z"),
            )
    assert dev is not None
    return dev


@pytest.mark.parametrize(("window", "found"), [(10, False), (120, True)])
def test_configured_ip_match_window_applies(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock, window: int, found: bool
) -> None:
    settings = Settings(data_dir=tmp_path, allowed_hosts=TEST_HOSTS, ip_match_window_min=window)
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    dev = _mover(db)
    with TestClient(app) as c:
        rows = c.get("/api/v1/devices", params={"q": "192.0.2.80"}).json()["items"]
        assert ({r["id"] for r in rows} == {dev}) is found
        assert c.get(f"/api/v1/devices/{dev}").json()["ipv4"] == "192.0.2.81"
    assert app.state.service.ip_match_window_min == window


# ------------------------------------------------------------ forget device


def test_delete_device_forgets_and_undo_restores(client: TestClient) -> None:
    dev = _device_with_ip(client)
    r = client.delete(f"/api/v1/devices/{dev['id']}")
    assert r.status_code == 200
    batch = r.json()["batch_id"]
    assert client.get(f"/api/v1/devices/{dev['id']}").status_code == 404
    assert client.delete(f"/api/v1/devices/{dev['id']}").status_code == 404
    assert client.post(f"/api/v1/changes/{batch}/undo").status_code == 200
    assert client.get(f"/api/v1/devices/{dev['id']}").json()["name"] == dev["name"]


def test_delete_device_refused_with_links_is_422(client: TestClient) -> None:
    devices = client.get("/api/v1/devices", params={"limit": 1000}).json()["items"]
    a, b = devices[0]["id"], devices[1]["id"]
    body = {"a_device_id": a, "b_device_id": b, "kind": "wired"}
    assert client.post("/api/v1/links", json=body).status_code == 200
    r = client.delete(f"/api/v1/devices/{a}")
    assert r.status_code == 422 and "links" in json.dumps(r.json())
    assert client.get(f"/api/v1/devices/{a}").status_code == 200


def test_delete_device_validates_id(client: TestClient) -> None:
    assert client.delete("/api/v1/devices/0").status_code == 422


# ------------------------------------------------------------ text bounds


def test_text_fields_at_limit_and_one_over(client: TestClient) -> None:
    d = _device_with_ip(client)
    url = f"/api/v1/devices/{d['id']}"
    for field, limit in (("name", 200), ("owner", 200), ("notes", 4000)):
        assert client.patch(url, json={"fields": {field: "x" * limit}}).status_code == 200
        r = client.patch(url, json={"fields": {field: "x" * (limit + 1)}})
        assert r.status_code == 422
        assert f"{field} must be at most {limit} characters" in r.json()["detail"]
        assert client.get(url).json()[field] == "x" * limit

    put = f"{url}/place"
    assert client.put(put, json={"name": "p" * 200}).status_code == 200
    r = client.put(put, json={"name": "p" * 201})
    assert r.status_code == 422

    ph = "/api/v1/devices/placeholder"
    assert client.post(ph, json={"name": "n" * 200, "type": "t" * 200}).status_code == 200
    assert client.post(ph, json={"name": "n" * 201, "type": "switch"}).status_code == 422
    assert client.post(ph, json={"name": "n", "type": "t" * 201}).status_code == 422

    a, b = (x["id"] for x in client.get("/api/v1/devices", params={"limit": 2}).json()["items"])
    link = {"a_device_id": a, "b_device_id": b, "kind": "wired"}
    assert client.post("/api/v1/links", json={**link, "detail": "d" * 200}).status_code == 200
    assert client.post("/api/v1/links", json={**link, "detail": "d" * 201}).status_code == 422


def test_openapi_shows_text_limits(client: TestClient) -> None:
    schemas = client.get("/api/openapi.json").json()["components"]["schemas"]
    assert schemas["PlaceBody"]["properties"]["name"]["maxLength"] == 200
    assert schemas["PlaceholderBody"]["properties"]["type"]["maxLength"] == 200
    detail = schemas["LinkBody"]["properties"]["detail"]
    assert 200 in {opt.get("maxLength") for opt in detail["anyOf"]}


def test_padded_place_name_is_the_same_place(client: TestClient, app: FastAPI) -> None:
    a, b = (x["id"] for x in client.get("/api/v1/devices", params={"limit": 2}).json()["items"])
    assert client.put(f"/api/v1/devices/{a}/place", json={"name": " Office "}).status_code == 200
    assert client.put(f"/api/v1/devices/{b}/place", json={"name": "Office"}).status_code == 200
    places = {client.get(f"/api/v1/devices/{i}").json()["place"] for i in (a, b)}
    assert places == {"Office"}
    assert app.state.conn.execute("select count(*) from place").fetchone()[0] == 1


def test_empty_text_clears_the_field(client: TestClient) -> None:
    d = _device_with_ip(client)
    url = f"/api/v1/devices/{d['id']}"
    client.patch(url, json={"fields": {"owner": "Sam"}})
    assert client.patch(url, json={"fields": {"owner": "  "}}).status_code == 200
    assert client.get(url).json()["owner"] is None


# -------------------------------------------------------- JSON body limit


def test_json_body_over_64_kib_is_413(client: TestClient) -> None:
    d = _device_with_ip(client)
    url = f"/api/v1/devices/{d['id']}"
    big = json.dumps({"fields": {"notes": "x" * (64 * 1024)}})
    r = client.patch(url, content=big, headers={"content-type": "application/json"})
    assert r.status_code == 413 and "64 KiB" in r.json()["detail"]
    ok = json.dumps({"fields": {"notes": "x" * 4000}})
    r = client.patch(url, content=ok, headers={"content-type": "application/json"})
    assert r.status_code == 200


def test_chunked_json_body_over_limit_is_413(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(70):
            yield b" " * 1024
        yield b"{}"

    r = client.patch(
        "/api/v1/devices/1", content=chunks(), headers={"content-type": "application/json"}
    )
    assert r.status_code == 413


def test_chunked_json_body_under_limit_is_replayed(client: TestClient) -> None:
    d = _device_with_ip(client)

    def chunks() -> Iterator[bytes]:
        yield b'{"fields": {"owner"'
        yield b': "Sam"}}'

    r = client.patch(
        f"/api/v1/devices/{d['id']}",
        content=chunks(),
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 200
    assert client.get(f"/api/v1/devices/{d['id']}").json()["owner"] == "Sam"


def test_body_limit_does_not_apply_to_the_plan_upload(client: TestClient) -> None:
    # 100 KiB of junk to the form upload gets the upload's own refusal (not 413).
    r = client.post(
        "/floorplan/plan",
        files={"file": ("x.png", b"\x89PNG" + b"0" * (100 * 1024), "image/png")},
        follow_redirects=False,
    )
    assert r.status_code != 413


# ----------------------------------------------------- domain errors versus bugs


def test_known_not_found_and_invalid_keep_status_and_message(client: TestClient) -> None:
    r = client.get("/api/v1/devices/999999")
    assert r.status_code == 404 and r.json() == {"detail": "no device with id 999999"}
    d = _device_with_ip(client)
    r = client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"trust": "maybe"}})
    assert r.status_code == 422 and "trust must be one of" in r.json()["detail"]
    assert client.get("/api/v1/devices/9223372036854775808").status_code == 422


@pytest.mark.parametrize("exc", [KeyError("secret_column"), ValueError("secret_column")])
def test_bare_key_and_value_errors_are_logged_500s(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    """A bug (row["missing"], int("x")) is not the client's fault: logged 500, generic text."""

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(q, "get_device", boom)
    with caplog.at_level(logging.ERROR, logger="lanscape_atlas.errors"):
        r = client.get("/api/v1/devices/1")
    assert r.status_code == 500
    assert r.json() == {"detail": "internal error"}
    assert "secret_column" not in r.text
    records = [rec for rec in caplog.records if rec.name == "lanscape_atlas.errors"]
    assert len(records) == 1
    assert records[0].exc_info is not None and records[0].exc_info[1] is exc
    assert "GET /api/v1/devices/1" in records[0].getMessage()


# ------------------------------------------------------------ inbox, search


def test_inbox_lists_new_and_random_mac_devices(client: TestClient, db: sqlite3.Connection) -> None:
    rows = client.get("/api/v1/inbox").json()
    expected = q.inbox(db, window_min=60)
    assert rows and {r["id"] for r in rows} == {d.id for d in expected}
    assert all(set(r) >= {"id", "name", "type", "trust", "ipv4", "macs"} for r in rows)
    # Marking a "new" device known takes it out of the inbox, as on the page.
    new = next(r for r in rows if r["trust"] == "new")
    patch = client.patch(f"/api/v1/devices/{new['id']}", json={"fields": {"trust": "known"}})
    assert patch.status_code == 200
    assert new["id"] not in {d.id for d in q.inbox(db, window_min=60) if d.trust == "new"}


def test_search_ranks_devices_then_rooms(client: TestClient) -> None:
    d = _device_with_ip(client)
    hits = client.get("/api/v1/search", params={"q": d["ipv4"]}).json()
    assert hits[0] == {
        "kind": "device",
        "device_id": d["id"],
        "name": (d["name"] or "").strip(),
        "type": d["type"],
    }
    assert (
        client.put(
            "/api/v1/floorplan/rooms",
            json={
                "name": "Search Room",
                "polygon": [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5], [0.1, 0.5]],
            },
        ).status_code
        == 200
    )
    rooms = [
        h
        for h in client.get("/api/v1/search", params={"q": "search r"}).json()
        if h["kind"] == "room"
    ]
    assert [(r["name"], set(r)) for r in rooms] == [("Search Room", {"kind", "place_id", "name"})]
    # The same answer as the floor plan page's search box.
    assert (
        client.get("/floorplan/search", params={"q": "search r"}).json()
        == client.get("/api/v1/search", params={"q": "search r"}).json()
    )


def test_search_blank_and_too_long(client: TestClient) -> None:
    assert client.get("/api/v1/search").json() == []
    assert client.get("/api/v1/search", params={"q": "   "}).json() == []
    assert client.get("/api/v1/search", params={"q": "x" * 100}).status_code == 200
    assert client.get("/api/v1/search", params={"q": "x" * 101}).status_code == 422


def test_inbox_and_search_require_token(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    app = _make_app(tmp_path, db, clock, token=TOKEN)
    with TestClient(app) as c:
        for path in ("/api/v1/inbox", "/api/v1/search?q=a"):
            assert c.get(path).status_code == 401, path
            ok = c.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
            assert ok.status_code == 200, path


# ------------------------------------------------------------------ list envelope


def test_devices_list_says_total_and_next_offset(client: TestClient) -> None:
    everything = client.get("/api/v1/devices", params={"limit": 1000}).json()
    total = everything["total"]
    assert total == len(everything["items"]) > 5
    assert set(everything) == {"items", "total", "limit", "offset", "next_offset"}
    assert everything["next_offset"] is None  # nothing was cut

    seen: list[int] = []
    offset: int | None = 0
    while offset is not None:
        page = client.get("/api/v1/devices", params={"limit": 4, "offset": offset}).json()
        assert page["total"] == total and page["offset"] == offset and page["limit"] == 4
        assert len(page["items"]) <= 4
        seen += [d["id"] for d in page["items"]]
        offset = page["next_offset"]
    assert seen == [d["id"] for d in everything["items"]]

    cut = client.get("/api/v1/devices", params={"limit": 4}).json()
    assert cut["next_offset"] == 4 and cut["total"] == total
    # The total follows the filters, not the page.
    online = client.get("/api/v1/devices", params={"online": "true", "limit": 1}).json()
    assert online["total"] > 1 and online["next_offset"] == 1 and len(online["items"]) == 1
    none = client.get("/api/v1/devices", params={"q": "no-such-device"}).json()
    assert (none["items"], none["total"], none["next_offset"]) == ([], 0, None)
    past = client.get("/api/v1/devices", params={"offset": 10_000}).json()
    assert (past["items"], past["total"], past["next_offset"]) == ([], total, None)


def test_changes_list_pages_by_cursor(client: TestClient) -> None:
    d = _device_with_ip(client)
    for owner in ("Kim", "Lee", "Pat", "Sam", "Alex"):
        client.patch(f"/api/v1/devices/{d['id']}", json={"fields": {"owner": owner}})
    everything = client.get("/api/v1/changes", params={"limit": 1000}).json()
    assert set(everything) == {"items", "total", "limit", "next_before"}
    assert everything["next_before"] is None and everything["total"] == len(everything["items"])

    seen: list[int] = []
    before: int | None = None
    while True:
        params: dict[str, Any] = {"limit": 3}
        if before is not None:
            params["before"] = before
        page = client.get("/api/v1/changes", params=params).json()
        assert page["total"] == everything["total"]
        seen += [c["id"] for c in page["items"]]
        before = page["next_before"]
        if before is None:
            break
    assert seen == [c["id"] for c in everything["items"]]
    mine = client.get("/api/v1/changes", params={"actor": "user", "limit": 2}).json()
    assert mine["total"] == 5 and mine["next_before"] == mine["items"][-1]["id"]
    assert client.get("/api/v1/changes", params={"before": 0}).status_code == 422


# ------------------------------------------------------- wire snapshots
#
# The JSON on the wire is a contract. Each endpoint's response is stored under
# tests/fixtures/api_snapshots/ (key order and number formatting included) and compared
# exactly. Regenerate them deliberately with ``UPDATE_API_SNAPSHOTS=1 pytest tests/test_api.py``
# and read the diff: a snapshot should change only when the API is meant to.

SNAPSHOTS = Path(__file__).parent / "fixtures" / "api_snapshots"
HIDDEN_ADDR = "00:00:5e:00:53:09"


def _assert_snapshot(name: str, r: Any) -> None:
    """``r`` equals the stored status and body; the file is rewritten under UPDATE_API_SNAPSHOTS."""
    doc = {"status": r.status_code, "body": r.json()}
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    path = SNAPSHOTS / f"{name}.json"
    if os.environ.get("UPDATE_API_SNAPSHOTS"):
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    assert path.read_text() == text, f"{name}: the wire format changed"


def _build_world(app: FastAPI, clock: FixedClock, db: sqlite3.Connection) -> None:
    """The fake house plus a plan, rooms, placements, shapes, links, Bluetooth and collector rows.

    Together they put every response shape on the wire: placed, roaming and unplaced devices
    with and without ``heard``, claimed Bluetooth devices with and without a sighting, derived
    ``ap-N`` edges and manual links, hidden and linked scanners.
    """
    svc: Service = app.state.service
    ids = [int(r[0]) for r in db.execute("SELECT id FROM device ORDER BY id")]
    svc.set_floor_plan("user", width=1600, height=1200, sha256="a" * 64, file_name="plan.png")
    svc.save_room("user", "Office", SQ_POINTS)
    svc.save_room("user", "Hall", [[0.6, 0.1], [0.9, 0.1], [0.9, 0.5], [0.6, 0.5]])
    office, hall = (int(r[0]) for r in db.execute("SELECT id FROM place ORDER BY id"))
    svc.place_devices(
        "user",
        [
            Placement(ids[0], office, 0.2, 0.3, False),
            Placement(ids[1], office, None, None, True),
            Placement(ids[2], hall, None, None, False),
        ],
        {},
    )
    svc.save_shapes(
        "user",
        creates=[
            NewShape("wall", {"points": [[0.1, 0.1], [0.4, 0.1]], "closed": False}),
            NewShape(
                "furniture",
                {"rect": {"cx": 0.5, "cy": 0.5, "w": 0.2, "h": 0.1, "angle": 20}},
                "Couch",
            ),
            NewShape("label", {"x": 0.5, "y": 0.5, "size": 0.02}, "Patio"),
        ],
        updates=[],
        deletes=[],
        based_on=0,
    )
    svc.add_link("user", ids[0], ids[3], "wired", "port 2")
    svc.add_link("user", ids[3], ids[4], "wifi")
    svc.create_placeholder_device("user", "Hall switch", "switch")

    # Bluetooth: one claimed device heard in a room, one claimed and never heard, one hidden.
    heard, silent = ids[5], ids[6]
    svc.claim_ble("user", Identity("address", BLE_ADDR), device_id=heard)
    svc.claim_ble("user", Identity("address", "00:00:5e:00:53:07"), device_id=silent)
    with db:  # the digest of a hidden identity lands in the change log: pin its salt
        db.execute("UPDATE ble_salt SET salt = ? WHERE id = 1", (b"\x01" * 16,))
    svc.hide_ble("user", Identity("address", HIDDEN_ADDR), "Neighbour tag")
    minute = clock().strftime(BLE_MINUTE_FMT)
    row = MinuteRow(heard, BLE_SCANNER, minute, -61, 4, clock())
    svc.record_ble_minutes([row])
    scanner_id = int(db.execute("SELECT id FROM ble_scanner").fetchone()[0])
    svc.link_scanner("user", scanner_id, ids[0])
    later = MinuteRow(
        heard,
        BLE_SCANNER,
        (clock() + timedelta(minutes=1)).strftime(BLE_MINUTE_FMT),
        -58,
        2,
        clock() + timedelta(minutes=1),
    )
    svc.record_ble_minutes([later])
    app.state.bluetooth = StubRuntime(
        [
            ble_candidate(clock),
            ble_candidate(clock, "00:00:5e:00:53:03", -40, None),
            ble_candidate(clock, "00:00:5e:00:53:02", -92),
            ble_candidate(clock, HIDDEN_ADDR, -50),
        ],
        db=db,
    )
    with db:
        db.execute(
            "INSERT INTO collector_status(name, last_ok, next_run_at) VALUES (?, ?, ?)",
            ("arp", "2026-01-01T00:00:00Z", "2026-01-01T00:05:00Z"),
        )
        db.execute(
            "INSERT INTO collector_status(name, last_error, last_error_at, consecutive_failures,"
            " next_run_at) VALUES (?, ?, ?, ?, ?)",
            ("router", "timed out", "2026-01-01T00:00:00Z", 3, "2026-01-01T00:10:00Z"),
        )
    clock.advance(minutes=10)


@pytest.fixture
def world(app: FastAPI, clock: FixedClock, db: sqlite3.Connection) -> FastAPI:
    _build_world(app, clock, db)
    return app


# (snapshot name, path, query params). Every GET route, with the variants that change the shape.
READ_SNAPSHOTS: list[tuple[str, str, dict[str, Any]]] = [
    ("devices", "/api/v1/devices", {"limit": 5}),
    ("devices_page2", "/api/v1/devices", {"limit": 5, "offset": 5}),
    ("devices_last_page", "/api/v1/devices", {"limit": 1000, "offset": 40}),
    ("devices_filtered", "/api/v1/devices", {"online": "true", "q": "office", "limit": 3}),
    ("devices_empty", "/api/v1/devices", {"q": "no-such-device"}),
    ("device_1", "/api/v1/devices/1", {}),
    ("device_6", "/api/v1/devices/6", {}),
    ("inbox", "/api/v1/inbox", {}),
    ("search_device_and_room", "/api/v1/search", {"q": "o"}),
    ("search_blank", "/api/v1/search", {"q": ""}),
    ("services", "/api/v1/services", {"device_id": 1}),
    ("services_by_port", "/api/v1/services", {"port": 443}),
    ("changes", "/api/v1/changes", {"limit": 4}),
    ("changes_next", "/api/v1/changes", {"limit": 4, "before": 10_000}),
    ("changes_last_page", "/api/v1/changes", {"limit": 1000, "actor": "user"}),
    ("topology", "/api/v1/topology", {}),
    ("collectors", "/api/v1/collectors", {}),
    ("floorplan", "/api/v1/floorplan", {}),
    ("find", "/api/v1/find", {}),
    ("find_filtered", "/api/v1/find", {"q": "zzz"}),
    ("ble_candidates", "/api/v1/ble/candidates", {}),
    ("ble_candidates_weak", "/api/v1/ble/candidates", {"include_weak": "true"}),
    ("ble_hidden", "/api/v1/ble/hidden", {}),
    ("ble_scanners", "/api/v1/ble/scanners", {}),
]


@pytest.mark.parametrize(
    ("name", "path", "params"), READ_SNAPSHOTS, ids=[n for n, _, _ in READ_SNAPSHOTS]
)
def test_read_snapshot(world: FastAPI, name: str, path: str, params: dict[str, Any]) -> None:
    with TestClient(world) as c:
        _assert_snapshot(name, c.get(path, params=params))


def test_snapshots_cover_the_variants(world: FastAPI) -> None:
    """The world really has the shapes the snapshots are meant to pin down."""
    with TestClient(world) as c:
        fp = c.get("/api/v1/floorplan").json()
        entries = [*fp["placed"], *fp["roaming"], *fp["unplaced"]]
        assert any("heard" in e for e in entries) and any("heard" not in e for e in entries)
        assert fp["placed"] and fp["roaming"] and fp["unplaced"] and fp["shapes"]
        assert "file_name" not in fp["plan"]
        edges = c.get("/api/v1/topology").json()["edges"]
        assert any(isinstance(e["id"], str) for e in edges)
        assert any(isinstance(e["id"], int) for e in edges)
        rows = c.get("/api/v1/find").json()
        assert [r["last"] is None for r in rows].count(True) == 1 and len(rows) == 2
        kinds = {h["kind"] for h in c.get("/api/v1/search", params={"q": "o"}).json()}
        assert kinds == {"device", "room"}
        assert c.get("/api/v1/devices", params={"limit": 5}).json()["next_offset"] == 5
        assert c.get("/api/v1/changes", params={"limit": 4}).json()["next_before"] is not None


def test_floorplan_snapshots_without_plan_and_blank(app: FastAPI) -> None:
    with TestClient(app) as c:
        _assert_snapshot("floorplan_no_plan", c.get("/api/v1/floorplan"))
        app.state.service.create_blank_plan(
            "user", width_mm=12_000, height_mm=9_000, units="metric"
        )
        _assert_snapshot("floorplan_blank_plan", c.get("/api/v1/floorplan"))


def test_candidates_snapshot_without_runtime(app: FastAPI) -> None:
    app.state.bluetooth = None
    with TestClient(app) as c:
        _assert_snapshot("ble_candidates_no_runtime", c.get("/api/v1/ble/candidates"))


def test_write_snapshots(world: FastAPI, db: sqlite3.Connection, clock: FixedClock) -> None:
    """Each write's response, in one fixed sequence over the same world."""
    with TestClient(world) as c:
        ids = [int(r[0]) for r in db.execute("SELECT id FROM device ORDER BY id")]
        a, b = ids[10], ids[11]
        r = c.post("/api/v1/devices/placeholder", json={"name": "Closet switch", "type": "switch"})
        _assert_snapshot("w_placeholder", r)
        placeholder = r.json()["device_id"]
        _assert_snapshot(
            "w_patch_device", c.patch(f"/api/v1/devices/{a}", json={"fields": {"name": "Hall NAS"}})
        )
        _assert_snapshot(
            "w_set_place", c.put(f"/api/v1/devices/{a}/place", json={"name": "Garage"})
        )
        iface = int(db.execute("SELECT id FROM interface WHERE device_id = ?", (b,)).fetchone()[0])
        _assert_snapshot(
            "w_claim_interface", c.post(f"/api/v1/interfaces/{iface}/claim", json={"device_id": a})
        )
        r = c.post(
            "/api/v1/links", json={"a_device_id": a, "b_device_id": placeholder, "kind": "wired"}
        )
        _assert_snapshot("w_add_link", r)
        _assert_snapshot("w_remove_link", c.delete(f"/api/v1/links/{r.json()['link_id']}"))
        layout = {"positions": {str(a): [10.5, 20], str(ids[12]): [0, 0.25]}}
        _assert_snapshot("w_layout", c.put("/api/v1/topology/layout", json=layout))
        batch = c.patch(f"/api/v1/devices/{ids[13]}", json={"fields": {"owner": "Kim"}}).json()[
            "batch_id"
        ]
        _assert_snapshot("w_undo", c.post(f"/api/v1/changes/{batch}/undo"))
        _assert_snapshot("w_forget_device", c.delete(f"/api/v1/devices/{placeholder}"))
        room = {"name": "Porch", "polygon": [[0.1, 0.6], [0.4, 0.6], [0.4, 0.9], [0.1, 0.9]]}
        _assert_snapshot("w_put_room", c.put("/api/v1/floorplan/rooms", json=room))
        porch = int(db.execute("SELECT id FROM place WHERE name = 'Porch'").fetchone()[0])
        _assert_snapshot(
            "w_rename_room",
            c.put(f"/api/v1/floorplan/rooms/{porch}/name", json={"name": "Veranda"}),
        )
        last = q.last_placement_batch(db, ids[14])
        placements = {
            "placements": [{"device_id": ids[14], "place_id": porch}],
            "based_on": {str(ids[14]): last},
        }
        _assert_snapshot("w_placements", c.post("/api/v1/floorplan/placements", json=placements))
        new = {
            "identity": "address:00:00:5e:00:53:03",
            "new": {"name": "Remote", "type": "remote"},
        }
        world.state.bluetooth = StubRuntime(
            [
                ble_candidate(clock, "00:00:5e:00:53:03", -40),
                ble_candidate(clock, "00:00:5e:00:53:04", -50),
            ],
            db=db,
        )
        _assert_snapshot("w_ble_claim", c.post("/api/v1/ble/claim", json=new))
        _assert_snapshot(
            "w_ble_hide", c.post("/api/v1/ble/hide", json={"identity": "address:00:00:5e:00:53:04"})
        )
        hidden_id = int(db.execute("SELECT id FROM ble_hidden ORDER BY id DESC").fetchone()[0])
        _assert_snapshot("w_ble_unhide", c.delete(f"/api/v1/ble/hidden/{hidden_id}"))
        scanner = int(db.execute("SELECT id FROM ble_scanner").fetchone()[0])
        _assert_snapshot(
            "w_ble_link_scanner",
            c.put(f"/api/v1/ble/scanners/{scanner}/device", json={"device_id": ids[1]}),
        )
        ident = int(db.execute("SELECT id FROM ble_identity ORDER BY id DESC").fetchone()[0])
        _assert_snapshot("w_ble_unclaim", c.delete(f"/api/v1/ble/identities/{ident}"))


def test_deep_scan_snapshot(app: FastAPI) -> None:
    app.state.deep_scan_runner = FakeRunner()
    with TestClient(app) as c:
        _assert_snapshot(
            "w_deep_scan", c.post(f"/api/v1/devices/{_device_with_ip(c)['id']}/deep-scan")
        )


# ------------------------------------------------------- typed responses


def _is_untyped(schema: dict[str, Any]) -> bool:
    """A schema that says nothing about its value: any, or an object of unnamed keys and any values.

    ``anyOf`` with null and arrays are looked through; a ``$ref`` is typed by what it points to.
    """
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            return any(_is_untyped(s) for s in schema[key] if s != {"type": "null"})
    if "$ref" in schema or "const" in schema or "enum" in schema:
        return False
    kind = schema.get("type")
    if kind is None:
        return True
    if kind == "array":
        return _is_untyped(schema.get("items", {}))
    return (
        kind == "object"
        and "properties" not in schema
        and schema.get("additionalProperties", True) in (True, {})
    )


def _reachable_models(schemas: list[dict[str, Any]], spec: dict[str, Any]) -> dict[str, Any]:
    """Every component schema reachable by ``$ref`` from the given response schemas."""
    found: dict[str, Any] = {}
    todo: list[Any] = list(schemas)
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                name = ref.rsplit("/", 1)[1]
                if name not in found:
                    found[name] = spec["components"]["schemas"][name]
                    todo.append(found[name])
            todo.extend(v for v in node.values() if isinstance(v, dict | list))
        elif isinstance(node, list):
            todo.extend(node)
    return found


# Free-form by nature: JSON a collector or the owner wrote, shaped by a kind or a field.
FREE_FORM_FIELDS = {
    "InterfaceView.hints",
    "ChangeView.old_value",
    "ChangeView.new_value",
    "ShapeView.geometry",
}


def test_no_response_schema_is_an_untyped_object(client: TestClient) -> None:
    """Every route says what it returns: no bare ``object`` or ``{}``, at the top or inside."""
    spec = client.get("/api/openapi.json").json()
    schemas: list[dict[str, Any]] = []
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            ok = [code for code in op["responses"] if code.startswith("2")]
            assert ok, f"{method.upper()} {path} documents no success response"
            for code in ok:
                content = op["responses"][code].get("content", {})
                assert "application/json" in content, f"{method.upper()} {path} {code}: no schema"
                schema = content["application/json"]["schema"]
                assert not _is_untyped(schema), f"{method.upper()} {path} {code}: untyped response"
                schemas.append(schema)
    assert len(schemas) >= 30
    # Inside the models, only the fields that are free-form on purpose.
    models = _reachable_models(schemas, spec)
    found = {
        f"{name}.{field}"
        for name, body in models.items()
        for field, sub in body.get("properties", {}).items()
        if _is_untyped(sub)
    }
    assert found == FREE_FORM_FIELDS
    assert not [n for n, b in models.items() if "properties" not in b and "oneOf" not in b]


def test_models_mirror_the_query_dataclasses() -> None:
    """A field added to a dataclass in ``service`` must reach the API on purpose, not by drift."""
    pairs: list[tuple[Any, Any]] = [
        (web_api.DeviceSummary, q.DeviceSummary),
        (web_api.DeviceView, q.DeviceView),
        (web_api.InterfaceView, q.InterfaceView),
        (web_api.LeaseView, q.LeaseView),
        (web_api.ServiceView, q.ServiceView),
        (web_api.ChangeView, q.ChangeView),
        (ble_api.LastHeard, bq.LastHeard),
        (ble_api.FindRow, bq.FindRow),
        (ble_api.ScannerView, bq.ScannerView),
        (ble_api.HiddenView, bq.HiddenView),
    ]
    for model, dataclass in pairs:
        assert list(model.model_fields) == [f.name for f in dataclasses.fields(dataclass)], (
            model.__name__
        )


def test_every_response_field_is_required_except_heard(client: TestClient) -> None:
    """Keys are always on the wire (null for no value); only ``heard`` can be absent."""
    spec = client.get("/api/openapi.json").json()
    schemas = [
        content["application/json"]["schema"]
        for ops in spec["paths"].values()
        for op in ops.values()
        for code, resp in op["responses"].items()
        if code.startswith("2")
        for content in [resp["content"]]
    ]
    optional = {
        f"{name}.{field}"
        for name, body in _reachable_models(schemas, spec).items()
        for field in body.get("properties", {})
        if field not in body.get("required", [])
    }
    assert optional == {"PlacedDevice.heard", "RoamingDevice.heard", "UnplacedDevice.heard"}


def test_status_snapshot(app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``/api/v1/status``: the version and the commit the installer stamped."""
    stamp = tmp_path / ".deployed-commit"
    stamp.write_text("0123456789abcdef0123456789abcdef01234567\n")
    monkeypatch.setattr(build_info, "DEPLOYED_COMMIT_FILE", stamp)
    with TestClient(app) as c:
        _assert_snapshot("status", c.get("/api/v1/status"))


def test_status_commit_is_null_without_stamp(
    app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_info, "DEPLOYED_COMMIT_FILE", tmp_path / "absent")
    with TestClient(app) as c:
        body = c.get("/api/v1/status").json()
    assert body["commit"] is None
    assert body["version"] == __version__


# ------------------------------------------------------- /healthz and /metrics
# Both are outside /api/v1 and have no response model: /healthz is a small fixed JSON
# object, /metrics is Prometheus text. Neither is in the OpenAPI spec.


class _Sched:
    def __init__(self, running: bool) -> None:
        self.running = running


class _BrokenConn:
    def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")


def test_healthz_ok_without_background_work(client: TestClient) -> None:
    """start_background=False (how tests build the app) has no scheduler by design."""
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "database": "ok",
        "scheduler": "disabled",
        "commit": None,
    }
    assert r.headers["cache-control"] == "no-store"
    assert "default-src 'self'" in r.headers["content-security-policy"]


def test_healthz_answers_head(client: TestClient) -> None:
    r = client.head("/healthz")
    assert r.status_code == 200 and r.content == b""


def test_healthz_ok_when_the_scheduler_runs(app: FastAPI) -> None:
    with TestClient(app) as c:
        # The lifespan (start_background=False) leaves no scheduler; stand one in after it.
        app.state.background = True
        app.state.scheduler = _Sched(running=True)
        r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json()["scheduler"] == "running"


@pytest.mark.parametrize("sched", [None, _Sched(running=False)], ids=["missing", "stopped"])
def test_healthz_503_when_the_scheduler_is_not_running(app: FastAPI, sched: _Sched | None) -> None:
    with TestClient(app) as c:
        app.state.background = True
        app.state.scheduler = sched
        r = c.get("/healthz")
    assert r.status_code == 503
    assert r.json() == {
        "status": "unavailable",
        "database": "ok",
        "scheduler": "stopped",
        "commit": None,
    }


def test_healthz_503_when_the_database_errors(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.state.service, "conn", _BrokenConn())
    with TestClient(app) as c:
        r = c.get("/healthz")
    assert r.status_code == 503
    assert r.json() == {
        "status": "unavailable",
        "database": "unavailable",
        "scheduler": "disabled",
        "commit": None,
    }
    assert "locked" not in r.text  # no error text, only the state


def test_healthz_503_when_the_database_lock_is_stuck(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import health

    monkeypatch.setattr(health, "DB_LOCK_TIMEOUT_S", 0.05)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with app.state.service.lock:
            held.set()
            release.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    try:
        assert held.wait(5)
        with TestClient(app) as c:
            started = time.monotonic()
            r = c.get("/healthz")
            assert time.monotonic() - started < 5
    finally:
        release.set()
        t.join()
    assert r.status_code == 503
    assert r.json()["database"] == "unavailable"


def test_healthz_reports_the_release_commit_on_every_request(
    app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ha-deploy's release mode: ``commit`` is line 1 of the release's COMMIT, never cached."""
    release = tmp_path / "COMMIT"
    release.write_text("0123456789abcdef0123456789abcdef01234567\nSDNick484/lanscape-atlas\n")
    monkeypatch.setattr(build_info, "RELEASE_COMMIT_FILE", release)
    with TestClient(app) as c:
        assert c.get("/healthz").json()["commit"] == "0123456789abcdef0123456789abcdef01234567"
        release.write_text("1" * 40 + "\n")
        assert c.get("/healthz").json()["commit"] == "1" * 40
        # a 503 still says which code runs
        app.state.background = True
        app.state.scheduler = None
        r = c.get("/healthz")
    assert r.status_code == 503 and r.json()["commit"] == "1" * 40


def test_healthz_needs_no_token_but_passes_the_host_check(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    app = _make_app(tmp_path, db, clock, token=TOKEN)
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200  # no Authorization header
        refused = c.get("/healthz", headers={"Host": "evil.example.com"})
        assert refused.status_code == 421
        assert "healthz" not in refused.text and "allowed_hosts" in refused.text
        assert c.get("/healthz", headers={"Host": "localhost:8720"}).status_code == 200
        assert c.get("/healthz", headers={"Host": "127.0.0.1"}).status_code == 200


def test_metrics_values(app: FastAPI, clock: FixedClock, db: sqlite3.Connection) -> None:
    with db:
        db.execute("update device set online = 0 where id = (select min(id) from device)")
    runner = app.state.runner
    runner.record_status("arp", None)  # last_ok = now
    clock.advance(seconds=90)
    runner.record_status("nmap_light", "boom")
    runner.record_status("nmap_light", "boom again")
    runner.last_duration_s["arp"] = 1.5
    clock.advance(seconds=30)
    with TestClient(app) as c:
        r = c.get("/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
    assert r.headers["cache-control"] == "no-store"
    lines = r.text.splitlines()
    samples = {ln.rsplit(" ", 1)[0]: ln.rsplit(" ", 1)[1] for ln in lines if ln[0] != "#"}
    counts = q.device_counts(db)
    assert counts.total > counts.online > 0
    assert samples['lanscape_atlas_devices{state="online"}'] == str(counts.online)
    assert samples['lanscape_atlas_devices{state="offline"}'] == str(counts.total - counts.online)
    assert samples["lanscape_atlas_inbox_devices"] == str(counts.inbox)
    assert (
        samples['lanscape_atlas_collector_last_success_age_seconds{collector="arp"}'] == "120.000"
    )
    # A collector that never succeeded has no age, only its failure count.
    assert not any('age_seconds{collector="nmap_light"}' in k for k in samples)
    assert samples['lanscape_atlas_collector_consecutive_failures{collector="arp"}'] == "0"
    assert samples['lanscape_atlas_collector_consecutive_failures{collector="nmap_light"}'] == "2"
    assert samples['lanscape_atlas_collector_last_duration_seconds{collector="arp"}'] == "1.500"
    observations = db.execute("select count(*) from observation").fetchone()[0]
    assert observations > 0
    assert samples["lanscape_atlas_observation_rows"] == str(observations)
    assert samples["lanscape_atlas_ble_sighting_rows"] == "0"
    size = int(samples["lanscape_atlas_database_size_bytes"])
    assert (
        size
        == db.execute("pragma page_count").fetchone()[0]
        * db.execute("pragma page_size").fetchone()[0]
    )
    assert size > 0
    # No notifier configured: no notification metrics.
    assert not any("notifications" in ln for ln in lines)
    # Every metric has one HELP and one TYPE before its samples, and the page ends in a newline.
    helps = [ln.split()[2] for ln in lines if ln.startswith("# HELP")]
    types = [ln.split()[2] for ln in lines if ln.startswith("# TYPE")]
    assert helps == types and len(set(helps)) == len(helps)
    assert r.text.endswith("\n")


def test_metrics_without_collector_rows(app: FastAPI) -> None:
    with TestClient(app) as c:
        text = c.get("/metrics").text
    assert "lanscape_atlas_devices{" in text
    assert "collector" not in text  # no rows yet: the metric families are left out


def test_metrics_notification_counters(app: FastAPI) -> None:
    from lanscape_atlas.notify import DeliveryHealth

    class Stub:
        def health(self) -> DeliveryHealth:
            return DeliveryHealth(
                target="ntfy://ntfy.example.com",
                sent=7,
                failed=2,
                dropped=1,
                quiet=3,
                queued=4,
                consecutive_failures=2,
                last_ok=None,
                last_error="HTTP 500 with a secret in it",
                last_error_at=None,
            )

    app.state.notifier = Stub()
    with TestClient(app) as c:
        text = c.get("/metrics").text
    assert "# TYPE lanscape_atlas_notifications_sent_total counter\n" in text
    for line in (
        "lanscape_atlas_notifications_sent_total 7",
        "lanscape_atlas_notifications_failed_total 2",
        "lanscape_atlas_notifications_dropped_total 1",
        "lanscape_atlas_notifications_quiet_total 3",
        "lanscape_atlas_notifications_queued 4",
        "lanscape_atlas_notifications_consecutive_failures 2",
    ):
        assert line in text.splitlines()
    # Counts only: the target and the last error text stay on the Status page.
    assert "ntfy" not in text and "secret" not in text


def test_metrics_escapes_label_values(app: FastAPI) -> None:
    from lanscape_atlas.web.health import build_metrics

    app.state.runner.record_status('we"ird\\name\n', None)
    svc = app.state.service
    text = build_metrics(svc, app.state.clock(), {}, None)
    assert 'collector="we\\"ird\\\\name\\n"' in text


def test_metrics_token_rule(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock) -> None:
    app = _make_app(tmp_path, db, clock, token=TOKEN)
    good = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as c:
        for path in ("/metrics", "/metrics/"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 401, path
            assert r.headers["www-authenticate"] == "Bearer"
            assert "lanscape_atlas" not in r.text
            wrong = c.get(path, headers={"Authorization": "Bearer nope"}, follow_redirects=False)
            assert wrong.status_code == 401, path
        ok = c.get("/metrics", headers=good)
        assert ok.status_code == 200 and "lanscape_atlas_devices" in ok.text
        # The Host check comes first, with or without a token.
        refused = c.get("/metrics", headers={**good, "Host": "evil.example.com"})
        assert refused.status_code == 421


def test_metrics_without_a_token_is_open_like_the_rest(client: TestClient) -> None:
    assert client.get("/metrics").status_code == 200


def test_metrics_passes_the_host_check(client: TestClient) -> None:
    assert client.get("/metrics", headers={"Host": "evil.example.com"}).status_code == 421


def test_health_and_metrics_are_not_in_the_api_spec(client: TestClient) -> None:
    paths = client.get("/api/openapi.json").json()["paths"]
    assert "/healthz" not in paths and "/metrics" not in paths
