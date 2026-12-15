"""Playwright pass over /floorplan. Skipped when Playwright or its browser is unavailable."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from conftest import FixedClock
from helpers.floorplan_fixtures import dev_position, drag_outside_room, drag_to_room_centre
from helpers.plan import SQ_POINTS, svc_last
from lanscape_atlas.config import HubitatSettings, Settings
from lanscape_atlas.observation import Observation
from lanscape_atlas.service import Placement, Service
from lanscape_atlas.web.app import create_app
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

pytest.importorskip("playwright.sync_api")


def _add_device(db_path: Path, name: str, *, online: int = 1) -> int:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO device(name, first_seen, last_seen, trust, online)"
                " VALUES (?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'new', ?)",
                (name, online),
            )
        assert cur.lastrowid is not None
        return cur.lastrowid
    finally:
        conn.close()


def _room_id(db_path: Path, name: str = "Room A") -> int:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        row = conn.execute("SELECT id FROM place WHERE name = ?", (name,)).fetchone()
        return int(row[0])
    finally:
        conn.close()


def _api(base: str, method: str, path: str, **kw: Any) -> httpx.Response:
    with httpx.Client(base_url=base) as c:
        c.get("/topology")
        headers = {"X-CSRF-Token": c.cookies.get("atlas_csrf", "")}
        return c.request(method, path, headers=headers, **kw)


def _place(base: str, device_id: int, room: int, x: float, y: float, based_on: int = 0) -> int:
    body = {
        "placements": [
            {"device_id": device_id, "place_id": room, "x": x, "y": y, "roaming": False}
        ],
        "based_on": {str(device_id): based_on},
    }
    return _api(base, "POST", "/floorplan/placements", json=body).status_code


def test_drag_inside_room_saves(page: Any, synthetic_plan_and_room: str, tmp_path: Path) -> None:
    base = synthetic_plan_and_room
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{base}/floorplan")
    tray = page.locator(f"[data-tray-device='{dev}']")
    tray.scroll_into_view_if_needed()
    assert page.locator(f"[data-device-id='{dev}']").count() == 0
    drag_to_room_centre(page, tray)
    assert page.locator(f"[data-device-id='{dev}']").count() == 1
    page.click("#save-changes")
    page.wait_for_selector(".flash")
    assert page.locator(".flash").inner_text() == "Changes saved."
    assert page.locator(f"[data-device-id='{dev}']").count() == 1


def test_drag_outside_room_reverts(page: Any, synthetic_plan_and_room: str, tmp_path: Path) -> None:
    base = synthetic_plan_and_room
    dev = _add_device(tmp_path / "live.db", "Device One")
    assert _place(base, dev, _room_id(tmp_path / "live.db"), 0.3, 0.3) == 200
    page.goto(f"{base}/floorplan")
    marker = page.locator(f"[data-device-id='{dev}']")
    before = dev_position(page, dev)
    assert before is not None
    drag_outside_room(page, marker)
    assert dev_position(page, dev) == before
    assert page.locator("#save-changes").is_disabled()
    assert "stays inside" in page.locator("#fp-status").inner_text()


def test_offline_marker_and_markup_room_name_render_safely(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    base = synthetic_plan_and_room
    db = tmp_path / "live.db"
    dev = _add_device(db, "Sleeper", online=0)
    assert _place(base, dev, _room_id(db), 0.3, 0.3) == 200
    poly = [[0.4, 0.4], [0.9, 0.6], [0.9, 0.9], [0.6, 0.9]]
    resp = _api(
        base,
        "POST",
        "/floorplan/rooms",
        data={"name": "<b>x</b>", "polygon": json.dumps(poly)},
        follow_redirects=False,
    )
    assert resp.status_code in (200, 303)
    page.goto(f"{base}/floorplan")
    assert "offline" in (page.locator(f"[data-device-id='{dev}']").get_attribute("class") or "")
    labels = page.locator("#plan-svg .fp-room-label")
    texts = [labels.nth(i).text_content() for i in range(labels.count())]
    assert "<b>x</b>" in texts
    assert page.locator("#plan-svg b").count() == 0


def test_stale_save_shows_conflict(page: Any, synthetic_plan_and_room: str, tmp_path: Path) -> None:
    base = synthetic_plan_and_room
    db = tmp_path / "live.db"
    dev = _add_device(db, "Device One")
    room = _room_id(db)
    page.goto(f"{base}/floorplan")
    tray = page.locator(f"[data-tray-device='{dev}']")
    tray.scroll_into_view_if_needed()
    drag_to_room_centre(page, tray)
    # Another tab changes the same device after this page loaded.
    assert _place(base, dev, room, 0.2, 0.2) == 200
    page.click("#save-changes")
    page.wait_for_selector("#fp-conflict:not([hidden])")
    assert page.url.endswith("/floorplan")
    assert "reload" in page.locator("#fp-conflict").inner_text().lower()
    assert page.locator("#save-changes").is_disabled()  # until the user chooses
    page.click("#fp-conflict button:has-text('Keep editing')")
    page.wait_for_selector("#fp-conflict", state="hidden")
    assert page.locator("#save-changes").is_enabled()  # the placement is kept


def test_roaming_tray_stamp_and_checkbox_gating(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    base = synthetic_plan_and_room
    db = tmp_path / "live.db"
    dev = _add_device(db, "Phone")
    body = {
        "placements": [
            {"device_id": dev, "place_id": _room_id(db), "x": None, "y": None, "roaming": True}
        ],
        "based_on": {str(dev): 0},
    }
    assert _api(base, "POST", "/floorplan/placements", json=body).status_code == 200
    page.goto(f"{base}/floorplan")
    item = page.locator(f"[data-tray-device='{dev}']")
    # Drawn by the script (the server markup is replaced on load): who set it, and when.
    stamp = item.locator(".set-by").text_content()
    assert stamp is not None and stamp.startswith("last set by user at 20")
    box = item.locator("input[data-roaming-for]")
    assert box.is_enabled()
    page.click("#mode-layout")
    assert page.locator(f"[data-tray-device='{dev}'] input[data-roaming-for]").is_disabled()


# ------------------------------------------------------------ live updates


def _set_online(db_path: Path, device_id: int, online: int) -> None:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        with conn:
            conn.execute("UPDATE device SET online = ? WHERE id = ?", (online, device_id))
    finally:
        conn.close()


def _marker(page: Any, device_id: int) -> Any:
    return page.locator(f"[data-device-id='{device_id}']")


def test_live_markers_follow_other_changes_without_a_reload(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    base = synthetic_plan_and_room
    db = tmp_path / "live.db"
    first, second = _add_device(db, "Lamp"), _add_device(db, "Speaker")
    room = _room_id(db)
    assert _place(base, first, room, 0.3, 0.3) == 200
    page.goto(f"{base}/floorplan")
    page.evaluate("window.__same_page = true")
    assert _marker(page, first).count() == 1 and _marker(page, second).count() == 0
    page.focus(f"[data-tray-device='{second}']")

    _set_online(db, first, 0)  # the presence flip is read with the placement below
    assert _place(base, second, room, 0.4, 0.4) == 200
    page.wait_for_selector(f"[data-device-id='{second}']")
    assert "offline" in (_marker(page, first).get_attribute("class") or "")
    assert page.evaluate("window.__same_page") is True
    assert page.locator(f"[data-tray-device='{second}']").count() == 0  # left the tray
    assert page.locator("#fp-status").inner_text() == ""


def test_live_refresh_leaves_unsaved_edits_alone(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    base = synthetic_plan_and_room
    db = tmp_path / "live.db"
    mine, theirs = _add_device(db, "Mine"), _add_device(db, "Theirs")
    room = _room_id(db)
    page.goto(f"{base}/floorplan")
    tray = page.locator(f"[data-tray-device='{mine}']")
    tray.scroll_into_view_if_needed()
    drag_to_room_centre(page, tray)
    assert "dirty" in (_marker(page, mine).get_attribute("class") or "")

    assert _place(base, theirs, room, 0.4, 0.4) == 200
    page.wait_for_timeout(1500)  # well past the debounce and one retry
    assert _marker(page, theirs).count() == 0  # not drawn over the user's edit
    assert "dirty" in (_marker(page, mine).get_attribute("class") or "")
    assert "1 unsaved change" in page.locator("#fp-status").inner_text()

    page.click("#save-changes")
    page.wait_for_selector(".flash")
    assert _marker(page, mine).count() == 1 and _marker(page, theirs).count() == 1


def test_live_refresh_waits_for_place_mode(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    base = synthetic_plan_and_room
    db = tmp_path / "live.db"
    dev = _add_device(db, "Lamp")
    page.goto(f"{base}/floorplan")
    page.click("#mode-layout")
    assert _place(base, dev, _room_id(db), 0.3, 0.3) == 200
    page.wait_for_timeout(1500)
    assert _marker(page, dev).count() == 0  # drawing a room: the plan is not redrawn
    page.click("#mode-layout")  # back to placing
    page.wait_for_selector(f"[data-device-id='{dev}']", timeout=5000)


# ------------------------------------------------- Z-Wave layer (Phase 5, Task 12)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
ROOM_B = [[0.55, 0.1], [0.95, 0.1], [0.95, 0.5], [0.55, 0.5]]
PLAN_W_MM, PLAN_H_MM = 20000, 15000  # a blank plan: its pixel size is its size in mm
LINES = "#plan-svg .fp-zwave line.zw-hop"
RINGS = "#plan-svg .fp-zwave circle.zw-ring"


class ZWorld(NamedTuple):
    base: str
    svc: Service
    dev: dict[int, int]  # Z-Wave node id -> device id
    hub: int  # the device the hub's address leases to
    room_a: int
    room_b: int


def _on_plan(svc: Service, device: int, room: int, x: float | None, y: float | None) -> None:
    with svc.lock:
        seen = svc_last(svc.conn, device)
    svc.place_devices("user", [Placement(device, room, x, y)], {device: seen})


@pytest.fixture
def zworld(tmp_path: Any, clock: FixedClock) -> Iterator[ZWorld]:
    """A blank plan with two rooms and the Z-Wave fixture mesh, partly placed.

    Placed with a point: the hub, nodes 24 and 5 (Room A), nodes 2 and 22 (Room B).
    Node 3 is in Room B with no point. Node 4 is in a room with no outline. Nodes 6, 7, 8
    and 20 have no room. The mesh is hub > 2, 3, 24; 24 > 4, 5, 6, 7, 8, 22; 22 > 20.
    """
    uvicorn = pytest.importorskip("uvicorn")
    from lanscape_atlas.store.db import migrate, open_db

    conn = open_db(tmp_path / "live.db")
    migrate(conn)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(
        data_dir=tmp_path,
        allowed_hosts=(f"127.0.0.1:{port}",),
        hubitat=HubitatSettings(url="http://192.0.2.20"),
    )
    app = create_app(settings, conn=conn, clock=clock, start_background=False)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=1
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)

    house = json.loads((FIXTURES / "fake_house.json").read_text())
    assert (
        app.state.ingestor.ingest([Observation.from_json(json.dumps(d)) for d in house]).dropped
        == 0
    )
    details = json.loads((FIXTURES / "hubitat_zwave_details.json").read_text())
    rooms, room_of, driver_of = parse_rooms(
        json.loads((FIXTURES / "hubitat_rooms.json").read_text())
    )
    poll = HubitatPoll(clock(), tuple(parse_details(details)), rooms, room_of, driver_of)
    app.state.ingestor.ingest_zwave(poll)

    svc: Service = app.state.service
    svc.create_blank_plan("user", width_mm=PLAN_W_MM, height_mm=PLAN_H_MM, units="metric")
    svc.save_room("user", "Room A", SQ_POINTS)
    svc.save_room("user", "Room B", ROOM_B)
    with svc.lock:
        place = {
            str(r[0]): int(r[1]) for r in conn.execute("SELECT name, id FROM place").fetchall()
        }
        dev = {
            int(r[0]): int(r[1])
            for r in conn.execute(
                "SELECT s.node_id, i.device_id FROM zwave_state s"
                " JOIN interface i ON i.id = s.interface_id WHERE s.in_mesh = 1"
            )
        }
        hub = int(
            conn.execute(
                "SELECT i.device_id FROM ip_lease l JOIN interface i ON i.id = l.interface_id"
                " WHERE l.ipv4 = '192.0.2.20'"
            ).fetchone()[0]
        )
    a, b = place["Room A"], place["Room B"]
    _on_plan(svc, hub, a, 0.15, 0.2)
    _on_plan(svc, dev[24], a, 0.35, 0.3)
    _on_plan(svc, dev[5], a, 0.2, 0.45)
    _on_plan(svc, dev[2], b, 0.7, 0.2)
    _on_plan(svc, dev[22], b, 0.85, 0.4)
    _on_plan(svc, dev[3], b, None, None)  # in Room B, no point: drawn at its centroid
    svc.set_place("user", dev[4], "Room C")  # a room that has no outline on the plan
    yield ZWorld(f"http://127.0.0.1:{port}", svc, dev, hub, a, b)
    server.should_exit = True
    thread.join(timeout=5)
    conn.close()


def _hops(page: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = page.evaluate(
        "Array.from(document.querySelectorAll('#plan-svg .fp-zwave line.zw-hop')).map(l => ({"
        " a: l.dataset.a, b: l.dataset.b, cls: l.getAttribute('class'),"
        " x1: +l.getAttribute('x1'), y1: +l.getAttribute('y1'),"
        " x2: +l.getAttribute('x2'), y2: +l.getAttribute('y2')}))"
    )
    return out


def _open_zwave_layer(page: Any, w: ZWorld, lines: int | None = 5) -> list[str]:
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{w.base}/floorplan")
    page.wait_for_selector("[data-device-id]")
    page.check("#zwave-toggle")
    if lines is not None:
        page.wait_for_function(f"document.querySelectorAll('{LINES}').length === {lines}")
    return errors


def test_zwave_layer_off_by_default(page: Any, zworld: ZWorld) -> None:
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url))
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{zworld.base}/floorplan")
    page.wait_for_selector("[data-device-id]")
    assert page.is_visible("#zwave-toggle") and not page.is_checked("#zwave-toggle")
    assert page.is_hidden("#zw-legend")
    assert page.locator("#plan-svg .fp-zwave").count() == 0
    page.wait_for_timeout(300)
    assert not [u for u in requests if "/topology/zwave/data" in u]  # nothing fetched yet

    page.check("#zwave-toggle")
    page.wait_for_function(f"document.querySelectorAll('{LINES}').length > 0")
    assert page.is_visible("#zw-legend")
    page.uncheck("#zwave-toggle")
    page.wait_for_function("document.querySelectorAll('#plan-svg .fp-zwave').length === 0")
    assert page.is_hidden("#zw-legend")
    assert errors == []


def test_zwave_layer_draws_routes(page: Any, zworld: ZWorld) -> None:
    d = zworld.dev
    errors = _open_zwave_layer(page, zworld)
    mesh = page.evaluate("fetch('/topology/zwave/data').then(r => r.json())")
    placed = {"hub"} | {f"dev:{d[n]}" for n in (24, 5, 2, 22, 3)}
    expected = [h for h in mesh["hops"] if h["a"] in placed and h["b"] in placed]
    hops = _hops(page)
    # One line per hop whose two ends are both drawn: 2, 3 and 24 off the hub, then 5 and 22 off 24.
    assert len(hops) == len(expected) == 5
    assert {(h["a"], h["b"]) for h in hops} == {(h["a"], h["b"]) for h in expected}
    # Lines run from marker to marker (the plan's own pixel space).
    marker = {
        k: page.evaluate(
            f"(() => {{ const c = document.querySelector('circle.fp-dev[data-device-id=\"{v}\"]');"
            " return [+c.getAttribute('cx'), +c.getAttribute('cy')]; })()"
        )
        for k, v in {"hub": zworld.hub, "24": d[24], "5": d[5]}.items()
    }
    hub_to_24 = next(h for h in hops if (h["a"], h["b"]) == ("hub", f"dev:{d[24]}"))
    assert [hub_to_24["x1"], hub_to_24["y1"]] == pytest.approx(marker["hub"], abs=0.01)
    assert [hub_to_24["x2"], hub_to_24["y2"]] == pytest.approx(marker["24"], abs=0.01)
    # Width follows the count: the hub's hop to 24 carries 8 routes, so it is the thickest.
    counts = {(h["a"], h["b"]): h["count"] for h in mesh["hops"]}
    assert counts[("hub", f"dev:{d[24]}")] == 8
    assert "zw-w6" in hub_to_24["cls"]
    thin = next(h for h in hops if (h["a"], h["b"]) == ("hub", f"dev:{d[2]}"))
    assert "zw-w1" in thin["cls"]
    # Weak hops are amber and dashed; healthy hops are neither (the colours are in app.css).
    weak = {(h["a"], h["b"]) for h in mesh["hops"] if h["weak"]}
    assert (f"dev:{d[24]}", f"dev:{d[5]}") in weak  # a packet error rate above zero
    for h in hops:
        style = page.evaluate(
            "(sel) => { const s = getComputedStyle(document.querySelector(sel));"
            " return [s.strokeDasharray, s.stroke]; }",
            f'{LINES}[data-a="{h["a"]}"][data-b="{h["b"]}"]',
        )
        is_weak = (h["a"], h["b"]) in weak
        assert ("zw-weak" in h["cls"]) is is_weak
        assert (style[0] != "none") is is_weak
    amber = page.evaluate(
        "getComputedStyle(document.documentElement).getPropertyValue('--edge-wifi')"
    )
    wired = page.evaluate(
        "getComputedStyle(document.documentElement).getPropertyValue('--edge-wired')"
    )
    assert amber.strip() and wired.strip() and amber != wired
    assert page.is_visible("#zw-legend")
    # The layer never takes a click away from the plan, and sits under the markers.
    assert page.evaluate(
        "(() => { const g = document.querySelector('#plan-svg .fp-zwave');"
        " return getComputedStyle(g).pointerEvents === 'none'"
        " && g.nextElementSibling.classList.contains('fp-devices'); })()"
    )
    assert errors == []


def test_zwave_layer_uses_room_centroid_without_point(page: Any, zworld: ZWorld) -> None:
    d = zworld.dev
    errors = _open_zwave_layer(page, zworld)
    assert page.locator(f"[data-device-id='{d[3]}']").count() == 0  # no marker: no point
    hop = next(h for h in _hops(page) if h["b"] == f"dev:{d[3]}")
    cx = sum(p[0] for p in ROOM_B) / len(ROOM_B) * PLAN_W_MM
    cy = sum(p[1] for p in ROOM_B) / len(ROOM_B) * PLAN_H_MM
    assert [hop["x2"], hop["y2"]] == pytest.approx([cx, cy], abs=0.01)
    assert errors == []


def test_zwave_layer_counts_unplaced(page: Any, zworld: ZWorld) -> None:
    errors = _open_zwave_layer(page, zworld)
    # Nodes 4 (a room with no outline), 6, 7, 8 and 20 (no room) cannot be drawn.
    assert page.inner_text("#zw-count").strip() == "5 Z-Wave devices not on the plan."
    d = zworld.dev
    assert not [h for h in _hops(page) if h["b"] in {f"dev:{d[n]}" for n in (4, 6, 7, 8, 20)}]
    # One device less to place: the count follows the live update, and so does the drawing.
    _on_plan(zworld.svc, d[6], zworld.room_a, 0.4, 0.45)
    page.wait_for_function(f"document.querySelectorAll('{LINES}').length === 6")
    assert page.inner_text("#zw-count").strip() == "4 Z-Wave devices not on the plan."
    for n in (7, 8, 4):
        _on_plan(zworld.svc, d[n], zworld.room_a, 0.45, 0.2 + n / 100)
    page.wait_for_function("document.getElementById('zw-count').textContent.startsWith('1 ')")
    assert page.inner_text("#zw-count").strip() == "1 Z-Wave device not on the plan."
    assert errors == []


def test_zwave_layer_says_when_the_hub_is_not_on_the_plan(page: Any, zworld: ZWorld) -> None:
    zworld.svc.set_place("user", zworld.hub, "Room C")  # no outline: off the plan
    errors = _open_zwave_layer(page, zworld, lines=2)  # only 24 > 5 and 24 > 22 remain
    assert not [h for h in _hops(page) if h["a"] == "hub"]
    assert "hub is not on the plan" in page.inner_text("#zw-count")
    assert errors == []


def test_zwave_select_lights_route_and_dependents(page: Any, zworld: ZWorld) -> None:
    d = zworld.dev
    errors = _open_zwave_layer(page, zworld)
    assert page.locator(f"{LINES}.zw-on, {LINES}.zw-dim, {RINGS}").count() == 0
    page.click(f"[data-device-id='{d[24]}']")
    page.wait_for_function(f"document.querySelectorAll('{LINES}.zw-on').length === 3")
    on = {(h["a"], h["b"]) for h in _hops(page) if "zw-on" in h["cls"]}
    dim = {(h["a"], h["b"]) for h in _hops(page) if "zw-dim" in h["cls"]}
    k24 = f"dev:{d[24]}"
    # Its route back to the hub, and the two placed devices it relays for.
    assert on == {("hub", k24), (k24, f"dev:{d[5]}"), (k24, f"dev:{d[22]}")}
    assert dim == {("hub", f"dev:{d[2]}"), ("hub", f"dev:{d[3]}")}
    rings = page.evaluate(
        "Array.from(document.querySelectorAll('#plan-svg .fp-zwave circle.zw-ring'))"
        ".map(c => [c.dataset.key, c.getAttribute('class')])"
    )
    kinds = {key: cls.split()[-1] for key, cls in rings}
    assert kinds == {
        k24: "zw-sel",
        "hub": "zw-route",
        f"dev:{d[5]}": "zw-dep",
        f"dev:{d[22]}": "zw-dep",
    }

    # Further down: its route (hub and 24), and nothing placed hangs off it.
    page.click(f"[data-device-id='{d[22]}']")
    page.wait_for_function(
        f"document.querySelector('{RINGS}.zw-sel').dataset.key === 'dev:{d[22]}'"
    )
    on = {(h["a"], h["b"]) for h in _hops(page) if "zw-on" in h["cls"]}
    assert on == {("hub", k24), (k24, f"dev:{d[22]}")}
    assert page.locator(f"{RINGS}.zw-dep").count() == 0  # node 20 is not on the plan

    # Empty plan space clears it.
    box = page.locator("#floorplan").bounding_box()
    page.mouse.click(box["x"] + box["width"] - 6, box["y"] + box["height"] - 6)
    page.wait_for_function(f"document.querySelectorAll('{LINES}.zw-dim').length === 0")
    assert page.locator(f"{LINES}.zw-on, {RINGS}").count() == 0
    assert errors == []


def test_zwave_layer_follows_zoom_and_writes_nothing(page: Any, zworld: ZWorld) -> None:
    d = zworld.dev
    sent: list[str] = []
    page.on("request", lambda r: sent.append(f"{r.method} {r.url}") if r.method != "GET" else None)
    errors = _open_zwave_layer(page, zworld)
    page.click(f"[data-device-id='{d[24]}']")
    page.wait_for_selector(f"{RINGS}.zw-sel")
    r0 = float(page.get_attribute(f"{RINGS}.zw-sel", "r") or 0)
    page.click("#zoom-in")
    page.wait_for_function(
        f"+document.querySelector('{RINGS}.zw-sel').getAttribute('r') < {r0} - 0.01"
    )
    r1 = float(page.get_attribute(f"{RINGS}.zw-sel", "r") or 0)
    assert r1 == pytest.approx(r0 / 1.25, rel=0.01)  # the ring keeps its size on screen
    assert len(_hops(page)) == 5
    # Looking at the layer is not an edit: no save pending and nothing sent but reads.
    assert page.is_disabled("#save-changes")
    assert sent == []
    assert errors == []


def test_zwave_layer_follows_an_unsaved_drag(page: Any, zworld: ZWorld) -> None:
    d = zworld.dev
    errors = _open_zwave_layer(page, zworld)
    k22 = f"dev:{d[22]}"
    before = next(h for h in _hops(page) if h["b"] == k22)
    marker = page.locator(f"[data-device-id='{d[22]}']")
    box = marker.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] - 20, box["y"] + 10, steps=6)
    page.mouse.up()
    assert not page.is_disabled("#save-changes")  # the drag is an unsaved edit
    # The line's end settles on the marker (the last redraw follows the last move).
    page.wait_for_function(
        f"(() => {{ const l = document.querySelector('{LINES}[data-b=\"{k22}\"]');"
        f" const c = document.querySelector('circle.fp-dev[data-device-id=\"{d[22]}\"]');"
        f" return +l.getAttribute('x2') !== {before['x2']}"
        " && Math.abs(+l.getAttribute('x2') - +c.getAttribute('cx')) < 0.01"
        " && Math.abs(+l.getAttribute('y2') - +c.getAttribute('cy')) < 0.01; })()"
    )
    assert errors == []
