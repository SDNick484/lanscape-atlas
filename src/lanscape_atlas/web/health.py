"""``GET /healthz`` (liveness and readiness) and ``GET /metrics`` (Prometheus text).

Both are outside ``/api/v1`` and answer with no response model: ``/healthz`` is a tiny
fixed JSON object and ``/metrics`` is Prometheus text, so neither is part of the typed
API or its OpenAPI spec (``include_in_schema=False``).

``/healthz`` also names the commit that is running (``build_info.deployed_commit``, read on
every request), which ha-deploy's release mode compares with the commit it deployed.

``/healthz`` carries no inventory data, so it needs no bearer token; it still passes the
Host check like every other path. ``/metrics`` reveals counts (devices, rows, collector
health), so ``BearerAuthMiddleware`` covers it when ``api_token`` is set (see
``app._is_protected``). The text format is written by hand, with no new dependency.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from lanscape_atlas import build_info
from lanscape_atlas.clock import parse_iso
from lanscape_atlas.service import Service
from lanscape_atlas.service import queries as q

router = APIRouter(include_in_schema=False)

# How long /healthz waits for the database lock before calling the database unavailable
# (a write holds it for milliseconds; a stuck one is exactly what it should report).
DB_LOCK_TIMEOUT_S = 2.0
METRICS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
NO_STORE = {"Cache-Control": "no-store"}


def _database_ok(svc: Service) -> bool:
    if not svc.lock.acquire(timeout=DB_LOCK_TIMEOUT_S):
        return False
    try:
        svc.conn.execute("SELECT 1").fetchone()
        return True
    except sqlite3.Error:
        return False
    finally:
        svc.lock.release()


def _scheduler_state(request: Request) -> str:
    """``running``, ``stopped``, or ``disabled`` (the app was built without background work)."""
    state = request.app.state
    if not state.background:
        return "disabled"
    sched = state.scheduler
    return "running" if sched is not None and sched.running else "stopped"


@router.api_route("/healthz", methods=["GET", "HEAD"])
def healthz(request: Request) -> Response:
    """200 when the database answers and the scheduler is running, else 503.

    ``commit`` is the deployed commit (``None`` when none is recorded), in both cases: a 503
    still says which code is running.
    """
    db = "ok" if _database_ok(request.app.state.service) else "unavailable"
    sched = _scheduler_state(request)
    ok = db == "ok" and sched in ("running", "disabled")
    return JSONResponse(
        {
            "status": "ok" if ok else "unavailable",
            "database": db,
            "scheduler": sched,
            "commit": build_info.deployed_commit(),
        },
        status_code=200 if ok else 503,
        headers=NO_STORE,
    )


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _number(value: float | int) -> str:
    """Integers in full (``:g`` would round a byte count), floats to millisecond precision."""
    return str(value) if isinstance(value, int) else f"{value:.3f}"


class _Metrics:
    """Accumulates the text exposition format: one HELP and TYPE per metric, then samples."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(
        self,
        name: str,
        kind: str,
        help_: str,
        samples: Iterable[tuple[dict[str, str], float | int]],
    ) -> None:
        rows = list(samples)
        if not rows:
            return
        self.lines.append(f"# HELP {name} {help_}")
        self.lines.append(f"# TYPE {name} {kind}")
        for labels, value in rows:
            tag = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
            sample = _number(value)
            self.lines.append(f"{name}{{{tag}}} {sample}" if tag else f"{name} {sample}")

    def render(self) -> str:
        return "\n".join(self.lines) + "\n"


def _count(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()  # noqa: S608 - fixed names
    return int(row[0])


def _database_bytes(conn: sqlite3.Connection) -> int:
    """Main database file size (pages in use); the WAL file is not counted."""
    pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
    size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    return pages * size


def _age_s(now: datetime, stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return max(0.0, (now - parse_iso(stamp)).total_seconds())
    except ValueError:
        return None


def build_metrics(
    svc: Service,
    now: datetime,
    durations: dict[str, float],
    notify: Any | None,
) -> str:
    """The metrics page. ``notify`` is a ``notify.DeliveryHealth`` or ``None`` (not configured)."""
    with svc.lock:
        counts = q.device_counts(svc.conn)
        collectors = q.collector_status(svc.conn)
        observations = _count(svc.conn, "observation")
        ble_rows = _count(svc.conn, "ble_sighting")
        db_bytes = _database_bytes(svc.conn)
    m = _Metrics()
    m.add(
        "lanscape_atlas_devices",
        "gauge",
        "Devices in the inventory by presence state.",
        [
            ({"state": "online"}, counts.online),
            ({"state": "offline"}, counts.total - counts.online),
        ],
    )
    m.add(
        "lanscape_atlas_inbox_devices",
        "gauge",
        "Devices waiting in the inbox (new, or only random MAC addresses).",
        [({}, counts.inbox)],
    )
    ages = [(c["name"], _age_s(now, c["last_ok"])) for c in collectors]
    m.add(
        "lanscape_atlas_collector_last_success_age_seconds",
        "gauge",
        "Seconds since each collector last succeeded (absent until its first success).",
        [({"collector": n}, a) for n, a in ages if a is not None],
    )
    m.add(
        "lanscape_atlas_collector_consecutive_failures",
        "gauge",
        "Failed runs of each collector since its last success.",
        [({"collector": c["name"]}, int(c["consecutive_failures"])) for c in collectors],
    )
    m.add(
        "lanscape_atlas_collector_last_duration_seconds",
        "gauge",
        "Seconds the last run of each collector took since this process started.",
        [({"collector": n}, d) for n, d in sorted(durations.items())],
    )
    m.add(
        "lanscape_atlas_observation_rows",
        "gauge",
        "Raw sightings stored (pruned after observation_retention_days).",
        [({}, observations)],
    )
    m.add(
        "lanscape_atlas_ble_sighting_rows",
        "gauge",
        "Bluetooth sighting rows stored (pruned after bluetooth.retention_days).",
        [({}, ble_rows)],
    )
    m.add(
        "lanscape_atlas_database_size_bytes",
        "gauge",
        "Size of the SQLite database file, without its write-ahead log.",
        [({}, db_bytes)],
    )
    if notify is not None:
        for name, value in (
            ("sent", notify.sent),
            ("failed", notify.failed),
            ("dropped", notify.dropped),
            ("quiet", notify.quiet),
        ):
            m.add(
                f"lanscape_atlas_notifications_{name}_total",
                "counter",
                f"Notifications {name} since this process started.",
                [({}, value)],
            )
        m.add(
            "lanscape_atlas_notifications_queued",
            "gauge",
            "Notifications waiting to be sent.",
            [({}, notify.queued)],
        )
        m.add(
            "lanscape_atlas_notifications_consecutive_failures",
            "gauge",
            "Failed deliveries since the last success.",
            [({}, notify.consecutive_failures)],
        )
    return m.render()


@router.get("/metrics")
def metrics(request: Request) -> Response:
    state = request.app.state
    notifier = state.notifier
    text = build_metrics(
        state.service,
        state.clock(),
        dict(state.runner.last_duration_s),
        notifier.health() if notifier is not None else None,
    )
    return PlainTextResponse(text, media_type=METRICS_CONTENT_TYPE, headers=NO_STORE)
