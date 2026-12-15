"""The Devices pages: the filtered list (``/``), one device's page and its writes.

``GET /`` and ``GET /partials/devices`` are the list (filters, sort, paging);
``/devices/{id}`` is the device page: save, deep scan, roaming and the forget
confirmation. Reads go through ``service.queries`` under ``service.lock``; writes go
through ``Service`` with ``actor="user"``. ``Invalid`` and the scan/stale refusals render
inline (422 and 409); anything left over falls through to the app-level handlers.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from lanscape_atlas.clock import parse_iso
from lanscape_atlas.collectors.nmap import ScanRefused
from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.ingest.zwave import OK_STATE
from lanscape_atlas.service import Placement, Service, StaleWrite
from lanscape_atlas.service import ble_queries as bq
from lanscape_atlas.service import queries as q
from lanscape_atlas.service import zwave_queries as zq
from lanscape_atlas.web.ble_api import ago, where
from lanscape_atlas.web.common import (
    ACTOR,
    MAX_PAGE,
    Form,
    PathId,
    clean_text,
    exc_message,
    form_text,
    get_service,
    redirect,
    render,
)
from lanscape_atlas.web.deep_scan import start_deep_scan
from lanscape_atlas.web.floorplan_api import STALE_MESSAGE

# Device page form: free-text fields ("" clears) and the two enumerations.
TEXT_FIELDS = ("name", "type", "icon", "owner", "notes")
CHOICE_FIELDS = ("trust", "scan_policy")
TRUST_CHOICES = ("new", "known", "unwanted")
SCAN_POLICY_CHOICES = ("normal", "never")
_STRIP_HOURS = 24
# The Z-Wave panel's history window and its signal sparkline (an inline SVG, 240 by 48).
ZWAVE_DAYS = 30
SPARK_W = 240
SPARK_H = 48
SPARK_PAD = 3
# The sparkline's signal axis runs from 0 dB at the top down to this, or lower if a sample is.
SPARK_FLOOR_DB = -30
# One page of the Devices list (rows).
DEVICE_PAGE_SIZE = 200

router = APIRouter(include_in_schema=False)


# ------------------------------------------------------------------ devices


@dataclass(frozen=True)
class DeviceFilters:
    online: bool | None = None
    type: str | None = None
    trust: str | None = None
    place: str | None = None
    ap_node: str | None = None
    q: str | None = None
    sort: str = "id"
    desc: bool = False
    page: int = 1
    raw: dict[str, str] = field(default_factory=dict)

    def query(self, **overrides: str) -> str:
        params = {k: v for k, v in {**self.raw, **overrides}.items() if v}
        return urlencode(params)


SORT_KEYS: dict[str, Callable[[q.DeviceSummary], Any]] = {
    "id": lambda d: d.id,
    "online": lambda d: (not d.online, d.id),
    "name": lambda d: ((d.name or "").lower(), d.id),
    "ipv4": lambda d: (d.ipv4 is None, int(ipaddress.IPv4Address(d.ipv4)) if d.ipv4 else 0),
    "vendor": lambda d: ((d.vendor or "").lower(), d.id),
    "place": lambda d: ((d.place or "").lower(), d.id),
    "services": lambda d: (d.service_count, d.id),
    "last_seen": lambda d: (d.last_seen, d.id),
}


def device_filters(
    online: Annotated[str | None, Query()] = None,
    type: Annotated[str | None, Query()] = None,
    trust: Annotated[str | None, Query()] = None,
    place: Annotated[str | None, Query()] = None,
    ap_node: Annotated[str | None, Query()] = None,
    q_: Annotated[str | None, Query(alias="q")] = None,
    sort: Annotated[str | None, Query()] = None,
    dir: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
) -> DeviceFilters:
    """Same filters as ``GET /api/v1/devices``; empty values (from the GET form) mean none."""
    flag = (online or "").strip().lower()
    if flag not in ("", "true", "false"):
        raise HTTPException(status_code=422, detail="online must be true or false")
    sort_key = sort if sort in SORT_KEYS else "id"
    raw = {
        "online": flag,
        "type": (type or "").strip(),
        "trust": (trust or "").strip(),
        "place": (place or "").strip(),
        "ap_node": (ap_node or "").strip(),
        "q": (q_ or "").strip(),
        "sort": "" if sort_key == "id" else sort_key,
        "dir": "desc" if dir == "desc" else "",
    }
    return DeviceFilters(
        online=None if not flag else flag == "true",
        type=raw["type"] or None,
        trust=raw["trust"] or None,
        place=raw["place"] or None,
        ap_node=raw["ap_node"] or None,
        q=raw["q"] or None,
        sort=sort_key,
        desc=dir == "desc",
        page=page,
        raw=raw,
    )


Filters = Annotated[DeviceFilters, Depends(device_filters)]


@dataclass(frozen=True)
class DeviceListing:
    """One page of the filtered Devices list plus where it sits in the whole."""

    devices: list[q.DeviceSummary]
    aps: dict[str, tuple[int, str | None]]
    total: int
    page: int
    pages: int

    @property
    def first(self) -> int:
        return (self.page - 1) * DEVICE_PAGE_SIZE + 1 if self.devices else 0

    @property
    def last(self) -> int:
        return (self.page - 1) * DEVICE_PAGE_SIZE + len(self.devices)


def _filter_kwargs(svc: Service, f: DeviceFilters) -> dict[str, Any]:
    """The ``service.queries`` keyword arguments for the filters (shared by list and export)."""
    return {
        "online": f.online,
        "type": f.type,
        "trust": f.trust,
        "place": f.place,
        "ap_node": f.ap_node,
        "q": f.q,
        "window_min": svc.ip_match_window_min,
    }


def _matching(svc: Service, f: DeviceFilters) -> list[q.DeviceSummary]:
    """Every device the filters match, in the order the list shows them, with no page cut."""
    filters = _filter_kwargs(svc, f)
    with svc.lock:
        if f.sort == "id":
            return q.list_devices(svc.conn, limit=None, descending=f.desc, **filters)
        everything = q.list_devices(svc.conn, limit=None, **filters)
    return sorted(everything, key=SORT_KEYS[f.sort], reverse=f.desc)


def _devices(svc: Service, f: DeviceFilters) -> DeviceListing:
    """One page of filtered, sorted rows plus ``{AP MAC: (device id, name)}`` for the AP column.

    Sorting by id pages in SQL. Any other sort needs the whole filtered set to order it
    before the page is cut, so that set is loaded and sliced.
    """
    filters = _filter_kwargs(svc, f)
    with svc.lock:
        total = q.count_devices(svc.conn, **filters)
        pages = max(1, -(-total // DEVICE_PAGE_SIZE))
        page = min(f.page, pages)  # a stale link past the end shows the last page
        start = (page - 1) * DEVICE_PAGE_SIZE
        if f.sort == "id":
            rows = q.list_devices(
                svc.conn, limit=DEVICE_PAGE_SIZE, offset=start, descending=f.desc, **filters
            )
        else:
            everything = q.list_devices(svc.conn, limit=None, **filters)
            ordered = sorted(everything, key=SORT_KEYS[f.sort], reverse=f.desc)
            rows = ordered[start : start + DEVICE_PAGE_SIZE]
        aps = q.ap_device_names(svc.conn, (d.ap_node for d in rows))
    return DeviceListing(rows, aps, total, page, pages)


@router.get("/", response_class=HTMLResponse)
def devices_page(request: Request, filters: Filters) -> HTMLResponse:
    listing = _devices(get_service(request), filters)
    return render(
        request,
        "devices.html",
        {"nav": "devices", "listing": listing, "f": filters, "sort_keys": SORT_KEYS},
    )


@router.get("/partials/devices", response_class=HTMLResponse)
def devices_partial(request: Request, filters: Filters) -> HTMLResponse:
    listing = _devices(get_service(request), filters)
    return render(
        request,
        "_device_rows.html",
        {"devices": listing.devices, "aps": listing.aps, "f": filters},
    )


# --------------------------------------------------------------- export

# Columns of the CSV and the keys of each JSON object, in this order.
EXPORT_FIELDS = (
    "id",
    "name",
    "trust",
    "online",
    "type",
    "icon",
    "ipv4",
    "macs",
    "vendor",
    "place",
    "ap_node",
    "band",
    "services",
    "last_seen",
)
EXPORT_TYPES = {"csv": "text/csv; charset=utf-8", "json": "application/json"}
# A spreadsheet runs a cell that starts with one of these as a formula. OWASP's list also
# includes tab and carriage return, which some spreadsheets treat the same way.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _export_row(d: q.DeviceSummary) -> dict[str, Any]:
    return {
        "id": d.id,
        "name": d.name,
        "trust": d.trust,
        "online": d.online,
        "type": d.type,
        "icon": d.icon,
        "ipv4": d.ipv4,
        "macs": d.macs,
        "vendor": d.vendor,
        "place": d.place,
        "ap_node": d.ap_node,
        "band": d.band,
        "services": d.service_count,
        "last_seen": d.last_seen,
    }


def _csv_cell(value: Any) -> str:
    """A cell as text. Device names and vendors come off the LAN, so a formula is defused."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        value = ";".join(value)
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return str(value)


def _export_csv(rows: list[q.DeviceSummary]) -> Iterator[str]:
    line = io.StringIO()
    writer = csv.writer(line)

    def emit(cells: list[str]) -> str:
        line.seek(0)
        line.truncate(0)
        writer.writerow(cells)
        return line.getvalue()

    yield emit(list(EXPORT_FIELDS))
    for d in rows:
        yield emit([_csv_cell(v) for v in _export_row(d).values()])


def _export_json(rows: list[q.DeviceSummary]) -> Iterator[str]:
    yield "["
    for i, d in enumerate(rows):
        yield ("" if i == 0 else ",") + json.dumps(_export_row(d))
    yield "]"


def _export(request: Request, f: DeviceFilters, fmt: str) -> StreamingResponse:
    """The filtered Devices list as a download. Not capped at ``DEVICE_PAGE_SIZE``."""
    rows = _matching(get_service(request), f)
    body = _export_csv(rows) if fmt == "csv" else _export_json(rows)
    return StreamingResponse(
        body,
        media_type=EXPORT_TYPES[fmt],
        headers={"Content-Disposition": f'attachment; filename="devices.{fmt}"'},
    )


# These must sit above ``/devices/{device_id}``, which would otherwise match ``export.csv``.
@router.get("/devices/export.csv")
def devices_export_csv(request: Request, filters: Filters) -> StreamingResponse:
    return _export(request, filters, "csv")


@router.get("/devices/export.json")
def devices_export_json(request: Request, filters: Filters) -> StreamingResponse:
    return _export(request, filters, "json")


# -------------------------------------------------------------- device page


def _or(value: str | None, fallback: str) -> str:
    return fallback if value is None else value


def _form_values(view: q.DeviceView) -> dict[str, str]:
    values = {f: getattr(view, f) or "" for f in TEXT_FIELDS}
    values.update(place=view.place or "", trust=view.trust, scan_policy=view.scan_policy)
    values["notify_presence"] = "on" if view.notify_presence else "off"
    return values


@dataclass(frozen=True)
class DevicePage:
    view: q.DeviceView
    aps: dict[str, tuple[int, str | None]]
    roaming: bool = False
    ble: dict[str, Any] | None = None
    zwave: list[dict[str, Any]] = field(default_factory=list)


def _device_page(
    request: Request,
    page: DevicePage,
    *,
    values: dict[str, str] | None = None,
    origs: dict[str, str] | None = None,
    flash: tuple[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    current = _form_values(page.view)
    return render(
        request,
        "device.html",
        {
            "nav": "devices",
            "d": page.view,
            "aps": page.aps,
            "roaming": page.roaming,
            "ble": page.ble,
            "zwave": page.zwave,
            "weak_db": zq.WEAK_RSSI_DB,
            "values": values or current,
            "origs": origs or current,
            "trust_choices": TRUST_CHOICES,
            "scan_policy_choices": SCAN_POLICY_CHOICES,
            "flash": flash,
            "deep_scan": request.app.state.deep_scan_status.get(page.view.id),
        },
        status_code,
    )


def _load_view(svc: Service, device_id: int) -> DevicePage:
    with svc.lock:
        view = q.get_device(svc.conn, device_id, window_min=svc.ip_match_window_min)
        aps = q.ap_device_names(svc.conn, (i.ap_node for i in view.interfaces))
        row = svc.conn.execute("SELECT roaming FROM device WHERE id = ?", (device_id,)).fetchone()
        ble = _ble_section(svc, device_id)
        now = svc.clock()
        zwave = [_zwave_panel(v, now) for v in zq.device_zwave(svc.conn, device_id, now=now)]
    return DevicePage(view, aps, bool(row[0]), ble, zwave)


def _state_label(v: zq.ZwaveInterfaceView) -> str:
    """``In the mesh``, ``Failed (Hubitat: <raw state>)`` or ``Left the mesh on <date>``.

    Hubitat's raw ``nodeState`` is shown as it came, so a value this code has never seen
    (``INITIALIZING``) reads as itself and counts as not OK.
    """
    if not v.in_mesh:
        return f"Left the mesh on {(v.left_at or '')[:10]}"
    raw = v.state.get("node_state")
    if raw == OK_STATE:
        return "In the mesh"
    return f"Failed (Hubitat: {raw or 'no state'})"


def _route_text(v: zq.ZwaveInterfaceView) -> str:
    """``Hub → Scene Controller → Bathroom Light → this``; ``No route`` with fewer than two ids."""
    if len(v.route_names) < 2:
        return "No route"
    return zq.ROUTE_ARROW.join([*v.route_names[:-1], "this"])


def _sparkline(samples: list[dict[str, Any]], now: datetime, days: int) -> dict[str, Any] | None:
    """Signal over the window as SVG coordinates, or None with no signal reading in it.

    Server-rendered so the page needs no script. Time runs left to right across ``days``
    days ending at ``now``; 0 dB is the top and the weak mark (``WEAK_RSSI_DB``) is drawn as a
    dashed line.
    """
    readings: list[tuple[str, int]] = [
        (s["at"], int(s["rssi_db"])) for s in samples if s.get("rssi_db") is not None
    ]
    if not readings:
        return None
    start = now.timestamp() - days * 86400
    span = days * 86400
    floor: int = min(SPARK_FLOOR_DB, *(r for _, r in readings))
    inner_h = SPARK_H - 2 * SPARK_PAD

    def y_of(db: float) -> float:
        return SPARK_PAD + (0 - db) / (0 - floor) * inner_h

    points = []
    for at, rssi in readings:
        frac = (parse_iso(at).timestamp() - start) / span
        points.append((round(min(max(frac, 0.0), 1.0) * SPARK_W, 1), round(y_of(rssi), 1)))
    return {
        "width": SPARK_W,
        "height": SPARK_H,
        "points": " ".join(f"{x},{y}" for x, y in points),
        "last": points[-1],
        "weak_y": round(y_of(zq.WEAK_RSSI_DB), 1),
        "low": min(r for _, r in readings),
        "high": max(r for _, r in readings),
        "count": len(readings),
    }


def _zwave_panel(v: zq.ZwaveInterfaceView, now: datetime) -> dict[str, Any]:
    return {
        "v": v,
        "state_label": _state_label(v),
        "ok": v.in_mesh and v.state.get("node_state") == OK_STATE,
        "route": _route_text(v),
        "spark": _sparkline(v.samples, now, ZWAVE_DAYS),
    }


def _ble_section(svc: Service, device_id: int) -> dict[str, Any] | None:
    """Last heard, the 24 h strip and identities; ``None`` when nothing is claimed.

    The caller holds ``svc.lock``.
    """
    idents = bq.identities(svc.conn, device_id)
    if not idents:
        return None
    now = svc.clock()
    last = bq.last_heard(svc.conn, device_id)
    strip = bq.hourly_strip(svc.conn, device_id, now=now)
    heard = None
    if last is not None:
        age = max(0, int((now - last.at).total_seconds()))
        place = f"near {last.place_name}" if last.place_name else where(last)
        heard = f"{place}, {ago(age)}"
    cells = [{"hours_ago": _STRIP_HOURS - 1 - i, "label": label} for i, label in enumerate(strip)]
    return {"last": heard, "strip": cells, "identities": idents}


@router.get("/devices/{device_id}", response_class=HTMLResponse)
def device_page(request: Request, device_id: PathId, scan: str | None = None) -> HTMLResponse:
    page = _load_view(get_service(request), device_id)
    flash = ("ok", "Deep scan started.") if scan == "started" else None
    return _device_page(request, page, flash=flash)


@router.post("/devices/{device_id}", response_model=None)
def device_save(request: Request, device_id: PathId, form: Form) -> Response:
    """Write only fields the user changed (submitted value != the value shown)."""
    svc = get_service(request)
    current = _form_values(_load_view(svc, device_id).view)
    submitted = {k: form_text(form, k) for k in current}
    origs = {k: form_text(form, f"orig_{k}") for k in current}
    # Fields absent from the form are left alone; a missing orig_ falls back to the DB value.
    base: dict[str, str] = {k: _or(origs[k], current[k]) for k in current}
    changes: dict[str, Any] = {}
    for key in (*TEXT_FIELDS, *CHOICE_FIELDS):
        new = submitted[key]
        if new is None:
            continue
        # Text goes to the Service as typed: it trims, clears empties and bounds the length.
        if new != base[key]:
            changes[key] = new
    alerts = submitted["notify_presence"]
    if alerts is not None and alerts != base["notify_presence"]:
        # "on"/"off" -> bool; anything else reaches the Service as is and is refused there.
        changes["notify_presence"] = {"on": True, "off": False}.get(alerts, alerts)
    place = submitted["place"]
    new_place = clean_text(place) if place is not None else clean_text(base["place"])
    place_changed = new_place != clean_text(base["place"])
    if place_changed and new_place is None:
        changes["place_id"] = None
    try:
        if changes:
            svc.update_device(ACTOR, device_id, changes)
        if place_changed and new_place is not None:
            svc.set_place(ACTOR, device_id, new_place)
    except Invalid as e:
        values = {k: _or(submitted[k], current[k]) for k in current}
        return _device_page(
            request,
            _load_view(svc, device_id),
            values=values,
            origs=base,
            flash=("error", exc_message(e)),
            status_code=422,
        )
    return redirect(request, f"/devices/{device_id}")


@router.post("/devices/{device_id}/deep-scan", response_model=None)
async def device_deep_scan(request: Request, device_id: PathId, form: Form) -> Response:
    try:
        start_deep_scan(request.app.state, device_id)
    except ScanRefused as e:
        page = await run_in_threadpool(_load_view, get_service(request), device_id)
        return _device_page(request, page, flash=("error", exc_message(e)), status_code=409)
    return redirect(request, f"/devices/{device_id}?scan=started")


@router.post("/devices/{device_id}/roaming", response_model=None)
def device_roaming(request: Request, device_id: PathId, form: Form) -> Response:
    """Roaming on (needs a room; clears the point) or off (keeps the room, no point)."""
    svc = get_service(request)
    choice = form_text(form, "roaming")
    try:
        if choice not in ("on", "off"):
            raise Invalid("roaming must be on or off")
        with svc.lock:
            row = svc.conn.execute(
                "SELECT place_id FROM device WHERE id = ?", (device_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"no device with id {device_id}")
            seen = q.last_placement_batch(svc.conn, device_id)
        if row[0] is None:
            raise Invalid("assign a room before marking the device roaming")
        placement = Placement(device_id, int(row[0]), None, None, roaming=choice == "on")
        svc.place_devices(ACTOR, [placement], {device_id: seen})
    except StaleWrite:
        page = _load_view(svc, device_id)
        return _device_page(request, page, flash=("error", STALE_MESSAGE), status_code=409)
    except Invalid as e:
        page = _load_view(svc, device_id)
        return _device_page(request, page, flash=("error", exc_message(e)), status_code=422)
    return redirect(request, f"/devices/{device_id}")


def _forget_page(
    request: Request,
    device_id: int,
    nxt: str,
    flash: tuple[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    page = _load_view(get_service(request), device_id)
    return render(
        request,
        "forget.html",
        {"nav": "devices", "d": page.view, "next": nxt, "flash": flash},
        status_code,
    )


def _forget_next(raw: str | None) -> str:
    """Where to go after forgetting: the Inbox if asked, else the device list."""
    return "inbox" if raw == "inbox" else "devices"


@router.get("/devices/{device_id}/forget", response_class=HTMLResponse)
def device_forget_confirm(
    request: Request, device_id: PathId, next: str | None = None
) -> HTMLResponse:
    """The confirmation step: a plain page with a POST form, no JavaScript dialog."""
    return _forget_page(request, device_id, _forget_next(next))


@router.post("/devices/{device_id}/forget", response_model=None)
def device_forget(request: Request, device_id: PathId, form: Form) -> Response:
    nxt = _forget_next(form_text(form, "next"))
    try:
        get_service(request).forget_device(ACTOR, device_id)
    except Invalid as e:
        return _forget_page(request, device_id, nxt, ("error", exc_message(e)), 422)
    return redirect(request, "/inbox" if nxt == "inbox" else "/")
