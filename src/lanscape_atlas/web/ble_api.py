"""Bluetooth JSON API under ``/api/v1``: find, candidates, claim, identities, scanners, hidden.

Writes go through ``Service`` with ``actor="user"``. Bodies are strict (unknown
fields rejected, ids not coerced). Responses have models that describe, and do not change,
the dicts the shared helpers (also used by MCP and the pages) build. Errors are mapped by
the app-level handlers in ``app.py`` (NotFound 404, Invalid 422, UndoConflict 409).

``GET /ble/candidates``, ``POST /ble/claim`` and ``POST /ble/hide`` are ``async def``:
the aggregator is not thread-safe and is only touched on the event loop; their DB work
runs in a worker thread so the loop never blocks on ``service.lock``.

Hidden ("Not mine") candidates are left out of every candidate list (and of
``weak_hidden``), but ``require_candidate`` checks the unfiltered list: claiming a
hidden candidate through the API or MCP works and unhides it.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from lanscape_atlas.bluetooth.aggregator import Candidate, hide_label, visible_candidates
from lanscape_atlas.bluetooth.match import Identity
from lanscape_atlas.bluetooth.runtime import BluetoothRuntime
from lanscape_atlas.clock import iso
from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.service import Service
from lanscape_atlas.service import ble_queries as bq
from lanscape_atlas.web.topology import BatchResult, ResponseModel

ACTOR = "user"

router = APIRouter(prefix="/api/v1")


def _service(request: Request) -> Service:
    svc: Service = request.app.state.service
    return svc


def candidate_dict(c: Candidate) -> dict[str, Any]:
    return {
        "identity": c.identity.key(),
        "name": c.name,
        "best_rssi": c.best_rssi,
        "source": c.source,
        "first_heard": iso(c.first_heard),
        "last_heard": iso(c.last_heard),
        "adverts": c.adverts,
        "typical_gap_s": c.typical_gap_s,
    }


def find_row_dict(row: bq.FindRow) -> dict[str, Any]:
    last = None
    if row.last is not None:
        last = {**asdict(row.last), "at": iso(row.last.at)}
    return {
        "device_id": row.device_id,
        "name": row.name,
        "type": row.type,
        "last": last,
        "badge": row.badge,
    }


def scanner_dict(s: bq.ScannerView) -> dict[str, Any]:
    d = asdict(s)
    d["last_seen"] = iso(s.last_seen)
    return d


def age_seconds(row: bq.FindRow, now: datetime) -> int | None:
    if row.last is None:
        return None
    return max(0, int((now - row.last.at).total_seconds()))


def ago(seconds: int) -> str:
    """Human age: under a minute "just now", under an hour "N min ago", else "H h ago"."""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago"


def where(last: bq.LastHeard) -> str:
    """The room a sighting was in, else ``near <scanner>``."""
    return last.place_name or f"near {last.scanner_name or last.scanner_source}"


def require_candidate(runtime: BluetoothRuntime | None, key: str) -> Identity:
    """The parsed identity if it is a current candidate (hidden or not); else ``Invalid``."""
    identity = Identity.parse(key)
    if runtime is None or not any(c.identity == identity for c in runtime.aggregator.candidates()):
        raise Invalid("no such candidate")
    return identity


def current_candidate(runtime: BluetoothRuntime | None, key: str) -> Candidate:
    """The current candidate (hidden or not) for ``key``; ``NotFound`` (404) if none.

    A malformed key raises ``Invalid`` (422). Call on the event loop.
    """
    identity = Identity.parse(key)
    for c in [] if runtime is None else runtime.aggregator.candidates():
        if c.identity == identity:
            return c
    raise NotFound("no such candidate")


async def hide_candidate(
    svc: Service, runtime: BluetoothRuntime | None, actor: str, key: str
) -> dict[str, Any]:
    """Hide a current candidate as "Not mine": ``{"id", "label", "batch_id"}``.

    The label is computed here from the candidate (``hide_label``). Call on the event
    loop; the write runs in a worker thread.
    """
    c = current_candidate(runtime, key)
    assert runtime is not None
    label = hide_label(c, runtime.vendor)
    hidden_id, batch_id = await asyncio.to_thread(svc.hide_ble, actor, c.identity, label)
    return {"id": hidden_id, "label": label, "batch_id": batch_id}


def hidden_dict(h: bq.HiddenView) -> dict[str, Any]:
    return {"id": h.id, "label": h.label, "hidden_at": h.hidden_at}


class LastHeard(ResponseModel):
    """The newest sighting of a device (``ble_queries.LastHeard``); ``at`` is ISO 8601 UTC."""

    device_id: int
    at: str
    rssi: int
    place_id: int | None
    place_name: str | None
    scanner_name: str | None
    scanner_source: str


class FindRow(ResponseModel):
    """A claimed device with where it was last heard (``ble_queries.FindRow``)."""

    device_id: int
    name: str | None
    type: str | None
    last: LastHeard | None  # null when it has never been heard
    badge: bq.Badge


class BleCandidate(ResponseModel):
    """An unclaimed Bluetooth identity heard lately (``aggregator.Candidate``)."""

    identity: str  # the key to claim or hide it by, e.g. ``address:00:00:5e:00:53:01``
    name: str | None
    best_rssi: int
    source: str  # the scanner that heard it best
    first_heard: str  # ISO 8601 UTC
    last_heard: str
    adverts: int
    typical_gap_s: float | None


class CandidateList(ResponseModel):
    connected: bool | None  # null when Home Assistant is not configured
    min_rssi: int
    weak_hidden: int  # candidates below ``min_rssi`` that are left out
    candidates: list[BleCandidate]


class ClaimResult(ResponseModel):
    device_id: int
    batch_id: int


class HideResult(ResponseModel):
    id: int  # the hidden entry, for ``DELETE /ble/hidden/{id}``
    label: str
    batch_id: int


class HiddenView(ResponseModel):
    id: int
    label: str
    hidden_at: str


class ScannerView(ResponseModel):
    """A Bluetooth scanner (``ble_queries.ScannerView``); ``last_seen`` is ISO 8601 UTC."""

    id: int
    source: str
    name: str | None
    device_id: int | None  # the device it is linked to, if any
    device_name: str | None
    place_name: str | None
    last_seen: str
    suggestions: list[int]  # device ids it could be linked to


class NewDevice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(max_length=200)]
    type: Annotated[str, Field(max_length=100)]


class ClaimBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity: Annotated[str, Field(max_length=200)]
    device_id: StrictInt | None = None
    new: NewDevice | None = None

    @model_validator(mode="after")
    def _one_target(self) -> ClaimBody:
        if (self.device_id is None) == (self.new is None):
            raise Invalid("give exactly one of device_id or new")
        return self


class HideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity: Annotated[str, Field(max_length=200)]


class ScannerLinkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: StrictInt | None


@router.get("/find")
def find(request: Request, q: str | None = None) -> list[FindRow]:
    svc = _service(request)
    with svc.lock:
        rows = bq.find(svc.conn, q, now=svc.clock())
    return [FindRow.model_validate(find_row_dict(r)) for r in rows]


def candidates_payload(
    runtime: BluetoothRuntime | None, *, min_rssi: int, include_weak: bool
) -> dict[str, Any]:
    """The candidate list for the API and MCP. Call on the event loop (reads the aggregator)."""
    if runtime is None:
        return {"connected": None, "min_rssi": min_rssi, "weak_hidden": 0, "candidates": []}
    view = visible_candidates(
        runtime.aggregator.candidates(),
        min_rssi=min_rssi,
        include_weak=include_weak,
        exclude=runtime.is_hidden,
    )
    return {
        "connected": runtime.status().connected,
        "min_rssi": min_rssi,
        "weak_hidden": 0 if include_weak else view.weak,
        "candidates": [candidate_dict(c) for c in view.shown],
    }


@router.get("/ble/candidates")
async def candidates(request: Request, include_weak: bool = False) -> CandidateList:
    return CandidateList.model_validate(
        candidates_payload(
            request.app.state.bluetooth,
            min_rssi=request.app.state.settings.bluetooth.candidate_min_rssi,
            include_weak=include_weak,
        )
    )


@router.post("/ble/claim")
async def claim(request: Request, body: ClaimBody) -> ClaimResult:
    svc = _service(request)
    identity = require_candidate(request.app.state.bluetooth, body.identity)
    new = body.new
    device_id, batch_id = await asyncio.to_thread(
        lambda: svc.claim_ble(
            ACTOR,
            identity,
            device_id=body.device_id,
            new_name=None if new is None else new.name,
            new_type=None if new is None else new.type,
        )
    )
    return ClaimResult(device_id=device_id, batch_id=batch_id)


@router.delete("/ble/identities/{identity_id}")
def unclaim(request: Request, identity_id: int) -> BatchResult:
    return BatchResult(batch_id=_service(request).unclaim_ble(ACTOR, identity_id))


@router.post("/ble/hide")
async def hide(request: Request, body: HideBody) -> HideResult:
    hidden = await hide_candidate(
        _service(request), request.app.state.bluetooth, ACTOR, body.identity
    )
    return HideResult.model_validate(hidden)


@router.get("/ble/hidden")
def hidden(request: Request) -> list[HiddenView]:
    svc = _service(request)
    with svc.lock:
        views = bq.hidden(svc.conn)
    return [HiddenView.model_validate(hidden_dict(h)) for h in views]


@router.delete("/ble/hidden/{hidden_id}")
def unhide(request: Request, hidden_id: int) -> BatchResult:
    return BatchResult(batch_id=_service(request).unhide_ble(ACTOR, hidden_id))


@router.get("/ble/scanners")
def scanners(request: Request) -> list[ScannerView]:
    svc = _service(request)
    with svc.lock:
        views = bq.scanners(svc.conn)
    return [ScannerView.model_validate(scanner_dict(s)) for s in views]


@router.put("/ble/scanners/{scanner_id}/device")
def link_scanner(request: Request, scanner_id: int, body: ScannerLinkBody) -> BatchResult:
    return BatchResult(batch_id=_service(request).link_scanner(ACTOR, scanner_id, body.device_id))
