"""Z-Wave ingest: Hubitat polls become devices, state, history, ghosts and rooms (Task 5)."""

from __future__ import annotations

import copy
import json
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import T0, FixedClock, dump_state
from lanscape_atlas.clock import iso
from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.events import EVENT_FIRST_SEEN, EventBus
from lanscape_atlas.ingest import Ingestor, zwave
from lanscape_atlas.ingest.zwave import PollRejected
from lanscape_atlas.service import Service
from lanscape_atlas.zwave.parse import (
    HubitatPoll,
    HubitatRoom,
    PayloadError,
    ZwaveNode,
    parse_details,
    parse_rooms,
)

FIX = Path(__file__).parent / "fixtures"
DETAILS: dict[str, Any] = json.loads((FIX / "hubitat_zwave_details.json").read_text())
ROOMS: dict[str, Any] = json.loads((FIX / "hubitat_rooms.json").read_text())
ALL_IDS = tuple(range(101, 111))


def poll_from_raw(at: datetime, details: Any = None, rooms: Any = None) -> HubitatPoll:
    """Parse raw payloads the way the collector does (PayloadError for an untrusted one)."""
    nodes = parse_details(DETAILS if details is None else details)
    parsed_rooms, room_of, driver_of = parse_rooms(ROOMS if rooms is None else rooms)
    return HubitatPoll(at, nodes, parsed_rooms, room_of, driver_of)


def make_poll(
    at: datetime,
    *,
    only: tuple[int, ...] | None = None,
    ghosts: bool = True,
    changes: dict[int, dict[str, Any]] | None = None,
    extra: tuple[ZwaveNode, ...] = (),
    rooms: tuple[HubitatRoom, ...] | None = None,
) -> HubitatPoll:
    """The fixture poll at ``at``: ``only`` keeps those Hubitat device ids (plus ghosts),
    ``changes`` replaces fields on the node with that device id."""
    base = poll_from_raw(at)
    nodes = []
    for node in base.nodes:
        if node.device_id is None:
            if ghosts:
                nodes.append(node)
            continue
        if only is not None and node.device_id not in only:
            continue
        nodes.append(replace(node, **(changes or {}).get(node.device_id, {})))
    return replace(
        base,
        nodes=(*nodes, *extra),
        rooms=base.rooms if rooms is None else rooms,
    )


def iface_of(db: sqlite3.Connection, device_id: int) -> sqlite3.Row:
    row: sqlite3.Row = db.execute(
        "SELECT * FROM interface WHERE kind = 'zwave' AND address = ?",
        (zwave.address(device_id),),
    ).fetchone()
    assert row is not None
    return row


def device_of(db: sqlite3.Connection, hubitat_id: int) -> sqlite3.Row:
    row: sqlite3.Row = db.execute(
        "SELECT * FROM device WHERE id = ?", (iface_of(db, hubitat_id)["device_id"],)
    ).fetchone()
    return row


def state_of(db: sqlite3.Connection, hubitat_id: int) -> sqlite3.Row:
    row: sqlite3.Row = db.execute(
        "SELECT * FROM zwave_state WHERE interface_id = ?", (iface_of(db, hubitat_id)["id"],)
    ).fetchone()
    return row


def samples_of(db: sqlite3.Connection, hubitat_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM zwave_sample WHERE interface_id = ? ORDER BY at",
        (iface_of(db, hubitat_id)["id"],),
    ).fetchall()


def sample_count(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT count(*) FROM zwave_sample").fetchone()[0])


def first_seen_events(bus: EventBus) -> list[dict[str, Any]]:
    return [e.payload for e in bus.recorded if e.name == EVENT_FIRST_SEEN]


# ------------------------------------------------------------------ creation


def test_first_poll_is_baseline_no_events(ing: Ingestor, bus: EventBus, db: sqlite3.Connection):
    result = ing.ingest_zwave(make_poll(T0))
    assert result.created == 10 and result.updated == 0
    assert first_seen_events(bus) == []
    kinds = db.execute("SELECT kind, count(*) FROM interface GROUP BY kind").fetchall()
    assert [tuple(r) for r in kinds] == [("zwave", 10)]  # the ghost is no interface
    assert db.execute("SELECT count(*) FROM device").fetchone()[0] == 10
    assert db.execute("SELECT count(*) FROM zwave_state").fetchone()[0] == 10
    # Presence ran: every healthy node was seen at the poll time.
    assert {r[0] for r in db.execute("SELECT online FROM device")} == {1}


def test_later_new_node_one_first_seen_event(
    ing: Ingestor, bus: EventBus, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0, only=ALL_IDS[:-1]))
    assert first_seen_events(bus) == []
    result = ing.ingest_zwave(make_poll(clock.advance(minutes=2)))
    assert result.created == 1 and result.updated == 9
    new_id = iface_of(db, 110)["device_id"]
    assert first_seen_events(bus) == [{"device_id": new_id, "mac": None, "is_random": False}]
    # A third poll with the same devices announces nothing.
    ing.ingest_zwave(make_poll(clock.advance(minutes=2)))
    assert len(first_seen_events(bus)) == 1


def test_interface_shape(ing: Ingestor, db: sqlite3.Connection):
    assert zwave.address(101) == "hubitat:101"
    ing.ingest_zwave(make_poll(T0))
    light1 = iface_of(db, 101)
    assert light1["kind"] == "zwave"
    assert light1["address"] == "hubitat:101"
    assert light1["is_random"] == 0
    assert light1["vendor"] == "Zooz Zen76 S2 Switch"
    assert json.loads(light1["hints"]) == {"hubitat_name": "Light 1", "hubitat_room_id": "1"}
    assert light1["first_seen"] == light1["last_seen"] == iso(T0)
    # Light 10 is in no room and has no driver in the rooms list.
    light10 = iface_of(db, 110)
    assert light10["vendor"] is None
    assert json.loads(light10["hints"]) == {"hubitat_name": "Light 10"}
    assert db.execute("SELECT count(*) FROM ip_lease").fetchone()[0] == 0
    dev = device_of(db, 101)
    assert dev["trust"] == "new" and dev["first_seen"] == dev["last_seen"] == iso(T0)
    st = state_of(db, 110)
    assert st["node_id"] == 20
    assert json.loads(st["route"]) == [1, 24, 22, 20]
    assert st["speed"] == "100kbps" and st["rssi_db"] == -20 and st["per"] == 2
    assert st["neighbors"] == 3 and st["route_changes"] == 1 and st["msg_count"] == 1533
    assert st["node_state"] == "OK"
    assert st["last_heard"] == "2026-12-05T05:44:48Z"
    assert st["zwave_type"] == "POWER_SWITCH_MULTILEVEL"
    assert st["security"] == "S2_AUTHENTICATED"
    assert st["polled_at"] == iso(T0)
    assert st["missing_polls"] == 0 and st["in_mesh"] == 1


def test_names_and_types_from_hubitat(ing: Ingestor, db: sqlite3.Connection, clock: FixedClock):
    ing.ingest_zwave(make_poll(T0))
    assert device_of(db, 101)["name"] == "Light 1"
    assert device_of(db, 101)["type"] == "switch"  # POWER_SWITCH_BINARY
    assert device_of(db, 102)["type"] == "dimmer"  # POWER_SWITCH_MULTILEVEL
    batches = db.execute("SELECT id, actor FROM batch").fetchall()
    assert [r["actor"] for r in batches] == ["collector:hubitat"]
    actors = {
        r[0]
        for r in db.execute(
            "SELECT actor FROM field_source WHERE entity = 'device' AND field IN ('name', 'type')"
        )
    }
    assert actors == {"collector:hubitat"}

    # Nothing changed: the empty batch is not kept.
    ing.ingest_zwave(make_poll(clock.advance(minutes=2)))
    assert db.execute("SELECT count(*) FROM batch").fetchone()[0] == 1

    # Renamed in Hubitat, and an unknown Z-Wave type: the name follows, the type is kept.
    ing.ingest_zwave(
        make_poll(
            clock.advance(minutes=2),
            changes={101: {"name": "Light 1b", "zwave_type": "SENSOR_MULTILEVEL"}},
        )
    )
    assert device_of(db, 101)["name"] == "Light 1b"
    assert device_of(db, 101)["type"] == "switch"
    assert db.execute("SELECT count(*) FROM batch").fetchone()[0] == 2
    assert json.loads(iface_of(db, 101)["hints"])["hubitat_name"] == "Light 1b"


def test_hubitat_rename_respects_user_name(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0))
    dev_id = iface_of(db, 101)["device_id"]
    svc.update_device("user", dev_id, {"name": "Porch light", "type": "light"})
    ing.ingest_zwave(
        make_poll(
            clock.advance(minutes=2),
            changes={101: {"name": "Light 1 renamed", "zwave_type": "POWER_SWITCH_MULTILEVEL"}},
        )
    )
    dev = device_of(db, 101)
    assert dev["name"] == "Porch light" and dev["type"] == "light"
    # The hub's own name is still recorded as a hint.
    assert json.loads(iface_of(db, 101)["hints"])["hubitat_name"] == "Light 1 renamed"


def test_record_collector_field_accepts_place_id(svc: Service, make_device: Any):
    d = make_device()
    with svc.conn:
        db = svc.conn
        place_id = db.execute("INSERT INTO place(name) VALUES ('Room A')").lastrowid
        b = svc.begin_batch("collector:hubitat")
        assert svc.record_collector_field(b, d, "place_id", place_id, "hubitat") is True
    assert svc.conn.execute("SELECT place_id FROM device WHERE id = ?", (d,)).fetchone()[0] == (
        place_id
    )
    with svc.conn:
        b = svc.begin_batch("collector:hubitat")
        with pytest.raises(ValueError):
            svc.record_collector_field(b, d, "pos_x", 1.0, "hubitat")


# ------------------------------------------------------------------ health and presence


@pytest.mark.parametrize("state", ["INITIALIZING", "FAILED", "ok", None])
def test_unknown_node_state_is_not_ok(
    ing: Ingestor, db: sqlite3.Connection, clock: FixedClock, state: str | None
):
    assert zwave.OK_STATE == "OK"
    ing.ingest_zwave(make_poll(T0))
    t1 = clock.advance(minutes=5)
    ing.ingest_zwave(make_poll(t1, changes={101: {"node_state": state}}))
    # No last_seen bump for the node that is not OK; the others are bumped.
    assert iface_of(db, 101)["last_seen"] == iso(T0)
    assert device_of(db, 101)["last_seen"] == iso(T0)
    assert iface_of(db, 102)["last_seen"] == iso(t1)
    assert device_of(db, 102)["last_seen"] == iso(t1)
    # Its raw state is kept, and its other values are still recorded.
    assert state_of(db, 101)["node_state"] == state
    assert state_of(db, 101)["polled_at"] == iso(t1)
    assert state_of(db, 101)["in_mesh"] == 1
    # Past the grace it goes offline while the healthy ones stay online.
    ing.ingest_zwave(make_poll(clock.advance(minutes=6), changes={101: {"node_state": state}}))
    assert device_of(db, 101)["online"] == 0
    assert device_of(db, 102)["online"] == 1


def test_missing_once_then_twice_leaves_mesh(
    ing: Ingestor, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0))
    t1 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t1, only=ALL_IDS[:-1]))
    st = state_of(db, 110)
    assert st["missing_polls"] == 1 and st["in_mesh"] == 1
    assert len(samples_of(db, 110)) == 1
    assert iface_of(db, 110)["last_seen"] == iso(T0)

    t2 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t2, only=ALL_IDS[:-1]))
    st = state_of(db, 110)
    assert st["missing_polls"] == 2 and st["in_mesh"] == 0
    assert st["polled_at"] == iso(T0)  # the values are still those of the last poll it was in
    samples = samples_of(db, 110)
    assert [(s["at"], s["in_mesh"]) for s in samples] == [(iso(T0), 1), (iso(t2), 0)]
    assert samples[-1]["node_id"] == 20 and json.loads(samples[-1]["route"]) == [1, 24, 22, 20]
    assert iface_of(db, 110)["last_seen"] == iso(T0)
    # The device stays in Atlas.
    assert device_of(db, 110)["name"] == "Light 10"

    # Further misses add no samples.
    ing.ingest_zwave(make_poll(clock.advance(minutes=2), only=ALL_IDS[:-1]))
    assert len(samples_of(db, 110)) == 2
    assert state_of(db, 110)["in_mesh"] == 0


def test_returning_device_rejoins_mesh(
    ing: Ingestor, bus: EventBus, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0))
    ing.ingest_zwave(make_poll(clock.advance(minutes=2), only=ALL_IDS[:-1]))
    ing.ingest_zwave(make_poll(clock.advance(minutes=2), only=ALL_IDS[:-1]))
    assert state_of(db, 110)["in_mesh"] == 0
    t3 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t3))
    st = state_of(db, 110)
    assert st["in_mesh"] == 1 and st["missing_polls"] == 0 and st["polled_at"] == iso(t3)
    assert samples_of(db, 110)[-1]["in_mesh"] == 1
    assert samples_of(db, 110)[-1]["at"] == iso(t3)
    assert iface_of(db, 110)["last_seen"] == iso(t3)
    assert first_seen_events(bus) == []  # the same interface, not a new device


def _without(raw: dict[str, Any], **changes: Any) -> dict[str, Any]:
    out = copy.deepcopy(raw)
    out.update(changes)
    return out


def _ghost_only() -> dict[str, Any]:
    return _without(DETAILS, nodes=[n for n in DETAILS["nodes"] if n.get("deviceId") is None])


@pytest.mark.parametrize(
    ("first", "bad"),
    [
        # A hub restarting its Z-Wave stack: empty, ghosts only, disabled, unhealthy.
        (ALL_IDS, _without(DETAILS, nodes=[])),
        (ALL_IDS, _ghost_only()),
        (ALL_IDS, _without(DETAILS, enabled=False)),
        (ALL_IDS, _without(DETAILS, healthy=False)),
        # Partial lists: 3 of 5 missing, and 2 of 3 missing.
        (ALL_IDS[:5], (101, 102)),
        (ALL_IDS[:3], (101,)),
    ],
    ids=["empty", "ghosts-only", "disabled", "unhealthy", "3-of-5-missing", "2-of-3-missing"],
)
def test_unhealthy_payloads_rejected(
    ing: Ingestor,
    bus: EventBus,
    db: sqlite3.Connection,
    clock: FixedClock,
    first: tuple[int, ...],
    bad: dict[str, Any] | tuple[int, ...],
):
    ing.ingest_zwave(make_poll(T0, only=first))
    before = dump_state(db)
    recorded = len(bus.recorded)
    later = clock.advance(minutes=2)
    with pytest.raises(CollectorError) as excinfo:
        if isinstance(bad, tuple):
            ing.ingest_zwave(make_poll(later, only=bad))
        else:
            ing.ingest_zwave(poll_from_raw(later, details=bad))
    assert isinstance(excinfo.value, PollRejected | PayloadError)
    assert not db.in_transaction
    assert dump_state(db) == before
    assert len(bus.recorded) == recorded


def test_poll_rejected_before_any_write(svc: Service, db: sqlite3.Connection):
    """``apply_poll`` itself refuses before writing, not only by the rollback around it."""
    with db:
        zwave.apply_poll(db, svc, make_poll(T0))
    before = dump_state(db)
    db.execute("BEGIN")
    try:
        with pytest.raises(PollRejected, match="ignored"):
            zwave.apply_poll(db, svc, make_poll(T0, only=()))
        assert dump_state(db) == before
    finally:
        db.rollback()


def test_rejection_message_names_no_device(ing: Ingestor, clock: FixedClock):
    ing.ingest_zwave(make_poll(T0))
    with pytest.raises(PollRejected) as excinfo:
        ing.ingest_zwave(make_poll(clock.advance(minutes=2), only=(101,)))
    assert "9 of 10" in str(excinfo.value)
    assert "Light" not in str(excinfo.value)


def test_single_exclusion_in_small_mesh_allowed(
    ing: Ingestor, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0, only=(101, 102)))
    ing.ingest_zwave(make_poll(clock.advance(minutes=2), only=(101,)))
    assert state_of(db, 102)["missing_polls"] == 1
    # Exactly half (2 of 4) is not more than half: allowed.
    ing.ingest_zwave(make_poll(clock.advance(minutes=2), only=(101, 102, 103, 104)))
    ing.ingest_zwave(make_poll(clock.advance(minutes=2), only=(101, 102)))
    assert state_of(db, 103)["missing_polls"] == 1
    assert state_of(db, 104)["missing_polls"] == 1


def test_first_poll_with_no_devices_is_accepted(ing: Ingestor, db: sqlite3.Connection):
    """Nothing is in the mesh yet, so an empty list is not a failure (only ghosts stored)."""
    ing.ingest_zwave(make_poll(T0, only=()))
    assert db.execute("SELECT count(*) FROM interface").fetchone()[0] == 0
    assert [r[0] for r in db.execute("SELECT node_id FROM zwave_ghost")] == [9]


# ------------------------------------------------------------------ history


def test_samples_on_change_and_hourly(ing: Ingestor, db: sqlite3.Connection, clock: FixedClock):
    ing.ingest_zwave(make_poll(T0))
    assert sample_count(db) == 10

    # Signal and counters alone are not a change worth a sample, but the state follows them.
    t1 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t1, changes={103: {"rssi_db": -30, "msg_count": 2000}}))
    assert sample_count(db) == 10
    assert state_of(db, 103)["rssi_db"] == -30

    # A route change and a node_state change each write one.
    t2 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t2, changes={101: {"route": (1, 22, 24)}}))
    assert sample_count(db) == 11
    assert json.loads(samples_of(db, 101)[-1]["route"]) == [1, 22, 24]
    assert samples_of(db, 101)[-1]["at"] == iso(t2)
    changed = {101: {"route": (1, 22, 24)}, 102: {"node_state": "FAILED"}}
    t3 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t3, changes=changed))
    assert sample_count(db) == 12
    assert samples_of(db, 102)[-1]["node_state"] == "FAILED"

    # An hour after T0, every interface whose newest sample is that old gets one.
    clock.now = T0.replace(hour=1)
    ing.ingest_zwave(make_poll(clock(), changes=changed))
    assert sample_count(db) == 12 + 8
    assert len(samples_of(db, 101)) == 2 and len(samples_of(db, 102)) == 2
    assert samples_of(db, 103)[-1]["at"] == iso(clock())


# ------------------------------------------------------------------ ghosts and rooms


def test_ghosts_replaced_each_poll(ing: Ingestor, db: sqlite3.Connection, clock: FixedClock):
    def ghosts() -> list[tuple[Any, ...]]:
        return [tuple(r) for r in db.execute("SELECT * FROM zwave_ghost ORDER BY node_id")]

    ing.ingest_zwave(make_poll(T0))
    assert ghosts() == [(9, iso(T0), iso(T0))]
    ghost30 = replace(make_poll(T0).nodes[7], node_id=30)
    assert ghost30.device_id is None
    t1 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t1, extra=(ghost30,)))
    assert ghosts() == [(9, iso(T0), iso(t1)), (30, iso(t1), iso(t1))]
    t2 = clock.advance(minutes=2)
    ing.ingest_zwave(make_poll(t2, ghosts=False))
    assert ghosts() == []


def test_rooms_upserted(ing: Ingestor, db: sqlite3.Connection, clock: FixedClock):
    ing.ingest_zwave(make_poll(T0))
    rows = db.execute("SELECT id, name, place_id, last_seen FROM hubitat_room ORDER BY id")
    assert [tuple(r) for r in rows] == [
        (1, "Room A", None, iso(T0)),
        (2, "Room B", None, iso(T0)),
        (3, "Room C", None, iso(T0)),
        (4, "Room D", None, iso(T0)),
    ]
    with db:
        place_id = db.execute("INSERT INTO place(name) VALUES ('Kitchen')").lastrowid
        db.execute("UPDATE hubitat_room SET place_id = ? WHERE id = 1", (place_id,))
    t1 = clock.advance(minutes=2)
    rooms = (HubitatRoom(1, "Room A2"), HubitatRoom(2, "Room B"), HubitatRoom(5, "Room E"))
    ing.ingest_zwave(make_poll(t1, rooms=rooms))
    rows = db.execute("SELECT id, name, place_id, last_seen FROM hubitat_room ORDER BY id")
    assert [tuple(r) for r in rows] == [
        (1, "Room A2", place_id, iso(t1)),  # the owner's mapping is kept
        (2, "Room B", None, iso(t1)),
        (3, "Room C", None, iso(T0)),  # gone from Hubitat: kept, not refreshed
        (4, "Room D", None, iso(T0)),
        (5, "Room E", None, iso(t1)),
    ]


# ------------------------------------------------------------------ empty rooms list

ROOM_WARNING = "poll lists no Hubitat rooms"


def no_rooms_poll(at: datetime, **kwargs: Any) -> HubitatPoll:
    """A poll whose rooms list is empty, as a restarting hub may answer: devices are good."""
    return replace(make_poll(at, **kwargs), rooms=(), room_of={})


def room_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if ROOM_WARNING in r.getMessage()]


def placed_devices(db: sqlite3.Connection) -> dict[int, int | None]:
    rows = db.execute(
        "SELECT d.id, d.place_id FROM device d JOIN interface i ON i.device_id = d.id"
        " WHERE i.kind = 'zwave' ORDER BY d.id"
    )
    return {int(r[0]): r[1] for r in rows}


def batch_count(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT count(*) FROM batch").fetchone()[0])


def test_empty_rooms_keeps_placement_over_two_polls(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0))
    with db:
        place_id = db.execute("INSERT INTO place(name) VALUES ('Kitchen')").lastrowid
    svc.map_hubitat_room("user", 1, place_id)
    ing.ingest_zwave(make_poll(clock.advance(minutes=2)))
    placed = placed_devices(db)
    assert {d for d, p in placed.items() if p == place_id}, "room 1 should place devices"
    batches = batch_count(db)

    ing.ingest_zwave(no_rooms_poll(clock.advance(minutes=2)))
    assert placed_devices(db) == placed
    ing.ingest_zwave(no_rooms_poll(clock.advance(minutes=2)))  # the second such poll
    assert placed_devices(db) == placed
    assert batch_count(db) == batches  # no History batch for the empty rooms list


def test_empty_rooms_keeps_room_hint(ing: Ingestor, db: sqlite3.Connection, clock: FixedClock):
    ing.ingest_zwave(make_poll(T0))
    assert json.loads(iface_of(db, 101)["hints"])["hubitat_room_id"] == "1"
    ing.ingest_zwave(no_rooms_poll(clock.advance(minutes=2)))
    hints = json.loads(iface_of(db, 101)["hints"])
    assert hints == {"hubitat_name": "Light 1", "hubitat_room_id": "1"}


def test_empty_rooms_still_ingests_state_samples_and_presence(
    ing: Ingestor, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0))
    t1 = clock.advance(minutes=2)
    route = (1, 22, 24)
    ing.ingest_zwave(
        no_rooms_poll(t1, changes={101: {"route": route}, 102: {"node_state": "FAILED"}})
    )
    assert json.loads(state_of(db, 101)["route"]) == list(route)
    assert samples_of(db, 101)[-1]["at"] == iso(t1)
    assert state_of(db, 102)["node_state"] == "FAILED"
    assert device_of(db, 101)["last_seen"] == iso(t1)
    assert device_of(db, 102)["last_seen"] == iso(T0)  # not healthy: presence not bumped


def test_poll_with_rooms_after_empty_applies_a_changed_room(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0))
    with db:
        place_a = db.execute("INSERT INTO place(name) VALUES ('Kitchen')").lastrowid
        place_b = db.execute("INSERT INTO place(name) VALUES ('Den')").lastrowid
    svc.map_hubitat_room("user", 1, place_a)
    svc.map_hubitat_room("user", 2, place_b)
    ing.ingest_zwave(make_poll(clock.advance(minutes=2)))
    ing.ingest_zwave(no_rooms_poll(clock.advance(minutes=2)))
    t3 = clock.advance(minutes=2)
    base = make_poll(t3)
    ing.ingest_zwave(replace(base, room_of={**base.room_of, 101: 2}))
    assert placed_devices(db)[device_of(db, 101)["id"]] == place_b
    assert json.loads(iface_of(db, 101)["hints"])["hubitat_room_id"] == "2"


def test_device_missing_from_nonempty_rooms_is_unplaced(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0))
    with db:
        place_id = db.execute("INSERT INTO place(name) VALUES ('Kitchen')").lastrowid
    svc.map_hubitat_room("user", 1, place_id)
    ing.ingest_zwave(make_poll(clock.advance(minutes=2)))
    assert placed_devices(db)[device_of(db, 101)["id"]] == place_id
    t2 = clock.advance(minutes=2)
    base = make_poll(t2)  # rooms still listed, but device 101 is in none of them
    ing.ingest_zwave(replace(base, room_of={k: v for k, v in base.room_of.items() if k != 101}))
    assert placed_devices(db)[device_of(db, 101)["id"]] is None
    assert json.loads(iface_of(db, 101)["hints"]).get("hubitat_room_id") is None


def test_first_poll_with_no_rooms_is_accepted(
    ing: Ingestor, db: sqlite3.Connection, caplog: pytest.LogCaptureFixture
):
    result = ing.ingest_zwave(no_rooms_poll(T0))
    assert result.created == 10
    assert db.execute("SELECT count(*) FROM hubitat_room").fetchone()[0] == 0
    assert room_warnings(caplog) == []  # nothing stored yet, so nothing is missing


def test_empty_rooms_warns_once_and_again_after_rooms_return(
    ing: Ingestor, clock: FixedClock, caplog: pytest.LogCaptureFixture
):
    ing.ingest_zwave(make_poll(T0))
    caplog.set_level("WARNING")
    for _ in range(3):
        ing.ingest_zwave(no_rooms_poll(clock.advance(minutes=2)))
    warnings = room_warnings(caplog)
    assert len(warnings) == 1
    assert "Room" not in warnings[0] and "Light" not in warnings[0]

    ing.ingest_zwave(make_poll(clock.advance(minutes=2)))  # rooms come back
    ing.ingest_zwave(no_rooms_poll(clock.advance(minutes=2)))  # a later outage
    ing.ingest_zwave(no_rooms_poll(clock.advance(minutes=2)))
    assert len(room_warnings(caplog)) == 2


# ------------------------------------------------------------------ transaction


def test_ingest_zwave_publishes_after_commit(
    ing: Ingestor, bus: EventBus, db: sqlite3.Connection, clock: FixedClock
):
    ing.ingest_zwave(make_poll(T0, only=ALL_IDS[:-1]))
    seen = []

    def handler(ev: Any) -> None:
        count = db.execute("SELECT count(*) FROM interface WHERE kind = 'zwave'").fetchone()[0]
        seen.append((db.in_transaction, count))

    bus.subscribe(EVENT_FIRST_SEEN, handler)
    ing.ingest_zwave(make_poll(clock.advance(minutes=2)))
    assert seen == [(False, 10)]


def test_ingest_zwave_rolls_back_on_error(
    ing: Ingestor, bus: EventBus, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
):
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(zwave, "apply_placement", boom)
    with pytest.raises(RuntimeError):
        ing.ingest_zwave(make_poll(T0))
    assert not db.in_transaction
    assert db.execute("SELECT count(*) FROM device").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM batch").fetchone()[0] == 0
    assert bus.recorded == []
