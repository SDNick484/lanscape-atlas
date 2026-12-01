"""The Find page (Phase 3 spec 6.1), "Not mine", and BLE unclaim from the device page.

``GET /find``, ``GET /partials/find``, ``POST /find/claim`` and ``POST /find/hide`` are
``async def``:
the aggregator is not thread-safe, so candidates are copied on the event loop and
all DB work runs in a worker thread. The device-page unclaim is a plain DB write.

The banner shows only when Bluetooth is configured, the HA connection is down and has
been for more than ``BANNER_AFTER``. The client stamps ``since`` at start, so a
never-connected client counts from startup; ``since is None`` (not started) shows none.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from lanscape_atlas.bluetooth.aggregator import visible_candidates
from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.service import Service
from lanscape_atlas.service import ble_queries as bq
from lanscape_atlas.service import queries as q
from lanscape_atlas.web.ble_api import (
    age_seconds,
    ago,
    candidate_dict,
    hide_candidate,
    require_candidate,
    where,
)
from lanscape_atlas.web.common import (
    ACTOR,
    DEVICE_LIMIT,
    MAX_ID,
    Form,
    PathId,
    QueryId,
    clean_text,
    exc_message,
    form_text,
    get_service,
    redirect,
    render,
)

BANNER_AFTER = timedelta(minutes=2)
STALE_MESSAGE = "That device is no longer in range; nothing was claimed."
PICK_MESSAGE = "Choose a candidate to claim."
STALE_HIDE_MESSAGE = "That device is no longer in range; nothing was hidden."
HIDE_PICK_MESSAGE = "Choose a candidate to hide."
HIDDEN_FLASH = "Hidden {label}. Undo it from History or the Status page."
BADGE_LABELS = {
    "steady": "Steady",
    "intermittent": "Intermittent",
    "not_heard_24h": "Not heard in 24 h",
}
INTERMITTENT_HINT = "Heard only sometimes — pressed, idle, or throttled"

router = APIRouter(include_in_schema=False)


@dataclass(frozen=True)
class RowView:
    device_id: int
    name: str | None
    type: str | None
    where: str | None
    age: str | None
    rssi: int | None
    badge: str
    badge_label: str


def _row_view(row: bq.FindRow, now: Any) -> RowView:
    age = age_seconds(row, now)
    return RowView(
        device_id=row.device_id,
        name=row.name,
        type=row.type,
        where=where(row.last) if row.last else None,
        age=None if age is None else ago(age),
        rssi=row.last.rssi if row.last else None,
        badge=row.badge,
        badge_label=BADGE_LABELS[row.badge],
    )


def _banner(request: Request, now: Any) -> str | None:
    runtime = request.app.state.bluetooth
    if runtime is None:
        return None
    status = runtime.status()
    if status.connected or status.since is None or now - status.since <= BANNER_AFTER:
        return None
    text = "Home Assistant is unreachable — Bluetooth sightings are stale."
    return f"{text} {status.last_error}" if status.last_error else text


def _db_context(svc: Service, search: str | None, with_candidates: bool) -> dict[str, Any]:
    now = svc.clock()
    devices: list[Any] = []
    scanners: dict[str, tuple[str | None, str | None]] = {}
    with svc.lock:
        rows = bq.find(svc.conn, search, now=now)
        if with_candidates:
            devices = q.list_devices(
                svc.conn, limit=DEVICE_LIMIT, window_min=svc.ip_match_window_min
            )
            scanners = bq.scanner_labels(svc.conn)
    return {"rows": [_row_view(r, now) for r in rows], "devices": devices, "scanners": scanners}


async def _context(
    request: Request, search: str | None, *, full: bool, weak: bool = False
) -> dict[str, Any]:
    svc = get_service(request)
    runtime = request.app.state.bluetooth
    now = svc.clock()
    # Aggregator: loop only. Copy the candidates before leaving the loop.
    view = visible_candidates(
        [] if runtime is None else runtime.aggregator.candidates(),
        min_rssi=request.app.state.settings.bluetooth.candidate_min_rssi,
        include_weak=weak,
        exclude=None if runtime is None else runtime.is_hidden,
    )
    found = view.shown
    ctx = await run_in_threadpool(_db_context, svc, search, full and bool(found))
    scanners = ctx.pop("scanners")
    candidates = []
    for c in found:
        d = candidate_dict(c)
        d["age"] = ago(max(0, int((now - c.last_heard).total_seconds())))
        d["scanner_name"], d["scanner_room"] = scanners.get(c.source, (None, None))
        candidates.append(d)
    ctx.update(
        configured=runtime is not None,
        banner=_banner(request, now),
        candidates=candidates,
        weak_count=view.weak,
        show_weak=weak,
        min_rssi=request.app.state.settings.bluetooth.candidate_min_rssi,
        q=search or "",
        intermittent_hint=INTERMITTENT_HINT,
    )
    return ctx


def _find_page(
    request: Request,
    ctx: dict[str, Any],
    flash: tuple[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(request, "find.html", {"nav": "find", "flash": flash, **ctx}, status_code)


@router.get("/find", response_class=HTMLResponse)
async def find_page(
    request: Request,
    q: str | None = None,
    claimed: QueryId = None,
    weak: bool = False,
    hidden: QueryId = None,
) -> Response:
    ctx = await _context(request, q, full=True, weak=weak)
    flash = None
    if claimed is not None:
        name = await run_in_threadpool(_device_name, get_service(request), claimed)
        flash = ("ok", f"Claimed as {name}.")
    elif hidden is not None:
        label = await run_in_threadpool(_hidden_label, get_service(request), hidden)
        if label is not None:  # unhidden since: no flash
            flash = ("ok", HIDDEN_FLASH.format(label=label))
    return _find_page(request, ctx, flash)


@router.get("/partials/find", response_class=HTMLResponse)
async def find_partial(request: Request, q: str | None = None) -> Response:
    # Claimed rows only; the candidate list is not part of the partial.
    ctx = await _context(request, q, full=False)
    return render(request, "_find_rows.html", ctx)


def _device_name(svc: Service, device_id: int) -> str:
    with svc.lock:
        row = svc.conn.execute("SELECT name FROM device WHERE id = ?", (device_id,)).fetchone()
    return (row[0] if row and row[0] else f"device {device_id}") if row else "a device"


def _hidden_label(svc: Service, hidden_id: int) -> str | None:
    with svc.lock:
        row = svc.conn.execute("SELECT label FROM ble_hidden WHERE id = ?", (hidden_id,)).fetchone()
    return None if row is None else str(row[0])


def _claim_args(form: FormData) -> tuple[int | None, str | None, str | None]:
    """``(device_id, new_name, new_type)`` from the claim form; ``Invalid`` if unusable."""
    raw = (form_text(form, "device_id") or "").strip()
    name = clean_text(form_text(form, "new_name"))
    kind = clean_text(form_text(form, "new_type"))
    if raw and name:
        raise Invalid("Choose an existing device or give a new name, not both.")
    if raw:
        if not raw.isdigit() or not 1 <= int(raw) <= MAX_ID:
            raise Invalid("Choose a device to attach to.")
        return int(raw), None, None
    if not name or not kind:
        raise Invalid("Choose an existing device, or give a name and a type for a new one.")
    return None, name, kind


@router.post("/find/claim", response_model=None)
async def find_claim(request: Request, form: Form) -> Response:
    svc = get_service(request)
    runtime = request.app.state.bluetooth
    try:
        device_id, new_name, new_type = _claim_args(form)
        key = (form_text(form, "identity") or "").strip()
        if not key:
            raise Invalid(PICK_MESSAGE)
        try:
            identity = require_candidate(runtime, key)
        except Invalid:
            raise Invalid(STALE_MESSAGE) from None
        claimed, _ = await run_in_threadpool(
            lambda: svc.claim_ble(
                ACTOR, identity, device_id=device_id, new_name=new_name, new_type=new_type
            )
        )
    except Invalid as e:
        # Re-render the view the form came from, so a weak candidate stays listed.
        weak = (form_text(form, "weak") or "") == "1"
        ctx = await _context(request, None, full=True, weak=weak)
        return _find_page(request, ctx, ("error", exc_message(e)), 422)
    return redirect(request, f"/find?claimed={claimed}")


@router.post("/find/hide", response_model=None)
async def find_hide(request: Request, form: Form) -> Response:
    """ "Not mine": hide one candidate (its row's button submits the separate hide form)."""
    weak = (form_text(form, "weak") or "") == "1"
    try:
        key = (form_text(form, "identity") or "").strip()
        if not key:
            raise Invalid(HIDE_PICK_MESSAGE)
        try:
            done = await hide_candidate(
                get_service(request), request.app.state.bluetooth, ACTOR, key
            )
        except NotFound:
            raise Invalid(STALE_HIDE_MESSAGE) from None
    except Invalid as e:
        ctx = await _context(request, None, full=True, weak=weak)
        return _find_page(request, ctx, ("error", exc_message(e)), 422)
    return redirect(request, ("/find?weak=1&" if weak else "/find?") + f"hidden={done['id']}")


@router.post("/devices/{device_id}/ble/{identity_id}/unclaim", response_model=None)
def unclaim(request: Request, device_id: PathId, identity_id: PathId, form: Form) -> Response:
    svc = get_service(request)
    with svc.lock:
        owned = {i["id"] for i in bq.identities(svc.conn, device_id)}
    if identity_id not in owned:
        raise NotFound(f"device {device_id} has no Bluetooth identity {identity_id}")
    svc.unclaim_ble(ACTOR, identity_id)
    return redirect(request, f"/devices/{device_id}")
