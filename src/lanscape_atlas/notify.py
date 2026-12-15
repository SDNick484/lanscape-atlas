"""Notifications: a never-seen device joined, or an opted-in device went offline or came back.

:class:`Notifier` subscribes to the event bus. Ingest publishes after its commit, on a
worker thread; the handler only appends the event to a bounded queue and wakes the
notifier's asyncio task, so a slow or dead target never blocks ingest. The task then:

1. Debounces. A new device notifies once. An online/offline change notifies only after it
   has held for ``hold_min`` (a device that comes back within that time sends nothing),
   only for devices whose ``notify_presence`` field is on, and only for the events listed
   in ``[notify] events``. New devices with a randomised MAC are skipped unless
   ``random_macs`` is set.
2. Stays quiet after a start: presence changes are taken as the baseline until the
   Ingestor's startup hold on the offline sweep is over plus ``max(hold, STARTUP_SETTLE)``,
   so a restart sends nothing. On a first start (no devices yet) new devices are the
   initial inventory and are not announced either.
3. Drops anything that falls in ``quiet_hours`` (local time), counting it.
4. POSTs to one target, a generic JSON webhook or an ntfy topic, with a timeout, no
   redirects followed, and retries with capped exponential backoff on network errors,
   timeouts, 408, 429 and 5xx.

Both queues are bounded: when full the oldest entry is dropped and counted, with a
warning at most once a minute. :meth:`Notifier.health` feeds the Status page. The
secret is sent only in the ``Authorization`` header and never logged; logs name the
target by scheme and host only (an ntfy topic in the path is itself a secret).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from lanscape_atlas.backoff import capped_backoff
from lanscape_atlas.clock import Clock, iso
from lanscape_atlas.config import NotifySettings
from lanscape_atlas.events import EVENT_FIRST_SEEN, EVENT_OFFLINE, EVENT_ONLINE, Event, EventBus
from lanscape_atlas.ingest import Ingestor
from lanscape_atlas.service import Service
from lanscape_atlas.service import queries as q
from lanscape_atlas.service import zwave_queries as zq

log = logging.getLogger(__name__)

QUEUE_SIZE = 100
MAX_ATTEMPTS = 5
RETRY_BASE_S = 2.0
RETRY_CAP_S = 60.0
# Presence changes within this long after the startup hold ends are the baseline.
STARTUP_SETTLE = timedelta(minutes=2)
TICK_S = 5.0
DROP_WARN_EVERY = timedelta(minutes=1)
USER_AGENT = "lanscape-atlas"

# HTTP statuses worth another attempt; any other non-2xx is final.
_RETRY_STATUSES = frozenset({408, 429})

# A POST returns the HTTP status; it raises aiohttp.ClientError or TimeoutError on failure.
Poster = Callable[[str, dict[str, Any], dict[str, str]], Awaitable[int]]


@dataclass(frozen=True)
class Notice:
    """One notification, ready to send."""

    event: str  # "new_device" | "online" | "offline"
    device_id: int
    at: datetime
    title: str
    message: str
    device: dict[str, Any]


@dataclass(frozen=True)
class DeliveryHealth:
    target: str  # kind and scheme://host, never the path
    sent: int
    failed: int
    dropped: int
    quiet: int
    queued: int  # events and notices waiting (not presence changes still being held)
    consecutive_failures: int
    last_ok: str | None
    last_error: str | None
    last_error_at: str | None


@dataclass
class _Pending:
    online: bool
    since: datetime  # when the change was published
    due: datetime


@dataclass
class _Stats:
    sent: int = 0
    failed: int = 0
    dropped: int = 0
    quiet: int = 0
    consecutive_failures: int = 0
    last_ok: str | None = None
    last_error: str | None = None
    last_error_at: str | None = None


@dataclass
class _Candidate:
    event: str
    device_id: int
    at: datetime
    online: bool | None = None  # presence candidates: the state that held


@dataclass
class _DeviceInfo:
    summary: q.DeviceSummary
    notify_presence: bool
    zwave_detail: str | None = None  # zwave_queries.notice_detail, for a device with no IP or MAC


def target_label(settings: NotifySettings) -> str:
    """``"ntfy https://ntfy.example.com"``: kind plus scheme and host (no path, no query)."""
    parts = urlsplit(settings.url)
    return f"{settings.kind} {parts.scheme}://{parts.netloc}"


def ntfy_publish_url(url: str) -> tuple[str, str]:
    """Split an ntfy topic URL into (server root URL, topic) for JSON publishing."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    base, _, topic = path.rpartition("/")
    return urlunsplit((parts.scheme, parts.netloc, base + "/", "", "")), topic


def in_quiet_hours(local: time, quiet: tuple[time, time] | None) -> bool:
    """True when ``local`` is in ``[start, end)``; the window may wrap past midnight."""
    if quiet is None:
        return False
    start, end = quiet
    if start < end:
        return start <= local < end
    return local >= start or local < end


def _label(d: q.DeviceSummary) -> str:
    return d.name or d.vendor or (d.macs[0] if d.macs else f"device #{d.id}")


def build_notice(
    event: str, at: datetime, d: q.DeviceSummary, zwave_detail: str | None = None
) -> Notice:
    """The notice for ``event``. ``zwave_detail`` (``"Z-Wave, Room A"``) is the new-device
    detail of a device with no IP and no MAC, in place of its vendor (the Hubitat driver)."""
    name = _label(d)
    if zwave_detail and not d.ipv4 and not d.macs:
        details = zwave_detail
    else:
        details = ", ".join(x for x in (d.ipv4, d.macs[0] if d.macs else None, d.vendor) if x)
    if event == "new_device":
        title = "New device on the network"
        message = f"{name} ({details})" if details and name != details else name
    elif event == "online":
        title = "Device back online"
        message = f"{name} is back online"
    else:
        title = "Device offline"
        message = f"{name} went offline"
    device = {
        "id": d.id,
        "name": d.name,
        "type": d.type,
        "vendor": d.vendor,
        "ipv4": d.ipv4,
        "macs": list(d.macs),
        "online": d.online,
        "trust": d.trust,
    }
    return Notice(event, d.id, at, title, message, device)


class Notifier:
    def __init__(
        self,
        settings: NotifySettings,
        service: Service,
        ingestor: Ingestor,
        clock: Clock,
        *,
        tz: tzinfo | None = None,
        poster: Poster | None = None,
        tick_s: float = TICK_S,
        retry_base_s: float = RETRY_BASE_S,
        retry_cap_s: float = RETRY_CAP_S,
    ) -> None:
        self.settings = settings
        self.service = service
        self.ingestor = ingestor
        self.clock = clock
        self.tz = tz
        self._poster = poster
        self.tick_s = tick_s
        self.retry_base_s = retry_base_s
        self.retry_cap_s = retry_cap_s
        self.hold = timedelta(minutes=settings.hold_min)
        self.target = target_label(settings)
        # Thread-safe intake, written by bus handlers on any thread.
        self._lock = threading.Lock()
        self._intake: deque[tuple[Event, datetime]] = deque()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        # Owned by the notifier task.
        self._outbox: deque[Notice] = deque()
        self._pending: dict[int, _Pending] = {}
        self._known: dict[int, bool] = {}  # last state announced or taken as the baseline
        self._announced: set[int] = set()
        self._ready_at: datetime | None = None
        self._inventory = False  # first start: new devices are the initial inventory
        self._stats = _Stats()
        self._last_drop_warning: datetime | None = None
        self.passes = 0  # completed step() calls; lets callers wait for a full pass

    # ------------------------------------------------------------------ intake

    def attach(self, bus: EventBus) -> None:
        for name in (EVENT_FIRST_SEEN, EVENT_ONLINE, EVENT_OFFLINE):
            bus.subscribe(name, self.handle)

    def handle(self, event: Event) -> None:
        """Bus handler: queue the event and wake the task. Never blocks, never raises."""
        loop, wake = self._loop, self._wake
        if loop is None or wake is None:
            return  # not running: nothing is queued for later (no burst after a start)
        wanted = self.settings.events
        if event.name == EVENT_FIRST_SEEN and "new_device" not in wanted:
            return
        if event.name != EVENT_FIRST_SEEN and "online" not in wanted and "offline" not in wanted:
            return
        with self._lock:
            if len(self._intake) >= QUEUE_SIZE:
                self._intake.popleft()
                self._dropped()
            self._intake.append((event, self.clock()))
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass  # loop closed during shutdown

    def _dropped(self) -> None:
        """Count one dropped entry; warn at most once per DROP_WARN_EVERY. Caller holds _lock."""
        self._stats.dropped += 1
        now = self.clock()
        if self._last_drop_warning is None or now - self._last_drop_warning >= DROP_WARN_EVERY:
            self._last_drop_warning = now
            log.warning(
                "notification queue full (%d): dropped the oldest; %d dropped so far",
                QUEUE_SIZE,
                self._stats.dropped,
            )

    # ------------------------------------------------------------------ health

    def health(self) -> DeliveryHealth:
        with self._lock:
            s = self._stats
            return DeliveryHealth(
                target=self.target,
                sent=s.sent,
                failed=s.failed,
                dropped=s.dropped,
                quiet=s.quiet,
                queued=len(self._intake) + len(self._outbox),
                consecutive_failures=s.consecutive_failures,
                last_ok=s.last_ok,
                last_error=s.last_error,
                last_error_at=s.last_error_at,
            )

    # ------------------------------------------------------------------ task

    async def run(self) -> None:
        """Process events until cancelled. Start it as a task from the app lifespan."""
        # Accept events from here on; they are only judged in step(), after the check below.
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._inventory = not await asyncio.to_thread(self._has_devices)
        session: aiohttp.ClientSession | None = None
        if self._poster is None:
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.settings.timeout_s),
                headers={"User-Agent": USER_AGENT},
            )
            self._poster = _aiohttp_poster(session)
        log.info("notifications to %s", self.target)
        try:
            while True:
                self._wake.clear()
                try:
                    await self.step()
                    if self._outbox:
                        await self._deliver(self._outbox.popleft())
                        continue
                except Exception:  # noqa: BLE001 - one bad pass must not end notifications
                    log.exception("notification pass failed")
                try:
                    await asyncio.wait_for(self._wake.wait(), self._wait_s())
                except TimeoutError:
                    pass
        finally:
            self._loop = None
            self._wake = None
            if session is not None:
                await session.close()

    def _wait_s(self) -> float:
        if not self._pending:
            return self.tick_s
        due = min(p.due for p in self._pending.values())
        return max(0.0, min(self.tick_s, (due - self.clock()).total_seconds()))

    async def step(self) -> None:
        """Debounce queued events and move what is due into the outbox."""
        now = self.clock()
        if not self._settled(now):
            # The quiet period runs from when the startup hold is seen to be over; a hold
            # placed after an earlier pass (the scheduler starts after this task) restarts it.
            if not self.ingestor.offline_sweep_ready:
                self._ready_at = None
            elif self._ready_at is None:
                self._ready_at = now
        with self._lock:
            events = list(self._intake)
            self._intake.clear()
        candidates: list[_Candidate] = []
        for event, at in events:
            cand = self._accept(event, at)
            if cand is not None:
                candidates.append(cand)
        for device_id, p in sorted(self._pending.items()):
            if p.due <= now:
                del self._pending[device_id]
                candidates.append(
                    _Candidate("online" if p.online else "offline", device_id, p.since, p.online)
                )
        if candidates:
            await self._queue_notices(now, candidates)
        self.passes += 1

    async def _queue_notices(self, now: datetime, candidates: list[_Candidate]) -> None:
        infos = await asyncio.to_thread(self._lookup, sorted({c.device_id for c in candidates}))
        for cand in candidates:
            notice = self._decide(cand, infos.get(cand.device_id))
            if notice is None:
                continue
            if in_quiet_hours(self._local(now).time(), self.settings.quiet_hours):
                with self._lock:
                    self._stats.quiet += 1
                log.debug("notification for device %d held back: quiet hours", cand.device_id)
                continue
            with self._lock:
                if len(self._outbox) >= QUEUE_SIZE:
                    self._outbox.popleft()
                    self._dropped()
            self._outbox.append(notice)

    @property
    def startup_quiet_until(self) -> datetime | None:
        """When the quiet period after a start ends; None while the startup hold lasts."""
        if self._ready_at is None:
            return None
        return self._ready_at + max(self.hold, STARTUP_SETTLE)

    def _settled(self, at: datetime) -> bool:
        """True once the startup hold is over and ``at`` is past the settle margin."""
        until = self.startup_quiet_until
        return until is not None and at >= until

    def _accept(self, event: Event, at: datetime) -> _Candidate | None:
        device_id = event.payload.get("device_id")
        if not isinstance(device_id, int):
            return None
        if event.name == EVENT_FIRST_SEEN:
            if device_id in self._announced:
                return None
            self._announced.add(device_id)
            if event.payload.get("is_random") and not self.settings.random_macs:
                log.debug("device %d has a randomised MAC: not announced", device_id)
                return None
            if self._inventory and not self._settled(at):
                return None
            return _Candidate("new_device", device_id, at)
        online = event.name == EVENT_ONLINE
        if not self._settled(at):
            self._known[device_id] = online
            self._pending.pop(device_id, None)
            return None
        known = self._known.setdefault(device_id, not online)
        if online == known:
            self._pending.pop(device_id, None)  # back to the announced state within the hold
            return None
        p = self._pending.get(device_id)
        if p is None or p.online != online:
            self._pending[device_id] = _Pending(online, at, at + self.hold)
        return None

    def _decide(self, cand: _Candidate, info: _DeviceInfo | None) -> Notice | None:
        if info is None:  # forgotten since
            self._known.pop(cand.device_id, None)
            return None
        if cand.online is None:
            return build_notice(cand.event, cand.at, info.summary, info.zwave_detail)
        current = info.summary.online
        self._known[cand.device_id] = current
        if current != cand.online:
            return None  # changed back without an event reaching us; nothing held
        if not info.notify_presence or cand.event not in self.settings.events:
            return None
        return build_notice(cand.event, cand.at, info.summary, info.zwave_detail)

    def _local(self, at: datetime) -> datetime:
        return at.astimezone(self.tz) if self.tz is not None else at.astimezone()

    # ------------------------------------------------------------------ database

    def _has_devices(self) -> bool:
        with self.service.lock:
            return self.service.conn.execute("SELECT 1 FROM device LIMIT 1").fetchone() is not None

    def _lookup(self, device_ids: list[int]) -> dict[int, _DeviceInfo]:
        out: dict[int, _DeviceInfo] = {}
        svc = self.service
        with svc.lock:
            for device_id in device_ids:
                try:
                    summary = q.get_device(svc.conn, device_id, window_min=svc.ip_match_window_min)
                except KeyError:
                    continue
                detail = None
                if not summary.ipv4 and not summary.macs:
                    detail = zq.notice_detail(svc.conn, device_id)
                out[device_id] = _DeviceInfo(summary, self._opted_in(device_id), detail)
        return out

    def _opted_in(self, device_id: int) -> bool:
        """The device's ``notify_presence`` opt-in. Caller holds ``service.lock``."""
        row = self.service.conn.execute(
            "SELECT notify_presence FROM device WHERE id = ?", (device_id,)
        ).fetchone()
        return row is not None and bool(row[0])

    # ------------------------------------------------------------------ delivery

    def _request(self, notice: Notice) -> tuple[str, dict[str, Any], dict[str, str]]:
        headers: dict[str, str] = {}
        if self.settings.secret:
            headers["Authorization"] = f"Bearer {self.settings.secret}"
        if self.settings.kind == "ntfy":
            root, topic = ntfy_publish_url(self.settings.url)
            body: dict[str, Any] = {
                "topic": topic,
                "title": notice.title,
                "message": notice.message,
                "tags": ["lanscape-atlas", notice.event],
            }
            return root, body, headers
        body = {
            "event": notice.event,
            "at": iso(notice.at),
            "title": notice.title,
            "message": notice.message,
            "device": notice.device,
        }
        return self.settings.url, body, headers

    async def _deliver(self, notice: Notice) -> bool:
        assert self._poster is not None
        url, body, headers = self._request(notice)
        error = "no attempt"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            retry = True
            try:
                status = await self._poster(url, body, headers)
            except (aiohttp.ClientError, TimeoutError) as e:
                error = type(e).__name__  # the type only: a message may carry the URL
            except Exception as e:  # noqa: BLE001 - a malformed request will not improve
                error = type(e).__name__
                retry = False
            else:
                if 200 <= status < 300:
                    with self._lock:
                        self._stats.sent += 1
                        self._stats.consecutive_failures = 0
                        self._stats.last_ok = iso(self.clock())
                    return True
                if 300 <= status < 400:
                    error = f"HTTP {status} (redirects are not followed)"
                    retry = False
                else:
                    error = f"HTTP {status}"
                    retry = status in _RETRY_STATUSES or status >= 500
            if not retry or attempt == MAX_ATTEMPTS:
                break
            delay = capped_backoff(self.retry_base_s, attempt - 1, self.retry_cap_s)
            log.debug(
                "notification to %s failed (%s); attempt %d of %d, retrying in %.0f s",
                self.target,
                error,
                attempt,
                MAX_ATTEMPTS,
                delay,
            )
            await asyncio.sleep(delay)
        with self._lock:
            self._stats.failed += 1
            self._stats.consecutive_failures += 1
            self._stats.last_error = error
            self._stats.last_error_at = iso(self.clock())
        log.warning(
            "notification (%s, device %d) to %s failed after %d attempt(s): %s",
            notice.event,
            notice.device_id,
            self.target,
            attempt,
            error,
        )
        return False


def _aiohttp_poster(session: aiohttp.ClientSession) -> Poster:
    async def post(url: str, body: dict[str, Any], headers: dict[str, str]) -> int:
        async with session.post(url, json=body, headers=headers, allow_redirects=False) as resp:
            return resp.status

    return post


async def stop_notifier(task: asyncio.Task[None] | None) -> None:
    """Cancel the notifier task and wait for it (queued notices are not sent)."""
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


__all__ = [
    "DeliveryHealth",
    "Notice",
    "Notifier",
    "build_notice",
    "in_quiet_hours",
    "ntfy_publish_url",
    "stop_notifier",
    "target_label",
]
