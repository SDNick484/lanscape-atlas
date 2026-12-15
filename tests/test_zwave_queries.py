"""Z-Wave read queries: the mesh, a device's history, room suggestions, replacements (Task 8)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import T0, FixedClock
from lanscape_atlas.clock import iso
from lanscape_atlas.ingest import Ingestor, zwave
from lanscape_atlas.service import Service
from lanscape_atlas.service import zwave_queries as zq
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

FIX = Path(__file__).parent / "fixtures"
DETAILS: dict[str, Any] = json.loads((FIX / "hubitat_zwave_details.json").read_text())
ROOMS: dict[str, Any] = json.loads((FIX / "hubitat_rooms.json").read_text())
HUB_IP = "192.0.2.20"
NEW_ID = 111  # the Hubitat id a re-included replacement for device 101 gets
ARROW = zq.ROUTE_ARROW


def make_poll(
    at: datetime,
    *,
    without: tuple[int, ...] = (),
    changes: dict[int, dict[str, Any]] | None = None,
    replacement: dict[str, Any] | None = None,
) -> HubitatPoll:
    """The fixture poll at ``at``. ``without`` drops Hubitat device ids, ``changes`` replaces
    fields of the node with that device id, and ``replacement`` adds device ``NEW_ID``
    (node 12, a copy of device 101 with those fields changed)."""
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


def mesh(db: sqlite3.Connection, hub_host: str | None = None) -> zq.ZwaveMesh:
    return zq.zwave_mesh(db, hub_host=hub_host, window_min=10)


def node_of(m: zq.ZwaveMesh, key: str) -> zq.MeshNode:
    return next(n for n in m.nodes if n.key == key)


def hop_of(m: zq.ZwaveMesh, a: str, b: str) -> zq.MeshHop:
    return next(h for h in m.hops if (h.a, h.b) == (a, b))


def dev(db: sqlite3.Connection, hubitat_id: int) -> str:
    return f"dev:{atlas_id(db, hubitat_id)}"


def place(db: sqlite3.Connection, name: str) -> int:
    with db:
        cur = db.execute("INSERT INTO place(name) VALUES (?)", (name,))
    assert cur.lastrowid is not None
    return cur.lastrowid


def leave(ing: Ingestor, clock: FixedClock, **kw: Any) -> None:
    """Two successful polls without the devices in ``without``: they leave the mesh."""
    for _ in range(2):
        ing.ingest_zwave(make_poll(clock.advance(minutes=2), **kw))


@pytest.fixture
def seeded(ing: Ingestor) -> Ingestor:
    ing.ingest_zwave(make_poll(T0))
    return ing


# ------------------------------------------------------------------ mesh


def test_mesh_counts_relays_and_hops(seeded: Ingestor, db: sqlite3.Connection):
    m = mesh(db)
    repeater = node_of(m, dev(db, 101))  # node 24 (0x18)
    assert repeater.node_id == 24 and repeater.name == "Light 1"
    assert repeater.relays == 7
    assert hop_of(m, "hub", repeater.key).count == 8  # its own route and the seven it relays
    light9 = node_of(m, dev(db, 109))  # node 22, relays for Light 10 only
    assert light9.relays == 1
    assert hop_of(m, repeater.key, light9.key).count == 2
    assert hop_of(m, light9.key, dev(db, 110)).count == 1
    assert node_of(m, dev(db, 102)).relays == 0
    assert hop_of(m, "hub", dev(db, 102)).count == 1
    assert node_of(m, "hub").relays == 0
    # Ten devices, the hub, and one ghost; each route pair appears once.
    assert len(m.nodes) == 12
    assert len({(h.a, h.b) for h in m.hops}) == len(m.hops)
    assert sum(h.count for h in m.hops) == 18  # one pair per hop of every route


def test_mesh_node_fields(seeded: Ingestor, db: sqlite3.Connection):
    m = mesh(db)
    n = node_of(m, dev(db, 110))
    assert (n.node_id, n.device_id, n.name) == (20, atlas_id(db, 110), "Light 10")
    assert (n.state, n.raw_state, n.rssi_db, n.per) == ("ok", "OK", -20, 2)
    assert (n.place_id, n.pos_x, n.pos_y) == (None, None, None)


def test_weak_hop_rules():
    assert zq.WEAK_RSSI_DB == -15
    assert zq.is_weak(-15, 0, 1)
    assert not zq.is_weak(-14, 0, 1)
    assert zq.is_weak(None, 1, 1)
    assert not zq.is_weak(None, 0, 2)
    assert not zq.is_weak(None, None, 1)
    assert zq.is_weak(-5, 0, 3)


def test_weak_hops_in_the_mesh(ing: Ingestor, db: sqlite3.Connection):
    # Light 2: exactly -15 (weak). Light 3: -14 (not). Light 4: per 1 (weak). Light 10 has
    # a 3-hop route with a good signal and no errors (weak by hops alone). Light 9: 2 hops.
    ing.ingest_zwave(
        make_poll(
            T0,
            changes={
                102: {"rssi_db": -15, "per": 0},
                103: {"rssi_db": -14, "per": 0},
                104: {"rssi_db": -5, "per": 1},
                110: {"rssi_db": -5, "per": 0},
                109: {"rssi_db": -5, "per": 0},
            },
        )
    )
    m = mesh(db)
    assert hop_of(m, "hub", dev(db, 102)).weak
    assert not hop_of(m, "hub", dev(db, 103)).weak
    assert hop_of(m, dev(db, 101), dev(db, 104)).weak
    assert hop_of(m, dev(db, 109), dev(db, 110)).weak
    assert not hop_of(m, dev(db, 101), dev(db, 109)).weak


def test_failed_and_unknown_node_state(ing: Ingestor, db: sqlite3.Connection):
    ing.ingest_zwave(make_poll(T0, changes={102: {"node_state": "INITIALIZING"}}))
    n = node_of(mesh(db), dev(db, 102))
    assert (n.state, n.raw_state) == ("failed", "INITIALIZING")


def test_no_route_node_has_no_hops(ing: Ingestor, db: sqlite3.Connection):
    ing.ingest_zwave(make_poll(T0, changes={102: {"route": (), "speed": None}}))
    m = mesh(db)
    assert node_of(m, dev(db, 102)).state == "ok"
    assert all(dev(db, 102) not in (h.a, h.b) for h in m.hops)


def _hub_device(db: sqlite3.Connection, ipv4: str) -> int:
    with db:
        d = db.execute(
            "INSERT INTO device(name, first_seen, last_seen, trust) VALUES (?, ?, ?, 'known')",
            ("Hub box", iface(T0), iface(T0)),
        ).lastrowid
        i = db.execute(
            "INSERT INTO interface(device_id, kind, address, first_seen, last_seen)"
            " VALUES (?, 'ethernet', '00:00:5e:00:53:20', ?, ?)",
            (d, iface(T0), iface(T0)),
        ).lastrowid
        db.execute(
            "INSERT INTO ip_lease(interface_id, ipv4, first_seen, last_seen, closed)"
            " VALUES (?, ?, ?, ?, 0)",
            (i, ipv4, iface(T0), iface(T0)),
        )
    assert d is not None
    return d


def iface(at: datetime) -> str:
    return iso(at)


def test_hub_linked_by_lease(seeded: Ingestor, db: sqlite3.Connection):
    hub = _hub_device(db, HUB_IP)
    place_id = place(db, "Closet")
    with db:
        db.execute(
            "UPDATE device SET place_id = ?, pos_x = 0.5, pos_y = 0.25 WHERE id = ?",
            (place_id, hub),
        )
    m = mesh(db, HUB_IP)
    assert m.hub_device_id == hub
    n = node_of(m, "hub")
    assert (n.device_id, n.name, n.state, n.node_id) == (hub, "Hub box", "hub", 1)
    assert (n.place_id, n.pos_x, n.pos_y) == (place_id, 0.5, 0.25)
    # A lease outside the match window of the interface's last_seen is not current.
    with db:
        db.execute(
            "UPDATE interface SET last_seen = ? WHERE device_id = ?",
            (iface(T0 + timedelta(hours=2)), hub),
        )
    assert mesh(db, HUB_IP).hub_device_id is None


def test_hub_unlinked_for_hostname(seeded: Ingestor, db: sqlite3.Connection):
    _hub_device(db, HUB_IP)
    for host in ("hubitat.example.com", None, ""):
        m = mesh(db, host)
        assert m.hub_device_id is None
        n = node_of(m, "hub")
        assert (n.device_id, n.name, n.state) == (None, "Hubitat hub", "hub")
    assert mesh(db, "192.0.2.99").hub_device_id is None


def test_ghost_in_mesh_nodes(seeded: Ingestor, db: sqlite3.Connection):
    ghost = node_of(mesh(db), "ghost:9")
    assert (ghost.state, ghost.device_id, ghost.node_id, ghost.relays) == ("ghost", None, 9, 0)
    assert ghost.raw_state is None and ghost.name == "Node 9"
    assert zq.ghosts(db) == [(9, iso(T0))]


def test_route_through_unknown_node_is_drawn_as_a_ghost(ing: Ingestor, db: sqlite3.Connection):
    ing.ingest_zwave(make_poll(T0, changes={102: {"route": (1, 99, 2)}}))
    m = mesh(db)
    assert node_of(m, "ghost:99").relays == 1
    assert hop_of(m, "hub", "ghost:99").count == 1


def test_left_devices_listed_not_drawn(seeded: Ingestor, db: sqlite3.Connection, clock: FixedClock):
    leave(seeded, clock, without=(108,))
    left_id = atlas_id(db, 108)
    m = mesh(db)
    assert m.left == [(left_id, "Light 8")]
    assert f"dev:{left_id}" not in {n.key for n in m.nodes}
    assert all(f"dev:{left_id}" not in (h.a, h.b) for h in m.hops)
    assert hop_of(m, "hub", dev(db, 101)).count == 7  # Light 8's route no longer counts
    # One miss is not leaving.
    seeded.ingest_zwave(make_poll(clock.advance(minutes=2), without=(108, 107)))
    assert [i for i, _ in mesh(db).left] == [left_id]


# ------------------------------------------------------------------ one device


def test_device_without_zwave_returns_empty(db: sqlite3.Connection, make_device):
    plain = make_device(name="Laptop")
    assert zq.device_zwave(db, plain, now=T0) == []
    assert zq.device_zwave(db, 9999, now=T0) == []
    assert zq.replacement_candidates(db, plain) == []


def test_device_zwave_history_and_route_changes(
    seeded: Ingestor, db: sqlite3.Connection, clock: FixedClock
):
    # Light 10 reroutes through Light 1 only, then back; both changes are in the window.
    seeded.ingest_zwave(make_poll(clock.advance(minutes=30), changes={110: {"route": (1, 24, 20)}}))
    seeded.ingest_zwave(make_poll(clock.advance(minutes=30), changes={110: {"route": (1, 24, 20)}}))
    seeded.ingest_zwave(make_poll(clock.advance(minutes=30)))
    now = clock()
    [view] = zq.device_zwave(db, atlas_id(db, 110), now=now)
    assert view.interface_id == iface_id(db, 110) and view.node_id == 20 and view.in_mesh
    assert view.left_at is None
    assert view.route_names == ["Hub", "Light 1", "Light 9", "Light 10"]
    assert view.state["route"] == [1, 24, 22, 20]
    assert (view.state["hops"], view.state["weak"], view.state["driver"]) == (3, True, None)
    assert view.state["rssi_db"] == -20 and view.state["node_state"] == "OK"
    assert view.relays_for == []
    assert [s["route"] for s in view.samples] == [[1, 24, 22, 20], [1, 24, 20], [1, 24, 22, 20]]
    assert view.samples[0]["in_mesh"] is True
    assert [s["at"] for s in view.samples] == sorted(s["at"] for s in view.samples)
    assert view.route_changes == [
        (
            iso(T0 + timedelta(minutes=30)),
            ARROW.join(["Hub", "Light 1", "Light 9", "Light 10"]),
            ARROW.join(["Hub", "Light 1", "Light 10"]),
        ),
        (
            iso(T0 + timedelta(minutes=90)),
            ARROW.join(["Hub", "Light 1", "Light 10"]),
            ARROW.join(["Hub", "Light 1", "Light 9", "Light 10"]),
        ),
    ]
    # A window that starts after the first change keeps the baseline from before it.
    [late] = zq.device_zwave(db, atlas_id(db, 110), now=T0 + timedelta(days=30, minutes=45))
    assert [c[0] for c in late.route_changes] == [iso(T0 + timedelta(minutes=90))]
    assert [s["at"] for s in late.samples] == [iso(T0 + timedelta(minutes=90))]
    # Days bound the samples.
    [short] = zq.device_zwave(db, atlas_id(db, 110), now=T0 + timedelta(days=5), days=1)
    assert short.samples == [] and short.route_changes == []


def test_relays_for(seeded: Ingestor, db: sqlite3.Connection):
    [view] = zq.device_zwave(db, atlas_id(db, 101), now=T0)
    assert [name for _, name in view.relays_for] == [
        "Light 10",
        "Light 4",
        "Light 5",
        "Light 6",
        "Light 7",
        "Light 8",
        "Light 9",
    ]
    assert {i for i, _ in view.relays_for} == {atlas_id(db, h) for h in range(104, 111)}
    [mid] = zq.device_zwave(db, atlas_id(db, 109), now=T0)
    assert mid.relays_for == [(atlas_id(db, 110), "Light 10")]


def test_device_zwave_after_replace_lists_both_interfaces(
    seeded: Ingestor, db: sqlite3.Connection, clock: FixedClock, svc: Service
):
    old = atlas_id(db, 101)
    leave(seeded, clock, without=(101,), replacement={})
    new_iface = iface_id(db, NEW_ID)
    svc.claim_interface("user", new_iface, old)
    assert atlas_id(db, NEW_ID) == old
    live, gone = zq.device_zwave(db, old, now=clock())
    assert (live.in_mesh, live.node_id, live.interface_id) == (True, 12, new_iface)
    assert (gone.in_mesh, gone.node_id, gone.interface_id) == (False, 24, iface_id(db, 101))
    assert live.left_at is None
    assert gone.left_at == iso(T0 + timedelta(minutes=4))  # the sample written on leaving
    assert gone.relays_for == []
    assert gone.state["in_mesh"] == 0 and gone.state["missing_polls"] == 2
    assert [s["in_mesh"] for s in gone.samples] == [True, False]
    assert all(s["node_id"] == 12 for s in live.samples)


def test_left_at_falls_back_to_last_poll_when_samples_are_gone(
    seeded: Ingestor, db: sqlite3.Connection, clock: FixedClock
):
    leave(seeded, clock, without=(108,))
    with db:
        db.execute("DELETE FROM zwave_sample WHERE in_mesh = 0")
    [view] = zq.device_zwave(db, atlas_id(db, 108), now=clock())
    assert view.left_at == iso(T0)  # polled_at of the last poll that saw it


# ------------------------------------------------------------------ rooms


PLACES = [(1, "Kitchen"), (2, "Bedroom"), (3, "Office"), (4, "Room A"), (5, "Room B")]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Kitchen", 1),
        ("  kitchen ", 1),
        ("Bedoom", 2),
        ("Alex's Office", 3),
        ("Alex’s Office", 3),
        ("Room C", None),  # one edit from both Room A and Room B
        ("Garage", None),
        ("", None),
    ],
)
def test_suggest_place(name: str, expected: int | None):
    assert zq.suggest_place(name, PLACES) == expected


def test_suggest_place_prefers_exact_and_possessive_over_distance():
    assert zq.suggest_place("Room A", PLACES) == 4
    # "Offices" is one edit from "Office", but the possessive form of another place is exact.
    assert zq.suggest_place("Office", [(1, "Offices"), (2, "Alex's Office")]) == 2
    assert zq.suggest_place("Kitchen", [(1, "kitchen"), (2, "KITCHEN")]) is None
    assert zq.suggest_place("Kitchen", []) is None


def test_hubitat_rooms_rows(seeded: Ingestor, db: sqlite3.Connection, svc: Service):
    room_a = place(db, "Room A")
    place(db, "Room Z")
    rows = zq.hubitat_rooms(db)
    assert [r.name for r in rows] == ["Room A", "Room B", "Room C", "Room D"]
    first = rows[0]
    assert (first.id, first.place_id, first.place_name) == (1, None, None)
    assert first.suggested_place_id == room_a
    assert rows[3].suggested_place_id is None  # "Room D" is as close to "Room Z" as it gets
    svc.map_hubitat_room("user", 1, room_a)
    again = zq.hubitat_rooms(db)[0]
    assert (again.place_id, again.place_name) == (room_a, "Room A")


# ------------------------------------------------------------------ replacing, ghosts


def test_replacement_candidates_by_hubitat_name(
    seeded: Ingestor, db: sqlite3.Connection, clock: FixedClock
):
    old = atlas_id(db, 101)
    assert zq.replacement_candidates(db, old) == []  # nothing has left
    leave(seeded, clock, without=(101,), replacement={"name": "  LIGHT 1 "})
    new = atlas_id(db, NEW_ID)
    assert zq.replacement_candidates(db, new) == [(old, "Light 1")]
    assert zq.replacement_candidates(db, old) == []  # it is not its own replacement
    assert zq.replacement_candidates(db, atlas_id(db, 102)) == []  # different name


def test_replacement_candidates_ignore_a_device_that_is_still_in_the_mesh(
    seeded: Ingestor, db: sqlite3.Connection, clock: FixedClock
):
    # A second device named like Light 1 appears while Light 1 is still in the mesh.
    seeded.ingest_zwave(make_poll(clock.advance(minutes=2), replacement={}))
    assert zq.replacement_candidates(db, atlas_id(db, NEW_ID)) == []


def test_ghosts_are_listed_in_node_order(seeded: Ingestor, db: sqlite3.Connection):
    assert zq.ghosts(db) == [(9, iso(T0))]


# ------------------------------------------------------------------ notices


def test_notice_detail(seeded: Ingestor, db: sqlite3.Connection, svc: Service, make_device):
    light1 = atlas_id(db, 101)
    # No place: the Hubitat room name, which the hint carries.
    assert zq.notice_detail(db, light1) == "Z-Wave, Room A"
    # No place and no room (Light 10 is in none): just "Z-Wave".
    assert zq.notice_detail(db, atlas_id(db, 110)) == "Z-Wave"
    # A place wins over the Hubitat room.
    place_id = place(db, "Hall")
    with db:
        db.execute("UPDATE device SET place_id = ? WHERE id = ?", (place_id, light1))
    assert zq.notice_detail(db, light1) == "Z-Wave, Hall"
    # Not a Z-Wave device.
    assert zq.notice_detail(db, make_device(name="Laptop")) is None
    assert zq.notice_detail(db, 9999) is None
