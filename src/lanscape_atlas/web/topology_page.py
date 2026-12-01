"""The Topology page and the JSON endpoints it reads and writes.

The page uses ``/topology/*`` rather than ``/api``, which may need a bearer token the
browser does not have. These endpoints take and return JSON (CSRF token in
``X-CSRF-Token`` only) and their errors are JSON, with the same 404/422/409 mapping as
``/api`` (see ``app._wants_json``). Writes share their logic with the API (``web.topology``
and the ``Service``). The module is named ``topology_page`` because ``web.topology`` holds
the graph builder and request models both surfaces use.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from lanscape_atlas.web.common import ACTOR, CsrfHeader, PathId, get_service, render
from lanscape_atlas.web.search import SearchQuery, search_devices
from lanscape_atlas.web.topology import (
    Graph,
    LayoutBody,
    LinkBody,
    PlaceholderBody,
    add_link,
    create_placeholder,
    topology_graph,
)

router = APIRouter(include_in_schema=False)


@router.get("/topology", response_class=HTMLResponse)
def topology_page(request: Request) -> HTMLResponse:
    return render(request, "topology.html", {"nav": "topology"})


@router.get("/topology/data")
def topology_data(request: Request) -> Graph:
    """Same JSON as ``GET /api/v1/topology``."""
    svc = get_service(request)
    with svc.lock:
        return topology_graph(svc.conn)


@router.get("/topology/search")
def topology_search(request: Request, q: SearchQuery = "") -> list[dict[str, Any]]:
    """Ranked device matches for the page's search box (see ``web.search``)."""
    svc = get_service(request)
    with svc.lock:
        return search_devices(svc.conn, q, window_min=svc.ip_match_window_min)


@router.post("/topology/layout", dependencies=[CsrfHeader])
def topology_layout(request: Request, body: LayoutBody) -> dict[str, int]:
    return {"updated": get_service(request).save_topology_layout(body.positions)}


@router.post("/topology/links", dependencies=[CsrfHeader])
def topology_add_link(request: Request, body: LinkBody) -> dict[str, int]:
    return add_link(get_service(request), ACTOR, body)


@router.post("/topology/links/{link_id}/delete", dependencies=[CsrfHeader])
def topology_remove_link(request: Request, link_id: PathId) -> dict[str, int]:
    return {"batch_id": get_service(request).remove_link(ACTOR, link_id)}


@router.post("/topology/placeholder", dependencies=[CsrfHeader])
def topology_placeholder(request: Request, body: PlaceholderBody) -> dict[str, int]:
    return create_placeholder(get_service(request), ACTOR, body)
