"""Starting an on-demand deep scan; shared by the JSON API and the web pages."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Literal

from lanscape_atlas.clock import iso
from lanscape_atlas.collectors.nmap import Runner, ScanRefused, check_deep_scan, scan_ip
from lanscape_atlas.ingest import Ingestor
from lanscape_atlas.scheduler import run_blocking
from lanscape_atlas.service import Service

log = logging.getLogger(__name__)

# Process-wide cap on deep scans running at once (across all devices). A request over
# the cap is refused, not queued: nmap -p- is heavy and a looping client must not be able
# to start one per device at the same moment.
MAX_DEEP_SCANS = 2

# Longest error kept for the device page (nmap's stderr is already capped near this).
_ERROR_MAX = 400


@dataclass(frozen=True, slots=True)
class DeepScanStatus:
    """The latest deep scan of one device, kept in memory (lost on restart).

    ``state`` is ``running``, ``finished`` (``open_ports`` set) or ``failed`` (``error``
    set). Times are ISO strings as stored elsewhere (``clock.iso``).
    """

    state: Literal["running", "finished", "failed"]
    started_at: str
    finished_at: str | None = None
    open_ports: int | None = None
    error: str | None = None


class DeepScanLimitReached(ScanRefused):
    """Refused: ``MAX_DEEP_SCANS`` deep scans are already running."""


def _recheck(svc: Service, device_id: int) -> str:
    with svc.lock:
        return check_deep_scan(svc.conn, device_id, svc.ip_match_window_min)


async def _deep_scan_job(
    svc: Service,
    ingestor: Ingestor,
    runner: Runner,
    device_id: int,
    statuses: dict[int, DeepScanStatus],
    started: DeepScanStatus,
) -> None:
    # The database work runs in a worker thread (run_blocking) so a held Service.lock or
    # another process's write lock never stalls the event loop; cancelling the task (app
    # shutdown) waits for a started ingest to commit or roll back.
    try:
        # Re-validate at run time: policy or leases may have changed since the request.
        ip = await run_blocking(_recheck, svc, device_id)
        observations = await scan_ip(ip, runner=runner, clock=svc.clock)
        result = await run_blocking(ingestor.ingest, observations)
        log.info("deep scan of device %d ingested: %s", device_id, result)
        ports = sum(len(o.attrs.get("services") or ()) for o in observations)
        if statuses.get(device_id) is started:
            statuses[device_id] = DeepScanStatus(
                "finished", started.started_at, iso(svc.clock()), open_ports=ports
            )
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - a background scan must not crash the app
        log.warning("deep scan of device %d failed: %s: %s", device_id, type(e).__name__, e)
        if statuses.get(device_id) is started:
            error = f"{type(e).__name__}: {e}"[:_ERROR_MAX]
            statuses[device_id] = DeepScanStatus(
                "failed", started.started_at, iso(svc.clock()), error=error
            )


def start_deep_scan(state: Any, device_id: int) -> asyncio.Task[None]:
    """Validate and start a background deep scan of ``device_id`` on the running loop.

    ``state`` is ``app.state``. Raises ``NotFound`` (unknown device) or
    ``ScanRefused`` (policy, no usable IPv4, a scan of this device already running,
    or ``MAX_DEEP_SCANS`` scans running) before anything starts. Must be called on the
    event loop thread: check-then-insert into ``state.deep_scan_tasks`` relies on that to
    allow at most one in-flight scan per device (Ruling 33c) and at most
    ``MAX_DEEP_SCANS`` overall.

    A running scan occupies its ``state.deep_scan_tasks`` entry until the task is done,
    whatever ended it (finish, failure, cancellation, or cancellation before it started):
    the done callback removes the entry, so the slot is released on every path.
    """
    svc: Service = state.service
    tasks: dict[int, asyncio.Task[None]] = state.deep_scan_tasks
    with svc.lock:
        check_deep_scan(svc.conn, device_id, svc.ip_match_window_min)
    running = tasks.get(device_id)
    if running is not None and not running.done():
        raise ScanRefused("deep scan already running")
    if sum(1 for t in tasks.values() if not t.done()) >= MAX_DEEP_SCANS:
        raise DeepScanLimitReached(f"too many deep scans running (limit {MAX_DEEP_SCANS})")
    statuses: dict[int, DeepScanStatus] = state.deep_scan_status
    started = DeepScanStatus("running", iso(svc.clock()))
    statuses[device_id] = started
    task = asyncio.create_task(
        _deep_scan_job(svc, state.ingestor, state.deep_scan_runner, device_id, statuses, started),
        name=f"deep-scan:{device_id}",
    )
    tasks[device_id] = task

    def _forget(t: asyncio.Task[None]) -> None:
        if tasks.get(device_id) is t:
            del tasks[device_id]
        # Cancelled (app shutdown), possibly before the job ran: never leave "running".
        if statuses.get(device_id) is started:
            statuses[device_id] = DeepScanStatus(
                "failed", started.started_at, iso(svc.clock()), error="cancelled"
            )

    task.add_done_callback(_forget)
    return task
