"""Floor plan JSON API under ``/api/v1/floorplan``.

Writes go through ``Service`` with ``actor="user"`` (the ``/api/v1`` convention).
Request bodies are strict: unknown fields are rejected (so a client cannot name
its own actor) and ids and flags are not coerced. Errors are mapped by the
app-level handlers in ``app.py`` (NotFound 404, Invalid 422, StaleWrite 409).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt

from lanscape_atlas.errors import Invalid
from lanscape_atlas.service import Placement, Service
from lanscape_atlas.service import queries as q
from lanscape_atlas.service.service import SHORT_TEXT_MAX
from lanscape_atlas.web.topology import MAX_ID

ACTOR = "user"

router = APIRouter(prefix="/api/v1/floorplan")

MAX_ITEMS = 1000
STALE_MESSAGE = "Some devices changed since this page loaded. Reload to see the latest values."
STALE_SHAPES_MESSAGE = (
    "The drawing changed since this page loaded (another tab, or an undo). Nothing was"
    " saved. Reload to see the latest drawing."
)
Number = StrictInt | StrictFloat


def _service(request: Request) -> Service:
    svc: Service = request.app.state.service
    return svc


class RoomBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(max_length=200)]
    polygon: Annotated[list[Any], Field(max_length=MAX_ITEMS)]


class RoomNameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(max_length=SHORT_TEXT_MAX)]


class PlacementBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: StrictInt
    place_id: StrictInt | None
    x: Number | None = None
    y: Number | None = None
    roaming: StrictBool = False


class PlacementsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    placements: Annotated[list[PlacementBody], Field(max_length=MAX_ITEMS)]
    based_on: dict[str, StrictInt] = Field(default_factory=dict)


@router.get("")
def get_floorplan(request: Request) -> dict[str, Any]:
    svc = _service(request)
    with svc.lock:
        view = q.floor_plan_view(svc.conn, now=svc.clock())
    # The stored file name is server-side detail (the image is served by the page only),
    # and get_floor_plan on MCP leaves it out too.
    if view["plan"] is not None:
        view["plan"] = {k: v for k, v in view["plan"].items() if k != "file_name"}
    return view


@router.put("/rooms")
def put_room(request: Request, body: RoomBody) -> dict[str, int]:
    return {"batch_id": _service(request).save_room(ACTOR, body.name, body.polygon)}


@router.put("/rooms/{place_id}/name")
def rename_room(
    request: Request, place_id: Annotated[int, Path(ge=1, le=MAX_ID)], body: RoomNameBody
) -> dict[str, int]:
    """Rename a room, keeping its id and devices; 404 unknown room, 422 blank or taken name.

    ``batch_id`` is 0 when the name is unchanged.
    """
    return {"batch_id": _service(request).rename_room(ACTOR, place_id, body.name)}


def apply_placements(svc: Service, actor: str, body: PlacementsBody) -> int:
    """``Service.place_devices`` for a validated body; shared with the floor plan page."""
    try:
        based_on = {int(k): v for k, v in body.based_on.items()}
    except ValueError:
        raise Invalid("based_on keys must be device ids") from None
    placements = [
        Placement(
            p.device_id,
            p.place_id,
            None if p.x is None else float(p.x),
            None if p.y is None else float(p.y),
            p.roaming,
        )
        for p in body.placements
    ]
    return svc.place_devices(actor, placements, based_on)


@router.post("/placements")
def post_placements(request: Request, body: PlacementsBody) -> dict[str, int]:
    return {"batch_id": apply_placements(_service(request), ACTOR, body)}
