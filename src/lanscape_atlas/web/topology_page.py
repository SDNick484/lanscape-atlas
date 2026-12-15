"""The Topology page and the JSON endpoints it reads and writes.

The page uses ``/topology/*`` rather than ``/api``, which may need a bearer token the
browser does not have. These endpoints take and return JSON (CSRF token in
``X-CSRF-Token`` only) and their errors are JSON, with the same 404/422/409 mapping as
``/api`` (see ``app._wants_json``). Writes share their logic with the API (``web.topology``
and the ``Service``). The module is named ``topology_page`` because ``web.topology`` holds
the graph builder and request models both surfaces use.

The page has two graphs. ``/topology/data`` is the network graph; ``/topology/zwave/data`` is
the Z-Wave mesh (``zwave_api.mesh_payload``, the JSON of ``GET /api/v1/zwave/mesh``). They do
not mix: a device whose only interfaces are Z-Wave ones is drawn in the mesh and left out of
the network graph and its search. Without that, a Z-Wave switch (type "switch") would be
drawn as a network switch, and a user could wire it up as one.
"""

from __future__ import annotations

import sqlite3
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
from lanscape_atlas.web.zwave_api import hub_host, mesh_payload

router = APIRouter(include_in_schema=False)


def zwave_only_ids(conn: sqlite3.Connection) -> set[int]:
    """Devices with a Z-Wave interface and no other kind: they belong to the mesh graph only.

    A device that also has an IP-side interface (say the Hubitat hub itself, or a Z-Wave
    device someone has since given an address) stays on the network graph. A Z-Wave device
    that left the mesh is still Z-Wave only. The caller holds ``service.lock``.
    """
    return {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT device_id FROM interface WHERE kind = 'zwave' AND device_id NOT IN"
            " (SELECT device_id FROM interface WHERE kind != 'zwave')"
        )
    }


@router.get("/topology", response_class=HTMLResponse)
def topology_page(request: Request) -> HTMLResponse:
    # The Z-Wave tab exists only when [hubitat] is configured.
    zwave = request.app.state.settings.hubitat is not None
    return render(request, "topology.html", {"nav": "topology", "zwave": zwave})


@router.get("/topology/data")
def topology_data(request: Request) -> Graph:
    """``GET /api/v1/topology`` without the Z-Wave-only devices (see the module docstring)."""
    svc = get_service(request)
    with svc.lock:
        graph = topology_graph(svc.conn)
        hidden = zwave_only_ids(svc.conn)
    if not hidden:
        return graph
    nodes = [n for n in graph["nodes"] if n["id"] not in hidden]
    edges = [e for e in graph["edges"] if e["source"] not in hidden and e["target"] not in hidden]
    return {"nodes": nodes, "edges": edges, "places": graph["places"]}


@router.get("/topology/zwave/data")
def topology_zwave_data(request: Request) -> dict[str, Any]:
    """The Z-Wave mesh, the same JSON as ``GET /api/v1/zwave/mesh`` (same-origin, no token)."""
    svc = get_service(request)
    with svc.lock:
        return mesh_payload(
            svc.conn,
            hub_host=hub_host(request.app.state.settings),
            window_min=svc.ip_match_window_min,
        )


@router.get("/topology/search")
def topology_search(request: Request, q: SearchQuery = "") -> list[dict[str, Any]]:
    """Ranked device matches for the page's search box (see ``web.search``)."""
    svc = get_service(request)
    with svc.lock:
        found = search_devices(svc.conn, q, window_min=svc.ip_match_window_min)
        hidden = zwave_only_ids(svc.conn)
    return [r for r in found if r["device_id"] not in hidden]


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
