"""The Status page: collectors, ingest counts, notification health, scanners, hidden devices.

``GET /status`` shows them; the POSTs link or unlink a Bluetooth scanner and unhide a hidden
device, each redirecting back with a one-line confirmation.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from lanscape_atlas import __version__
from lanscape_atlas.build_info import deployed_commit
from lanscape_atlas.errors import Invalid
from lanscape_atlas.service import ble_queries as bq
from lanscape_atlas.service import queries as q
from lanscape_atlas.web.ble_api import ago
from lanscape_atlas.web.common import (
    ACTOR,
    DEVICE_LIMIT,
    MAX_ID,
    Form,
    PathId,
    form_text,
    get_service,
    redirect,
    render,
)

router = APIRouter(include_in_schema=False)


SCANNER_FLASH = {
    "linked": "Scanner linked.",
    "unlinked": "Scanner unlinked.",
    "unchanged": "No change.",
}


UNHIDDEN_FLASH = "Unhidden. It is listed on Find again while it is in range."


@router.get("/status", response_class=HTMLResponse)
def status_page(
    request: Request, scanner: str | None = None, unhidden: str | None = None
) -> HTMLResponse:
    svc = get_service(request)
    now = svc.clock()
    with svc.lock:
        collectors = q.collector_status(svc.conn)
        runs = [
            dict(r)
            for r in svc.conn.execute(
                "SELECT name, run_at, run_created, run_updated, run_unattached, run_dropped"
                " FROM collector_status WHERE run_at IS NOT NULL ORDER BY name"
            ).fetchall()
        ]
        counts = q.device_counts(svc.conn)
        scanners = bq.scanners(svc.conn)
        hidden = bq.hidden(svc.conn)
        devices = (
            q.list_devices(svc.conn, limit=DEVICE_LIMIT, window_min=svc.ip_match_window_min)
            if scanners
            else []
        )
    names = {d.id: d.name or "(unnamed)" for d in devices}
    rows = [
        {
            "s": s,
            "suggested": [(i, names.get(i, f"#{i}")) for i in s.suggestions if i != s.device_id],
            "linked_suggested": s.device_id in s.suggestions,
            "others": [d for d in devices if d.id not in s.suggestions and d.id != s.device_id],
            "age": ago(max(0, int((now - s.last_seen).total_seconds()))),
        }
        for s in scanners
    ]
    msg = UNHIDDEN_FLASH if unhidden == "1" else SCANNER_FLASH.get(scanner or "")
    notifier = getattr(request.app.state, "notifier", None)
    return render(
        request,
        "status.html",
        {
            "nav": "status",
            "collectors": collectors,
            "runs": runs,
            "counts": counts,
            "scanners": rows,
            "hidden": hidden,
            "notify": notifier.health() if notifier is not None else None,
            "build": {"version": __version__, "commit": deployed_commit()},
            "flash": ("ok", msg) if msg else None,
        },
    )


@router.post("/status/scanners/{scanner_id}/link", response_model=None)
def status_link_scanner(request: Request, scanner_id: PathId, form: Form) -> Response:
    raw = form_text(form, "device_id") or ""
    try:
        device_id = int(raw) if raw.strip() else None
    except ValueError:
        raise Invalid("device_id must be a number or empty") from None
    if device_id is not None and not 1 <= device_id <= MAX_ID:
        raise Invalid("device_id out of range")
    batch = get_service(request).link_scanner(ACTOR, scanner_id, device_id)
    outcome = "unchanged" if batch == 0 else ("linked" if device_id is not None else "unlinked")
    return redirect(request, f"/status?scanner={outcome}")


@router.post("/status/ble-hidden/{hidden_id}/unhide", response_model=None)
def status_unhide_ble(request: Request, hidden_id: PathId, form: Form) -> Response:
    get_service(request).unhide_ble(ACTOR, hidden_id)
    return redirect(request, "/status?unhidden=1")
