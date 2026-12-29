"""Z-Wave ingest: a Hubitat poll becomes devices, state, history, ghosts and rooms (spec §4.3, §5).

``apply_poll`` is called by ``Ingestor.ingest_zwave`` inside its write transaction, under
``Service.lock``. It writes nothing when the poll cannot be trusted (``PollRejected``), and
returns the ``device.first_seen`` events for the caller to publish after the commit.

A Z-Wave device is an ``interface`` row (``kind 'zwave'``, ``address 'hubitat:<deviceId>'``).
The interface's ``last_seen`` (and so presence) moves only for a node whose ``node_state`` is
exactly ``OK``. ``zwave_state`` keeps the latest values, ``zwave_sample`` their history, and
``zwave_ghost`` the nodes with no Hubitat device behind them. Device ``name`` and ``type`` go
through ``Service.record_collector_field`` in one ``collector:hubitat`` batch per poll, so a
value a person set is never overwritten. ``place_id`` goes the same way, from the owner's
Hubitat room mapping, until a person touches the device's placement (``apply_placement``).
Nothing here writes ``pos_x``, ``pos_y`` or ``roaming``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta

from lanscape_atlas.clock import iso
from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.events import EVENT_FIRST_SEEN, Event
from lanscape_atlas.service import Service
from lanscape_atlas.service.core import TEXT_LIMITS
from lanscape_atlas.zwave.parse import HubitatPoll, ZwaveNode

COLLECTOR = "hubitat"
ACTOR = f"collector:{COLLECTOR}"
# A node is healthy only when Hubitat says exactly this. Any other value, including one this
# code has never seen, counts as not OK: no presence bump, and the raw value is kept.
OK_STATE = "OK"
# Successful polls in a row without a device id before it has left the mesh (spec §4.3).
LEAVE_AFTER_MISSES = 2
# With nothing else changed, at most one zwave_sample row per interface this often.
SAMPLE_EVERY = timedelta(hours=1)
# Hubitat's Z-Wave type to an Atlas device type. Anything else sets no type.
TYPE_OF_ZWAVE = {
    "POWER_SWITCH_BINARY": "switch",
    "POWER_SWITCH_MULTILEVEL": "dimmer",
}

_STATE_COLUMNS = (
    "node_id",
    "route",
    "speed",
    "rssi_db",
    "per",
    "neighbors",
    "route_changes",
    "msg_count",
    "node_state",
    "last_heard",
)


class PollRejected(CollectorError):
    """The poll answered but looks like a hub restarting; nothing was written.

    The message gives counts only, never device names.
    """


@dataclass
class ZwaveApplied:
    created: set[int] = field(default_factory=set)  # device ids created by this poll
    updated: set[int] = field(default_factory=set)  # existing device ids present in the poll
    events: list[Event] = field(default_factory=list)
    # True when the poll's rooms list was empty although rooms are known: the room information
    # is treated as missing, so placement and the room hints were left as they were.
    rooms_missing: bool = False


def address(device_id: int) -> str:
    """The interface address of Hubitat device ``device_id``."""
    return f"hubitat:{device_id}"


def apply_poll(conn: sqlite3.Connection, service: Service, poll: HubitatPoll) -> ZwaveApplied:
    """Write one successful poll. Caller holds ``service.lock`` and owns the transaction.

    Raises ``PollRejected`` before any write when the poll lists no device while some are in
    the mesh, or when at least two, and more than half, of the devices in the mesh are
    missing from it.
    """
    devices = _devices(poll)
    wanted = {address(device_id) for device_id in devices}
    in_mesh = [
        str(r[0])
        for r in conn.execute(
            "SELECT i.address FROM zwave_state s JOIN interface i ON i.id = s.interface_id"
            " WHERE s.in_mesh = 1"
        )
    ]
    _check_trusted(len(devices), len(in_mesh), sum(1 for a in in_mesh if a not in wanted))

    at = iso(poll.polled_at)
    applied = ZwaveApplied()
    baseline = conn.execute("SELECT 1 FROM interface WHERE kind = 'zwave' LIMIT 1").fetchone()
    announce = baseline is not None
    rooms_missing = _rooms_missing(conn, poll)
    applied.rooms_missing = rooms_missing
    batch_id = service.begin_batch(ACTOR)

    for device_id, node in devices.items():
        iface_id, atlas_id = _upsert_interface(
            conn, applied, poll, device_id, node, at, announce, rooms_missing
        )
        _write_state(conn, iface_id, node, poll, at)
        _write_fields(service, batch_id, atlas_id, node)

    _mark_missing(conn, wanted, poll, at)
    _replace_ghosts(conn, poll, at)
    _upsert_rooms(conn, poll, at)
    if not rooms_missing:
        apply_placement(conn, service, batch_id, poll)

    if conn.execute("SELECT 1 FROM change WHERE batch_id = ? LIMIT 1", (batch_id,)).fetchone():
        return applied
    conn.execute("DELETE FROM batch WHERE id = ?", (batch_id,))
    return applied


def apply_placement(
    conn: sqlite3.Connection, service: Service, batch_id: int, poll: HubitatPoll
) -> None:
    """Place each collector-owned Z-Wave device in its Hubitat room's mapped place (spec §5.3).

    Runs after this poll's state is written. Only devices with an interface in this poll
    (``in_mesh = 1`` and ``missing_polls = 0``) move: a device missed once, or one that has
    left the mesh, stays where it is. The target is ``hubitat_room.place_id`` for the
    device's room in this poll, or None (unplaced) when the room has no mapping or the
    device has no room. It is written as ``place_id`` through ``record_collector_field``,
    with no point, and only while ``Service.collector_owns_placement``. A device that has a
    point or is roaming is left alone too: nothing here writes ``pos_x``, ``pos_y`` or
    ``roaming``, so moving it would strand its point in another room. When a device has
    more than one interface in the poll (it should not), the newest interface decides.

    ``apply_poll`` skips this call when the poll's rooms list is empty while ``hubitat_room``
    has rows (a hub that is restarting may answer that way). Devices then keep their place.
    The accepted consequence: if the owner deletes every room in Hubitat, the devices keep
    their last place in Atlas, and they move again only after a poll lists rooms.
    """
    hubitat_of = {address(device_id): device_id for device_id in _devices(poll)}
    room_of: dict[int, int | None] = {}
    for row in conn.execute(
        "SELECT i.device_id, i.address FROM interface i"
        " JOIN zwave_state s ON s.interface_id = i.id"
        " WHERE i.kind = 'zwave' AND s.in_mesh = 1 AND s.missing_polls = 0 ORDER BY i.id"
    ):
        hubitat_id = hubitat_of.get(str(row["address"]))
        if hubitat_id is not None:
            room_of[int(row["device_id"])] = poll.room_of.get(hubitat_id)
    place_of = {int(r[0]): r[1] for r in conn.execute("SELECT id, place_id FROM hubitat_room")}
    for atlas_id, room in room_of.items():
        if not service.collector_owns_placement(atlas_id):
            continue
        dev = conn.execute(
            "SELECT pos_x, pos_y, roaming FROM device WHERE id = ?", (atlas_id,)
        ).fetchone()
        if dev["pos_x"] is not None or dev["pos_y"] is not None or dev["roaming"]:
            continue
        target = None if room is None else place_of.get(room)
        service.record_collector_field(batch_id, atlas_id, "place_id", target, COLLECTOR)


# ---------------------------------------------------------------------- rejection


def _rooms_missing(conn: sqlite3.Connection, poll: HubitatPoll) -> bool:
    """True when the poll lists no rooms but Atlas already knows some (see ``apply_poll``)."""
    if poll.rooms:
        return False
    return conn.execute("SELECT 1 FROM hubitat_room LIMIT 1").fetchone() is not None


def _devices(poll: HubitatPoll) -> dict[int, ZwaveNode]:
    """The poll's nodes that have a Hubitat device, by device id (the first entry wins)."""
    out: dict[int, ZwaveNode] = {}
    for node in poll.nodes:
        if node.device_id is not None and node.device_id not in out:
            out[node.device_id] = node
    return out


def _check_trusted(listed: int, in_mesh: int, missing: int) -> None:
    if in_mesh and not listed:
        raise PollRejected(
            f"hubitat: the poll lists no Z-Wave devices but {in_mesh} are in the mesh"
            " (is the hub restarting?); poll ignored"
        )
    if missing >= 2 and 2 * missing > in_mesh:
        raise PollRejected(
            f"hubitat: {missing} of {in_mesh} Z-Wave devices in the mesh are missing from the"
            " poll (is the hub restarting?); poll ignored"
        )


# ---------------------------------------------------------------------- devices


def _upsert_interface(
    conn: sqlite3.Connection,
    applied: ZwaveApplied,
    poll: HubitatPoll,
    device_id: int,
    node: ZwaveNode,
    at: str,
    announce: bool,
    rooms_missing: bool,
) -> tuple[int, int]:
    """Create or refresh the interface for ``device_id``; returns (interface id, device id).

    While ``rooms_missing``, the stored ``hubitat_room_id`` hint is kept instead of the poll's.
    """
    addr = address(device_id)
    vendor = poll.driver_of.get(device_id)
    healthy = node.node_state == OK_STATE
    row = conn.execute(
        "SELECT id, device_id, hints FROM interface WHERE kind = 'zwave' AND address = ?",
        (addr,),
    ).fetchone()
    room_id = poll.room_of.get(device_id)
    if rooms_missing and row is not None:
        room_id = _stored_room_id(row["hints"])
    hints = _hints(node, room_id)
    if row is None:
        # Creation is the first sighting, so both rows start at the poll time whatever the
        # node's state; from then on only a healthy node moves last_seen.
        dev = conn.execute(
            "INSERT INTO device(trust, first_seen, last_seen) VALUES ('new', ?, ?)", (at, at)
        )
        assert dev.lastrowid is not None
        atlas_id = dev.lastrowid
        iface = conn.execute(
            "INSERT INTO interface(device_id, kind, address, is_random, vendor, hints,"
            " first_seen, last_seen) VALUES (?, 'zwave', ?, 0, ?, ?, ?, ?)",
            (atlas_id, addr, vendor, hints, at, at),
        )
        assert iface.lastrowid is not None
        applied.created.add(atlas_id)
        if announce:
            applied.events.append(
                Event(EVENT_FIRST_SEEN, {"device_id": atlas_id, "mac": None, "is_random": False})
            )
        return iface.lastrowid, atlas_id
    iface_id, atlas_id = int(row["id"]), int(row["device_id"])
    applied.updated.add(atlas_id)
    # The driver name is kept when the rooms list stops giving one.
    conn.execute(
        "UPDATE interface SET hints = ?, vendor = coalesce(?, vendor) WHERE id = ?",
        (hints, vendor, iface_id),
    )
    if healthy:
        for table, row_id in (("interface", iface_id), ("device", atlas_id)):
            conn.execute(
                f"UPDATE {table} SET last_seen = ? WHERE id = ? AND last_seen < ?",
                (at, row_id, at),
            )
    return iface_id, atlas_id


def _stored_room_id(hints: str | None) -> int | None:
    """The ``hubitat_room_id`` hint of a stored interface, or None when it has none."""
    value = json.loads(hints or "{}").get("hubitat_room_id")
    return int(value) if value is not None else None


def _hints(node: ZwaveNode, room_id: int | None) -> str:
    hints: dict[str, str] = {}
    if node.name is not None:
        hints["hubitat_name"] = node.name
    if room_id is not None:
        hints["hubitat_room_id"] = str(room_id)
    return json.dumps(hints, sort_keys=True)


def _write_fields(service: Service, batch_id: int, atlas_id: int, node: ZwaveNode) -> None:
    """Name and type from Hubitat, as collector values a person's own value always beats."""
    if node.name is not None:
        name = node.name[: TEXT_LIMITS["name"]].strip()
        if name:
            service.record_collector_field(batch_id, atlas_id, "name", name, COLLECTOR)
    device_type = TYPE_OF_ZWAVE.get(node.zwave_type or "")
    if device_type is not None:
        service.record_collector_field(batch_id, atlas_id, "type", device_type, COLLECTOR)


# ---------------------------------------------------------------------- state and history


def _values(node: ZwaveNode) -> dict[str, object]:
    return {
        "node_id": node.node_id,
        "route": json.dumps(list(node.route)) if node.route else None,
        "speed": node.speed,
        "rssi_db": node.rssi_db,
        "per": node.per,
        "neighbors": node.neighbors,
        "route_changes": node.route_changes,
        "msg_count": node.msg_count,
        "node_state": node.node_state,
        "last_heard": iso(node.last_heard) if node.last_heard is not None else None,
    }


def _write_state(
    conn: sqlite3.Connection, iface_id: int, node: ZwaveNode, poll: HubitatPoll, at: str
) -> None:
    values = _values(node)
    prev = conn.execute(
        "SELECT route, node_state, in_mesh FROM zwave_state WHERE interface_id = ?", (iface_id,)
    ).fetchone()
    conn.execute(
        "INSERT INTO zwave_state(interface_id, node_id, route, speed, rssi_db, per, neighbors,"
        " route_changes, msg_count, node_state, last_heard, zwave_type, security, polled_at,"
        " missing_polls, in_mesh)"
        " VALUES (:iface, :node_id, :route, :speed, :rssi_db, :per, :neighbors, :route_changes,"
        " :msg_count, :node_state, :last_heard, :zwave_type, :security, :at, 0, 1)"
        " ON CONFLICT(interface_id) DO UPDATE SET node_id = excluded.node_id,"
        " route = excluded.route, speed = excluded.speed, rssi_db = excluded.rssi_db,"
        " per = excluded.per, neighbors = excluded.neighbors,"
        " route_changes = excluded.route_changes, msg_count = excluded.msg_count,"
        " node_state = excluded.node_state, last_heard = excluded.last_heard,"
        " zwave_type = excluded.zwave_type, security = excluded.security,"
        " polled_at = excluded.polled_at, missing_polls = 0, in_mesh = 1",
        {
            **values,
            "iface": iface_id,
            "zwave_type": node.zwave_type,
            "security": node.security,
            "at": at,
        },
    )
    changed = (
        prev is None
        or prev["route"] != values["route"]
        or prev["node_state"] != values["node_state"]
        or prev["in_mesh"] != 1
    )
    if changed or _sample_due(conn, iface_id, poll):
        _insert_sample(conn, iface_id, at, values, in_mesh=1)


def _sample_due(conn: sqlite3.Connection, iface_id: int, poll: HubitatPoll) -> bool:
    newest = conn.execute(
        "SELECT max(at) FROM zwave_sample WHERE interface_id = ?", (iface_id,)
    ).fetchone()[0]
    return newest is None or str(newest) <= iso(poll.polled_at - SAMPLE_EVERY)


def _insert_sample(
    conn: sqlite3.Connection, iface_id: int, at: str, values: dict[str, object], *, in_mesh: int
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO zwave_sample(interface_id, at, node_id, route, speed, rssi_db,"
        " per, neighbors, route_changes, msg_count, node_state, last_heard, in_mesh)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (iface_id, at, *(values[c] for c in _STATE_COLUMNS), in_mesh),
    )


def _mark_missing(conn: sqlite3.Connection, wanted: set[str], poll: HubitatPoll, at: str) -> None:
    """Count a miss for every Z-Wave interface the poll lacks; at two it leaves the mesh."""
    rows = conn.execute(
        "SELECT s.*, i.address FROM zwave_state s JOIN interface i ON i.id = s.interface_id"
        " ORDER BY s.interface_id"
    ).fetchall()
    for row in rows:
        if str(row["address"]) in wanted:
            continue
        misses = int(row["missing_polls"]) + 1
        leaves = bool(row["in_mesh"]) and misses >= LEAVE_AFTER_MISSES
        conn.execute(
            "UPDATE zwave_state SET missing_polls = ?, in_mesh = ? WHERE interface_id = ?",
            (misses, 0 if leaves else int(row["in_mesh"]), int(row["interface_id"])),
        )
        if leaves:
            values = {c: row[c] for c in _STATE_COLUMNS}
            _insert_sample(conn, int(row["interface_id"]), at, values, in_mesh=0)


# ---------------------------------------------------------------------- ghosts and rooms


def _replace_ghosts(conn: sqlite3.Connection, poll: HubitatPoll, at: str) -> None:
    ghosts = sorted({n.node_id for n in poll.nodes if n.device_id is None})
    marks = ",".join("?" for _ in ghosts)
    conn.execute(f"DELETE FROM zwave_ghost WHERE node_id NOT IN ({marks})", ghosts)
    for node_id in ghosts:
        conn.execute(
            "INSERT INTO zwave_ghost(node_id, first_seen, last_seen) VALUES (?, ?, ?)"
            " ON CONFLICT(node_id) DO UPDATE SET last_seen = excluded.last_seen",
            (node_id, at, at),
        )


def _upsert_rooms(conn: sqlite3.Connection, poll: HubitatPoll, at: str) -> None:
    for room in poll.rooms:
        conn.execute(
            "INSERT INTO hubitat_room(id, name, last_seen) VALUES (?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET name = excluded.name, last_seen = excluded.last_seen",
            (room.room_id, room.name, at),
        )
