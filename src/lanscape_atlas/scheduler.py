"""Run collectors on a schedule, ingest their results and track health/backoff.

Database access (ruling 26): one shared sqlite connection guarded by
``Service.lock``. Every ``collector_status`` read/write here takes that lock;
``collect()`` network I/O runs outside it; ``Ingestor.ingest`` takes it itself.

None of that database work runs on the event loop: each call goes through
:func:`run_blocking`, a worker thread, because the lock can be held for a while by a
threadpool request handler and SQLite can wait up to ``busy_timeout`` for another
process's write lock. Events are therefore published from that worker thread, after the
commit, as request handlers already do.

A collector that hangs, raises, or whose results fail to ingest is recorded in
``collector_status`` and backed off; it never stops the other jobs.

The ``hubitat`` collector returns a parsed poll instead of observations; it goes to
``Ingestor.ingest_zwave``. Each of its runs also sets the Ingestor's Z-Wave presence
freeze: on while the last run failed (collect, or a poll the ingest rejected), off after
a success, so a hub that is rebooting or unreachable never sends offline alerts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler  # type: ignore[import-untyped]
from apscheduler.triggers.cron import CronTrigger  # type: ignore[import-untyped]
from apscheduler.triggers.interval import IntervalTrigger  # type: ignore[import-untyped]
from tzlocal import get_localzone

from lanscape_atlas.backoff import capped_backoff
from lanscape_atlas.clock import Clock, iso
from lanscape_atlas.collectors.base import Collector
from lanscape_atlas.config import Settings, default_collectors
from lanscape_atlas.ingest import Ingestor, IngestResult
from lanscape_atlas.service import Service
from lanscape_atlas.store.db import write_transaction
from lanscape_atlas.zwave.parse import HubitatPoll

if TYPE_CHECKING:
    from lanscape_atlas.bluetooth.runtime import BluetoothRuntime

log = logging.getLogger(__name__)

BACKOFF_CAP_S = 3600.0
CRON_BACKOFF_BASE_S = 3600.0
DEFAULT_INTERVAL_S = 300.0
MAX_ERROR_LEN = 500
# The runner's outer timeout is ``timeout_s + TIMEOUT_GRACE_S`` so a collector's own
# timeout (with its clearer message and subprocess cleanup) normally fires first.
TIMEOUT_GRACE_S = 5.0
PRESENCE_INTERVAL_S = 60
PRUNE_HOUR, PRUNE_MINUTE = 4, 41
# APScheduler skips a job that fires more than ``misfire_grace_time`` late, and its default
# is 1 s: a short stall of the event loop at 03:17 would drop that night's scan with only a
# warning. Cron jobs run when up to an hour late and are skipped beyond that (a nightly
# scan should not start mid-morning after the host was suspended). Interval jobs have no
# limit: with ``coalesce`` they run once, however many firings were missed.
CRON_MISFIRE_GRACE_S = 3600
# The collector whose runs freeze and thaw Z-Wave presence (Ingestor.set_zwave_frozen).
ZWAVE_COLLECTOR = "hubitat"

# Worker-thread calls started by run_blocking and not yet finished (any event loop).
_in_flight: set[asyncio.Future[Any]] = set()


async def run_blocking[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run blocking (database) work in a worker thread and await its result.

    Cancelling the caller does not abandon the work: the thread cannot be interrupted, so
    the caller waits for it to finish (its transaction committed or rolled back) and only
    then re-raises ``CancelledError``. A cancelled job therefore never ends while its write
    is still running, which keeps ``max_instances=1`` true and lets shutdown wait for the
    write (:func:`wait_blocking`) before the connection is closed.
    """
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.done():
            raise
        while not task.done():
            # Further cancellations while waiting are folded into the one re-raised below.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # retrieved: the caller is cancelled and will not see it
        raise


async def wait_blocking() -> None:
    """Wait until no :func:`run_blocking` call started on this loop is still running."""
    loop = asyncio.get_running_loop()
    while pending := {t for t in _in_flight if t.get_loop() is loop}:
        await asyncio.wait(pending)


def next_delay(base_s: float, failures: int) -> float:
    """Exponential backoff: ``min(base_s * 2**failures, 3600)``, for any ``failures >= 0``."""
    return capped_backoff(base_s, failures, BACKOFF_CAP_S)


@dataclass(frozen=True)
class RunOutcome:
    ok: bool
    error: str | None
    result: IngestResult | None


class CollectorRunner:
    """Run one collector with a timeout, ingest its output and upsert its status row."""

    def __init__(
        self,
        service: Service,
        ingestor: Ingestor,
        clock: Clock,
        *,
        secrets: Iterable[str] = (),
        intervals: dict[str, float | None] | None = None,
    ) -> None:
        self.service = service
        self.ingestor = ingestor
        self.clock = clock
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)
        # Per-collector interval_s (None = cron-scheduled); used as the backoff base.
        if intervals is None:
            intervals = {n: cs.interval_s for n, cs in default_collectors().items()}
        self._intervals = intervals
        # Names of long-lived collectors whose start() has succeeded.
        self._started: set[str] = set()
        # Seconds the last run of each collector took, collect and ingest together, whether it
        # succeeded or failed (kept in memory only: /metrics reports it, nothing stores it).
        self.last_duration_s: dict[str, float] = {}

    @classmethod
    def from_settings(
        cls, settings: Settings, service: Service, ingestor: Ingestor, clock: Clock
    ) -> CollectorRunner:
        secrets = [settings.api_token or ""]
        if settings.router is not None:
            secrets.append(settings.router.password)
        if settings.home_assistant is not None:
            secrets.append(settings.home_assistant.token)
        return cls(
            service,
            ingestor,
            clock,
            secrets=secrets,
            intervals={n: cs.interval_s for n, cs in settings.collectors.items()},
        )

    # ------------------------------------------------------------------ helpers

    def _base_delay(self, name: str) -> float:
        if name not in self._intervals:
            return DEFAULT_INTERVAL_S
        interval = self._intervals[name]
        return CRON_BACKOFF_BASE_S if interval is None else float(interval)

    def redact(self, msg: str) -> str:
        """Mask configured secrets in ``msg`` and truncate it (the stored/logged form)."""
        # Redact before truncating so a secret cut at the boundary cannot leak.
        for s in self._secrets:
            msg = msg.replace(s, "***")
        return msg[:MAX_ERROR_LEN]

    def _format_error(self, e: BaseException, c: Collector) -> str:
        if isinstance(e, TimeoutError) and not str(e):
            msg = f"TimeoutError: timed out after {c.timeout_s + TIMEOUT_GRACE_S:g}s"
        else:
            msg = f"{type(e).__name__}: {e}"
        return self.redact(msg)

    def _record_ok(self, name: str, result: IngestResult | None = None) -> None:
        """Mark a success; with ``result``, also keep that run's ingest counts (last run only)."""
        now = self.clock()
        counts: tuple[Any, ...] = (None,) * 5
        if result is not None:
            counts = (
                iso(now),
                result.created,
                result.updated,
                result.unattached,
                result.dropped,
            )
        with write_transaction(self.service.conn, self.service.lock) as conn:
            conn.execute(
                "INSERT INTO collector_status(name, last_ok, consecutive_failures, next_run_at,"
                " run_at, run_created, run_updated, run_unattached, run_dropped)"
                " VALUES (?, ?, 0, NULL, ?, ?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET last_ok = excluded.last_ok,"
                " consecutive_failures = 0, next_run_at = NULL,"
                " run_at = COALESCE(excluded.run_at, run_at),"
                " run_created = COALESCE(excluded.run_created, run_created),"
                " run_updated = COALESCE(excluded.run_updated, run_updated),"
                " run_unattached = COALESCE(excluded.run_unattached, run_unattached),"
                " run_dropped = COALESCE(excluded.run_dropped, run_dropped)",
                (name, iso(now), *counts),
            )

    def _record_failure(self, c: Collector, error: str) -> None:
        self._record_failure_named(c.name, error)

    def _record_failure_named(self, name: str, error: str) -> None:
        now = self.clock()
        with write_transaction(self.service.conn, self.service.lock) as conn:
            row = conn.execute(
                "SELECT consecutive_failures FROM collector_status WHERE name = ?", (name,)
            ).fetchone()
            failures = (int(row[0]) if row else 0) + 1
            next_run = now + timedelta(seconds=next_delay(self._base_delay(name), failures))
            conn.execute(
                "INSERT INTO collector_status(name, last_error, last_error_at,"
                " consecutive_failures, next_run_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET last_error = excluded.last_error,"
                " last_error_at = excluded.last_error_at,"
                " consecutive_failures = excluded.consecutive_failures,"
                " next_run_at = excluded.next_run_at",
                (name, error, iso(now), failures, iso(next_run)),
            )

    # ------------------------------------------------------------------ public

    def record_status(self, name: str, error: str | None) -> None:
        """Record health for a component that is not run via ``run_once`` (e.g. Bluetooth).

        ``error=None`` is a success (``last_ok``, failures reset); otherwise the message is
        redacted and truncated and counted as one more failure. Raises on DB errors.
        """
        if error is None:
            self._record_ok(name)
        else:
            self._record_failure_named(name, self.redact(error))

    async def run_once(self, c: Collector) -> RunOutcome:
        """Collect (with timeout) and ingest. Never raises except ``CancelledError``."""
        started = time.monotonic()
        try:
            return await self._run_once(c)
        finally:
            self.last_duration_s[c.name] = time.monotonic() - started

    async def _run_once(self, c: Collector) -> RunOutcome:
        try:
            collected = await asyncio.wait_for(c.collect(), timeout=c.timeout_s + TIMEOUT_GRACE_S)
            if isinstance(collected, HubitatPoll):
                result = await run_blocking(self.ingestor.ingest_zwave, collected)
            else:
                result = await run_blocking(self.ingestor.ingest, collected)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - one collector must never stop the others
            if c.name == ZWAVE_COLLECTOR:
                # Nothing was written; until a poll succeeds, no Z-Wave device goes offline.
                self.ingestor.set_zwave_frozen(True)
            return await self._fail(c, e, "failed")
        if c.name == ZWAVE_COLLECTOR:
            self.ingestor.set_zwave_frozen(False)
        # Ingested: counts toward ending the startup hold on the offline sweep.
        self.ingestor.note_collector_run(c.name)
        log.info(
            "collector %s ingested: %d created, %d updated, %d unattached, %d dropped",
            c.name,
            result.created,
            result.updated,
            result.unattached,
            result.dropped,
        )
        try:
            await run_blocking(self._record_ok, c.name, result)
        except Exception as ex:  # noqa: BLE001
            log.error(
                "could not record success of collector %s: %s", c.name, self._format_error(ex, c)
            )
        return RunOutcome(True, None, result)

    async def _fail(self, c: Collector, e: BaseException, what: str) -> RunOutcome:
        """Log the redacted error and record it through the normal failure path."""
        error = self._format_error(e, c)
        log.warning("collector %s %s: %s", c.name, what, error)
        try:
            await run_blocking(self._record_failure, c, error)
        except Exception as ex:  # noqa: BLE001
            # No exc_info: the chained traceback would carry the unredacted original.
            log.error(
                "could not record failure of collector %s: %s", c.name, self._format_error(ex, c)
            )
        return RunOutcome(False, error, None)

    async def ensure_started(self, c: Collector) -> RunOutcome | None:
        """Await ``start()`` on a long-lived collector not yet started.

        Returns None when there is nothing to do or start succeeded; otherwise the
        failure, recorded in ``collector_status`` (redacted, failures++, backoff).
        """
        start = getattr(c, "start", None)
        if start is None or c.name in self._started:
            return None
        try:
            # Bounded like collect(): a hung start() must not block the scheduler.
            await asyncio.wait_for(start(), timeout=c.timeout_s + TIMEOUT_GRACE_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a failed start must not block the rest
            return await self._fail(c, e, "failed to start")
        self._started.add(c.name)
        return None

    async def stop(self, c: Collector) -> None:
        """Await ``stop()`` on a long-lived collector; errors are logged redacted."""
        self._started.discard(c.name)
        stop = getattr(c, "stop", None)
        if stop is None:
            return
        try:
            await stop()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("collector %s failed to stop: %s", c.name, self._format_error(e, c))

    def _read_next_run(self, name: str) -> Any:
        with self.service.lock:
            return self.service.conn.execute(
                "SELECT next_run_at FROM collector_status WHERE name = ?", (name,)
            ).fetchone()

    async def run_if_due(self, c: Collector) -> RunOutcome | None:
        """Scheduler job body: skip (return None) while ``next_run_at`` is in the future."""
        try:
            row = await run_blocking(self._read_next_run, c.name)
        except Exception as ex:  # noqa: BLE001
            log.error(
                "could not read status of collector %s: %s", c.name, self._format_error(ex, c)
            )
            row = None
        if row is not None and row[0] is not None and row[0] > iso(self.clock()):
            log.debug("collector %s in backoff until %s; skipping", c.name, row[0])
            return None
        failed = await self.ensure_started(c)
        if failed is not None:
            return failed
        return await self.run_once(c)


# ---------------------------------------------------------------------- jobs


async def _prune_job(
    service: Service,
    days: int,
    ble_days: int,
    device_days: int = 0,
    lease_days: int = 0,
    service_days: int = 0,
    history_days: int = 0,
    zwave_days: int = 0,
) -> None:
    """Nightly prune; each prune runs even if another fails.

    ``device_days``, ``lease_days``, ``service_days`` and ``history_days`` are the expiry
    settings (``Settings.uncurated_device_retention_days`` and friends); ``0`` skips that
    rule. Devices go first, so the leases and services of a forgotten device leave with it
    (logged), and the other two only see what remains. ``zwave_days`` is
    ``[hubitat] retention_days`` for the Z-Wave history (``0``, no ``[hubitat]``, skips it).
    The change log goes last, so tonight's own batch from the device expiry is never a
    candidate.
    """
    try:
        n = await run_blocking(service.prune_observations, days)
        log.info("pruned %d observations older than %d days", n, days)
    except Exception:  # noqa: BLE001
        log.exception("observation prune failed")
    try:
        n = await run_blocking(service.prune_ble, ble_days)
        log.info("pruned %d BLE sightings older than %d days", n, ble_days)
    except Exception:  # noqa: BLE001
        log.exception("BLE sighting prune failed")
    if device_days:
        try:
            n = await run_blocking(service.expire_uncurated_devices, device_days)
            log.info("forgot %d never-curated devices unseen for %d days", n, device_days)
        except Exception:  # noqa: BLE001
            log.exception("expiry of never-curated devices failed")
    if lease_days:
        try:
            n = await run_blocking(service.prune_closed_leases, lease_days)
            log.info("pruned %d closed IP leases older than %d days", n, lease_days)
        except Exception:  # noqa: BLE001
            log.exception("closed IP lease prune failed")
    if service_days:
        try:
            n = await run_blocking(service.prune_services, service_days)
            log.info("pruned %d services not seen for %d days", n, service_days)
        except Exception:  # noqa: BLE001
            log.exception("stale service prune failed")
    if zwave_days:
        try:
            n = await run_blocking(service.prune_zwave, zwave_days)
            log.info("pruned %d Z-Wave samples older than %d days", n, zwave_days)
        except Exception:  # noqa: BLE001
            log.exception("Z-Wave sample prune failed")
    if history_days:
        try:
            n = await run_blocking(service.prune_history, history_days)
            log.info("pruned %d change-log batches older than %d days", n, history_days)
        except Exception:  # noqa: BLE001
            log.exception("change-log prune failed")


async def _presence_job(ingestor: Ingestor) -> None:
    try:
        await run_blocking(ingestor.refresh_presence)
    except Exception:  # noqa: BLE001
        log.exception("presence refresh failed")


async def start_scheduler(
    settings: Settings,
    runner: CollectorRunner,
    collectors: list[Collector],
    service: Service,
    bluetooth: BluetoothRuntime | None = None,
) -> AsyncIOScheduler:
    """Start long-lived collectors, register all jobs and start the scheduler.

    Must be awaited inside the running event loop that will execute the jobs.
    """
    tz = get_localzone()
    for c in collectors:
        # A failure is recorded (with backoff); the job retries start() when next due.
        await runner.ensure_started(c)
    if bluetooth is not None:
        await bluetooth.start()

    sched = AsyncIOScheduler(timezone=tz)
    common: dict[str, Any] = {"max_instances": 1, "coalesce": True, "replace_existing": True}
    interval_job: dict[str, Any] = {**common, "misfire_grace_time": None}
    cron_job: dict[str, Any] = {**common, "misfire_grace_time": CRON_MISFIRE_GRACE_S}
    # Interval jobs also fire once at startup instead of first waiting a whole interval;
    # cron jobs (nmap_light, prune) keep their wall-clock schedule.
    now = datetime.now(tz)
    first_run: list[str] = []  # interval collectors that fire at startup
    for c in collectors:
        cs = settings.collectors.get(c.name)
        trigger: CronTrigger | IntervalTrigger
        extra: dict[str, Any]
        if cs is not None and cs.cron:
            trigger = CronTrigger.from_crontab(cs.cron, timezone=tz)
            extra = cron_job
        elif cs is not None and cs.interval_s:
            trigger = IntervalTrigger(seconds=cs.interval_s, timezone=tz)
            extra = {**interval_job, "next_run_time": now}
            first_run.append(c.name)
        else:
            log.warning("collector %s has no schedule; not scheduled", c.name)
            continue
        sched.add_job(
            runner.run_if_due,
            trigger,
            args=[c],
            id=f"collector:{c.name}",
            name=f"collector:{c.name}",
            **extra,
        )
    sched.add_job(
        _prune_job,
        CronTrigger(hour=PRUNE_HOUR, minute=PRUNE_MINUTE, timezone=tz),
        args=[
            service,
            settings.observation_retention_days,
            settings.bluetooth.retention_days,
            settings.uncurated_device_retention_days,
            settings.closed_lease_retention_days,
            settings.service_retention_days,
            settings.history_retention_days,
            settings.hubitat.retention_days if settings.hubitat is not None else 0,
        ],
        id="prune",
        name="prune",
        **cron_job,
    )
    sched.add_job(
        _presence_job,
        IntervalTrigger(seconds=PRESENCE_INTERVAL_S, timezone=tz),
        args=[runner.ingestor],
        id="presence",
        name="presence",
        next_run_time=now,
        **interval_job,
    )
    if bluetooth is not None:
        sched.add_job(
            bluetooth.flush,
            IntervalTrigger(seconds=settings.bluetooth.flush_s, timezone=tz),
            id="ble_flush",
            name="ble_flush",
            **interval_job,
        )
    # Device rows still carry pre-restart sightings: mark nothing offline until each interval
    # collector has reported once (or one grace has passed), so a restart after downtime
    # does not publish offline then online for every device.
    runner.ingestor.hold_offline_sweep(first_run)
    if first_run:
        log.info(
            "offline sweep held until %s ran once, or %d min",
            first_run,
            int(runner.ingestor.grace.total_seconds() // 60),
        )
    sched.start()
    return sched


async def stop_scheduler(
    scheduler: AsyncIOScheduler,
    collectors: list[Collector],
    runner: CollectorRunner,
    bluetooth: BluetoothRuntime | None = None,
) -> None:
    """Shut the scheduler down, then await ``stop()`` on long-lived collectors.

    Jobs cancelled by the shutdown first finish any database write they had started
    (:func:`run_blocking`); this waits for those before stopping anything else. The
    Bluetooth runtime (if any) is stopped last: it flushes its open minutes.

    Stop errors are logged redacted and started-ness is reset by the runner.
    """
    if scheduler.running:
        scheduler.shutdown(wait=False)
        await asyncio.sleep(0)  # AsyncIOScheduler defers _shutdown to the loop
    await wait_blocking()
    for c in collectors:
        await runner.stop(c)
    if bluetooth is not None:
        await bluetooth.stop()
