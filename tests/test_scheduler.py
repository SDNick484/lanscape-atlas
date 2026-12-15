from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from tzlocal import get_localzone

from conftest import T0, dump_state
from helpers.fake_hubitat import fixture_json
from lanscape_atlas import collectors as collectors_pkg
from lanscape_atlas import scheduler as scheduler_mod
from lanscape_atlas.clock import iso
from lanscape_atlas.collectors import REGISTRY, build_collectors
from lanscape_atlas.collectors.arp import ArpCollector
from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.config import (
    BluetoothSettings,
    CollectorSettings,
    HubitatSettings,
    RouterSettings,
    Settings,
)
from lanscape_atlas.observation import Observation
from lanscape_atlas.scheduler import (
    BACKOFF_CAP_S,
    CollectorRunner,
    RunOutcome,
    next_delay,
    start_scheduler,
    stop_scheduler,
)
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

MAC = "00:00:5e:00:53:01"
IP = "192.0.2.10"
PASSWORD = "hunter2-router-secret"
TOKEN = "api-token-abcdef"


def obs(source: str, mac: str, ip: str) -> Observation:
    return Observation(
        source=source, seen_at=T0, iface_kind=None, mac=mac, ipv4=ip, hostname=None, attrs={}
    )


class FakeCollector:
    def __init__(
        self,
        name: str,
        observations: list[Observation] | None = None,
        exc: BaseException | None = None,
        delay: float = 0.0,
        timeout_s: float = 1.0,
    ) -> None:
        self.name = name
        self.timeout_s = timeout_s
        self.observations = observations or []
        self.exc = exc
        self.delay = delay
        self.calls = 0
        self.cancelled = False

    async def collect(self) -> list[Observation]:
        self.calls += 1
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.exc is not None:
            raise self.exc
        return list(self.observations)


class LongLivedCollector(FakeCollector):
    def __init__(self, name: str = "mdns") -> None:
        super().__init__(name)
        self.started = 0
        self.stopped = 0

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1


def status(db, name: str) -> dict | None:
    row = db.execute("select * from collector_status where name = ?", (name,)).fetchone()
    return dict(row) if row else None


@pytest.fixture
def runner(svc, ing, clock) -> CollectorRunner:
    return CollectorRunner(svc, ing, clock, secrets=[PASSWORD, TOKEN, ""])


@pytest.fixture
def short_grace(monkeypatch) -> None:
    """Shrink the runner's outer-timeout grace so hung fakes are cut off quickly."""
    monkeypatch.setattr(scheduler_mod, "TIMEOUT_GRACE_S", 0.05)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, scan_interface="eth9")


# ------------------------------------------------------------------ next_delay


def test_next_delay_caps_at_3600() -> None:
    assert next_delay(60, 0) == 60
    assert next_delay(60, 1) == 120
    assert next_delay(60, 3) == 480
    assert next_delay(60, 6) == 3600
    assert next_delay(60, 50) == 3600
    assert next_delay(3600, 1) == 3600


# ------------------------------------------------------------------ run_once


async def test_run_once_success_resets_failures(runner, db, clock) -> None:
    db.execute(
        "insert into collector_status(name, last_error, last_error_at, consecutive_failures,"
        " next_run_at) values ('arp', 'old error', '2025-12-31T23:00:00Z', 3,"
        " '2025-12-31T23:59:00Z')"
    )
    db.commit()
    c = FakeCollector("arp", [obs("arp", MAC, IP)])
    out = await runner.run_once(c)
    assert isinstance(out, RunOutcome)
    assert out.ok and out.error is None
    assert out.result is not None and out.result.created == 1
    st = status(db, "arp")
    assert st == {
        "name": "arp",
        "last_ok": iso(clock()),
        "last_error": "old error",
        "last_error_at": "2025-12-31T23:00:00Z",
        "consecutive_failures": 0,
        "next_run_at": None,
        "run_at": iso(clock()),
        "run_created": 1,
        "run_updated": 0,
        "run_unattached": 0,
        "run_dropped": 0,
    }
    assert db.execute("select count(*) from device").fetchone()[0] == 1


async def test_run_once_timeout_recorded(runner, db, clock, settings, short_grace) -> None:
    """Review Focus 4: a hung collect() is cut off at timeout_s and recorded as a failure."""
    c = FakeCollector("arp", [obs("arp", MAC, IP)], delay=30, timeout_s=0.05)
    t = time.monotonic()
    out = await runner.run_once(c)
    assert time.monotonic() - t < 5
    assert not out.ok and out.result is None
    assert out.error is not None and out.error.startswith("TimeoutError")
    assert c.cancelled  # the hung coroutine was cancelled, not left running
    st = status(db, "arp")
    assert st is not None
    assert st["last_error"] == out.error
    assert st["last_error_at"] == iso(clock())
    assert st["consecutive_failures"] == 1
    assert st["last_ok"] is None
    # arp's default interval is 300 s; one failure doubles it.
    assert st["next_run_at"] == "2026-01-01T00:10:00Z"
    assert db.execute("select count(*) from device").fetchone()[0] == 0


async def test_run_once_keeps_the_last_duration_for_metrics(runner, short_grace) -> None:
    """``/metrics`` reports it: kept for a success and for a failure, in memory only."""
    assert runner.last_duration_s == {}
    await runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)]))
    first = runner.last_duration_s["arp"]
    assert 0 <= first < 5
    failing = FakeCollector("mdns", delay=30, timeout_s=0.05)
    await runner.run_once(failing)
    assert 0.04 <= runner.last_duration_s["mdns"] < 5
    assert set(runner.last_duration_s) == {"arp", "mdns"}


async def test_run_once_exception_isolated(runner, db) -> None:
    bad = FakeCollector("ssdp", exc=RuntimeError("boom"))
    good = FakeCollector("arp", [obs("arp", MAC, IP)])
    outs = [await runner.run_once(c) for c in (bad, good)]
    assert [o.ok for o in outs] == [False, True]
    assert outs[0].error == "RuntimeError: boom"
    assert status(db, "ssdp")["consecutive_failures"] == 1
    assert status(db, "arp")["consecutive_failures"] == 0
    assert db.execute("select count(*) from device").fetchone()[0] == 1


async def test_run_once_failures_accumulate_and_back_off(runner, db, clock) -> None:
    c = FakeCollector("ssdp", exc=RuntimeError("down"))
    for _ in range(3):
        await runner.run_once(c)
    st = status(db, "ssdp")
    assert st["consecutive_failures"] == 3
    # ssdp interval 600 s * 2**3 = 4800 -> capped at 3600.
    assert st["next_run_at"] == "2026-01-01T01:00:00Z"


async def test_run_once_cron_collector_uses_3600_base(runner, db) -> None:
    c = FakeCollector("nmap_light", exc=RuntimeError("nmap missing"))
    await runner.run_once(c)
    assert status(db, "nmap_light")["next_run_at"] == "2026-01-01T01:00:00Z"


async def test_error_message_redacts_router_password(runner, db) -> None:
    c = FakeCollector(
        "asusrouter", exc=RuntimeError(f"login failed for admin:{PASSWORD} token={TOKEN}")
    )
    out = await runner.run_once(c)
    assert out.error == "RuntimeError: login failed for admin:*** token=***"
    stored = status(db, "asusrouter")["last_error"]
    assert PASSWORD not in stored and TOKEN not in stored


async def test_error_message_truncated_to_500(runner, db) -> None:
    out = await runner.run_once(FakeCollector("arp", exc=ValueError("x" * 2000)))
    assert out.error is not None and len(out.error) == 500
    assert len(status(db, "arp")["last_error"]) == 500


async def test_ingest_exception_counts_as_failure(runner, db, monkeypatch) -> None:
    def explode(_obs):
        raise RuntimeError("ingest broke")

    monkeypatch.setattr(runner.ingestor, "ingest", explode)
    out = await runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)]))
    assert not out.ok and out.error == "RuntimeError: ingest broke"
    assert status(db, "arp")["consecutive_failures"] == 1


async def test_cancelled_error_propagates(runner) -> None:
    with pytest.raises(asyncio.CancelledError):
        await runner.run_once(FakeCollector("arp", exc=asyncio.CancelledError()))

    c = FakeCollector("arp", delay=30, timeout_s=60)
    task = asyncio.ensure_future(runner.run_once(c))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert c.cancelled


async def test_status_write_takes_service_lock(runner, svc, db) -> None:
    """A thread holding Service.lock blocks the status write until it releases."""
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with svc.lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    task = asyncio.ensure_future(
        asyncio.to_thread(asyncio.run, runner.run_once(FakeCollector("ssdp", exc=OSError("x"))))
    )
    await asyncio.sleep(0.2)
    assert status(db, "ssdp") is None
    release.set()
    await task
    t.join()
    assert status(db, "ssdp")["consecutive_failures"] == 1


# ------------------------------------------------------------------ backoff skip


async def test_run_if_due_skips_during_backoff(runner, db, clock) -> None:
    c = FakeCollector("ssdp", exc=RuntimeError("down"))
    await runner.run_once(c)  # next_run_at = now + 1200 s
    assert c.calls == 1
    clock.advance(seconds=600)
    assert await runner.run_if_due(c) is None
    assert c.calls == 1
    clock.advance(seconds=600)  # exactly next_run_at -> due
    c.exc = None
    out = await runner.run_if_due(c)
    assert out is not None and out.ok
    assert c.calls == 2
    assert status(db, "ssdp")["next_run_at"] is None


async def test_run_if_due_runs_without_status_row(runner) -> None:
    c = FakeCollector("arp")
    out = await runner.run_if_due(c)
    assert out is not None and out.ok and c.calls == 1


# ------------------------------------------------------------------ build_collectors


def test_build_collectors_defaults_skip_router(settings, svc) -> None:
    cs = build_collectors(settings, svc)
    assert [c.name for c in cs] == ["arp", "mdns", "ssdp", "nmap_light"]
    by = {c.name: c for c in cs}
    assert by["arp"]._interface == "eth9"
    for name, c in by.items():
        assert c.timeout_s == settings.collectors[name].timeout_s


def test_build_collectors_with_router_and_disabled(tmp_path, svc) -> None:
    cols = dict(Settings(data_dir=tmp_path).collectors)
    cols["asusrouter"] = CollectorSettings(True, 120, None, 12.5)
    cols["ssdp"] = CollectorSettings(False, 600, None, 10)
    s = Settings(
        data_dir=tmp_path,
        router=RouterSettings(host="192.0.2.1", username="admin", password=PASSWORD),
        collectors=cols,
    )
    cs = build_collectors(s, svc)
    assert [c.name for c in cs] == ["asusrouter", "arp", "mdns", "nmap_light"]
    assert cs[0].timeout_s == 12.5


async def test_asusrouter_import_failure_is_its_own_status_error(
    tmp_path, svc, runner, db, monkeypatch
) -> None:
    """An asusrouter release the code cannot import must not stop create_app: the build
    succeeds and the failed run is that collector's error in collector_status (Status page)."""
    monkeypatch.setitem(sys.modules, "asusrouter", None)
    cols = dict(Settings(data_dir=tmp_path).collectors)
    cols["asusrouter"] = CollectorSettings(True, 120, None, 12.5)
    s = Settings(
        data_dir=tmp_path,
        router=RouterSettings(host="192.0.2.1", username="admin", password=PASSWORD),
        collectors=cols,
    )
    c = next(c for c in build_collectors(s, svc) if c.name == "asusrouter")
    out = await runner.run_once(c)
    assert out.ok is False
    assert out.error is not None and out.error.startswith("CollectorError: asusrouter library")
    assert status(db, "asusrouter")["last_error"] == out.error
    assert status(db, "asusrouter")["consecutive_failures"] == 1


def test_build_collectors_router_enabled_but_missing(tmp_path, svc) -> None:
    cols = dict(Settings(data_dir=tmp_path).collectors)
    cols["asusrouter"] = CollectorSettings(True, 120, None, 30)
    s = Settings(data_dir=tmp_path, collectors=cols)
    assert "asusrouter" not in [c.name for c in build_collectors(s, svc)]


def test_registry_builders_swappable(settings, svc, monkeypatch) -> None:
    fake = FakeCollector("arp")
    monkeypatch.setitem(REGISTRY, "arp", lambda s, service, cs: fake)
    cs = build_collectors(settings, svc)
    assert cs[0] is fake
    assert collectors_pkg.REGISTRY is REGISTRY


async def test_nmap_reader_takes_service_lock(settings, svc) -> None:
    nmap = next(c for c in build_collectors(settings, svc) if c.name == "nmap_light")
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with svc.lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    result: list[list[str]] = []
    reader = threading.Thread(target=lambda: result.append(nmap._targets()))
    reader.start()
    reader.join(0.2)
    assert reader.is_alive()  # blocked on the lock
    release.set()
    reader.join(5)
    t.join()
    assert result == [[]]


# ------------------------------------------------------------------ off the event loop


class HeldLock:
    """Hold ``svc.lock`` in another thread until :meth:`release`, standing in for it.

    Swaps itself in as ``svc.lock`` and counts the callers that had to wait for it, so a
    test can wait (on a thread, not the loop) until a job is blocked on the lock.
    """

    def __init__(self, svc, monkeypatch) -> None:
        self._inner = svc.lock
        self._cond = threading.Condition()
        self.waited = 0
        self._release = threading.Event()
        held = threading.Event()

        def hold() -> None:
            with self._inner:
                held.set()
                self._release.wait(10)  # a safety net only; tests call release()

        monkeypatch.setattr(svc, "lock", self)
        self._thread = threading.Thread(target=hold, daemon=True)
        self._thread.start()
        assert held.wait(5)

    def __enter__(self) -> HeldLock:
        if not self._inner.acquire(blocking=False):
            with self._cond:
                self.waited += 1
                self._cond.notify_all()
            self._inner.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._inner.release()

    def wait_waiters(self, n: int) -> bool:
        """Block (call via ``asyncio.to_thread``) until ``n`` callers have waited."""
        with self._cond:
            return self._cond.wait_for(lambda: self.waited >= n, timeout=5)

    def release(self) -> None:
        self._release.set()
        self._thread.join(5)


def device_count(db) -> int:
    return int(db.execute("select count(*) from device").fetchone()[0])


@pytest.mark.parametrize("job", ["ingest", "status", "presence", "prune"])
async def test_loop_stays_responsive_while_db_work_waits_for_the_lock(
    job, runner, svc, db, monkeypatch
) -> None:
    jobs = {
        "ingest": lambda: runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)])),
        "status": lambda: runner.run_if_due(FakeCollector("arp", [obs("arp", MAC, IP)])),
        "presence": lambda: scheduler_mod._presence_job(runner.ingestor),
        "prune": lambda: scheduler_mod._prune_job(svc, 30, 14),
    }
    held = HeldLock(svc, monkeypatch)
    try:
        task = asyncio.create_task(jobs[job]())
        # Had the job taken the lock on the loop, the loop would be stuck until the holder
        # gave up; instead this coroutine keeps running while the job waits.
        assert await asyncio.to_thread(held.wait_waiters, 1)
        assert not task.done()
    finally:
        held.release()
    out = await task
    assert not db.in_transaction
    if job in ("ingest", "status"):
        assert out is not None and out.ok
        assert device_count(db) == 1
        assert status(db, "arp")["last_ok"] is not None


async def test_cancelled_run_waits_for_the_ingest_it_started(runner, svc, db, monkeypatch) -> None:
    held = HeldLock(svc, monkeypatch)
    try:
        task = asyncio.create_task(runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)])))
        assert await asyncio.to_thread(held.wait_waiters, 1)
        task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        # Not done while its write is pending: a job never overlaps its own previous run.
        assert not task.done()
    finally:
        held.release()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not db.in_transaction
    assert device_count(db) == 1  # the ingest that had started committed
    assert status(db, "arp") is None  # cancelled before recording the success


async def test_shutdown_during_a_blocked_ingest_ends_cleanly(
    settings, runner, svc, db, monkeypatch
) -> None:
    c = LongLivedCollector("arp")
    c.observations = [obs("arp", MAC, IP)]
    # Not in backoff, without reading collector_status: the job's first wait is the ingest.
    monkeypatch.setattr(runner, "_read_next_run", lambda name: None)
    held = HeldLock(svc, monkeypatch)
    try:
        sched = await start_scheduler(settings, runner, [c], svc)
        # arp and presence both fire at startup, and both wait for the lock in a thread.
        assert await asyncio.to_thread(held.wait_waiters, 2)
        assert c.calls == 1
        stopping = asyncio.create_task(stop_scheduler(sched, [c], runner))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not stopping.done()  # waits for the writes already started
        assert c.stopped == 0  # nothing is torn down under a running write
    finally:
        held.release()
    await stopping
    assert not sched.running
    assert c.stopped == 1
    assert not db.in_transaction
    assert device_count(db) == 1
    loop = asyncio.get_running_loop()
    assert not [t for t in scheduler_mod._in_flight if t.get_loop() is loop]


# ------------------------------------------------------------------ scheduler


async def test_scheduler_registers_jobs(settings, runner, svc) -> None:
    cs = [
        FakeCollector("arp"),
        FakeCollector("ssdp"),
        LongLivedCollector("mdns"),
        FakeCollector("nmap_light"),
    ]
    sched = await start_scheduler(settings, runner, cs, svc)
    try:
        jobs = {j.id: j for j in sched.get_jobs()}
        assert set(jobs) == {
            "collector:arp",
            "collector:ssdp",
            "collector:mdns",
            "collector:nmap_light",
            "prune",
            "presence",
        }
        for name, secs in (("arp", 300), ("ssdp", 600), ("mdns", 60)):
            trig = jobs[f"collector:{name}"].trigger
            assert isinstance(trig, IntervalTrigger)
            assert trig.interval.total_seconds() == secs
        nm = jobs["collector:nmap_light"].trigger
        assert isinstance(nm, CronTrigger)
        fields = {f.name: str(f) for f in nm.fields}
        assert fields["minute"] == "17" and fields["hour"] == "3"
        assert str(nm.timezone) == str(get_localzone())
        prune = jobs["prune"].trigger
        assert isinstance(prune, CronTrigger)
        pf = {f.name: str(f) for f in prune.fields}
        assert pf["hour"] == "4" and pf["minute"] == "41"
        assert str(prune.timezone) == str(get_localzone())
        pres = jobs["presence"].trigger
        assert isinstance(pres, IntervalTrigger) and pres.interval.total_seconds() == 60
        for j in jobs.values():
            assert j.max_instances == 1
            assert j.coalesce is True
    finally:
        await stop_scheduler(sched, cs, runner)


async def test_jobs_are_not_dropped_for_a_short_stall(settings, runner, svc) -> None:
    """APScheduler's default grace is 1 s: a job fired 2 s late is skipped until its next
    time, which for a nightly cron job is a whole day."""
    cs = [FakeCollector("arp"), FakeCollector("nmap_light")]
    sched = await start_scheduler(settings, runner, cs, svc)
    try:
        jobs = {j.id: j for j in sched.get_jobs()}
        # Cron jobs still run when up to an hour late, and are skipped beyond that
        # (a nightly scan should not start mid-morning after a long suspend).
        for jid in ("collector:nmap_light", "prune"):
            assert jobs[jid].misfire_grace_time == scheduler_mod.CRON_MISFIRE_GRACE_S == 3600
        # Interval jobs run once (coalesce) however late they are.
        for jid in ("collector:arp", "presence"):
            assert jobs[jid].misfire_grace_time is None
    finally:
        await stop_scheduler(sched, cs, runner)


async def test_collector_job_function_honors_backoff(settings, runner, svc, db, clock) -> None:
    c = FakeCollector("arp", [obs("arp", MAC, IP)])
    sched = await start_scheduler(settings, runner, [c], svc)
    sched.pause()  # the test drives the job functions; the scheduler must not too
    try:
        job = sched.get_job("collector:arp")
        db.execute(
            "insert into collector_status(name, consecutive_failures, next_run_at)"
            " values ('arp', 2, ?)",
            ("2026-01-01T00:05:00Z",),
        )
        db.commit()
        await job.func(*job.args)
        assert c.calls == 0
        clock.advance(minutes=5)
        await job.func(*job.args)
        assert c.calls == 1
        assert status(db, "arp")["consecutive_failures"] == 0
    finally:
        await stop_scheduler(sched, [c], runner)


async def test_failing_collector_job_does_not_stop_others(
    settings, runner, svc, db, short_grace
) -> None:
    bad = FakeCollector("ssdp", exc=RuntimeError("boom"))
    hung = FakeCollector("mdns", delay=30, timeout_s=0.05)
    good = FakeCollector("arp", [obs("arp", MAC, IP)])
    sched = await start_scheduler(settings, runner, [bad, hung, good], svc)
    sched.pause()  # the test drives the job functions; the scheduler must not too
    try:
        jobs = [sched.get_job(f"collector:{n}") for n in ("ssdp", "mdns", "arp")]
        await asyncio.gather(*(j.func(*j.args) for j in jobs))
        assert status(db, "arp")["last_ok"] is not None
        assert status(db, "ssdp")["consecutive_failures"] == 1
        assert status(db, "mdns")["last_error"].startswith("TimeoutError")
    finally:
        await stop_scheduler(sched, [bad, hung, good], runner)


async def test_start_and_stop_await_long_lived(settings, runner, svc) -> None:
    md = LongLivedCollector("mdns")
    plain = FakeCollector("arp")
    sched = await start_scheduler(settings, runner, [md, plain], svc)
    assert md.started == 1 and md.stopped == 0
    assert sched.running
    await stop_scheduler(sched, [md, plain], runner)
    assert md.stopped == 1
    assert not sched.running


class FlakyStart(LongLivedCollector):
    def __init__(self, name: str = "mdns", fail: int = 1) -> None:
        super().__init__(name)
        self.fail = fail
        self.observations = [obs(name, MAC, IP)]

    async def start(self) -> None:
        self.started += 1
        if self.fail > 0:
            self.fail -= 1
            raise OSError(f"no multicast for {PASSWORD}")


async def test_failing_start_recorded_and_retried(settings, runner, svc, db, clock, caplog) -> None:
    md = FlakyStart("mdns", fail=2)
    arp = FakeCollector("arp")
    sched = await start_scheduler(settings, runner, [md, arp], svc)
    sched.pause()  # the test drives the job functions; the scheduler must not too
    try:
        assert sched.get_job("collector:arp") is not None
        assert md.started == 1
        st = status(db, "mdns")
        assert st["consecutive_failures"] == 1
        assert st["last_error"] == "OSError: no multicast for ***"
        assert st["last_ok"] is None
        # mdns interval 60 s, one failure -> 120 s backoff.
        assert st["next_run_at"] == "2026-01-01T00:02:00Z"
        assert PASSWORD not in caplog.text

        job = sched.get_job("collector:mdns")
        await job.func(*job.args)  # still in backoff: start() not retried
        assert md.started == 1 and md.calls == 0

        clock.advance(seconds=120)
        out = await job.func(*job.args)  # start() fails again
        assert out is not None and not out.ok
        assert md.started == 2 and md.calls == 0
        st = status(db, "mdns")
        assert st["consecutive_failures"] == 2
        assert st["next_run_at"] == "2026-01-01T00:06:00Z"  # 120 s + 60 * 2**2

        clock.advance(seconds=240)
        out = await job.func(*job.args)  # start() succeeds, then collect runs
        assert out is not None and out.ok
        assert md.started == 3 and md.calls == 1
        st = status(db, "mdns")
        assert st["consecutive_failures"] == 0 and st["last_ok"] == iso(clock())

        await job.func(*job.args)  # started now: start() not called again
        assert md.started == 3 and md.calls == 2
    finally:
        await stop_scheduler(sched, [md, arp], runner)
    assert md.stopped == 1


async def test_hung_start_is_bounded(settings, runner, svc, db, short_grace) -> None:
    class HungStart(LongLivedCollector):
        async def start(self) -> None:
            await asyncio.sleep(30)

    md = HungStart("mdns")
    md.timeout_s = 0.05
    sched = await start_scheduler(settings, runner, [md], svc)
    try:
        assert status(db, "mdns")["last_error"].startswith("TimeoutError")
    finally:
        await stop_scheduler(sched, [md], runner)


async def test_failing_stop_logs_redacted(settings, runner, svc, caplog) -> None:
    class BadStop(LongLivedCollector):
        async def stop(self) -> None:
            raise OSError(f"close failed {TOKEN}")

    md = BadStop("mdns")
    sched = await start_scheduler(settings, runner, [md], svc)
    await stop_scheduler(sched, [md], runner)
    assert "close failed ***" in caplog.text
    assert TOKEN not in caplog.text


async def test_outer_timeout_grace_lets_collector_timeout_win(runner) -> None:
    class SelfTimed(FakeCollector):
        async def collect(self) -> list[Observation]:
            try:
                await asyncio.wait_for(asyncio.sleep(30), self.timeout_s)
            except TimeoutError:
                raise RuntimeError("own timeout fired") from None
            return []

    out = await runner.run_once(SelfTimed("arp", timeout_s=0.05))
    assert out.error == "RuntimeError: own timeout fired"


async def test_runner_timeout_kills_arp_child(runner, db, tmp_path, monkeypatch) -> None:
    pidfile = tmp_path / "pid"
    exe = tmp_path / "arp-scan"
    exe.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec {shutil.which('sleep')} 30\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(tmp_path))
    out = await runner.run_once(ArpCollector("eth0", timeout_s=0.3))
    assert not out.ok
    assert out.error == "CollectorError: arp-scan timed out after 0.3s"
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert status(db, "arp")["consecutive_failures"] == 1


async def test_runner_cancel_kills_arp_child(runner, tmp_path, monkeypatch) -> None:
    """The runner's outer wait_for cancelling collect() must still reap arp-scan."""
    monkeypatch.setattr(scheduler_mod, "TIMEOUT_GRACE_S", -0.2)  # outer 0.1 s < inner 0.3 s
    pidfile = tmp_path / "pid"
    exe = tmp_path / "arp-scan"
    exe.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec {shutil.which('sleep')} 30\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(tmp_path))
    # The outer wait_for fires first and cancels collect() mid-communicate().
    arp = ArpCollector("eth0", timeout_s=0.3)
    out = await runner.run_once(arp)
    assert not out.ok
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_prune_and_presence_jobs_call_through(settings, runner, svc, monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(svc, "prune_observations", lambda d: calls.append(("prune", d)) or 0)
    monkeypatch.setattr(
        runner.ingestor, "refresh_presence", lambda now=None: calls.append(("presence", now))
    )
    sched = await start_scheduler(settings, runner, [], svc)
    sched.pause()  # the test drives the job functions; the scheduler must not too
    try:
        for jid in ("prune", "presence"):
            j = sched.get_job(jid)
            await j.func(*j.args)
        assert calls == [("prune", 3), ("presence", None)]
    finally:
        await stop_scheduler(sched, [], runner)


async def test_prune_job_prunes_ble(tmp_path, runner, svc, monkeypatch) -> None:
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(svc, "prune_observations", lambda d: calls.append(("obs", d)) or 0)
    monkeypatch.setattr(svc, "prune_ble", lambda d: calls.append(("ble", d)) or 0)
    s = Settings(data_dir=tmp_path, bluetooth=BluetoothSettings(retention_days=9))
    sched = await start_scheduler(s, runner, [], svc)
    sched.pause()  # the test drives the job functions; the scheduler must not too
    try:
        j = sched.get_job("prune")
        await j.func(*j.args)
        assert calls == [("obs", 3), ("ble", 9)]
    finally:
        await stop_scheduler(sched, [], runner)


async def test_prune_job_ble_failure_does_not_block_observations(
    runner, svc, monkeypatch, caplog
) -> None:
    calls: list[tuple[str, int]] = []

    def boom(_d):
        raise RuntimeError("db gone")

    monkeypatch.setattr(svc, "prune_observations", lambda d: calls.append(("obs", d)) or 0)
    monkeypatch.setattr(svc, "prune_ble", boom)
    await scheduler_mod._prune_job(svc, 30, 14)  # must not raise
    assert calls == [("obs", 30)]
    assert "BLE sighting prune failed" in caplog.text


async def test_prune_job_failing_observation_prune_still_prunes_ble(
    runner, svc, monkeypatch, caplog
) -> None:
    calls: list[tuple[str, int]] = []

    def boom(_d):
        raise RuntimeError("db gone")

    monkeypatch.setattr(svc, "prune_observations", boom)
    monkeypatch.setattr(svc, "prune_ble", lambda d: calls.append(("ble", d)) or 0)
    await scheduler_mod._prune_job(svc, 30, 14)  # must not raise
    assert calls == [("ble", 14)]
    assert "observation prune failed" in caplog.text


async def test_prune_job_prunes_history_last_and_only_when_set(runner, svc, monkeypatch) -> None:
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(svc, "prune_observations", lambda d: calls.append(("obs", d)) or 0)
    monkeypatch.setattr(svc, "prune_ble", lambda d: calls.append(("ble", d)) or 0)
    monkeypatch.setattr(svc, "expire_uncurated_devices", lambda d: calls.append(("dev", d)) or 0)
    monkeypatch.setattr(svc, "prune_closed_leases", lambda d: calls.append(("lease", d)) or 0)
    monkeypatch.setattr(svc, "prune_services", lambda d: calls.append(("svc", d)) or 0)
    monkeypatch.setattr(svc, "prune_history", lambda d: calls.append(("history", d)) or 0)
    await scheduler_mod._prune_job(svc, 3, 14, 30, 30, 30, 365)
    assert calls == [
        ("obs", 3),
        ("ble", 14),
        ("dev", 30),
        ("lease", 30),
        ("svc", 30),
        ("history", 365),
    ]
    calls.clear()
    await scheduler_mod._prune_job(svc, 3, 14, 30, 30, 30, 0)  # 0 keeps the whole log
    assert ("history", 0) not in calls and [c[0] for c in calls][-1] == "svc"


async def test_prune_job_passes_the_history_setting(tmp_path, runner, svc, monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(svc, "prune_history", lambda d: calls.append(d) or 0)
    s = Settings(data_dir=tmp_path, history_retention_days=120)
    sched = await start_scheduler(s, runner, [], svc)
    sched.pause()  # the test drives the job functions; the scheduler must not too
    try:
        j = sched.get_job("prune")
        await j.func(*j.args)
        assert calls == [120]
    finally:
        await stop_scheduler(sched, [], runner)


async def test_prune_job_history_failure_is_logged_and_does_not_raise(
    runner, svc, monkeypatch, caplog
) -> None:
    def boom(_d):
        raise RuntimeError("db gone")

    monkeypatch.setattr(svc, "prune_history", boom)
    await scheduler_mod._prune_job(svc, 3, 14, history_days=365)  # must not raise
    assert "change-log prune failed" in caplog.text


async def test_prune_job_earlier_failures_do_not_stop_the_history_prune(
    runner, svc, monkeypatch
) -> None:
    calls: list[int] = []

    def boom(_d):
        raise RuntimeError("db gone")

    monkeypatch.setattr(svc, "prune_observations", boom)
    monkeypatch.setattr(svc, "prune_services", boom)
    monkeypatch.setattr(svc, "prune_history", lambda d: calls.append(d) or 0)
    await scheduler_mod._prune_job(svc, 3, 14, 0, 0, 30, 365)
    assert calls == [365]


async def test_prune_job_swallows_errors(settings, runner, svc, monkeypatch) -> None:
    def boom(_d):
        raise RuntimeError("db gone")

    monkeypatch.setattr(svc, "prune_observations", boom)
    sched = await start_scheduler(settings, runner, [], svc)
    sched.pause()  # the test drives the job functions; the scheduler must not too
    try:
        j = sched.get_job("prune")
        await j.func(*j.args)  # must not raise
    finally:
        await stop_scheduler(sched, [], runner)


async def test_runner_from_settings_redacts_and_uses_intervals(tmp_path, svc, ing, clock, db):
    cols = dict(Settings(data_dir=tmp_path).collectors)
    cols["arp"] = CollectorSettings(True, 100, None, 5)
    s = Settings(
        data_dir=tmp_path,
        api_token=TOKEN,
        router=RouterSettings(host="192.0.2.1", username="admin", password=PASSWORD),
        collectors=cols,
    )
    r = CollectorRunner.from_settings(s, svc, ing, clock)
    out = await r.run_once(FakeCollector("arp", exc=OSError(f"{PASSWORD}/{TOKEN}")))
    assert out.error == "OSError: ***/***"
    assert status(db, "arp")["next_run_at"] == "2026-01-01T00:03:20Z"  # 100 s * 2


async def test_runner_redacts_ha_token(tmp_path, svc, ing, clock, db):
    from lanscape_atlas.config import HomeAssistantSettings

    ha_token = "ha-secret-token"
    s = Settings(
        data_dir=tmp_path,
        home_assistant=HomeAssistantSettings(url="http://192.0.2.10:8123", token=ha_token),
    )
    r = CollectorRunner.from_settings(s, svc, ing, clock)
    out = await r.run_once(FakeCollector("arp", exc=OSError(f"auth failed {ha_token}")))
    assert out.error == "OSError: auth failed ***"
    assert ha_token not in status(db, "arp")["last_error"]


async def test_interval_jobs_fire_at_startup(settings, runner, svc) -> None:
    """M7: interval collectors run once right away, not only after the first interval."""
    from datetime import datetime, timedelta

    cs = [FakeCollector("arp"), LongLivedCollector("mdns"), FakeCollector("nmap_light")]
    before = datetime.now(get_localzone())
    sched = await start_scheduler(settings, runner, cs, svc)
    try:
        sched.pause()  # inspect the planned times without letting the jobs run
        jobs = {j.id: j for j in sched.get_jobs()}
        soon = before + timedelta(seconds=5)
        for job_id in ("collector:arp", "collector:mdns", "presence"):
            assert jobs[job_id].next_run_time <= soon, job_id
        # Cron jobs keep their schedule.
        nm = jobs["collector:nmap_light"].next_run_time
        assert (nm.hour, nm.minute) == (3, 17)
        pr = jobs["prune"].next_run_time
        assert (pr.hour, pr.minute) == (4, 41)
    finally:
        await stop_scheduler(sched, cs, runner=runner)


async def test_ble_flush_job_registered(tmp_path, runner, svc) -> None:
    from lanscape_atlas.config import HomeAssistantSettings

    s = Settings(
        data_dir=tmp_path,
        home_assistant=HomeAssistantSettings(url="http://192.0.2.10:8123", token="t"),
        bluetooth=BluetoothSettings(flush_s=42),
    )

    class FakeRuntime:
        def __init__(self) -> None:
            self.started = self.stopped = False
            self.flushes = 0

        async def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self.stopped = True

        async def flush(self) -> int:
            self.flushes += 1
            return 0

    rt = FakeRuntime()
    sched = await start_scheduler(s, runner, [], svc, bluetooth=rt)  # type: ignore[arg-type]
    try:
        assert rt.started
        job = {j.id: j for j in sched.get_jobs()}["ble_flush"]
        assert isinstance(job.trigger, IntervalTrigger)
        assert job.trigger.interval.total_seconds() == 42
        assert job.max_instances == 1 and job.coalesce is True
        assert job.func == rt.flush
    finally:
        await stop_scheduler(sched, [], runner=runner, bluetooth=rt)  # type: ignore[arg-type]
    assert rt.stopped


async def test_no_ble_flush_job_without_runtime(settings, runner, svc) -> None:
    sched = await start_scheduler(settings, runner, [], svc)
    try:
        assert "ble_flush" not in {j.id for j in sched.get_jobs()}
    finally:
        await stop_scheduler(sched, [], runner=runner)


@pytest.mark.parametrize(
    ("failures", "expected"),
    [
        (0, 60.0),
        (1, 120.0),
        (5, 1920.0),
        (20, 3600.0),
        (1023, 3600.0),
        (1024, 3600.0),
        (1025, 3600.0),
        (5000, 3600.0),
        (10**6, 3600.0),
    ],
)
def test_next_delay_is_total(failures: int, expected: float) -> None:
    # A float base: 2**1024 cannot be converted to float, which used to raise OverflowError.
    assert next_delay(60.0, failures) == expected


def test_record_status_after_huge_failure_count(runner, db, clock) -> None:
    # Production: Home Assistant unreachable for ~17 h, one failure a minute; once the count
    # passed ~1024 every status write raised OverflowError and the row went stale.
    with db:
        db.execute(
            "INSERT INTO collector_status(name, consecutive_failures) VALUES ('bluetooth', 2000)"
        )
    runner.record_status("bluetooth", "some error")
    st = status(db, "bluetooth")
    assert st["consecutive_failures"] == 2001
    assert st["last_error"] == "some error"
    assert st["last_error_at"] == iso(clock())
    assert st["next_run_at"] == iso(clock() + timedelta(seconds=BACKOFF_CAP_S))


async def test_record_status_ok_and_error_redacted(runner, db, clock) -> None:
    runner.record_status("bluetooth", f"boom {TOKEN}")
    st = status(db, "bluetooth")
    assert st["last_error"] == "boom ***" and st["consecutive_failures"] == 1
    runner.record_status("bluetooth", None)
    st = status(db, "bluetooth")
    assert st["consecutive_failures"] == 0 and st["last_ok"] == iso(clock())


# ------------------------------------------------------------ startup offline sweep

MAC2 = "00:00:5e:00:53:02"


def _online_flags(db) -> dict[str, int]:
    return {
        r["address"]: r["online"]
        for r in db.execute(
            "select i.address, d.online from device d join interface i on i.device_id = d.id"
        )
    }


def _offline_events(events) -> list[int]:
    return [e.payload["device_id"] for e in events.recorded if e.name == "device.offline"]


async def test_start_scheduler_holds_the_sweep_for_interval_collectors(
    settings, runner, svc
) -> None:
    cs = [FakeCollector("arp"), LongLivedCollector("mdns"), FakeCollector("nmap_light")]
    sched = await start_scheduler(settings, runner, cs, svc)
    sched.pause()
    try:
        # nmap_light runs by cron, so the hold does not wait for it.
        assert runner.ingestor.offline_sweep_waiting == {"arp", "mdns"}
        assert not runner.ingestor.offline_sweep_ready
    finally:
        await stop_scheduler(sched, cs, runner)


async def test_start_scheduler_without_interval_collectors_holds_nothing(
    settings, runner, svc
) -> None:
    runner.ingestor.hold_offline_sweep(["stale"])  # a hold from an earlier start is replaced
    sched = await start_scheduler(settings, runner, [], svc)
    sched.pause()
    try:
        assert runner.ingestor.offline_sweep_ready
    finally:
        await stop_scheduler(sched, [], runner)


# ------------------------------------------------------------------ expiry rules


def _record_expiry(svc, monkeypatch) -> list[tuple[str, int]]:
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(svc, "prune_observations", lambda d: 0)
    monkeypatch.setattr(svc, "prune_ble", lambda d: 0)
    monkeypatch.setattr(
        svc, "expire_uncurated_devices", lambda d: calls.append(("devices", d)) or 0
    )
    monkeypatch.setattr(svc, "prune_closed_leases", lambda d: calls.append(("leases", d)) or 0)
    monkeypatch.setattr(svc, "prune_services", lambda d: calls.append(("services", d)) or 0)
    return calls


async def test_prune_job_runs_each_expiry_rule_with_its_setting(
    tmp_path, runner, svc, monkeypatch
) -> None:
    calls = _record_expiry(svc, monkeypatch)
    s = Settings(
        data_dir=tmp_path,
        uncurated_device_retention_days=11,
        closed_lease_retention_days=12,
        service_retention_days=13,
    )
    sched = await start_scheduler(s, runner, [], svc)
    sched.pause()
    try:
        j = sched.get_job("prune")
        await j.func(*j.args)
        assert calls == [("devices", 11), ("leases", 12), ("services", 13)]
    finally:
        await stop_scheduler(sched, [], runner)


async def test_run_once_reports_success_but_not_failure_to_the_hold(runner) -> None:
    runner.ingestor.hold_offline_sweep(["arp", "ssdp"])
    await runner.run_once(FakeCollector("arp", exc=OSError("boom")))
    assert runner.ingestor.offline_sweep_waiting == {"arp", "ssdp"}
    await runner.run_once(FakeCollector("arp"))  # no observations is still a completed run
    assert runner.ingestor.offline_sweep_waiting == {"ssdp"}


async def test_restart_after_downtime_sends_no_offline_for_devices_seen_in_first_run(
    settings, runner, svc, db, clock, events
) -> None:
    runner.ingestor.ingest([obs("arp", MAC, IP), obs("arp", MAC2, "192.0.2.11")])
    clock.advance(hours=3)  # the downtime: longer than any grace
    events.recorded.clear()
    arp = FakeCollector(
        "arp",
        [Observation("arp", clock(), None, MAC, IP, None, {})],  # only the first device is back
    )
    mdns = LongLivedCollector("mdns")
    sched = await start_scheduler(settings, runner, [arp, mdns], svc)
    sched.pause()  # the test drives the jobs
    presence = sched.get_job("presence")
    try:
        await presence.func(*presence.args)  # the startup presence job, before any collector
        assert _offline_events(events) == []
        await runner.run_if_due(arp)
        await presence.func(*presence.args)
        assert _offline_events(events) == []  # mdns has not reported yet
        await runner.run_if_due(mdns)
        await presence.func(*presence.args)
        assert _offline_events(events) == [2]  # the device that did not come back, once
        assert _online_flags(db) == {MAC: 1, MAC2: 0}
    finally:
        await stop_scheduler(sched, [mdns], runner)


async def test_prune_job_expiry_defaults_are_30_days(tmp_path, runner, svc, monkeypatch) -> None:
    calls = _record_expiry(svc, monkeypatch)
    sched = await start_scheduler(Settings(data_dir=tmp_path), runner, [], svc)
    sched.pause()
    try:
        j = sched.get_job("prune")
        await j.func(*j.args)
        assert calls == [("devices", 30), ("leases", 30), ("services", 30)]
    finally:
        await stop_scheduler(sched, [], runner)


async def test_prune_job_zero_switches_each_expiry_rule_off(runner, svc, monkeypatch) -> None:
    calls = _record_expiry(svc, monkeypatch)
    await scheduler_mod._prune_job(svc, 3, 14, 0, 0, 0)
    assert calls == []
    await scheduler_mod._prune_job(svc, 3, 14, 5, 0, 0)
    await scheduler_mod._prune_job(svc, 3, 14, 0, 6, 0)
    await scheduler_mod._prune_job(svc, 3, 14, 0, 0, 7)
    assert calls == [("devices", 5), ("leases", 6), ("services", 7)]


@pytest.mark.parametrize(
    "failing,message",
    [
        ("expire_uncurated_devices", "expiry of never-curated devices failed"),
        ("prune_closed_leases", "closed IP lease prune failed"),
        ("prune_services", "stale service prune failed"),
    ],
)
async def test_prune_job_expiry_failure_does_not_block_the_others(
    runner, svc, monkeypatch, caplog, failing, message
) -> None:
    calls = _record_expiry(svc, monkeypatch)

    def boom(_d):
        raise RuntimeError("db gone")

    monkeypatch.setattr(svc, failing, boom)
    await scheduler_mod._prune_job(svc, 3, 14, 30, 30, 30)  # must not raise
    names = {"expire_uncurated_devices": "devices", "prune_closed_leases": "leases"}
    skipped = names.get(failing, "services")
    assert [name for name, _ in calls] == [
        n for n in ("devices", "leases", "services") if n != skipped
    ]
    assert message in caplog.text


async def test_prune_job_expires_for_real_on_a_database(
    runner, svc, db, make_device, clock
) -> None:
    old = iso(clock() - timedelta(days=31))
    stale = make_device(first_seen=old, last_seen=old)
    kept = make_device(first_seen=old, last_seen=old, trust="known")
    with db:
        db.executemany(
            "insert into service(device_id, port, proto, source, first_seen, last_seen)"
            " values (?, 22, 'tcp', 'nmap_light', ?, ?)",
            [(kept, old, old)],
        )
    await scheduler_mod._prune_job(svc, 3, 14, 30, 30, 30)
    assert [r[0] for r in db.execute("select id from device")] == [kept]
    assert stale not in [r[0] for r in db.execute("select id from device")]
    assert db.execute("select count(*) from service").fetchone()[0] == 0


# ------------------------------------------------------------- ingest counts


async def test_run_once_stores_and_logs_the_run_counts(runner, db, clock, caplog) -> None:
    caplog.set_level("INFO", logger="lanscape_atlas.scheduler")
    c = FakeCollector("arp", [obs("arp", MAC, IP)])
    out = await runner.run_once(c)
    assert out.result is not None and out.result.created == 1
    st = status(db, "arp")
    assert (st["run_at"], st["run_created"], st["run_updated"]) == (iso(clock()), 1, 0)
    assert (st["run_unattached"], st["run_dropped"]) == (0, 0)
    assert "collector arp ingested: 1 created, 0 updated, 0 unattached, 0 dropped" in caplog.text


async def test_failed_run_keeps_the_last_successful_counts(runner, db, clock) -> None:
    await runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)]))
    await runner.run_once(FakeCollector("arp", exc=OSError("down")))
    st = status(db, "arp")
    assert (st["run_created"], st["run_at"]) == (1, iso(clock()))
    assert st["consecutive_failures"] == 1


def test_record_status_ok_keeps_the_counts(runner, db) -> None:
    """Bluetooth's health row has no ingest run; its success must not erase other counts."""
    db.execute(
        "INSERT INTO collector_status(name, run_at, run_created, run_updated, run_unattached,"
        " run_dropped) VALUES ('arp', '2026-01-01T00:00:00Z', 3, 2, 1, 0)"
    )
    db.commit()
    runner.record_status("arp", None)
    st = status(db, "arp")
    assert (st["run_created"], st["run_updated"], st["run_unattached"]) == (3, 2, 1)


# ------------------------------------------------------------------ Hubitat (Phase 5)

HUB_IDS = tuple(range(101, 111))  # the Hubitat device ids in the fixture


def hub_poll(at, *, without: tuple[int, ...] = ()) -> HubitatPoll:
    """The fixture poll at ``at``, without the listed Hubitat device ids."""
    nodes = tuple(
        n
        for n in parse_details(fixture_json("hubitat_zwave_details.json"))
        if n.device_id not in without
    )
    rooms, room_of, driver_of = parse_rooms(fixture_json("hubitat_rooms.json"))
    return HubitatPoll(at, nodes, rooms, room_of, driver_of)


class FakeHub:
    """A ``hubitat`` collector that returns the fixture poll, or raises ``exc``."""

    name = "hubitat"
    timeout_s = 1.0

    def __init__(self, clock, exc: BaseException | None = None) -> None:
        self.clock = clock
        self.exc = exc
        self.without: tuple[int, ...] = ()
        self.calls = 0

    async def collect(self) -> HubitatPoll:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return hub_poll(self.clock(), without=self.without)


def zwave_online(db) -> set[int]:
    """Online flags of the Z-Wave devices, as a set of the values seen."""
    return {
        r[0]
        for r in db.execute(
            "select d.online from device d join interface i on i.device_id = d.id"
            " where i.kind = 'zwave'"
        )
    }


async def test_runner_routes_poll_to_ingest_zwave(runner, db, clock, monkeypatch) -> None:
    """A parsed poll goes to ``ingest_zwave``; observation lists still go to ``ingest``."""
    calls: list[str] = []
    real_zwave, real_ingest = runner.ingestor.ingest_zwave, runner.ingestor.ingest
    monkeypatch.setattr(
        runner.ingestor, "ingest_zwave", lambda p: calls.append("zwave") or real_zwave(p)
    )
    monkeypatch.setattr(
        runner.ingestor, "ingest", lambda o: calls.append("ingest") or real_ingest(o)
    )
    out = await runner.run_once(FakeHub(clock))
    assert out.ok and out.error is None
    assert out.result is not None and out.result.created == 10
    await runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)]))
    assert calls == ["zwave", "ingest"]
    assert db.execute("select count(*) from interface where kind = 'zwave'").fetchone()[0] == 10
    st = status(db, "hubitat")
    assert st["consecutive_failures"] == 0 and st["last_ok"] == iso(clock())
    assert (st["run_created"], st["run_updated"]) == (10, 0)


@pytest.mark.parametrize(
    "exc",
    [OSError("hub unreachable"), CollectorError("hubitat: HTTP 500 from /hub2/roomsList")],
)
async def test_failed_poll_freezes_zwave_presence(runner, db, clock, events, exc) -> None:
    """Review Focus 1: while the hub's polls fail, no Z-Wave device is marked offline.

    A device with a MAC still goes offline on time, through both presence paths.
    """
    hub = FakeHub(clock)
    assert (await runner.run_once(hub)).ok
    await runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)]))
    mac_device = db.execute("select device_id from interface where address = ?", (MAC,)).fetchone()[
        0
    ]
    assert not runner.ingestor.zwave_frozen
    hub.exc = exc
    clock.advance(minutes=2)
    out = await runner.run_once(hub)
    assert not out.ok
    assert runner.ingestor.zwave_frozen
    events.recorded.clear()
    clock.advance(hours=3)  # far past the grace: the hub is down for a long while
    runner.ingestor.refresh_presence()
    assert zwave_online(db) == {1}
    assert _offline_events(events) == [mac_device]
    runner.ingestor.ingest([])  # an ingest run applies the same freeze
    assert zwave_online(db) == {1}
    assert _offline_events(events) == [mac_device]


async def test_success_unfreezes(runner, db, clock, events) -> None:
    hub = FakeHub(clock, exc=OSError("hub unreachable"))
    await runner.run_once(hub)
    assert runner.ingestor.zwave_frozen
    hub.exc = None
    assert (await runner.run_once(hub)).ok
    assert not runner.ingestor.zwave_frozen
    # Unfrozen, a device that stops being seen goes offline after the grace as usual.
    clock.advance(hours=1)
    runner.ingestor.refresh_presence()
    assert zwave_online(db) == {0}
    assert len(_offline_events(events)) == 10


async def test_poll_rejected_is_collector_failure(runner, db, clock, events) -> None:
    """A poll that looks like a hub restarting is a failed run: recorded, frozen, unwritten."""
    hub = FakeHub(clock)
    await runner.run_once(hub)
    before = dump_state(db)
    hub.without = HUB_IDS[:6]  # 6 of 10 missing at once
    clock.advance(minutes=2)
    out = await runner.run_once(hub)
    assert not out.ok and out.result is None
    assert out.error is not None and out.error.startswith("PollRejected: hubitat: 6 of 10")
    st = status(db, "hubitat")
    assert st["last_error"] == out.error and st["last_error_at"] == iso(clock())
    assert st["consecutive_failures"] == 1
    assert st["next_run_at"] == iso(clock() + timedelta(seconds=240))  # 120 s base, doubled
    assert runner.ingestor.zwave_frozen
    after = dump_state(db)
    assert {k: v for k, v in after.items() if k != "collector_status"} == {
        k: v for k, v in before.items() if k != "collector_status"
    }
    events.recorded.clear()
    clock.advance(hours=1)
    runner.ingestor.refresh_presence()
    assert zwave_online(db) == {1}
    assert _offline_events(events) == []


async def test_only_hubitat_runs_move_the_freeze(runner, clock) -> None:
    """Only the hubitat collector's runs move the freeze."""
    await runner.run_once(FakeCollector("arp", exc=OSError("down")))
    assert not runner.ingestor.zwave_frozen
    await runner.run_once(FakeHub(clock, exc=OSError("down")))
    await runner.run_once(FakeCollector("arp", [obs("arp", MAC, IP)]))
    assert runner.ingestor.zwave_frozen


async def test_startup_hold_waits_for_hubitat(settings, runner, svc, clock) -> None:
    """The hubitat collector is an interval collector: the startup hold waits for its first
    successful run, and a failed run does not end it."""
    hub = FakeHub(clock, exc=OSError("hub unreachable"))
    sched = await start_scheduler(settings, runner, [hub], svc)
    sched.pause()
    try:
        assert runner.ingestor.offline_sweep_waiting == {"hubitat"}
        await runner.run_once(hub)
        assert runner.ingestor.offline_sweep_waiting == {"hubitat"}
        hub.exc = None
        await runner.run_once(hub)
        assert runner.ingestor.offline_sweep_ready
    finally:
        await stop_scheduler(sched, [hub], runner)


async def test_prune_job_prunes_zwave(tmp_path, runner, svc, monkeypatch, caplog) -> None:
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(svc, "prune_observations", lambda d: 0)
    monkeypatch.setattr(svc, "prune_ble", lambda d: 0)
    monkeypatch.setattr(svc, "prune_history", lambda d: calls.append(("history", d)) or 0)
    monkeypatch.setattr(svc, "prune_zwave", lambda d: calls.append(("zwave", d)) or 0)
    await scheduler_mod._prune_job(svc, 3, 14, 0, 0, 0, 365, zwave_days=9)
    assert calls == [("zwave", 9), ("history", 365)]  # the change log still goes last
    calls.clear()
    await scheduler_mod._prune_job(svc, 3, 14, 0, 0, 0, 0)  # 0 (no [hubitat]) skips it
    assert calls == []

    # start_scheduler passes [hubitat] retention_days, and nothing without [hubitat].
    for hubitat, expected in (
        (HubitatSettings(url="http://192.0.2.20", retention_days=9), [("zwave", 9)]),
        (None, []),
    ):
        calls.clear()
        s = Settings(data_dir=tmp_path, history_retention_days=0, hubitat=hubitat)
        sched = await start_scheduler(s, runner, [], svc)
        sched.pause()
        try:
            j = sched.get_job("prune")
            await j.func(*j.args)
            assert calls == expected
        finally:
            await stop_scheduler(sched, [], runner)

    def boom(_d):
        raise RuntimeError("db gone")

    calls.clear()
    monkeypatch.setattr(svc, "prune_zwave", boom)
    await scheduler_mod._prune_job(svc, 3, 14, 0, 0, 0, 365, zwave_days=9)  # must not raise
    assert "Z-Wave sample prune failed" in caplog.text
    assert calls == [("history", 365)]
