"""Z-Wave HTTP API: mesh, a device's history, Hubitat room mapping, auth and errors (Task 9)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import FixedClock
from lanscape_atlas.clock import iso
from lanscape_atlas.config import HubitatSettings, Settings
from lanscape_atlas.service import zwave_queries as zq
from lanscape_atlas.web.app import create_app
from lanscape_atlas.web.zwave_api import hub_host
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

FIX = Path(__file__).parent / "fixtures"
HUB_IP = "192.0.2.20"
TOKEN = "test-api-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _seed(app: FastAPI, clock: FixedClock) -> None:
    details = json.loads((FIX / "hubitat_zwave_details.json").read_text())
    rooms, room_of, driver_of = parse_rooms(json.loads((FIX / "hubitat_rooms.json").read_text()))
    poll = HubitatPoll(clock(), tuple(parse_details(details)), rooms, room_of, driver_of)
    app.state.ingestor.ingest_zwave(poll)


def _app(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock, **kw: Any) -> FastAPI:
    settings = Settings(
        data_dir=tmp_path,
        allowed_hosts=("testserver",),
        hubitat=HubitatSettings(url=f"http://{HUB_IP}"),
        **kw,
    )
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    _seed(app, clock)
    return app


@pytest.fixture
def app(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock) -> FastAPI:
    return _app(tmp_path, db, clock)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _device_id(db: sqlite3.Connection, hubitat_id: int) -> int:
    row = db.execute(
        "SELECT device_id FROM interface WHERE kind = 'zwave' AND address = ?",
        (f"hubitat:{hubitat_id}",),
    ).fetchone()
    return int(row[0])


# ------------------------------------------------------------------ mesh


def test_mesh_shape(client: TestClient, db: sqlite3.Connection) -> None:
    r = client.get("/api/v1/zwave/mesh")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"nodes", "hops", "hub_device_id", "left", "ghosts"}
    assert body["hub_device_id"] is None and body["left"] == []
    nodes = {n["key"]: n for n in body["nodes"]}
    assert len(nodes) == 12  # ten devices, the hub, and one ghost
    assert nodes["hub"]["state"] == "hub" and nodes["hub"]["name"] == "Hubitat hub"
    repeater = nodes[f"dev:{_device_id(db, 101)}"]
    assert (repeater["name"], repeater["node_id"], repeater["relays"]) == ("Light 1", 24, 7)
    assert set(repeater) == {
        "key",
        "node_id",
        "device_id",
        "name",
        "state",
        "raw_state",
        "rssi_db",
        "per",
        "place_id",
        "pos_x",
        "pos_y",
        "relays",
    }
    hop = next(h for h in body["hops"] if (h["a"], h["b"]) == ("hub", repeater["key"]))
    assert hop == {"a": "hub", "b": repeater["key"], "count": 8, "weak": hop["weak"]}
    [ghost] = body["ghosts"]
    assert set(ghost) == {"node_id", "first_seen"}
    assert f"ghost:{ghost['node_id']}" in nodes


def test_mesh_without_hubitat_is_only_the_hub(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    settings = Settings(data_dir=tmp_path, allowed_hosts=("testserver",))
    assert hub_host(settings) is None
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    with TestClient(app) as c:
        body = c.get("/api/v1/zwave/mesh").json()
    assert [n["key"] for n in body["nodes"]] == ["hub"]
    assert body["hops"] == [] and body["ghosts"] == [] and body["left"] == []


def test_hub_host_is_the_url_host() -> None:
    s = Settings(
        data_dir=Path("/nonexistent"), hubitat=HubitatSettings(url="https://hub.example.com:8443")
    )
    assert hub_host(s) == "hub.example.com"


def test_mesh_links_the_hub_device_by_lease(
    app: FastAPI, client: TestClient, db: sqlite3.Connection, make_device: Callable[..., int]
) -> None:
    hub = make_device(name="Hub box")
    now = iso(app.state.clock())
    with db:
        cur = db.execute(
            "INSERT INTO interface(device_id, kind, address, first_seen, last_seen)"
            " VALUES (?, 'ethernet', '00:00:5e:00:53:20', ?, ?)",
            (hub, now, now),
        )
        db.execute(
            "INSERT INTO ip_lease(interface_id, ipv4, first_seen, last_seen, closed)"
            " VALUES (?, ?, ?, ?, 0)",
            (cur.lastrowid, HUB_IP, now, now),
        )
    body = client.get("/api/v1/zwave/mesh").json()
    assert body["hub_device_id"] == hub
    node = next(n for n in body["nodes"] if n["key"] == "hub")
    assert (node["device_id"], node["name"]) == (hub, "Hub box")


def test_zwave_api_requires_bearer(
    tmp_path: Path, db: sqlite3.Connection, clock: FixedClock
) -> None:
    app = _app(tmp_path, db, clock, api_token=TOKEN)
    device = _device_id(db, 101)
    with TestClient(app) as c:
        for method, path in (
            ("GET", "/api/v1/zwave/mesh"),
            ("GET", f"/api/v1/devices/{device}/zwave"),
            ("GET", "/api/v1/hubitat/rooms"),
            ("PUT", "/api/v1/hubitat/rooms/1/place"),
        ):
            r = c.request(method, path, json={"place_id": None} if method == "PUT" else None)
            assert r.status_code == 401, path
            assert r.headers["www-authenticate"] == "Bearer"
        assert c.get("/api/v1/zwave/mesh", headers=AUTH).status_code == 200
        assert c.get("/api/v1/hubitat/rooms", headers=AUTH).status_code == 200
        r = c.put("/api/v1/hubitat/rooms/1/place", headers=AUTH, json={"place_id": None})
        assert r.status_code == 200


# ------------------------------------------------------------------ a device


def test_device_zwave_shape(client: TestClient, db: sqlite3.Connection) -> None:
    r = client.get(f"/api/v1/devices/{_device_id(db, 110)}/zwave")
    assert r.status_code == 200
    [view] = r.json()
    assert set(view) == {
        "interface_id",
        "node_id",
        "in_mesh",
        "left_at",
        "state",
        "route_names",
        "relays_for",
        "samples",
        "route_changes",
    }
    assert (view["node_id"], view["in_mesh"], view["left_at"]) == (20, True, None)
    assert view["route_names"] == ["Hub", "Light 1", "Light 9", "Light 10"]
    assert view["state"]["route"] == [1, 24, 22, 20] and view["state"]["rssi_db"] == -20
    assert (view["state"]["hops"], view["state"]["in_mesh"]) == (3, True)
    assert len(view["samples"]) == 1 and view["route_changes"] == []
    # A repeater lists who it relays for, as objects.
    [rep] = client.get(f"/api/v1/devices/{_device_id(db, 101)}/zwave").json()
    assert len(rep["relays_for"]) == 7
    assert set(rep["relays_for"][0]) == {"device_id", "name"}


def test_device_zwave_route_changes_are_objects(
    app: FastAPI, client: TestClient, db: sqlite3.Connection, clock: FixedClock
) -> None:
    details = json.loads((FIX / "hubitat_zwave_details.json").read_text())
    rooms, room_of, driver_of = parse_rooms(json.loads((FIX / "hubitat_rooms.json").read_text()))
    nodes = [
        replace(n, route=(1, 24, 20)) if n.device_id == 110 else n for n in parse_details(details)
    ]
    for _ in range(2):  # the route change is a new sample; a repeat keeps it
        app.state.ingestor.ingest_zwave(
            HubitatPoll(clock.advance(minutes=30), tuple(nodes), rooms, room_of, driver_of)
        )
    [view] = client.get(f"/api/v1/devices/{_device_id(db, 110)}/zwave").json()
    [change] = view["route_changes"]
    assert set(change) == {"at", "old_route", "new_route"}
    assert change["old_route"].endswith("Light 9" + zq.ROUTE_ARROW + "Light 10")
    assert change["new_route"] == zq.ROUTE_ARROW.join(["Hub", "Light 1", "Light 10"])


def test_device_without_zwave_is_empty(client: TestClient, make_device: Callable[..., int]) -> None:
    d = make_device(name="Plain")
    r = client.get(f"/api/v1/devices/{d}/zwave")
    assert r.status_code == 200 and r.json() == []


def test_device_zwave_404(client: TestClient) -> None:
    r = client.get("/api/v1/devices/99999/zwave")
    assert r.status_code == 404 and "99999" in r.json()["detail"]


@pytest.mark.parametrize("days", [0, 31, -1, "x"])
def test_days_out_of_range_422(client: TestClient, db: sqlite3.Connection, days: Any) -> None:
    r = client.get(f"/api/v1/devices/{_device_id(db, 101)}/zwave", params={"days": days})
    assert r.status_code == 422


@pytest.mark.parametrize("days", [1, 30])
def test_days_bounds_accepted(client: TestClient, db: sqlite3.Connection, days: int) -> None:
    r = client.get(f"/api/v1/devices/{_device_id(db, 101)}/zwave", params={"days": days})
    assert r.status_code == 200


# ------------------------------------------------------------------ rooms


def _place(db: sqlite3.Connection, name: str) -> int:
    with db:
        cur = db.execute("INSERT INTO place(name) VALUES (?)", (name,))
    assert cur.lastrowid is not None
    return cur.lastrowid


def test_rooms_shape(client: TestClient, db: sqlite3.Connection) -> None:
    room_a = _place(db, "Room A")
    rows = client.get("/api/v1/hubitat/rooms").json()
    assert [r["name"] for r in rows] == ["Room A", "Room B", "Room C", "Room D"]
    assert set(rows[0]) == {"id", "name", "place_id", "place_name", "suggested_place_id"}
    assert rows[0]["place_id"] is None and rows[0]["suggested_place_id"] == room_a


def test_map_room_put_and_undo(client: TestClient, db: sqlite3.Connection) -> None:
    room_a = _place(db, "Room A")
    room_id = client.get("/api/v1/hubitat/rooms").json()[0]["id"]
    r = client.put(f"/api/v1/hubitat/rooms/{room_id}/place", json={"place_id": room_a})
    assert r.status_code == 200
    batch = r.json()["batch_id"]
    assert batch > 0
    first = client.get("/api/v1/hubitat/rooms").json()[0]
    assert (first["place_id"], first["place_name"]) == (room_a, "Room A")
    actor = db.execute("SELECT actor FROM batch WHERE id = ?", (batch,)).fetchone()[0]
    assert actor == "user"
    # The same mapping again writes nothing.
    again = client.put(f"/api/v1/hubitat/rooms/{room_id}/place", json={"place_id": room_a})
    assert again.status_code == 200 and again.json() == {"batch_id": 0}
    undone = client.post(f"/api/v1/changes/{batch}/undo")
    assert undone.status_code == 200
    assert client.get("/api/v1/hubitat/rooms").json()[0]["place_id"] is None
    # null clears a mapping.
    client.put(f"/api/v1/hubitat/rooms/{room_id}/place", json={"place_id": room_a})
    cleared = client.put(f"/api/v1/hubitat/rooms/{room_id}/place", json={"place_id": None})
    assert cleared.json()["batch_id"] > 0
    assert client.get("/api/v1/hubitat/rooms").json()[0]["place_id"] is None


def test_map_room_unknown_404(client: TestClient, db: sqlite3.Connection) -> None:
    room_a = _place(db, "Room A")
    r = client.put("/api/v1/hubitat/rooms/99999/place", json={"place_id": room_a})
    assert r.status_code == 404
    room_id = client.get("/api/v1/hubitat/rooms").json()[0]["id"]
    r = client.put(f"/api/v1/hubitat/rooms/{room_id}/place", json={"place_id": 99999})
    assert r.status_code == 404


@pytest.mark.parametrize(
    "body",
    [{}, {"place_id": "1"}, {"place_id": 1.5}, {"place_id": True}, {"place_id": 1, "actor": "x"}],
)
def test_map_room_bad_body_422(client: TestClient, body: dict[str, Any]) -> None:
    room_id = client.get("/api/v1/hubitat/rooms").json()[0]["id"]
    r = client.put(f"/api/v1/hubitat/rooms/{room_id}/place", json=body)
    assert r.status_code == 422
