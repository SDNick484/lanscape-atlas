"""Z-Wave JSON API under ``/api/v1``: the mesh, a device's history, and the Hubitat room mapping.

Read-only against Hubitat: Atlas shows the mesh and cannot change it. The one write is the
room mapping (``PUT /hubitat/rooms/{room_id}/place``), which goes through
``Service.map_hubitat_room`` with ``actor="user"``. Bodies are strict (unknown fields rejected,
ids not coerced). Errors are mapped by the app-level handlers in ``app.py`` (NotFound 404,
Invalid 422, UndoConflict 409).

``mesh_payload`` builds the mesh JSON once for this API, the MCP tool and the Topology page.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, StrictInt

from lanscape_atlas.config import Settings
from lanscape_atlas.errors import NotFound
from lanscape_atlas.service import zwave_queries as zq
from lanscape_atlas.web.common import ACTOR, PathId, get_service
from lanscape_atlas.web.topology import BatchResult, ResponseModel

router = APIRouter(prefix="/api/v1")

MAX_DAYS = 30


def hub_host(settings: Settings) -> str | None:
    """The host of ``[hubitat] url`` (None when Hubitat is not configured)."""
    if settings.hubitat is None:
        return None
    return urlsplit(settings.hubitat.url).hostname


def mesh_payload(
    conn: sqlite3.Connection, *, hub_host: str | None, window_min: int
) -> dict[str, Any]:
    """The Z-Wave mesh as JSON: nodes, hops, the hub's device, ghosts, and devices that left.

    Pairs from the queries become objects: ``left`` is ``{device_id, name}`` and ``ghosts`` is
    ``{node_id, first_seen}``. Call with the Service lock held.
    """
    mesh = zq.zwave_mesh(conn, hub_host=hub_host, window_min=window_min)
    return {
        "nodes": [asdict(n) for n in mesh.nodes],
        "hops": [asdict(h) for h in mesh.hops],
        "hub_device_id": mesh.hub_device_id,
        "left": [{"device_id": i, "name": n} for i, n in mesh.left],
        "ghosts": [{"node_id": n, "first_seen": t} for n, t in zq.ghosts(conn)],
    }


class MeshNode(ResponseModel):
    """A node of the mesh (``zwave_queries.MeshNode``)."""

    key: str  # "hub", "dev:<device id>" or "ghost:<node id>"
    node_id: int
    device_id: int | None  # null for the hub (unless linked) and for ghosts
    name: str
    state: zq.NodeState
    raw_state: str | None  # Hubitat's nodeState as stored, whatever it is
    rssi_db: int | None
    per: int | None
    place_id: int | None
    pos_x: float | None
    pos_y: float | None
    relays: int  # routes this node is an intermediate of


class MeshHop(ResponseModel):
    """A link between two nodes (``zwave_queries.MeshHop``): ``a`` is nearer the hub."""

    a: str
    b: str
    count: int  # routes that contain the pair
    weak: bool


class LeftDevice(ResponseModel):
    device_id: int
    name: str


class Ghost(ResponseModel):
    """A node Hubitat lists with no device behind it."""

    node_id: int
    first_seen: str  # ISO 8601 UTC


class ZwaveMesh(ResponseModel):
    nodes: list[MeshNode]
    hops: list[MeshHop]
    hub_device_id: int | None  # the Atlas device the hub address leases to, if any
    left: list[LeftDevice]  # devices whose only Z-Wave interfaces left the mesh (not drawn)
    ghosts: list[Ghost]


class NamedDevice(ResponseModel):
    device_id: int
    name: str


class RouteChange(ResponseModel):
    at: str  # ISO 8601 UTC
    old_route: str  # names joined with an arrow
    new_route: str


class ZwaveSample(ResponseModel):
    """One stored sample of a node: written when the route, node state or mesh membership
    changes, and otherwise at most hourly."""

    at: str  # ISO 8601 UTC
    node_id: int
    route: list[int]  # node ids, the hub (1) first and this node last; empty when unknown
    speed: str | None
    rssi_db: int | None
    per: int | None
    neighbors: int | None
    route_changes: int | None
    msg_count: int | None
    node_state: str | None  # Hubitat's value as stored, whatever it is
    last_heard: str | None
    in_mesh: bool


class ZwaveState(ResponseModel):
    """The latest poll of a node: the sample fields plus what the page shows beside them."""

    node_id: int
    route: list[int]
    speed: str | None
    rssi_db: int | None
    per: int | None
    neighbors: int | None
    route_changes: int | None
    msg_count: int | None
    node_state: str | None
    last_heard: str | None
    zwave_type: str | None
    security: str | None
    polled_at: str  # ISO 8601 UTC
    missing_polls: int
    in_mesh: bool
    driver: str | None  # the Hubitat driver name
    hops: int
    weak: bool  # a weak link by the rules of ``zwave_queries.is_weak``


class ZwaveInterface(ResponseModel):
    """One Z-Wave interface of a device (``zwave_queries.ZwaveInterfaceView``)."""

    interface_id: int
    node_id: int
    in_mesh: bool
    left_at: str | None
    state: ZwaveState
    route_names: list[str]  # hub first, this node last
    relays_for: list[NamedDevice]
    samples: list[ZwaveSample]  # oldest first, within ``days``
    route_changes: list[RouteChange]


class HubitatRoom(ResponseModel):
    id: int
    name: str
    place_id: int | None  # the mapped Atlas place
    place_name: str | None
    suggested_place_id: int | None  # the closest-named place, for a person to confirm


class RoomPlaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    place_id: StrictInt | None


def interface_dict(v: zq.ZwaveInterfaceView) -> dict[str, Any]:
    d = asdict(v)
    d["relays_for"] = [{"device_id": i, "name": n} for i, n in v.relays_for]
    d["route_changes"] = [
        {"at": at, "old_route": old, "new_route": new} for at, old, new in v.route_changes
    ]
    return d


@router.get("/zwave/mesh")
def get_mesh(request: Request) -> ZwaveMesh:
    svc = get_service(request)
    with svc.lock:
        data = mesh_payload(
            svc.conn,
            hub_host=hub_host(request.app.state.settings),
            window_min=svc.ip_match_window_min,
        )
    return ZwaveMesh.model_validate(data)


@router.get("/devices/{device_id}/zwave")
def device_zwave(
    request: Request,
    device_id: PathId,
    days: Annotated[int, Query(ge=1, le=MAX_DAYS)] = 30,
) -> list[ZwaveInterface]:
    svc = get_service(request)
    with svc.lock:
        if svc.conn.execute("SELECT 1 FROM device WHERE id = ?", (device_id,)).fetchone() is None:
            raise NotFound(f"no device with id {device_id}")
        views = zq.device_zwave(svc.conn, device_id, now=svc.clock(), days=days)
    return [ZwaveInterface.model_validate(interface_dict(v)) for v in views]


@router.get("/hubitat/rooms")
def hubitat_rooms(request: Request) -> list[HubitatRoom]:
    svc = get_service(request)
    with svc.lock:
        rows = zq.hubitat_rooms(svc.conn)
    return [HubitatRoom.model_validate(r) for r in rows]


@router.put("/hubitat/rooms/{room_id}/place")
def map_room(request: Request, room_id: PathId, body: RoomPlaceBody) -> BatchResult:
    return BatchResult(
        batch_id=get_service(request).map_hubitat_room(ACTOR, room_id, body.place_id)
    )
