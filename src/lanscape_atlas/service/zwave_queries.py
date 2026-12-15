"""Read-only Z-Wave queries: the mesh, one device's history, Hubitat rooms and replacements.

Like ``queries``, the functions take the shared connection, never write, and rely on the
caller holding ``service.lock``. They read what ``ingest.zwave`` wrote (``zwave_state``,
``zwave_sample``, ``zwave_ghost``, ``hubitat_room``) and know nothing about the hub.

The mesh is drawn from each in-mesh node's current route only (spec section 6): Hubitat gives
a neighbour count, not the neighbour list. A route is stored as a JSON list of decimal node
ids, the hub (node 1) first and the node itself last, so a route of ``n`` ids has ``n - 1``
hops. Hop counting happens here in Python over the in-mesh rows.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from lanscape_atlas.clock import iso
from lanscape_atlas.ingest.zwave import OK_STATE
from lanscape_atlas.service.queries import current_lease_sql, window_arg

# A hop is weak at this signal or lower (spec 6.1). The owner's routes span -6 to -25 dB.
WEAK_RSSI_DB = -15
# A route of this many hops or more is weak, whatever its signal.
WEAK_HOPS = 3

HUB_NODE_ID = 1
HUB_KEY = "hub"
HUB_NAME = "Hubitat hub"
# How a device page names the hub in a route.
ROUTE_HUB_NAME = "Hub"
ROUTE_ARROW = " → "

NodeState = Literal["hub", "ok", "failed", "ghost"]


def is_weak(rssi_db: int | None, per: int | None, hops: int) -> bool:
    """A weak link: signal at ``WEAK_RSSI_DB`` or lower, any packet errors, or 3 or more hops."""
    return (
        (rssi_db is not None and rssi_db <= WEAK_RSSI_DB)
        or (per is not None and per > 0)
        or hops >= WEAK_HOPS
    )


@dataclass(frozen=True)
class MeshNode:
    key: str  # "hub", f"dev:{device_id}", or f"ghost:{node_id}"
    node_id: int
    device_id: int | None
    name: str
    state: NodeState
    raw_state: str | None  # Hubitat's nodeState as stored, whatever it is
    rssi_db: int | None
    per: int | None
    place_id: int | None
    pos_x: float | None
    pos_y: float | None
    relays: int  # routes this node is an intermediate of


@dataclass(frozen=True)
class MeshHop:
    a: str  # key of the node nearer the hub
    b: str  # key of the far end
    count: int  # routes that contain the pair a, b in a row
    weak: bool  # is_weak of the far-end node, with that node's own hop count


@dataclass(frozen=True)
class ZwaveMesh:
    nodes: list[MeshNode]
    hops: list[MeshHop]
    hub_device_id: int | None
    # Devices whose only Z-Wave interfaces have left the mesh: (device id, name).
    left: list[tuple[int, str]]


@dataclass(frozen=True)
class ZwaveInterfaceView:
    interface_id: int
    node_id: int
    in_mesh: bool
    left_at: str | None  # when it left the mesh; the last poll that saw it if no sample is left
    # The latest poll. ``route`` is a list of node ids; ``driver``, ``hops`` and ``weak`` are
    # added to the ``zwave_state`` columns.
    state: dict[str, Any]
    # The whole route by name, the hub (as "Hub") first and this node last; a node with no
    # name is its decimal node id.
    route_names: list[str]
    relays_for: list[tuple[int, str]]  # devices whose current route passes through this node
    samples: list[dict[str, Any]]  # oldest first, within ``days``; ``route`` is a list
    # (at, old route, new route), each route as names joined with an arrow.
    route_changes: list[tuple[str, str, str]]


@dataclass(frozen=True)
class RoomRow:
    id: int
    name: str
    place_id: int | None
    place_name: str | None
    suggested_place_id: int | None


# ---------------------------------------------------------------------- helpers


def _route(text: Any) -> list[int]:
    """A stored route (JSON list of ints) as a list; anything else is no route."""
    if not isinstance(text, str) or not text:
        return []
    try:
        value = json.loads(text)
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, int) and not isinstance(v, bool)]


def _hint(hints: Any, key: str) -> str | None:
    if not isinstance(hints, str) or not hints:
        return None
    try:
        value = json.loads(hints)
    except ValueError:
        return None
    got = value.get(key) if isinstance(value, dict) else None
    return got if isinstance(got, str) and got.strip() else None


def _label(name: Any, hints: Any, node_id: int) -> str:
    """The device's name, else Hubitat's name for it, else its node id."""
    if isinstance(name, str) and name.strip():
        return name
    return _hint(hints, "hubitat_name") or f"Node {node_id}"


def _hops_of(route: list[int]) -> int:
    return max(len(route) - 1, 0)


# ---------------------------------------------------------------------- mesh


def zwave_mesh(conn: sqlite3.Connection, *, hub_host: str | None, window_min: int) -> ZwaveMesh:
    """The Z-Wave mesh as drawn: in-mesh interfaces only, the hub, ghosts, and who has left.

    The hub is node 1, linked to the device whose current lease (``current_lease_sql``) has
    IPv4 ``hub_host``; with no such device ``hub_device_id`` is None and the node is called
    "Hubitat hub". ``hub_host`` may be a hostname, which links nothing.
    """
    rows = conn.execute(
        "SELECT s.*, i.id AS iface_id, i.hints, d.id AS dev_id, d.name AS dev_name,"
        " d.place_id, d.pos_x, d.pos_y"
        " FROM zwave_state s JOIN interface i ON i.id = s.interface_id"
        " JOIN device d ON d.id = i.device_id"
        " WHERE s.in_mesh = 1 ORDER BY i.id"
    ).fetchall()
    # Two live interfaces never share a node id; if they did, the newest would win.
    by_node = {int(r["node_id"]): r for r in rows}
    ghost_ids = {int(r[0]) for r in conn.execute("SELECT node_id FROM zwave_ghost")}
    extra_ghosts: set[int] = set()  # route ids with neither a device nor a ghost row

    def key_of(node_id: int) -> str:
        if node_id == HUB_NODE_ID:
            return HUB_KEY
        if node_id in by_node:
            return f"dev:{int(by_node[node_id]['dev_id'])}"
        if node_id not in ghost_ids:
            extra_ghosts.add(node_id)
        return f"ghost:{node_id}"

    pairs: Counter[tuple[str, str]] = Counter()
    relays: Counter[str] = Counter()
    for row in rows:
        route = _route(row["route"])
        if len(route) < 2:
            continue
        keys = [key_of(n) for n in route]
        self_key = f"dev:{int(row['dev_id'])}"
        for key in set(keys[1:-1]) - {HUB_KEY, self_key}:
            relays[key] += 1
        for pair in set(zip(keys, keys[1:], strict=False)):
            if pair[0] != pair[1]:
                pairs[pair] += 1
    weak_of: dict[str, bool] = {}
    for row in rows:
        weak_of[f"dev:{int(row['dev_id'])}"] = is_weak(
            row["rssi_db"], row["per"], _hops_of(_route(row["route"]))
        )

    hub = _hub_device(conn, hub_host, window_min)
    nodes: list[MeshNode] = [
        MeshNode(
            key=HUB_KEY,
            node_id=HUB_NODE_ID,
            device_id=None if hub is None else int(hub["id"]),
            name=HUB_NAME if hub is None or not hub["name"] else str(hub["name"]),
            state="hub",
            raw_state=None,
            rssi_db=None,
            per=None,
            place_id=None if hub is None else hub["place_id"],
            pos_x=None if hub is None else hub["pos_x"],
            pos_y=None if hub is None else hub["pos_y"],
            relays=0,
        )
    ]
    for node_id in sorted(by_node):
        row = by_node[node_id]
        key = f"dev:{int(row['dev_id'])}"
        raw = row["node_state"]
        nodes.append(
            MeshNode(
                key=key,
                node_id=node_id,
                device_id=int(row["dev_id"]),
                name=_label(row["dev_name"], row["hints"], node_id),
                state="ok" if raw == OK_STATE else "failed",
                raw_state=raw,
                rssi_db=row["rssi_db"],
                per=row["per"],
                place_id=row["place_id"],
                pos_x=row["pos_x"],
                pos_y=row["pos_y"],
                relays=relays[key],
            )
        )
    for node_id in sorted(ghost_ids | extra_ghosts):
        nodes.append(
            MeshNode(
                key=f"ghost:{node_id}",
                node_id=node_id,
                device_id=None,
                name=f"Node {node_id}",
                state="ghost",
                raw_state=None,
                rssi_db=None,
                per=None,
                place_id=None,
                pos_x=None,
                pos_y=None,
                relays=relays[f"ghost:{node_id}"],
            )
        )
    hops = [MeshHop(a, b, n, weak_of.get(b, False)) for (a, b), n in sorted(pairs.items())]
    return ZwaveMesh(
        nodes=nodes,
        hops=hops,
        hub_device_id=None if hub is None else int(hub["id"]),
        left=_left_devices(conn),
    )


def _hub_device(
    conn: sqlite3.Connection, hub_host: str | None, window_min: int
) -> sqlite3.Row | None:
    if not hub_host:
        return None
    row: sqlite3.Row | None = conn.execute(
        "SELECT d.id, d.name, d.place_id, d.pos_x, d.pos_y FROM ip_lease l"
        " JOIN interface i ON i.id = l.interface_id JOIN device d ON d.id = i.device_id"
        f" WHERE l.ipv4 = ? AND {current_lease_sql()} ORDER BY d.id LIMIT 1",
        (hub_host, window_arg(window_min)),
    ).fetchone()
    return row


def _left_devices(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """Devices with a Z-Wave interface that left the mesh and none still in it."""
    rows = conn.execute(
        "SELECT d.id, d.name, i.hints, s.node_id FROM device d"
        " JOIN interface i ON i.device_id = d.id AND i.kind = 'zwave'"
        " JOIN zwave_state s ON s.interface_id = i.id"
        " WHERE s.in_mesh = 0 AND NOT EXISTS ("
        "  SELECT 1 FROM interface i2 JOIN zwave_state s2 ON s2.interface_id = i2.id"
        "  WHERE i2.device_id = d.id AND i2.kind = 'zwave' AND s2.in_mesh = 1)"
        " ORDER BY d.id, i.id"
    ).fetchall()
    out: dict[int, str] = {}
    for r in rows:  # the newest departed interface names a device that has no name
        out[int(r["id"])] = _label(r["name"], r["hints"], int(r["node_id"]))
    return sorted(out.items(), key=lambda t: (t[1].casefold(), t[0]))


# ---------------------------------------------------------------------- one device


def device_zwave(
    conn: sqlite3.Connection, device_id: int, *, now: datetime, days: int = 30
) -> list[ZwaveInterfaceView]:
    """Every Z-Wave interface of a device, the live one first; ``[]`` when it has none.

    After a replace the old device has two: the departed node and the live one. Samples and
    route changes cover the last ``days`` days before ``now``.
    """
    ifaces = conn.execute(
        "SELECT i.id AS iface_id, i.vendor, s.* FROM interface i"
        " JOIN zwave_state s ON s.interface_id = i.id"
        " WHERE i.device_id = ? AND i.kind = 'zwave'"
        " ORDER BY s.in_mesh DESC, i.id DESC",
        (device_id,),
    ).fetchall()
    if not ifaces:
        return []
    names = _node_names(conn)
    cutoff = iso(now - timedelta(days=days))
    return [_interface_view(conn, r, names, cutoff) for r in ifaces]


def _node_names(conn: sqlite3.Connection) -> dict[int, str]:
    """Node id to a display name over every Z-Wave interface; live ones beat departed ones."""
    names: dict[int, str] = {HUB_NODE_ID: ROUTE_HUB_NAME}
    rows = conn.execute(
        "SELECT s.node_id, s.in_mesh, i.hints, d.name FROM zwave_state s"
        " JOIN interface i ON i.id = s.interface_id JOIN device d ON d.id = i.device_id"
        " ORDER BY s.in_mesh, i.id"  # departed first, newest last, so they win
    ).fetchall()
    for r in rows:
        node_id = int(r["node_id"])
        if node_id == HUB_NODE_ID:
            continue
        label = r["name"] if isinstance(r["name"], str) and r["name"].strip() else None
        names[node_id] = label or _hint(r["hints"], "hubitat_name") or str(node_id)
    return names


def _name_route(route: list[int], names: dict[int, str]) -> list[str]:
    return [names.get(n, str(n)) for n in route]


def _sample_dict(r: sqlite3.Row) -> dict[str, Any]:
    out = {k: r[k] for k in r.keys() if k != "interface_id"}  # noqa: SIM118 (sqlite3.Row)
    out["route"] = _route(r["route"])
    out["in_mesh"] = bool(r["in_mesh"])
    return out


def _interface_view(
    conn: sqlite3.Connection, r: sqlite3.Row, names: dict[int, str], cutoff: str
) -> ZwaveInterfaceView:
    iface_id = int(r["iface_id"])
    node_id = int(r["node_id"])
    in_mesh = bool(r["in_mesh"])
    route = _route(r["route"])
    hops = _hops_of(route)
    state: dict[str, Any] = {
        k: r[k]
        for k in r.keys()
        if k not in ("iface_id", "vendor", "interface_id")  # noqa: SIM118
    }
    state.update(
        route=route, driver=r["vendor"], hops=hops, weak=is_weak(r["rssi_db"], r["per"], hops)
    )

    left_at: str | None = None
    if not in_mesh:
        row = conn.execute(
            "SELECT max(at) FROM zwave_sample WHERE interface_id = ? AND in_mesh = 0", (iface_id,)
        ).fetchone()
        left_at = row[0] or r["polled_at"]

    samples = [
        _sample_dict(s)
        for s in conn.execute(
            "SELECT * FROM zwave_sample WHERE interface_id = ? AND at >= ? ORDER BY at",
            (iface_id, cutoff),
        )
    ]
    before = conn.execute(
        "SELECT route FROM zwave_sample WHERE interface_id = ? AND at < ? ORDER BY at DESC LIMIT 1",
        (iface_id, cutoff),
    ).fetchone()
    changes: list[tuple[str, str, str]] = []
    previous: list[int] | None = None if before is None else _route(before["route"])
    for s in samples:
        if previous is not None and s["route"] != previous:
            changes.append((s["at"], _join(previous, names), _join(s["route"], names)))
        previous = s["route"]

    return ZwaveInterfaceView(
        interface_id=iface_id,
        node_id=node_id,
        in_mesh=in_mesh,
        left_at=left_at,
        state=state,
        route_names=_name_route(route, names),
        relays_for=_relays_for(conn, node_id) if in_mesh else [],
        samples=samples,
        route_changes=changes,
    )


def _join(route: list[int], names: dict[int, str]) -> str:
    return ROUTE_ARROW.join(_name_route(route, names)) if route else "no route"


def _relays_for(conn: sqlite3.Connection, node_id: int) -> list[tuple[int, str]]:
    """In-mesh devices whose current route has ``node_id`` between the hub and themselves."""
    out: dict[int, str] = {}
    for r in conn.execute(
        "SELECT s.route, s.node_id, d.id AS dev_id, d.name, i.hints FROM zwave_state s"
        " JOIN interface i ON i.id = s.interface_id JOIN device d ON d.id = i.device_id"
        " WHERE s.in_mesh = 1 ORDER BY d.id"
    ):
        route = _route(r["route"])
        if node_id in route[1:-1] and int(r["node_id"]) != node_id:
            out[int(r["dev_id"])] = _label(r["name"], r["hints"], int(r["node_id"]))
    return sorted(out.items(), key=lambda t: (t[1].casefold(), t[0]))


# ---------------------------------------------------------------------- rooms


def hubitat_rooms(conn: sqlite3.Connection) -> list[RoomRow]:
    """Hubitat's rooms by name, each with its mapped place and the closest-named suggestion."""
    places = [(int(r[0]), str(r[1])) for r in conn.execute("SELECT id, name FROM place")]
    rows = conn.execute(
        "SELECT r.id, r.name, r.place_id, p.name AS place_name FROM hubitat_room r"
        " LEFT JOIN place p ON p.id = r.place_id ORDER BY r.name COLLATE NOCASE, r.id"
    ).fetchall()
    return [
        RoomRow(
            id=int(r["id"]),
            name=str(r["name"]),
            place_id=r["place_id"],
            place_name=r["place_name"],
            suggested_place_id=suggest_place(str(r["name"]), places),
        )
        for r in rows
    ]


def _fold(text: str) -> str:
    return " ".join(text.split()).casefold()


def _drop_possessive(text: str) -> str:
    """``"Alex's Office"`` to ``"Office"``: a word ending in a possessive ``'s`` is dropped."""
    words = [w for w in text.split() if not w.casefold().endswith(("'s", "’s"))]
    return " ".join(words)


def _distance(a: str, b: str) -> int:
    """Levenshtein distance."""
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def suggest_place(name: str, places: Sequence[tuple[int, str]]) -> int | None:
    """The place whose name is closest to a Hubitat room name, or None when unsure.

    In order: a case-insensitive exact match; the same after dropping a possessive ``'s``
    word from both names; the one place at the smallest Levenshtein distance, if that is at
    most 2 and no other place is as close. A tie at any step gives None. Suggestions are
    never applied automatically (spec 5.3).
    """
    target = _fold(name)
    if not target:
        return None
    folded = [(pid, _fold(pname)) for pid, pname in places]
    exact = [pid for pid, f in folded if f == target]
    if exact:
        return exact[0] if len(exact) == 1 else None
    bare_target = _fold(_drop_possessive(name))
    bare = [(pid, _fold(_drop_possessive(pname))) for pid, pname in places]
    if bare_target:
        same = [pid for pid, f in bare if f == bare_target]
        if same:
            return same[0] if len(same) == 1 else None
    else:
        bare_target = target
    scored = sorted((_distance(bare_target, f), pid) for pid, f in bare if f)
    if not scored or scored[0][0] > 2:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1]


# ---------------------------------------------------------------------- replacing, ghosts


def replacement_candidates(conn: sqlite3.Connection, device_id: int) -> list[tuple[int, str]]:
    """Devices a new Z-Wave device may replace: every Z-Wave interface left the mesh, and
    Hubitat's name for it matches this device's (trimmed, case-insensitive)."""
    wanted = {
        _fold(h)
        for r in conn.execute(
            "SELECT hints FROM interface WHERE device_id = ? AND kind = 'zwave'", (device_id,)
        )
        if (h := _hint(r["hints"], "hubitat_name"))
    }
    if not wanted:
        return []
    out: dict[int, str] = {}
    rows = conn.execute(
        "SELECT d.id, d.name, i.hints, s.node_id FROM device d"
        " JOIN interface i ON i.device_id = d.id AND i.kind = 'zwave'"
        " JOIN zwave_state s ON s.interface_id = i.id"
        " WHERE d.id != ? AND s.in_mesh = 0 AND NOT EXISTS ("
        "  SELECT 1 FROM interface i2 JOIN zwave_state s2 ON s2.interface_id = i2.id"
        "  WHERE i2.device_id = d.id AND i2.kind = 'zwave' AND s2.in_mesh = 1)"
        " ORDER BY d.id, i.id",
        (device_id,),
    ).fetchall()
    for r in rows:
        hub_name = _hint(r["hints"], "hubitat_name")
        if hub_name is not None and _fold(hub_name) in wanted:
            out[int(r["id"])] = _label(r["name"], r["hints"], int(r["node_id"]))
    return sorted(out.items())


def ghosts(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """Ghost nodes from the last successful poll: (node id, first seen)."""
    return [
        (int(r[0]), str(r[1]))
        for r in conn.execute("SELECT node_id, first_seen FROM zwave_ghost ORDER BY node_id")
    ]


def notice_detail(conn: sqlite3.Connection, device_id: int) -> str | None:
    """The detail of a notification for a Z-Wave device, which has no IP or MAC.

    ``"Z-Wave, <place name>"``; with no place, the Hubitat room name instead (spec 5.4);
    ``"Z-Wave"`` when neither is known; None when the device has no Z-Wave interface.
    """
    ifaces = conn.execute(
        "SELECT hints FROM interface WHERE device_id = ? AND kind = 'zwave' ORDER BY id DESC",
        (device_id,),
    ).fetchall()
    if not ifaces:
        return None
    place = conn.execute(
        "SELECT p.name FROM device d JOIN place p ON p.id = d.place_id WHERE d.id = ?",
        (device_id,),
    ).fetchone()
    if place is not None and str(place[0]).strip():
        return f"Z-Wave, {place[0]}"
    for iface in ifaces:
        room_id = _hint(iface["hints"], "hubitat_room_id")
        if room_id is None or not room_id.isdigit():
            continue
        room = conn.execute(
            "SELECT name FROM hubitat_room WHERE id = ?", (int(room_id),)
        ).fetchone()
        if room is not None and str(room[0]).strip():
            return f"Z-Wave, {room[0]}"
    return "Z-Wave"
