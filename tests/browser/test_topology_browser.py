"""Playwright pass over /topology on the fake house: zoom, search, legend, edge hiding."""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from conftest import FixedClock
from lanscape_atlas.config import HubitatSettings, Settings
from lanscape_atlas.events import EVENT_OFFLINE, EVENT_ONLINE, Event
from lanscape_atlas.observation import Observation
from lanscape_atlas.service import Service
from lanscape_atlas.web.app import create_app
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

pytest.importorskip("playwright.sync_api")

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
FIXTURE = FIXTURES / "fake_house.json"
MARKUP_NAME = "<b>x</b>"


class World(NamedTuple):
    base: str
    svc: Service
    # device ids placed in rooms
    in_a: int
    in_b: int
    in_markup: int
    # the topology client used by the edge-hiding test (derived edge to the router/mesh)
    client_dev: int


@pytest.fixture
def world(tmp_path: Any, clock: FixedClock) -> Iterator[World]:
    yield from _serve(tmp_path, clock, hubitat=False)


@pytest.fixture
def zworld(tmp_path: Any, clock: FixedClock) -> Iterator[World]:
    """The same house with Hubitat configured and the Z-Wave fixture poll ingested."""
    yield from _serve(tmp_path, clock, hubitat=True)


def _serve(tmp_path: Any, clock: FixedClock, *, hubitat: bool) -> Iterator[World]:
    uvicorn = pytest.importorskip("uvicorn")
    from lanscape_atlas.store.db import migrate, open_db

    conn = open_db(tmp_path / "live.db")
    migrate(conn)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings = Settings(
        data_dir=tmp_path,
        allowed_hosts=(f"127.0.0.1:{port}",),
        hubitat=HubitatSettings(url="http://192.0.2.20") if hubitat else None,
    )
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

    obs = [Observation.from_json(json.dumps(d)) for d in json.loads(FIXTURE.read_text())]
    assert app.state.ingestor.ingest(obs).dropped == 0
    svc: Service = app.state.service
    with svc.lock:
        ids = [int(r[0]) for r in conn.execute("SELECT id FROM device ORDER BY id")]
    if hubitat:
        details = json.loads((FIXTURES / "hubitat_zwave_details.json").read_text())
        rooms, room_of, driver_of = parse_rooms(
            json.loads((FIXTURES / "hubitat_rooms.json").read_text())
        )
        poll = HubitatPoll(clock(), tuple(parse_details(details)), rooms, room_of, driver_of)
        app.state.ingestor.ingest_zwave(poll)
    with svc.lock:
        client_dev = int(
            conn.execute(
                "SELECT i.device_id FROM interface i JOIN interface ap ON ap.address = i.ap_node"
                " JOIN device d ON d.id = i.device_id"
                " WHERE coalesce(d.type, '') NOT IN ('router', 'mesh_node', 'ap')"
                " AND ap.device_id != i.device_id ORDER BY i.id LIMIT 1"
            ).fetchone()[0]
        )
    in_a, in_b, in_markup = ids[0], ids[1], ids[2]
    svc.set_place("user", in_a, "Room A")
    svc.set_place("user", in_b, "Room B")
    svc.set_place("user", in_markup, MARKUP_NAME)
    yield World(f"http://127.0.0.1:{port}", svc, in_a, in_b, in_markup, client_dev)
    server.should_exit = True
    thread.join(timeout=5)
    conn.close()


def _open(page: Any, base: str) -> list[str]:
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}/topology")
    page.wait_for_function("window.atlasCy && window.atlasCy.nodes().length > 0")
    return errors


def _zoom(page: Any) -> float:
    return float(page.evaluate("window.atlasCy.zoom()"))


def _node_bg(page: Any, device_id: int) -> str:
    return str(
        page.evaluate(f"window.atlasCy.getElementById('d{device_id}').style('background-color')")
    )


def _css_rgb(page: Any, var: str) -> str:
    """``rgb(r, g, b)`` for a CSS custom property, in Cytoscape's spelling."""
    value = page.evaluate(
        "(v) => { const e = document.createElement('div'); e.style.background = 'var(' + v + ')';"
        " document.body.appendChild(e); const c = getComputedStyle(e).backgroundColor;"
        " e.remove(); return c; }",
        var,
    )
    return str(value)


def _norm(rgb: str) -> str:
    return rgb.replace(" ", "")


def test_zoom_buttons(page: Any, world: World) -> None:
    errors = _open(page, world.base)
    page.evaluate("window.atlasCy.zoom(1)")
    page.click("#topo-zoom-in")
    assert _zoom(page) == pytest.approx(1.25, rel=1e-3)
    page.click("#topo-zoom-out")
    page.click("#topo-zoom-out")
    assert _zoom(page) == pytest.approx(1 / 1.25, rel=1e-3)
    assert errors == []


def test_zoom_is_about_the_view_centre(page: Any, world: World) -> None:
    _open(page, world.base)
    page.evaluate("window.atlasCy.zoom(1); window.atlasCy.pan({x: 0, y: 0})")
    before = page.evaluate(
        "(() => { const c = window.atlasCy; const z = c.zoom(); const p = c.pan();"
        " return {x: (c.width() / 2 - p.x) / z, y: (c.height() / 2 - p.y) / z}; })()"
    )
    page.click("#topo-zoom-in")
    after = page.evaluate(
        "(() => { const c = window.atlasCy; const z = c.zoom(); const p = c.pan();"
        " return {x: (c.width() / 2 - p.x) / z, y: (c.height() / 2 - p.y) / z}; })()"
    )
    assert after["x"] == pytest.approx(before["x"], abs=0.01)
    assert after["y"] == pytest.approx(before["y"], abs=0.01)


def test_zoom_keys_need_graph_focus(page: Any, world: World) -> None:
    _open(page, world.base)
    page.evaluate("window.atlasCy.zoom(1)")
    page.focus("#cy")
    page.keyboard.press("+")
    assert _zoom(page) == pytest.approx(1.25, rel=1e-3)
    page.keyboard.press("=")
    assert _zoom(page) == pytest.approx(1.25**2, rel=1e-3)
    page.keyboard.press("-")
    assert _zoom(page) == pytest.approx(1.25, rel=1e-3)
    # Typing in the search box must not zoom.
    page.focus("#topo-search")
    page.keyboard.type("+-=")
    assert _zoom(page) == pytest.approx(1.25, rel=1e-3)


def test_zoom_in_at_max_is_a_noop(page: Any, world: World) -> None:
    errors = _open(page, world.base)
    page.evaluate("window.atlasCy.zoom(window.atlasCy.maxZoom())")
    top = _zoom(page)
    page.click("#topo-zoom-in")
    page.focus("#cy")
    page.keyboard.press("+")
    assert _zoom(page) == top == 4
    # And the minimum clamps too.
    page.evaluate("window.atlasCy.zoom(window.atlasCy.minZoom())")
    page.click("#topo-zoom-out")
    assert _zoom(page) == pytest.approx(0.1)
    assert errors == []


def test_search_centres_and_selects(page: Any, world: World) -> None:
    _open(page, world.base)
    name = page.evaluate(f"window.atlasCy.getElementById('d{world.in_b}').data('name')")
    page.evaluate("window.atlasCy.zoom(0.5)")
    page.fill("#topo-search", name)
    page.wait_for_selector(f"#topo-search-list [data-device-id='{world.in_b}']")
    assert page.get_attribute("#topo-search", "aria-expanded") == "true"
    ids = page.eval_on_selector_all(
        "#topo-search-list [role=option]", "els => els.map(e => Number(e.dataset.deviceId))"
    )
    for _ in range(ids.index(world.in_b) + 1):
        page.keyboard.press("ArrowDown")
    active = page.get_attribute("#topo-search", "aria-activedescendant")
    assert page.get_attribute(f"#{active}", "data-device-id") == str(world.in_b)
    page.keyboard.press("Enter")
    page.wait_for_function("window.atlasCy.zoom() >= 1.5 - 1e-6")
    node = f"window.atlasCy.getElementById('d{world.in_b}')"
    page.wait_for_function(
        f"(() => {{ const n = {node}; const c = window.atlasCy; const p = n.renderedPosition();"
        " return Math.abs(p.x - c.width() / 2) < 2 && Math.abs(p.y - c.height() / 2) < 2; })()"
    )
    assert page.evaluate(f"{node}.selected()") is True
    assert page.evaluate("window.atlasCy.nodes(':selected').length") == 1
    assert page.is_visible("#topo-panel")
    assert not page.is_visible("#topo-search-list")


def test_search_by_ip_and_escape(page: Any, world: World) -> None:
    _open(page, world.base)
    page.fill("#topo-search", "192.0.2.80")
    page.wait_for_selector("#topo-search-list [role=option]")
    assert page.locator("#topo-search-list [role=option]").count() == 1
    page.keyboard.press("Escape")
    assert not page.is_visible("#topo-search-list")
    assert page.get_attribute("#topo-search", "aria-expanded") == "false"


def test_search_pulses_node_once(page: Any, world: World) -> None:
    _open(page, world.base)
    name = page.evaluate(f"window.atlasCy.getElementById('d{world.in_a}').data('name')")
    page.fill("#topo-search", name)
    page.wait_for_selector(f"#topo-search-list [data-device-id='{world.in_a}']")
    page.locator(f"#topo-search-list [data-device-id='{world.in_a}']").click()
    node = f"window.atlasCy.getElementById('d{world.in_a}')"
    page.wait_for_function(f"{node}.hasClass('pulse')")
    page.wait_for_function(f"!{node}.hasClass('pulse')", timeout=3000)


def test_legend_swatches_match_places_with_nodes(page: Any, world: World) -> None:
    _open(page, world.base)
    # Three places have a device; "no place" is the extra entry.
    assert page.locator("#topo-places .sw-place").count() == 4
    names = page.locator("#topo-places .leg-name").all_inner_texts()
    assert names == ["Room A", "Room B", MARKUP_NAME, "no place"]


def test_place_name_markup_is_text(page: Any, world: World) -> None:
    _open(page, world.base)
    assert page.locator("#topo-places b").count() == 0
    assert MARKUP_NAME in page.locator("#topo-places").inner_text()


def test_unused_place_is_not_in_legend(page: Any, world: World) -> None:
    with world.svc.lock:
        world.svc.conn.execute("INSERT INTO place(name) VALUES ('Empty Room')")
        world.svc.conn.commit()
    _open(page, world.base)
    assert "Empty Room" not in page.locator("#topo-places").inner_text()
    assert page.locator("#topo-places .sw-place").count() == 4


def test_node_fill_is_the_place_colour(page: Any, world: World) -> None:
    _open(page, world.base)
    pid = page.evaluate(f"window.atlasCy.getElementById('d{world.in_a}').data('placeId')")
    expected = _css_rgb(page, f"--place-{pid % 10}")
    assert _norm(_node_bg(page, world.in_a)) == _norm(expected)
    # A device with no place keeps the neutral fill.
    free = page.evaluate(
        "window.atlasCy.nodes().filter(n => n.data('placeId') === null)[0].id()"
    ).lstrip("d")
    assert _norm(_node_bg(page, int(free))) == _norm(_css_rgb(page, "--node"))


def test_deleted_place_gets_neutral_fill(page: Any, world: World) -> None:
    with world.svc.lock:
        world.svc.conn.execute("DELETE FROM place WHERE name = 'Room A'")
        world.svc.conn.commit()
    _open(page, world.base)
    assert page.evaluate(f"window.atlasCy.getElementById('d{world.in_a}').data('placeId')") is None
    assert _norm(_node_bg(page, world.in_a)) == _norm(_css_rgb(page, "--node"))
    assert page.locator("#topo-places .sw-place").count() == 3


def test_border_keeps_online_state_with_place_fill(page: Any, world: World) -> None:
    _open(page, world.base)
    sel = f"window.atlasCy.getElementById('d{world.in_a}')"
    page.evaluate(f"{sel}.select()")
    assert _norm(str(page.evaluate(f"{sel}.style('border-color')"))) == _norm(
        _css_rgb(page, "--accent")
    )


def test_connecting_to_new_switch_hides_dashed_edge(page: Any, world: World) -> None:
    _open(page, world.base)
    cl = f"d{world.client_dev}"
    count = f"window.atlasCy.getElementById('{cl}').connectedEdges('[!manual]').length"
    assert page.evaluate(count) == 1
    page.fill("#topo-name", "Switch Z")
    page.select_option("#topo-type", "switch")
    page.click("#topo-add-btn")
    page.wait_for_function("window.atlasCy.nodes('[?placeholder]').length >= 1")
    sw = page.evaluate("window.atlasCy.nodes('[?placeholder]').map(n => n.id())[0]")
    page.evaluate(
        f"(() => {{ const c = window.atlasCy; c.elements().unselect();"
        f" c.getElementById('{cl}').select(); c.getElementById('{sw}').select(); }})()"
    )
    page.wait_for_function("!document.getElementById('topo-connect').disabled")
    page.click("#topo-connect")
    page.wait_for_function(f"{count} === 0")
    # The manual link is there instead, and a reload shows the same.
    assert (
        page.evaluate(f"window.atlasCy.getElementById('{cl}').connectedEdges('[?manual]').length")
        == 1
    )
    page.reload()
    page.wait_for_function("window.atlasCy && window.atlasCy.nodes().length > 0")
    assert page.evaluate(count) == 0


def test_howto_open_by_default_and_remembered(page: Any, world: World) -> None:
    _open(page, world.base)
    assert page.evaluate("document.getElementById('topo-howto').open") is True
    page.click("#topo-howto summary")
    page.wait_for_function("!document.getElementById('topo-howto').open")
    page.wait_for_function("localStorage.getItem('atlas.topology.howto') === 'closed'")
    page.reload()
    page.wait_for_function("window.atlasCy")
    assert page.evaluate("document.getElementById('topo-howto').open") is False
    page.click("#topo-howto summary")
    page.wait_for_function("localStorage.getItem('atlas.topology.howto') === 'open'")
    page.reload()
    page.wait_for_function("window.atlasCy")
    assert page.evaluate("document.getElementById('topo-howto').open") is True


def test_howto_defaults_open_when_storage_throws(page: Any, world: World) -> None:
    page.add_init_script(
        "Object.defineProperty(window, 'localStorage', {get() { throw new Error('denied'); }});"
    )
    errors = _open(page, world.base)
    assert page.evaluate("document.getElementById('topo-howto').open") is True
    page.click("#topo-howto summary")
    page.wait_for_function("!document.getElementById('topo-howto').open")
    assert errors == []


def _search_for(page: Any, device_id: int) -> int:
    """Type the device's name into the search box and wait for its option; returns how many
    ArrowDown presses highlight it."""
    name = page.evaluate(f"window.atlasCy.getElementById('d{device_id}').data('name')")
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    page.keyboard.type(name)
    page.wait_for_selector(f"#topo-search-list [data-device-id='{device_id}']")
    ids = page.eval_on_selector_all(
        "#topo-search-list [role=option]", "els => els.map(e => Number(e.dataset.deviceId))"
    )
    return int(ids.index(device_id)) + 1


def _selected_ids(page: Any) -> list[int]:
    return sorted(page.evaluate("window.atlasCy.nodes(':selected').map(n => n.data('deviceId'))"))


def test_no_matches_row_is_not_an_option(page: Any, world: World) -> None:
    _open(page, world.base)
    page.focus("#topo-search")
    page.keyboard.type("zz-no-such-device")
    page.wait_for_function(
        "document.getElementById('topo-search-list').textContent.includes('No matches')"
    )
    assert page.locator("#topo-search-list [role=option]").count() == 0
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowUp")
    assert page.get_attribute("#topo-search", "aria-activedescendant") is None
    # Enter on an empty result list picks nothing and changes nothing.
    page.keyboard.press("Enter")
    assert _selected_ids(page) == []


def test_keyboard_only_connect(page: Any, world: World) -> None:
    _open(page, world.base)
    a, b = world.in_a, world.in_b
    page.focus("#topo-search")
    for _ in range(_search_for(page, a)):
        page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    assert _selected_ids(page) == [a]
    assert page.is_disabled("#topo-connect")
    # A second plain Enter pick replaces the selection...
    # ...so the second device is added with Shift+Enter.
    for _ in range(_search_for(page, b)):
        page.keyboard.press("ArrowDown")
    page.keyboard.press("Shift+Enter")
    assert _selected_ids(page) == sorted([a, b])
    assert "2 devices selected" in page.inner_text("#topo-status")
    page.wait_for_function("!document.getElementById('topo-connect').disabled")
    # The next Tab stop is Connect (Add to selection is disabled: both are selected).
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "topo-connect"
    page.keyboard.press("Enter")
    edges = (
        f"window.atlasCy.getElementById('d{a}').edgesWith(window.atlasCy.getElementById('d{b}'))"
    )
    page.wait_for_function(f"{edges}.filter('[?manual]').length === 1")


def test_plain_enter_still_replaces_the_selection(page: Any, world: World) -> None:
    _open(page, world.base)
    page.evaluate(f"window.atlasCy.getElementById('d{world.in_a}').select()")
    page.focus("#topo-search")
    for _ in range(_search_for(page, world.in_b)):
        page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    assert _selected_ids(page) == [world.in_b]


def test_add_to_selection_button(page: Any, world: World) -> None:
    _open(page, world.base)
    a, b = world.in_a, world.in_b
    assert page.is_disabled("#topo-add-selection")
    page.focus("#topo-search")
    for _ in range(_search_for(page, a)):
        page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    # Results for the second device are showing but nothing is picked yet.
    presses = _search_for(page, b)
    for _ in range(presses):
        page.keyboard.press("ArrowDown")
    page.wait_for_function("!document.getElementById('topo-add-selection').disabled")
    # Tab away (this closes the list); the button still knows which device is highlighted.
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "topo-add-selection"
    page.keyboard.press("Enter")
    assert _selected_ids(page) == sorted([a, b])
    assert page.evaluate("document.activeElement.id") == "topo-connect"
    assert page.is_disabled("#topo-add-selection")


def test_shift_click_on_a_result_adds_it(page: Any, world: World) -> None:
    _open(page, world.base)
    page.evaluate(f"window.atlasCy.getElementById('d{world.in_a}').select()")
    name = page.evaluate(f"window.atlasCy.getElementById('d{world.in_b}').data('name')")
    page.fill("#topo-search", name)
    page.wait_for_selector(f"#topo-search-list [data-device-id='{world.in_b}']")
    page.locator(f"#topo-search-list [data-device-id='{world.in_b}']").click(modifiers=["Shift"])
    assert _selected_ids(page) == sorted([world.in_a, world.in_b])


# ------------------------------------------------------------ live updates

CY = "window.atlasCy"


def _node(device_id: int) -> str:
    return f"{CY}.getElementById('d{device_id}')"


def test_live_presence_change_updates_the_node_in_place(page: Any, world: World) -> None:
    errors = _open(page, world.base)
    page.evaluate(f"{_node(world.in_b)}.select()")
    page.evaluate(f"{CY}.zoom(0.8)")
    before = page.evaluate(f"{_node(world.in_a)}.position()")
    online = bool(page.evaluate(f"{_node(world.in_a)}.data('online')"))
    with world.svc.lock:
        world.svc.conn.execute(
            "UPDATE device SET online = ? WHERE id = ?", (not online, world.in_a)
        )
        world.svc.conn.commit()
    world.svc.events.publish(Event(EVENT_OFFLINE if online else EVENT_ONLINE, {"device_id": 1}))
    page.wait_for_function(f"{_node(world.in_a)}.data('online') === {str(not online).lower()}")
    assert page.evaluate(f"{_node(world.in_a)}.hasClass('offline')") == online
    # What the user arranged stays: position, selection, zoom.
    assert page.evaluate(f"{_node(world.in_a)}.position()") == before
    assert page.evaluate(f"{_node(world.in_b)}.selected()") is True
    assert abs(_zoom(page) - 0.8) < 1e-6
    assert not errors


def test_live_new_device_link_and_forgotten_device(page: Any, world: World) -> None:
    errors = _open(page, world.base)
    nodes = int(page.evaluate(f"{CY}.nodes().length"))
    edges = int(page.evaluate(f"{CY}.edges().length"))
    page.evaluate(f"{_node(world.in_b)}.select()")

    hub, _ = world.svc.create_placeholder_device("user", "Garage switch", "switch")
    page.wait_for_function(f"{CY}.nodes().length === {nodes + 1}")
    placed = page.evaluate(f"{_node(hub)}.position()")
    assert all(isinstance(v, (int, float)) and abs(v) < 1e6 for v in placed.values())
    assert page.evaluate(f"{_node(hub)}.data('label')") == "Garage switch"

    world.svc.add_link("user", hub, world.in_a, "wired")
    manual = f"{CY}.edges().filter(e => e.data('manual') === true).length"
    page.wait_for_function(f"{manual} === 1")  # (a switch also hides its client's derived edge)
    assert page.evaluate(f"{_node(world.in_b)}.selected()") is True
    assert page.evaluate(f"{_node(hub)}.position()") == placed  # not laid out again

    link_id = int(world.svc.conn.execute("SELECT id FROM link").fetchone()[0])
    world.svc.remove_link("user", link_id)
    page.wait_for_function(f"{manual} === 0")
    world.svc.forget_device("user", hub)
    page.wait_for_function(f"{CY}.nodes().length === {nodes}")
    assert page.evaluate(f"{CY}.edges().length") == edges
    assert "devices" in page.inner_text("#topo-status")
    assert not errors


def test_live_refresh_does_not_drop_a_device_being_added(page: Any, world: World) -> None:
    errors = _open(page, world.base)
    nodes = int(page.evaluate(f"{CY}.nodes().length"))
    page.fill("#topo-name", "Hallway hub")
    page.click("#topo-add button[type=submit]")
    page.wait_for_function(f"{CY}.nodes().length === {nodes + 1}")
    page.wait_for_timeout(1000)  # the event for that very write has come and gone
    assert page.evaluate(f"{CY}.nodes().length") == nodes + 1
    assert not errors


# ------------------------------------------------------------ Z-Wave tab

ZW = "window.atlasZwaveCy"


def _open_zwave(page: Any, base: str) -> list[str]:
    # Tall enough that the whole canvas is on screen: the tests click and drag on it.
    page.set_viewport_size({"width": 1280, "height": 1400})
    errors = _open(page, base)
    page.click("#topo-tab-zwave")
    page.wait_for_function(f"{ZW} && {ZW}.nodes().length > 0")
    return errors


def _zw_key(world: World, node_id: int) -> str:
    """The graph key of a Z-Wave node (``dev:<device id>``), looked up by its node id."""
    with world.svc.lock:
        row = world.svc.conn.execute(
            "SELECT i.device_id FROM zwave_state s JOIN interface i ON i.id = s.interface_id"
            " WHERE s.node_id = ? AND s.in_mesh = 1",
            (node_id,),
        ).fetchone()
    return f"dev:{int(row[0])}"


def _zw_click(page: Any, key: str) -> None:
    pos = page.evaluate(f"{ZW}.getElementById('{key}').renderedPosition()")
    box = page.locator("#cy-zwave").bounding_box()
    page.mouse.click(box["x"] + pos["x"], box["y"] + pos["y"])


def test_no_zwave_tab_without_hubitat(page: Any, world: World) -> None:
    _open(page, world.base)
    assert page.locator("#topo-tab-zwave").count() == 0
    assert page.locator("#topo-zwave").count() == 0
    assert page.evaluate("window.atlasZwaveCy === undefined")


def test_zwave_tab_renders_mesh(page: Any, zworld: World) -> None:
    errors = _open(page, zworld.base)
    # The Network tab is first, and the Z-Wave graph is not built until asked for.
    assert page.get_attribute("#topo-tab-network", "aria-selected") == "true"
    assert page.evaluate("window.atlasZwaveCy === undefined")
    page.click("#topo-tab-zwave")
    page.wait_for_function(f"{ZW} && {ZW}.nodes().length > 0")
    assert page.get_attribute("#topo-tab-zwave", "aria-selected") == "true"
    assert page.is_hidden("#topo-network") and page.is_visible("#topo-zwave")

    mesh = page.evaluate("fetch('/topology/zwave/data').then(r => r.json())")
    assert page.evaluate(f"{ZW}.nodes().length") == len(mesh["nodes"]) == 12
    assert page.evaluate(f"{ZW}.edges().length") == len(mesh["hops"]) == 10
    weak = sum(1 for h in mesh["hops"] if h["weak"])
    assert weak == 3
    assert page.evaluate(f"{ZW}.edges('.weak.dashed').length") == weak
    assert (
        page.evaluate(f"{ZW}.edges('.weak').filter(e => e.style('line-style') === 'dashed').length")
        == weak
    )
    assert page.evaluate(f"{ZW}.nodes('.ghost').length") == len(mesh["ghosts"]) == 1
    ghost = page.evaluate(f"{ZW}.nodes('.ghost')[0].data('label')")
    assert "no Hubitat device" in ghost and "Node 9" in ghost
    assert page.evaluate(f"{ZW}.getElementById('hub').hasClass('hub')") is True

    # Repeaters say "relays N", ids are decimal, and the busiest hop is the widest.
    repeater = _zw_key(zworld, 24)
    label = page.evaluate(f"{ZW}.getElementById('{repeater}').data('label')")
    assert label == "Light 1 (24)\nrelays 7"
    assert (
        page.evaluate(f"{ZW}.getElementById('{_zw_key(zworld, 2)}').data('label')") == "Light 2 (2)"
    )
    widths = page.evaluate(f"{ZW}.edges().map(e => [e.id(), e.data('count'), e.data('width')])")
    top = max(widths, key=lambda w: w[1])
    assert top[0] == f"hub>{repeater}" and top[1] == 8
    assert all(top[2] > w[2] for w in widths if w[1] < top[1])
    # Layered from the hub: every device sits below it.
    hub_y = page.evaluate(f"{ZW}.getElementById('hub').position('y')")
    below = page.evaluate(f"{ZW}.nodes('.ok').map(n => n.position('y'))")
    assert below and all(y > hub_y for y in below)
    assert "weak" in page.inner_text("#zw-status") and "1 ghost" in page.inner_text("#zw-status")
    assert errors == [] and page.csp_violations == []


def test_zwave_graph_stays_out_of_the_network_graph(page: Any, zworld: World) -> None:
    _open(page, zworld.base)
    with zworld.svc.lock:
        zw_only = {
            int(r[0])
            for r in zworld.svc.conn.execute(
                "SELECT DISTINCT device_id FROM interface WHERE kind = 'zwave' AND device_id NOT IN"
                " (SELECT device_id FROM interface WHERE kind != 'zwave')"
            )
        }
        total = int(zworld.svc.conn.execute("SELECT count(*) FROM device").fetchone()[0])
    assert len(zw_only) == 10
    assert page.evaluate("window.atlasCy.nodes().length") == total - len(zw_only)
    ids = page.evaluate("window.atlasCy.nodes().map(n => n.data('deviceId'))")
    assert not zw_only & set(ids)
    # Not drawn as network switches either, and a search for one finds nothing.
    assert page.evaluate("window.atlasCy.nodes('[type = \"switch\"]').length") == 0
    page.fill("#topo-search", "Light 1")
    page.wait_for_function("document.getElementById('topo-search-list')")
    page.wait_for_timeout(600)
    assert page.locator("#topo-search-list [role=option]").count() == 0


def test_zwave_select_highlights_dependents(page: Any, zworld: World) -> None:
    errors = _open_zwave(page, zworld.base)
    repeater = _zw_key(zworld, 24)
    _zw_click(page, repeater)
    page.wait_for_function(f"{ZW}.getElementById('{repeater}').selected()")
    dependents = page.evaluate(
        f"{ZW}.nodes('.dep').map(n => n.data('nodeId')).sort((a, b) => a - b)"
    )
    assert dependents == [4, 5, 6, 7, 8, 20, 22]
    assert page.evaluate(f"{ZW}.nodes('.route').map(n => n.id())") == ["hub"]
    # Light 2 and Light 3 route straight to the hub: not involved, so dimmed.
    for node_id in (2, 3):
        assert page.evaluate(f"{ZW}.getElementById('{_zw_key(zworld, node_id)}').hasClass('dim')")
    assert page.evaluate(f"{ZW}.getElementById('{repeater}').hasClass('dim')") is False
    assert page.is_visible("#zw-panel")
    assert page.inner_text("#zw-panel-name") == "Light 1"
    assert page.inner_text("#zw-panel-node") == "24 (0x18)"
    assert page.inner_text("#zw-panel-relays") == "relays 7"
    assert page.inner_text("#zw-panel-carries") == "7 nodes"
    href = page.get_attribute("#zw-panel-link", "href")
    assert re.fullmatch(r"/devices/\d+", href or "")

    # A node further down: its route back to the hub, and what hangs off it.
    leaf = _zw_key(zworld, 22)
    page.evaluate(f"{ZW}.nodes(':selected').unselect()")
    _zw_click(page, leaf)
    page.wait_for_function(f"{ZW}.getElementById('{leaf}').selected()")
    assert sorted(page.evaluate(f"{ZW}.nodes('.route').map(n => n.id())")) == sorted(
        ["hub", repeater]
    )
    assert page.evaluate(f"{ZW}.nodes('.dep').map(n => n.data('nodeId'))") == [20]
    assert page.evaluate(f"{ZW}.getElementById('{_zw_key(zworld, 2)}').hasClass('dim')")

    # Clicking empty space clears it.
    box = page.locator("#cy-zwave").bounding_box()
    page.mouse.click(box["x"] + 4, box["y"] + 4)
    page.wait_for_function(f"{ZW}.nodes(':selected').length === 0")
    assert page.evaluate(f"{ZW}.elements('.dim, .hl, .route, .dep').length") == 0
    assert page.is_hidden("#zw-panel")
    assert errors == []


def test_zwave_tooltip_has_the_hex_id(page: Any, zworld: World) -> None:
    _open_zwave(page, zworld.base)
    repeater = _zw_key(zworld, 24)
    pos = page.evaluate(f"{ZW}.getElementById('{repeater}').renderedPosition()")
    box = page.locator("#cy-zwave").bounding_box()
    page.mouse.move(box["x"] + pos["x"], box["y"] + pos["y"])
    page.wait_for_function("!document.getElementById('zw-tip').hidden")
    tip = page.inner_text("#zw-tip")
    assert "Node 24" in tip and "0x18" in tip
    page.mouse.move(box["x"] + 3, box["y"] + 3)
    page.wait_for_function("document.getElementById('zw-tip').hidden")


def test_zwave_tab_never_saves_layout(page: Any, zworld: World) -> None:
    posted: list[str] = []
    page.set_viewport_size({"width": 1280, "height": 1400})
    page.on(
        "request",
        lambda r: posted.append(r.url) if "/topology/layout" in r.url else None,
    )
    errors = _open_zwave(page, zworld.base)
    key = _zw_key(zworld, 24)
    before = page.evaluate(f"{ZW}.getElementById('{key}').position()")
    pos = page.evaluate(f"{ZW}.getElementById('{key}').renderedPosition()")
    box = page.locator("#cy-zwave").bounding_box()
    x, y = box["x"] + pos["x"], box["y"] + pos["y"]
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 60, y + 30, steps=6)
    page.mouse.up()
    page.wait_for_function(
        f"Math.abs({ZW}.getElementById('{key}').position('x') - {before['x']}) > 5"
    )
    page.wait_for_timeout(1600)  # past the network graph's one-second save delay
    assert posted == []
    # The same drag on the network graph does save, so the check above can fail.
    page.click("#topo-tab-network")
    page.wait_for_function("window.atlasCy.width() > 0")
    node = page.evaluate(
        "window.atlasCy.nodes().sort((a, b) => a.renderedPosition('y') - b.renderedPosition('y'))"
        "[0].renderedPosition()"
    )
    box = page.locator("#cy").bounding_box()
    x, y = box["x"] + node["x"], box["y"] + node["y"]
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 40, y + 20, steps=6)
    page.mouse.up()
    page.wait_for_function("document.getElementById('topo-status').textContent.includes('saved')")
    assert len(posted) == 1
    assert errors == []


def test_zwave_tab_switching_keeps_both_graphs_sized(page: Any, zworld: World) -> None:
    errors = _open_zwave(page, zworld.base)
    assert page.evaluate(f"{ZW}.width()") > 0 and page.evaluate(f"{ZW}.zoom()") > 0
    page.click("#topo-tab-network")
    assert page.is_visible("#topo-network") and page.is_hidden("#topo-zwave")
    assert page.evaluate("window.atlasCy.width()") > 0
    # Arrow keys move between the tabs.
    page.focus("#topo-tab-network")
    page.keyboard.press("ArrowRight")
    assert page.get_attribute("#topo-tab-zwave", "aria-selected") == "true"
    page.keyboard.press("ArrowLeft")
    assert page.get_attribute("#topo-tab-network", "aria-selected") == "true"
    assert errors == []


def test_zwave_tab_follows_a_live_change(page: Any, zworld: World) -> None:
    _open_zwave(page, zworld.base)
    with zworld.svc.lock:
        zworld.svc.conn.execute("UPDATE device SET name = 'Hall light' WHERE name = 'Light 2'")
        zworld.svc.conn.commit()
    zworld.svc.events.publish(Event(EVENT_ONLINE, {"device_id": 1}))
    page.wait_for_function(f"{ZW}.nodes().some(n => n.data('name') === 'Hall light')")
    assert page.evaluate(f"{ZW}.nodes().length") == 12
