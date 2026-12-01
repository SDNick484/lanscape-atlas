"""JSON API under ``/api/v1``, mirroring the service layer (spec section 8.2).

Writes go through ``Service`` with ``actor="user"``. Reads take ``service.lock``
(one shared connection). Handlers are plain ``def`` so FastAPI runs them in its
threadpool; only deep scan is ``async`` because it starts an asyncio task.
Every response has a model (below, and in ``topology.py`` for the shared ones) so the
OpenAPI schema describes it. The models mirror the query dataclasses in
``service/queries.py`` field for field (``tests/test_api.py`` checks that) and leave the
JSON as it was (``tests/fixtures/api_snapshots``). Errors are mapped by the app-level
handlers in ``app.py`` (NotFound 404, Invalid 422, UndoConflict and ScanRefused 409).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, TypeAdapter

from lanscape_atlas import __version__
from lanscape_atlas.build_info import deployed_commit
from lanscape_atlas.service import queries as q
from lanscape_atlas.service.core import SHORT_TEXT_MAX
from lanscape_atlas.web.common import ACTOR, PathId, QueryId, get_service
from lanscape_atlas.web.deep_scan import start_deep_scan
from lanscape_atlas.web.search import MAX_QUERY_LEN, search_all
from lanscape_atlas.web.topology import (
    BatchResult,
    BodyId,
    LayoutBody,
    LayoutResult,
    LinkBody,
    LinkResult,
    PlaceholderBody,
    PlaceholderResult,
    ResponseModel,
    TopologyGraph,
    add_link,
    create_placeholder,
    topology_graph,
)

router = APIRouter(prefix="/api/v1")


# ------------------------------------------------------------------ bodies


class PatchDeviceBody(BaseModel):
    fields: dict[str, Any]


class ClaimBody(BaseModel):
    device_id: BodyId


class PlaceBody(BaseModel):
    name: str = Field(max_length=SHORT_TEXT_MAX)


# --------------------------------------------------------------- responses


class DeviceSummary(ResponseModel):
    """One row of a device list (``queries.DeviceSummary``)."""

    id: int
    name: str | None
    type: str | None
    icon: str | None
    online: bool
    ipv4: str | None  # the current lease, if any
    macs: list[str]
    vendor: str | None
    place: str | None  # the room's name
    ap_node: str | None
    band: str | None
    service_count: int
    last_seen: str  # ISO 8601 UTC
    trust: Literal["known", "new", "unwanted"]


class InterfaceView(ResponseModel):
    id: int
    kind: Literal["ethernet", "wifi", "bluetooth", "zwave", "unknown"]
    address: str
    is_random: bool
    vendor: str | None
    ap_node: str | None
    band: str | None
    hints: dict[str, Any]  # collector-specific hints, free-form
    first_seen: str
    last_seen: str


class LeaseView(ResponseModel):
    id: int
    interface_id: int
    ipv4: str
    first_seen: str
    last_seen: str
    closed: bool


class ServiceView(ResponseModel):
    id: int
    device_id: int
    port: int
    proto: str
    name: str | None
    product: str | None
    version: str | None
    source: str
    first_seen: str
    last_seen: str


class DeviceView(DeviceSummary):
    """``GET /devices/{id}``: the summary plus owner, notes, interfaces, leases and services."""

    owner: str | None
    notes: str | None
    scan_policy: Literal["normal", "never"]
    interfaces: list[InterfaceView]
    leases: list[LeaseView]  # the newest only; ``lease_count`` says how many exist
    services: list[ServiceView]
    field_sources: dict[str, tuple[str, str]]  # field -> (actor that set it, when)
    lease_count: int
    notify_presence: bool


class DevicePage(ResponseModel):
    """``GET /devices``: a page of devices and where the next one starts."""

    items: list[DeviceSummary]
    total: int  # every device the filters match
    limit: int
    offset: int
    next_offset: int | None  # null when ``items`` reaches the end


class ChangeView(ResponseModel):
    """One row of the change log."""

    id: int
    batch_id: int
    actor: str
    at: str
    entity: str
    entity_id: int
    field: str  # ``*`` for a row-level creation or deletion
    old_value: Any  # JSON of any type, null when there was none
    new_value: Any


class ChangePage(ResponseModel):
    """``GET /changes``: newest rows first and the cursor for the older page."""

    items: list[ChangeView]
    total: int
    limit: int
    next_before: int | None  # pass as ``before`` for the next page; null at the end


class SearchDevice(ResponseModel):
    kind: Literal["device"]
    device_id: int
    name: str  # "" for an unnamed device
    type: str | None


class SearchRoom(ResponseModel):
    kind: Literal["room"]
    place_id: int
    name: str


SearchHit = Annotated[SearchDevice | SearchRoom, Field(discriminator="kind")]
_SEARCH_HITS: TypeAdapter[list[SearchHit]] = TypeAdapter(list[SearchHit])


class DeepScanStarted(ResponseModel):
    status: Literal["started"]


class AppStatus(ResponseModel):
    """What is running. ``commit`` is the installer's stamp, or null when it is missing."""

    version: str
    commit: str | None


class CollectorStatus(ResponseModel):
    """One ``collector_status`` row; ``last_error`` is already redacted by the runner."""

    name: str
    last_ok: str | None
    last_error: str | None
    last_error_at: str | None
    consecutive_failures: int
    next_run_at: str | None


# ----------------------------------------------------------------- devices


@router.get("/devices")
def list_devices(
    request: Request,
    online: bool | None = None,
    type: str | None = None,
    trust: str | None = None,
    place: str | None = None,
    ap_node: str | None = None,
    q_: str | None = Query(None, alias="q"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> DevicePage:
    """Devices ordered by id, in the list envelope ``{items, total, limit, offset, next_offset}``.

    ``total`` counts every match; ``next_offset`` is the ``offset`` of the next page, or
    ``null`` when ``items`` reaches the end.
    """
    svc = get_service(request)
    with svc.lock:
        page = q.device_page(
            svc.conn,
            online=online,
            type=type,
            trust=trust,
            place=place,
            ap_node=ap_node,
            q=q_,
            limit=limit,
            offset=offset,
            window_min=svc.ip_match_window_min,
        )
    return DevicePage.model_validate(page)


@router.post("/devices/placeholder")
def post_placeholder(request: Request, body: PlaceholderBody) -> PlaceholderResult:
    return PlaceholderResult.model_validate(create_placeholder(get_service(request), ACTOR, body))


@router.get("/devices/{device_id}")
def get_device(request: Request, device_id: PathId) -> DeviceView:
    svc = get_service(request)
    with svc.lock:
        view = q.get_device(svc.conn, device_id, window_min=svc.ip_match_window_min)
    return DeviceView.model_validate(view)


@router.patch("/devices/{device_id}")
def patch_device(request: Request, device_id: PathId, body: PatchDeviceBody) -> BatchResult:
    return BatchResult(batch_id=get_service(request).update_device(ACTOR, device_id, body.fields))


@router.delete("/devices/{device_id}")
def forget_device(request: Request, device_id: PathId) -> BatchResult:
    """Forget a device with its interfaces, leases and services; undoable by batch id.

    404 unknown device; 422 while it has links, Bluetooth identities or a linked scanner.
    """
    return BatchResult(batch_id=get_service(request).forget_device(ACTOR, device_id))


@router.put("/devices/{device_id}/place")
def set_place(request: Request, device_id: PathId, body: PlaceBody) -> BatchResult:
    return BatchResult(batch_id=get_service(request).set_place(ACTOR, device_id, body.name))


@router.post("/interfaces/{interface_id}/claim")
def claim_interface(request: Request, interface_id: PathId, body: ClaimBody) -> BatchResult:
    return BatchResult(
        batch_id=get_service(request).claim_interface(ACTOR, interface_id, body.device_id)
    )


@router.get("/inbox")
def get_inbox(request: Request) -> list[DeviceSummary]:
    """The Inbox page's devices: ``trust='new'`` or only random-MAC interfaces.

    Act on them with ``PATCH /devices/{id}``, ``POST /interfaces/{id}/claim`` and
    ``DELETE /devices/{id}``, as on the page.
    """
    svc = get_service(request)
    with svc.lock:
        rows = q.inbox(svc.conn, window_min=svc.ip_match_window_min)
    return [DeviceSummary.model_validate(r) for r in rows]


@router.get("/search")
def search(
    request: Request, q_: Annotated[str, Query(alias="q", max_length=MAX_QUERY_LEN)] = ""
) -> list[SearchHit]:
    """Ranked devices then matching rooms, as the floor plan's search box shows them.

    Each device is ``{kind: "device", device_id, name, type}`` and each room
    ``{kind: "room", place_id, name}``; an exact IPv4 or full MAC ranks first, then names
    that start with the text. ``q`` is at most 100 characters (422 above); blank gives ``[]``.
    """
    svc = get_service(request)
    with svc.lock:
        hits = search_all(svc.conn, q_, window_min=svc.ip_match_window_min)
    return _SEARCH_HITS.validate_python(hits)


# --------------------------------------------------------------- deep scan


@router.post("/devices/{device_id}/deep-scan", status_code=202)
async def deep_scan(request: Request, device_id: PathId) -> DeepScanStarted:
    # Refusals (409) and unknown devices (404) surface now, via the app handlers.
    start_deep_scan(request.app.state, device_id)
    return DeepScanStarted(status="started")


# ------------------------------------------------------- services / changes


@router.get("/services")
def list_services(
    request: Request,
    device_id: QueryId = None,
    port: Annotated[int | None, Query(ge=0, le=65535)] = None,
) -> list[ServiceView]:
    svc = get_service(request)
    with svc.lock:
        rows = q.list_services(svc.conn, device_id, port)
    return [ServiceView.model_validate(r) for r in rows]


@router.get("/changes")
def list_changes(
    request: Request,
    limit: int = Query(50, ge=1, le=1000),
    actor: str | None = None,
    before: QueryId = None,
) -> ChangePage:
    """Change rows newest first, in the envelope ``{items, total, limit, next_before}``.

    Pass the previous response's ``next_before`` as ``before`` for the next, older page;
    ``null`` means there is none.
    """
    svc = get_service(request)
    with svc.lock:
        page = q.change_page(svc.conn, limit=limit, actor=actor, before=before)
    return ChangePage.model_validate(page)


@router.post("/changes/{batch_id}/undo")
def undo(request: Request, batch_id: PathId) -> BatchResult:
    return BatchResult(batch_id=get_service(request).undo(ACTOR, batch_id))


# ------------------------------------------------------------------- links


@router.post("/links")
def post_link(request: Request, body: LinkBody) -> LinkResult:
    return LinkResult.model_validate(add_link(get_service(request), ACTOR, body))


@router.delete("/links/{link_id}")
def remove_link(request: Request, link_id: PathId) -> BatchResult:
    return BatchResult(batch_id=get_service(request).remove_link(ACTOR, link_id))


# ---------------------------------------------------------------- topology


@router.get("/topology")
def get_topology(request: Request) -> TopologyGraph:
    """Nodes and deduplicated edges; see ``web.topology.topology_graph``."""
    svc = get_service(request)
    with svc.lock:
        graph = topology_graph(svc.conn)
    return TopologyGraph.model_validate(graph)


@router.put("/topology/layout")
def put_layout(request: Request, body: LayoutBody) -> LayoutResult:
    """Upsert saved node positions (``Service.save_topology_layout``)."""
    return LayoutResult(updated=get_service(request).save_topology_layout(body.positions))


# ----------------------------------------------------------------- status


@router.get("/status")
def app_status() -> AppStatus:
    """The package version and the deployed commit, when the installer recorded one."""
    return AppStatus(version=__version__, commit=deployed_commit())


# -------------------------------------------------------------- collectors


@router.get("/collectors")
def list_collectors(request: Request) -> list[CollectorStatus]:
    """``collector_status`` rows; ``last_error`` is already redacted by the runner."""
    svc = get_service(request)
    with svc.lock:
        rows = q.collector_status(svc.conn)
    return [CollectorStatus.model_validate(r) for r in rows]
