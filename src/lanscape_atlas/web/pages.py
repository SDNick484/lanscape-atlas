"""Server-rendered web UI (spec section 8.1): Jinja2 templates plus HTMX.

This module only wires the pages together; each page lives in its own module:

====================  =====================================================
``devices``           Devices list (``/``, ``/partials/devices``) and the device page
``inbox``             Inbox (``/inbox``) and claiming an interface
``history``           History (``/history``) and undo
``topology_page``     Topology page and its ``/topology/*`` JSON endpoints
``status``            Status (``/status``): collectors, scanners, hidden devices
``find``              Find (Bluetooth candidates), included by ``web.app``
``floorplan``         Floor plan page and its writes, included by ``web.app``
``common``            Templating, CSRF, form helpers, ``PathId``, ``get_service``
====================  =====================================================

Pages are not behind the API token (the reverse proxy authenticates), so every
state-changing POST carries a CSRF token (see ``common``). Reads go through
``service.queries`` under ``service.lock``; writes go through ``Service`` with
``actor="user"``. Service errors are rendered as HTML by the page (``Invalid`` 422,
``UndoConflict`` and ``ScanRefused`` 409, inline); anything left over falls through to the
app-level handlers, which render HTML for page paths. The topology endpoints are the
exception: their errors are JSON, with the same 404/422/409 mapping as ``/api``.
"""

from __future__ import annotations

import mimetypes

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from lanscape_atlas.web import devices, history, icons, inbox, status, topology_page
from lanscape_atlas.web.common import HERE

# The order the page routers are included in. No two page paths overlap, so it is not
# load-bearing today; it is kept as it was when the pages were one router.
PAGE_ROUTERS = (
    devices.router,
    inbox.router,
    history.router,
    topology_page.router,
    status.router,
)

# Where the generated icons are served, and what the static mount is called. The route must
# be registered before the mount: a ``Mount("/static")`` answers every path under it, so a
# route added after it would never be reached (tests/test_pages.py checks the order).
ICON_ROUTE = "/static/icon-{size:int}.png"
STATIC_MOUNT = "/static"

# Python's mimetypes table may lack the manifest type (older 3.12 builds); StaticFiles reads it.
mimetypes.add_type("application/manifest+json", ".webmanifest")


def _icon(size: int) -> Response:
    if size not in icons.ICON_SIZES:
        raise HTTPException(status_code=404)
    return Response(
        icons.png(size), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"}
    )


def install(app: FastAPI) -> None:
    """Mount the static files and the page routes onto ``app``."""
    # Before the /static mount, so these generated icons win over the (absent) files.
    app.add_api_route(ICON_ROUTE, _icon, methods=["GET"], include_in_schema=False)
    app.mount(STATIC_MOUNT, StaticFiles(directory=HERE / "static"), name="static")
    for router in PAGE_ROUTERS:
        app.include_router(router)
