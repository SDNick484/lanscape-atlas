"""Hubitat room mapping, collector placement, and the Z-Wave replace claim (Phase 5 Task 6)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import T0, FixedClock, dump_state
from helpers.plan import save_square_room
from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.events import EVENT_CHANGE_APPLIED, EventBus
from lanscape_atlas.ingest import Ingestor, zwave
from lanscape_atlas.service import Placement, Service, StaleWrite, UndoConflict, queries
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

FIX = Path(__file__).parent / "fixtures"
DETAILS: dict[str, Any] = json.loads((FIX / "hubitat_zwave_details.json").read_text())
ROOMS: dict[str, Any] = json.loads((FIX / "hubitat_rooms.json").read_text())
# The fixture's Hubitat rooms: 1 "Room A" (101 to 103), 2 "Room B" (104, 105),
# 3 "Room C" (106 to 108), 4 "Room D" (109). Device 110 has no room.
ROOM_A, ROOM_B = 1, 2
# The Hubitat id a re-included replacement for device 101 gets.
NEW_ID = 111


def make_poll(
    at: datetime,
    *,
    room_of: dict[int, int] | None = None,
    without: tuple[int, ...] = (),
    replacement: bool = False,
) -> HubitatPoll:
    """The fixture poll at ``at``. ``room_of`` overrides single devices' rooms, ``without``
    drops Hubitat device ids, and ``replacement`` adds device ``NEW_ID``, named like 101."""
    nodes = [n for n in parse_details(DETAILS) if n.device_id not in without]
    if replacement:
        base = next(n for n in parse_details(DETAILS) if n.device_id == 101)
        nodes.append(replace(base, node_id=12, device_id=NEW_ID))
    rooms, base_room_of, driver_of = parse_rooms(ROOMS)
    rooms_now = dict(base_room_of)
    rooms_now.update(room_of or {})
    return HubitatPoll(at, tuple(nodes), rooms, rooms_now, driver_of)


def poll(ing: Ingestor, clock: FixedClock, **kw: Any) -> None:
    ing.ingest_zwave(make_poll(clock.advance(minutes=2), **kw))


def atlas_id(db: sqlite3.Connection, hubitat_id: int) -> int:
    row = db.execute(
        "SELECT device_id FROM interface WHERE kind = 'zwave' AND address = ?",
        (zwave.address(hubitat_id),),
    ).fetchone()
    assert row is not None
    return int(row[0])


def iface_id(db: sqlite3.Connection, hubitat_id: int) -> int:
    row = db.execute(
        "SELECT id FROM interface WHERE kind = 'zwave' AND address = ?",
        (zwave.address(hubitat_id),),
    ).fetchone()
    return int(row[0])


def placement(db: sqlite3.Connection, device_id: int) -> tuple[Any, ...]:
    row = db.execute(
        "SELECT place_id, pos_x, pos_y, roaming FROM device WHERE id = ?", (device_id,)
    ).fetchone()
    return tuple(row)


def place_of(db: sqlite3.Connection, hubitat_id: int) -> int | None:
    value = placement(db, atlas_id(db, hubitat_id))[0]
    return None if value is None else int(value)


def source(db: sqlite3.Connection, entity: str, entity_id: int, field: str) -> str | None:
    row = db.execute(
        "SELECT actor FROM field_source WHERE entity = ? AND entity_id = ? AND field = ?",
        (entity, entity_id, field),
    ).fetchone()
    return None if row is None else str(row[0])


def mapped(db: sqlite3.Connection, room_id: int) -> int | None:
    row = db.execute("SELECT place_id FROM hubitat_room WHERE id = ?", (room_id,)).fetchone()
    return None if row[0] is None else int(row[0])


def without_log(state: dict[str, Any]) -> dict[str, Any]:
    """``dump_state`` without the change log, which an undo appends to."""
    return {k: v for k, v in state.items() if k not in ("batch", "change")}


def batch_count(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT count(*) FROM batch").fetchone()[0])


@pytest.fixture
def rooms(ing: Ingestor, svc: Service) -> tuple[int, int]:
    """After a first poll: Atlas places "Room A" and "Room B" (drawn), none mapped yet."""
    ing.ingest_zwave(make_poll(T0))
    return save_square_room(svc, "Room A"), save_square_room(svc, "Room B")


# ------------------------------------------------------------------ mapping


def test_map_room_and_undo(svc: Service, db: sqlite3.Connection, events: EventBus, rooms):
    place_a, _ = rooms
    events.recorded.clear()
    b = svc.map_hubitat_room("user", ROOM_A, place_a)
    assert b > 0
    assert mapped(db, ROOM_A) == place_a
    assert source(db, "hubitat_room", ROOM_A, "place_id") == "user"
    row = db.execute("SELECT * FROM change WHERE batch_id = ?", (b,)).fetchall()
    assert [(r["entity"], r["entity_id"], r["field"]) for r in row] == [
        ("hubitat_room", ROOM_A, "place_id")
    ]
    assert (json.loads(row[0]["old_value"]), json.loads(row[0]["new_value"])) == (None, place_a)
    assert [(e.name, e.payload) for e in events.recorded] == [
        (EVENT_CHANGE_APPLIED, {"batch_id": b, "actor": "user"})
    ]
    undo = svc.undo("user", b)
    assert mapped(db, ROOM_A) is None
    assert source(db, "hubitat_room", ROOM_A, "place_id") is None
    svc.undo("user", undo)
    assert mapped(db, ROOM_A) == place_a
    assert source(db, "hubitat_room", ROOM_A, "place_id") == "user"


def test_map_unchanged_returns_0(svc: Service, db: sqlite3.Connection, events: EventBus, rooms):
    place_a, _ = rooms
    assert svc.map_hubitat_room("claude", ROOM_A, None) == 0
    svc.map_hubitat_room("claude", ROOM_A, place_a)
    batches = batch_count(db)
    events.recorded.clear()
    assert svc.map_hubitat_room("user", ROOM_A, place_a) == 0
    assert batch_count(db) == batches
    assert events.recorded == []
    assert svc.map_hubitat_room("user", ROOM_A, None) > 0
    assert mapped(db, ROOM_A) is None


def test_map_unknown_room_or_place_404(svc: Service, db: sqlite3.Connection, rooms):
    place_a, _ = rooms
    before = dump_state(db)
    with pytest.raises(NotFound, match="no Hubitat room with id 99"):
        svc.map_hubitat_room("user", 99, place_a)
    with pytest.raises(NotFound, match="no place with id 999"):
        svc.map_hubitat_room("user", ROOM_A, 999)
    with pytest.raises(Invalid):
        svc.map_hubitat_room("collector:hubitat", ROOM_A, place_a)
    with pytest.raises(Invalid):
        svc.map_hubitat_room("user", ROOM_A, "Room A")  # type: ignore[arg-type]
    with pytest.raises(Invalid):
        svc.map_hubitat_room("user", True, place_a)  # type: ignore[arg-type]
    assert dump_state(db) == before
    assert not db.in_transaction


def test_undo_place_creation_conflicts_with_mapping(svc: Service, db: sqlite3.Connection, rooms):
    """A mapping refers to the place, as a device in it does: undoing its creation waits."""
    place_a, _ = rooms
    created = int(
        db.execute(
            "SELECT batch_id FROM change WHERE entity = 'place' AND entity_id = ?"
            " AND field = 'name' AND old_value = 'null'",
            (place_a,),
        ).fetchone()[0]
    )
    m = svc.map_hubitat_room("user", ROOM_A, place_a)
    with pytest.raises(UndoConflict) as ei:
        svc.undo("user", created)
    assert m in ei.value.conflicting
    svc.undo("user", m)
    svc.undo("user", created)
    assert db.execute("SELECT 1 FROM place WHERE id = ?", (place_a,)).fetchone() is None


def test_undo_mapping_onto_deleted_place_conflicts(svc: Service, db: sqlite3.Connection, rooms):
    place_a, place_b = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    b = svc.map_hubitat_room("user", ROOM_A, place_b)
    with db:  # deleted outside the change log
        db.execute("DELETE FROM place WHERE id = ?", (place_a,))
    with pytest.raises(UndoConflict, match="no longer exists"):
        svc.undo("user", b)
    assert mapped(db, ROOM_A) == place_b


# ------------------------------------------------------------------ placement


def test_collector_places_in_mapped_room_without_point(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    place_a, _ = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    poll(ing, clock)
    for hubitat_id in (101, 102, 103):
        dev = atlas_id(db, hubitat_id)
        assert placement(db, dev) == (place_a, None, None, 0)
        assert source(db, "device", dev, "place_id") == "collector:hubitat"
        assert svc.collector_owns_placement(dev)
    for hubitat_id in (104, 109, 110):
        assert place_of(db, hubitat_id) is None
    fields = {
        r[0]
        for r in db.execute(
            "SELECT DISTINCT c.field FROM change c JOIN batch b ON b.id = c.batch_id"
            " WHERE b.actor = 'collector:hubitat' AND c.entity = 'device'"
        )
    }
    assert fields == {"name", "type", "place_id"}  # never pos_x, pos_y or roaming


def test_unmapped_room_stays_unplaced(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    place_a, _ = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    poll(ing, clock)
    poll(ing, clock)
    for hubitat_id in (104, 105, 106, 109, 110):  # Rooms B to D unmapped; 110 has no room
        dev = atlas_id(db, hubitat_id)
        assert placement(db, dev) == (None, None, None, 0)
        assert source(db, "device", dev, "place_id") is None


def test_device_follows_changed_and_undone_mapping(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    place_a, place_b = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    poll(ing, clock)
    assert place_of(db, 101) == place_a
    changed = svc.map_hubitat_room("user", ROOM_A, place_b)
    poll(ing, clock)
    assert place_of(db, 101) == place_b
    svc.undo("user", changed)
    poll(ing, clock)
    assert place_of(db, 101) == place_a
    # A room change in Hubitat moves it too.
    svc.map_hubitat_room("user", ROOM_B, place_b)
    poll(ing, clock, room_of={101: ROOM_B})
    assert (place_of(db, 101), place_of(db, 102)) == (place_b, place_a)
    # A cleared mapping unplaces its devices.
    svc.map_hubitat_room("user", ROOM_A, None)
    poll(ing, clock, room_of={101: ROOM_B})
    assert (place_of(db, 101), place_of(db, 102)) == (place_b, None)


def test_person_room_stops_collector(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    place_a, place_b = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    poll(ing, clock)
    dev = atlas_id(db, 101)
    svc.set_place("user", dev, "Room B")
    assert not svc.collector_owns_placement(dev)
    assert svc.collector_owns_placement(atlas_id(db, 102))
    svc.map_hubitat_room("user", ROOM_A, None)
    poll(ing, clock, room_of={101: 3})
    assert place_of(db, 101) == place_b
    assert place_of(db, 102) is None


def test_drag_alone_stops_collector(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    """A drag inside the collector's room writes only the point, and that is enough."""
    place_a, place_b = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    poll(ing, clock)
    dev = atlas_id(db, 101)
    seen = queries.last_placement_batch(db, dev)
    svc.place_devices("user", [Placement(dev, place_a, 0.3, 0.25)], based_on={dev: seen})
    assert source(db, "device", dev, "place_id") == "collector:hubitat"
    assert not svc.collector_owns_placement(dev)
    svc.map_hubitat_room("user", ROOM_A, place_b)
    poll(ing, clock)
    assert placement(db, dev) == (place_a, 0.3, 0.25, 0)
    assert place_of(db, 102) == place_b


def test_roaming_alone_stops_collector(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    place_a, place_b = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    poll(ing, clock)
    dev = atlas_id(db, 101)
    seen = queries.last_placement_batch(db, dev)
    svc.place_devices("claude", [Placement(dev, place_a, None, None, True)], based_on={dev: seen})
    assert not svc.collector_owns_placement(dev)
    svc.map_hubitat_room("user", ROOM_A, place_b)
    poll(ing, clock)
    assert placement(db, dev) == (place_a, None, None, 1)


def test_deleted_place_unplaces_collector_devices(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    """Review Focus 4. No Service write deletes a place something refers to, so the place
    goes outside the change log here; the schema's ON DELETE SET NULL clears both refs."""
    place_a, place_b = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    poll(ing, clock)
    assert place_of(db, 101) == place_a
    with db:
        db.execute("DELETE FROM place WHERE id = ?", (place_a,))
    assert mapped(db, ROOM_A) is None
    poll(ing, clock)  # no error
    for hubitat_id in (101, 102, 103):
        dev = atlas_id(db, hubitat_id)
        assert placement(db, dev) == (None, None, None, 0)
        assert svc.collector_owns_placement(dev)
    # Mapping the room again places them again.
    svc.map_hubitat_room("user", ROOM_A, place_b)
    poll(ing, clock)
    assert {place_of(db, h) for h in (101, 102, 103)} == {place_b}


def test_collector_placement_in_history_and_undoable(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    place_a, _ = rooms
    svc.map_hubitat_room("user", ROOM_A, place_a)
    dev = atlas_id(db, 101)
    seen = queries.last_placement_batch(db, dev)
    poll(ing, clock)
    placed = queries.last_placement_batch(db, dev)
    assert placed > seen
    actor = db.execute("SELECT actor FROM batch WHERE id = ?", (placed,)).fetchone()[0]
    assert actor == "collector:hubitat"
    changes = db.execute(
        "SELECT entity_id, old_value, new_value FROM change WHERE batch_id = ?"
        " AND field = 'place_id' ORDER BY entity_id",
        (placed,),
    ).fetchall()
    assert {(r[0], json.loads(r[1]), json.loads(r[2])) for r in changes} == {
        (atlas_id(db, h), None, place_a) for h in (101, 102, 103)
    }
    # A floor plan opened before the poll sees the collector's write.
    with pytest.raises(StaleWrite):
        svc.place_devices("user", [Placement(dev, place_a, 0.3, 0.25)], based_on={dev: seen})
    svc.undo("user", placed)
    assert placement(db, dev) == (None, None, None, 0)
    assert source(db, "device", dev, "place_id") is None


# ------------------------------------------------------------------ replace


def _exclude_101(ing: Ingestor, clock: FixedClock, **kw: Any) -> None:
    """Two polls without 101 (it leaves the mesh), then one with its replacement."""
    poll(ing, clock, without=(101,), **kw)
    poll(ing, clock, without=(101,), **kw)
    poll(ing, clock, without=(101,), replacement=True, **kw)


def test_replace_claim_moves_interface_and_merges(
    ing: Ingestor, svc: Service, db: sqlite3.Connection, clock: FixedClock, rooms
):
    place_a, _ = rooms
    old = atlas_id(db, 101)
    svc.update_device(
        "user", old, {"name": "Hall light", "notes": "left of the door", "notify_presence": True}
    )
    svc.place_devices("user", [Placement(old, place_a, 0.3, 0.25)], based_on={})
    _exclude_101(ing, clock)
    state = db.execute(
        "SELECT in_mesh FROM zwave_state WHERE interface_id = ?", (iface_id(db, 101),)
    ).fetchone()
    assert state[0] == 0
    new = atlas_id(db, NEW_ID)
    assert new != old
    kept = dict(db.execute("SELECT * FROM device WHERE id = ?", (old,)).fetchone())
    before = dump_state(db)

    b = svc.claim_interface("user", iface_id(db, NEW_ID), old)
    assert atlas_id(db, NEW_ID) == old
    assert db.execute("SELECT 1 FROM device WHERE id = ?", (new,)).fetchone() is None
    after = dict(db.execute("SELECT * FROM device WHERE id = ?", (old,)).fetchone())
    for field in ("id", "name", "notes", "place_id", "pos_x", "pos_y", "notify_presence"):
        assert after[field] == kept[field], field
    ifaces = db.execute(
        "SELECT address FROM interface WHERE device_id = ? AND kind = 'zwave' ORDER BY id",
        (old,),
    ).fetchall()
    assert [r[0] for r in ifaces] == ["hubitat:101", f"hubitat:{NEW_ID}"]
    # Each node keeps its own history.
    assert (
        db.execute(
            "SELECT count(DISTINCT interface_id) FROM zwave_sample WHERE interface_id IN (?, ?)",
            (iface_id(db, 101), iface_id(db, NEW_ID)),
        ).fetchone()[0]
        == 2
    )

    undo = svc.undo("user", b)
    assert without_log(dump_state(db)) == without_log(before)
    svc.undo("user", undo)
    assert atlas_id(db, NEW_ID) == old
    # The next poll leaves the person's name and placement alone.
    poll(ing, clock, without=(101,), replacement=True)
    final = dict(db.execute("SELECT * FROM device WHERE id = ?", (old,)).fetchone())
    assert (final["name"], final["place_id"], final["pos_x"]) == ("Hall light", place_a, 0.3)


@pytest.mark.parametrize("old_room_by", ["user", "collector"])
def test_replace_with_differing_collector_room(
    ing: Ingestor,
    svc: Service,
    db: sqlite3.Connection,
    clock: FixedClock,
    rooms,
    old_room_by: str,
):
    """Review Focus 5: the replacement landed in another room; the old device's wins."""
    place_a, place_b = rooms
    old = atlas_id(db, 101)
    svc.map_hubitat_room("user", ROOM_A, place_a)
    svc.map_hubitat_room("user", ROOM_B, place_b)
    if old_room_by == "user":
        svc.update_device("user", old, {"name": "Hall light", "notes": "left of the door"})
        svc.place_devices("user", [Placement(old, place_a, 0.3, 0.25)], based_on={})
        expected = (place_a, 0.3, 0.25, 0)
    else:
        poll(ing, clock)
        expected = (place_a, None, None, 0)
    assert placement(db, old) == expected
    _exclude_101(ing, clock, room_of={NEW_ID: ROOM_B})
    new = atlas_id(db, NEW_ID)
    assert placement(db, new) == (place_b, None, None, 0)
    assert source(db, "device", new, "place_id") == "collector:hubitat"
    kept = dict(db.execute("SELECT * FROM device WHERE id = ?", (old,)).fetchone())
    before = dump_state(db)

    b = svc.claim_interface("user", iface_id(db, NEW_ID), old)
    after = dict(db.execute("SELECT * FROM device WHERE id = ?", (old,)).fetchone())
    for field in ("name", "notes", "place_id", "pos_x", "pos_y", "roaming"):
        assert after[field] == kept[field], field
    assert placement(db, old) == expected
    assert db.execute("SELECT 1 FROM device WHERE id = ?", (new,)).fetchone() is None
    svc.undo("user", b)
    assert without_log(dump_state(db)) == without_log(before)
