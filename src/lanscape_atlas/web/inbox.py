"""The Inbox page: new devices waiting for a name, a trust decision or a claim.

``GET /inbox`` lists them; the POSTs name a device, mark it known or unwanted, or claim an
interface onto an existing device. Errors render inline (``Invalid`` as 422).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from lanscape_atlas.errors import Invalid
from lanscape_atlas.service import queries as q
from lanscape_atlas.web.common import (
    ACTOR,
    DEVICE_LIMIT,
    MAX_ID,
    Form,
    PathId,
    exc_message,
    form_text,
    get_service,
    redirect,
    render,
)

router = APIRouter(include_in_schema=False)


@dataclass(frozen=True)
class InboxItem:
    device: q.DeviceSummary
    interfaces: list[q.InterfaceView]


def _inbox_page(
    request: Request, flash: tuple[str, str] | None = None, status_code: int = 200
) -> HTMLResponse:
    svc = get_service(request)
    with svc.lock:
        items = [
            InboxItem(d, q.device_interfaces(svc.conn, d.id))
            for d in q.inbox(svc.conn, window_min=svc.ip_match_window_min)
        ]
        known = q.list_devices(
            svc.conn, trust="known", limit=DEVICE_LIMIT, window_min=svc.ip_match_window_min
        )
    return render(
        request,
        "inbox.html",
        {"nav": "inbox", "items": items, "known": known, "flash": flash},
        status_code,
    )


@router.get("/inbox", response_class=HTMLResponse)
def inbox_page(request: Request) -> HTMLResponse:
    return _inbox_page(request)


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
