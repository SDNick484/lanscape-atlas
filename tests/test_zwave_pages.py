"""Z-Wave on the web pages: the device panel, the Inbox replace button, Status (Task 10)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import T0, FixedClock
from lanscape_atlas.config import Settings
from lanscape_atlas.ingest import zwave
from lanscape_atlas.service import Service
from lanscape_atlas.web.app import create_app
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

FIX = Path(__file__).parent / "fixtures"
DETAILS: dict[str, Any] = json.loads((FIX / "hubitat_zwave_details.json").read_text())
ROOMS: dict[str, Any] = json.loads((FIX / "hubitat_rooms.json").read_text())
NEW_ID = 111  # the Hubitat id a re-included replacement for device 101 gets
ROOM_A = 1


def make_poll(
    at: datetime,
    *,
    without: tuple[int, ...] = (),
    changes: dict[int, dict[str, Any]] | None = None,
    replacement: dict[str, Any] | None = None,
) -> HubitatPoll:
    """The fixture poll at ``at`` (see ``test_zwave_queries.make_poll``)."""
    nodes = []
    for node in parse_details(DETAILS):
        if node.device_id in without:
            continue
        nodes.append(replace(node, **(changes or {}).get(node.device_id, {})))
    if replacement is not None:
        base = next(n for n in parse_details(DETAILS) if n.device_id == 101)
        nodes.append(replace(base, node_id=12, device_id=NEW_ID, **replacement))
    rooms, room_of, driver_of = parse_rooms(ROOMS)
    return HubitatPoll(at, tuple(nodes), rooms, room_of, driver_of)


@pytest.fixture
def app(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock) -> FastAPI:
    settings = Settings(data_dir=tmp_path, allowed_hosts=("testserver",))
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    app.state.ingestor.ingest_zwave(make_poll(T0))
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def ingest(app: FastAPI, poll: HubitatPoll) -> None:
    app.state.ingestor.ingest_zwave(poll)


def atlas_id(db: sqlite3.Connection, hubitat_id: int) -> int:
    row = db.execute(
        "SELECT device_id FROM interface WHERE kind = 'zwave' AND address = ?",
        (zwave.address(hubitat_id),),
    ).fetchone()
    return int(row[0])


def iface_id(db: sqlite3.Connection, hubitat_id: int) -> int:
    row = db.execute(
        "SELECT id FROM interface WHERE kind = 'zwave' AND address = ?",
        (zwave.address(hubitat_id),),
    ).fetchone()
    return int(row[0])


def leave(app: FastAPI, clock: FixedClock, **kw: Any) -> None:
    """Two successful polls without the devices in ``without``: they leave the mesh."""
    for _ in range(2):
        ingest(app, make_poll(clock.advance(minutes=2), **kw))


def post(client: TestClient, url: str, data: dict[str, str] | None = None) -> Any:
    if "atlas_csrf" not in client.cookies:
        assert client.get("/").status_code == 200
    body = {"csrf": client.cookies.get("atlas_csrf"), **(data or {})}
    return client.post(url, data=body, follow_redirects=False)


def panel(html: str) -> str:
    assert 'id="device-zwave"' in html
    return html.split('id="device-zwave"', 1)[1].split("<h2>Interfaces</h2>", 1)[0]


def place(db: sqlite3.Connection, name: str) -> int:
    with db:
        cur = db.execute("INSERT INTO place(name) VALUES (?)", (name,))
    assert cur.lastrowid is not None
    return cur.lastrowid


# ------------------------------------------------------------------ device panel


def test_device_page_zwave_panel(
    client: TestClient, app: FastAPI, db: sqlite3.Connection, clock: FixedClock
):
    # A second sample a while later gives the sparkline a line to draw.
    ingest(app, make_poll(T0 + timedelta(minutes=90), changes={110: {"rssi_db": -24}}))
    clock.advance(hours=2)
    r = client.get(f"/devices/{atlas_id(db, 110)}")
    assert r.status_code == 200
    html = panel(r.text)
    assert "Hub → Light 1 → Light 9 → this" in html
    for text in ("In the mesh", "100kbps", "-24 dB", "Node 20", "S2_AUTHENTICATED", "3 hops"):
        assert text in html, text
    spark = re.search(r"<svg[^>]*class=\"zwave-spark\"[^>]*>.*?</svg>", html, re.S)
    assert spark and "<polyline" in spark.group(0)
    assert "style=" not in html and "<script" not in html
    # The repeater lists the devices that lose their path while it is out.
    r = client.get(f"/devices/{atlas_id(db, 101)}")
    html = panel(r.text)
    assert "Relays for" in html
    for name in ("Light 4", "Light 9", "Light 10"):
        assert re.search(rf'<a href="/devices/\d+">{name}</a>', html), name


def test_device_page_zwave_route_changes(
    client: TestClient, app: FastAPI, db: sqlite3.Connection, clock: FixedClock
):
    ingest(app, make_poll(T0 + timedelta(minutes=30), changes={110: {"route": (1, 24, 20)}}))
    clock.advance(hours=1)
    html = panel(client.get(f"/devices/{atlas_id(db, 110)}").text)
    assert "Hub → Light 1 → Light 9 → Light 10 became Hub → Light 1 → Light 10" in html
    assert "2026-01-01 00:30" in html


def test_panel_shows_raw_node_state(client: TestClient, app: FastAPI, db: sqlite3.Connection):
    ingest(app, make_poll(T0 + timedelta(minutes=2), changes={102: {"node_state": "INITIALIZING"}}))
    r = client.get(f"/devices/{atlas_id(db, 102)}")
    assert r.status_code == 200
    html = panel(r.text)
    assert "Failed (Hubitat: INITIALIZING)" in html
    assert "In the mesh" not in html


def test_panel_escapes_a_hostile_node_state(
    client: TestClient, app: FastAPI, db: sqlite3.Connection
):
    ingest(
        app,
        make_poll(T0 + timedelta(minutes=2), changes={102: {"node_state": "<b>boom</b>"}}),
    )
    html = panel(client.get(f"/devices/{atlas_id(db, 102)}").text)
    assert "&lt;b&gt;boom&lt;/b&gt;" in html and "<b>boom" not in html


def test_panel_left_the_mesh_date(
    client: TestClient, app: FastAPI, db: sqlite3.Connection, clock: FixedClock
):
    leave(app, clock, without=(108,))
    html = panel(client.get(f"/devices/{atlas_id(db, 108)}").text)
    assert "Left the mesh on 2026-01-01" in html
    assert "In the mesh" not in html


def test_panel_after_replace_lists_both_interfaces(
    client: TestClient, app: FastAPI, db: sqlite3.Connection, clock: FixedClock
):
    old = atlas_id(db, 101)
    leave(app, clock, without=(101,), replacement={})
    svc: Service = app.state.service
    svc.claim_interface("user", iface_id(db, NEW_ID), old)
    html = panel(client.get(f"/devices/{old}").text)
    assert "Node 12" in html and "Node 24" in html
    assert html.index("Node 12") < html.index("Node 24")  # the live node first
    assert "In the mesh" in html and "Left the mesh on" in html


def test_device_page_without_zwave_has_no_panel(client: TestClient, app: FastAPI):
    svc: Service = app.state.service
    device_id, _ = svc.create_placeholder_device("user", "Laptop", "laptop")
    r = client.get(f"/devices/{device_id}")
    assert r.status_code == 200
    assert 'id="device-zwave"' not in r.text and "Relays for" not in r.text


# ------------------------------------------------------------------ Inbox


def _item(html: str, device_id: int) -> str:
    return html.split(f'id="inbox-{device_id}"', 1)[1].split("</article>", 1)[0]


def test_inbox_zwave_row_and_replaces_button(
    client: TestClient, app: FastAPI, db: sqlite3.Connection, clock: FixedClock
):
    old = atlas_id(db, 101)
    leave(app, clock, without=(101,), replacement={"name": "  LIGHT 1 "})
    new = atlas_id(db, NEW_ID)
    assert new != old
    r = client.get("/inbox")
    assert r.status_code == 200
    item = _item(r.text, new)
    assert ">Z-Wave<" in item  # where the MAC and IP would be
    new_iface = iface_id(db, NEW_ID)
    form = re.search(
        rf'<form class="inline replace"[^>]*action="/interfaces/{new_iface}/claim">(.*?)</form>',
        item,
        re.S,
    )
    assert form, item
    buttons = re.findall(
        r'<button[^>]*name="device_id"[^>]*value="(\d+)"[^>]*>(.*?)</button>', form.group(1), re.S
    )
    assert buttons == [(str(old), "Replaces Light 1")]
    # The button works: it posts to the claim route and the old device keeps its id.
    resp = post(client, f"/interfaces/{new_iface}/claim", {"device_id": str(old)})
    assert resp.status_code == 303
    assert atlas_id(db, NEW_ID) == old


def test_inbox_replaces_button_absent_without_match(
    client: TestClient, app: FastAPI, db: sqlite3.Connection, clock: FixedClock
):
    leave(app, clock, without=(101,), replacement={"name": "Something else"})
    new = atlas_id(db, NEW_ID)
    item = _item(client.get("/inbox").text, new)
    assert "Replaces" not in item
    # A device still in the mesh has nothing to replace either.
    assert "Replaces" not in _item(client.get("/inbox").text, atlas_id(db, 102))


def test_inbox_zwave_row_shows_the_hubitat_room(
    client: TestClient, app: FastAPI, db: sqlite3.Connection
):
    item = _item(client.get("/inbox").text, atlas_id(db, 102))
    assert ">Z-Wave<" in item and '<span class="muted">Room A</span>' in item
    assert "hubitat:102" in item and "Replaces" not in item
    # No MAC or IP column for a device that has neither.
    assert 'class="muted mono"' not in item.split("</header>")[0]


def test_inbox_zwave_without_room_shows_only_zwave(
    client: TestClient, app: FastAPI, db: sqlite3.Connection
):
    with db:
        db.execute("UPDATE interface SET hints = '{}' WHERE address = ?", (zwave.address(102),))
    item = _item(client.get("/inbox").text, atlas_id(db, 102))
    assert ">Z-Wave<" in item and "Room A" not in item


# ------------------------------------------------------------------ Status


def test_status_hubitat_rooms_and_map_post(
    client: TestClient, app: FastAPI, db: sqlite3.Connection
):
    kitchen = place(db, "Kitchen")
    room_a = place(db, "room a")  # same name apart from case: the suggestion
    r = client.get("/status")
    assert r.status_code == 200
    html = r.text
    assert "Hubitat rooms" in html
    row = html.split(f'id="hubitat-room-{ROOM_A}"', 1)[1].split("</tr>", 1)[0]
    assert "Room A" in row and "not mapped" in row.lower()
    assert re.search(rf'<option value="{room_a}"[^>]*selected', row)
    assert not re.search(rf'<option value="{kitchen}"[^>]*selected', row)
    assert f'action="/status/hubitat-rooms/{ROOM_A}/map"' in row
    # Mapping posts the choice and redirects back with a flash; it is one logged change.
    resp = post(client, f"/status/hubitat-rooms/{ROOM_A}/map", {"place_id": str(room_a)})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/status")
    stored = db.execute("SELECT place_id FROM hubitat_room WHERE id = ?", (ROOM_A,)).fetchone()
    assert stored[0] == room_a
    after = client.get(resp.headers["location"])
    assert "mapped" in after.text.lower()
    row = after.text.split(f'id="hubitat-room-{ROOM_A}"', 1)[1].split("</tr>", 1)[0]
    assert "room a" in row and re.search(rf'<option value="{room_a}"[^>]*selected', row)
    # An empty choice clears the mapping; mapping the same thing again changes nothing.
    assert post(client, f"/status/hubitat-rooms/{ROOM_A}/map", {"place_id": ""}).status_code == 303
    assert db.execute("SELECT place_id FROM hubitat_room").fetchone()[0] is None
    again = post(client, f"/status/hubitat-rooms/{ROOM_A}/map", {"place_id": ""})
    assert again.status_code == 303


def test_status_map_post_refusals(client: TestClient, db: sqlite3.Connection):
    assert post(client, "/status/hubitat-rooms/9999/map", {"place_id": ""}).status_code == 404
    assert post(client, f"/status/hubitat-rooms/{ROOM_A}/map", {"place_id": "x"}).status_code == 422
    assert (
        post(client, f"/status/hubitat-rooms/{ROOM_A}/map", {"place_id": "9999"}).status_code == 404
    )
    assert (
        db.execute("SELECT place_id FROM hubitat_room WHERE id = ?", (ROOM_A,)).fetchone()[0]
        is None
    )
    # A missing CSRF token is refused like any other write.
    assert (
        client.post(f"/status/hubitat-rooms/{ROOM_A}/map", data={"place_id": ""}).status_code == 403
    )


def test_status_without_hubitat_rooms_has_no_table(tmp_path: Path, db: sqlite3.Connection, clock):
    settings = Settings(data_dir=tmp_path, allowed_hosts=("testserver",))
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    with TestClient(app) as c:
        html = c.get("/status").text
    assert "Hubitat rooms" not in html and "Z-Wave ghosts" not in html


def test_status_ghosts_table_only_when_present(client: TestClient, db: sqlite3.Connection):
    html = client.get("/status").text
    assert "Z-Wave ghosts" in html
    row = html.split('id="ghost-9"', 1)[1].split("</tr>", 1)[0]
    assert ">9<" in row and "2026-01-01" in row
    assert "remove it in Hubitat's Z-Wave details page" in html
    with db:
        db.execute("DELETE FROM zwave_ghost")
    assert "Z-Wave ghosts" not in client.get("/status").text
