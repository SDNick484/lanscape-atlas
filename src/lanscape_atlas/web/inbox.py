"""The Inbox page: new devices waiting for a name, a trust decision or a claim.

``GET /inbox`` lists them; the POSTs name a device, mark it known or unwanted (one device, or
the ticked ones in one batch: ``POST /inbox/bulk``), or claim an interface onto an existing
device. Errors render inline (``Invalid`` as 422, ``NotFound`` as 404).

A claim picks its target with a search field. Without JavaScript the field is a GET form
(``/inbox?claim=<interface id>&q=...``) and the page lists the ranked matches, each a button
that POSTs the claim. ``atlas-inbox.js`` turns the field into a combobox over
``GET /inbox/search`` and adds *Select all*. The page has no live refresh (no ``hx-trigger``),
so a ``atlas:devices`` event never re-renders the list and never clears a ticked checkbox.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.service import queries as q
from lanscape_atlas.service import zwave_queries as zq
from lanscape_atlas.service.core import BULK_TRUST_MAX
from lanscape_atlas.web.common import (
    ACTOR,
    MAX_ID,
    Form,
    PathId,
    QueryId,
    exc_message,
    form_text,
    get_service,
    redirect,
    render,
)
from lanscape_atlas.web.search import SearchQuery, search_devices

router = APIRouter(include_in_schema=False)


@dataclass(frozen=True)
class ZwaveInbox:
    """What the Inbox shows for a Z-Wave device where the MAC and IP would be."""

    interface_id: int  # the Z-Wave interface a **Replaces** button claims onto the old device
    room: str | None  # Hubitat's name for its room
    replaces: list[tuple[int, str]]  # devices that left the mesh under the same Hubitat name


@dataclass(frozen=True)
class InboxItem:
    device: q.DeviceSummary
    interfaces: list[q.InterfaceView]
    zwave: ZwaveInbox | None = None


@dataclass(frozen=True)
class ClaimSearch:
    """The no-JavaScript claim search: matches for ``q`` that ``interface_id`` could move onto."""

    interface_id: int
    q: str
    results: list[dict[str, Any]]


def _item(conn: sqlite3.Connection, d: q.DeviceSummary, rooms: dict[int, str]) -> InboxItem:
    """One Inbox entry. A device with a Z-Wave interface also gets its room and replace buttons."""
    interfaces = q.device_interfaces(conn, d.id)
    live = next((i for i in interfaces if i.kind == "zwave"), None)
    if live is None:
        return InboxItem(d, interfaces)
    room_id = str(live.hints.get("hubitat_room_id", ""))
    room = rooms.get(int(room_id)) if room_id.isdigit() else None
    return InboxItem(
        d, interfaces, ZwaveInbox(live.id, room, zq.replacement_candidates(conn, d.id))
    )


def _inbox_page(
    request: Request,
    flash: tuple[str, str] | None = None,
    status_code: int = 200,
    *,
    claim: int | None = None,
    q_text: str = "",
    select_all: bool = False,
) -> HTMLResponse:
    svc = get_service(request)
    search: ClaimSearch | None = None
    with svc.lock:
        rooms = {
            int(r[0]): str(r[1]) for r in svc.conn.execute("SELECT id, name FROM hubitat_room")
        }
        items = [
            _item(svc.conn, d, rooms) for d in q.inbox(svc.conn, window_min=svc.ip_match_window_min)
        ]
        if claim is not None and q_text.strip():
            owner = next(
                (it.device.id for it in items if any(i.id == claim for i in it.interfaces)), None
            )
            if owner is not None:
                hits = search_devices(svc.conn, q_text, window_min=svc.ip_match_window_min)
                search = ClaimSearch(
                    claim, q_text.strip(), [h for h in hits if h["device_id"] != owner]
                )
    return render(
        request,
        "inbox.html",
        {
            "nav": "inbox",
            "items": items,
            "search": search,
            "select_all": select_all,
            "bulk_max": BULK_TRUST_MAX,
            "flash": flash,
        },
        status_code,
    )


@router.get("/inbox", response_class=HTMLResponse)
def inbox_page(
    request: Request,
    claim: QueryId = None,
    q: SearchQuery = "",
    select: str = "",
) -> HTMLResponse:
    return _inbox_page(request, claim=claim, q_text=q, select_all=select == "all")


@router.get("/inbox/search")
def inbox_search(request: Request, q: SearchQuery = "") -> list[dict[str, Any]]:
    """Ranked device matches for the claim search field (see ``web.search``)."""
    svc = get_service(request)
    with svc.lock:
        return search_devices(svc.conn, q, window_min=svc.ip_match_window_min)


@router.post("/inbox/bulk", response_model=None)
def inbox_bulk(request: Request, form: Form) -> Response:
    """Mark every ticked device known or unwanted: one batch, one History entry, one Undo."""
    action = form_text(form, "action") or ""
    try:
        if action not in ("known", "unwanted"):
            raise Invalid("choose Mark known or Mark unwanted")
        raw = [v for v in form.getlist("device_id") if isinstance(v, str)]
        ids: list[int] = []
        for value in raw:
            value = value.strip()
            if not value.isdigit() or not 1 <= int(value) <= MAX_ID:
                raise Invalid(f"not a device id: {value[:40]!r}")
            ids.append(int(value))
        if not ids:
            raise Invalid("tick at least one device first")
        get_service(request).set_trust(ACTOR, ids, action)
    except Invalid as e:
        return _inbox_page(request, ("error", exc_message(e)), 422)
    except NotFound as e:
        return _inbox_page(request, ("error", exc_message(e)), 404)
    return redirect(request, "/inbox")


@router.post("/inbox/{device_id}/name", response_model=None)
def inbox_name(request: Request, device_id: PathId, form: Form) -> Response:
    name = form_text(form, "name") or ""
    fields: dict[str, Any] = {"name": name}
    kind = form_text(form, "type")
    if kind is not None and kind.strip():
        fields["type"] = kind
    try:
        if not name.strip():
            raise Invalid("name must not be empty")
        get_service(request).update_device(ACTOR, device_id, fields)
    except Invalid as e:
        return _inbox_page(request, ("error", exc_message(e)), 422)
    return redirect(request, "/inbox")


@router.post("/inbox/{device_id}/{action}", response_model=None)
def inbox_action(request: Request, device_id: PathId, action: str, form: Form) -> Response:
    if action not in ("known", "unwanted"):
        raise HTTPException(status_code=404, detail=f"unknown inbox action {action!r}")
    get_service(request).update_device(ACTOR, device_id, {"trust": action})
    return redirect(request, "/inbox")


@router.post("/interfaces/{interface_id}/claim", response_model=None)
def claim(request: Request, interface_id: PathId, form: Form) -> Response:
    raw = (form_text(form, "device_id") or "").strip()
    try:
        if not raw.isdigit() or not 1 <= int(raw) <= MAX_ID:
            raise Invalid("choose a device to claim the interface onto")
        get_service(request).claim_interface(ACTOR, interface_id, int(raw))
    except Invalid as e:
        return _inbox_page(request, ("error", exc_message(e)), 422)
    return redirect(request, "/inbox")
