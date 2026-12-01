"""``GET /events``: a server-sent-events stream that tells open pages to refetch.

The stream carries no data, only names: ``devices``, ``topology``, ``floorplan`` and
``find``, each with a number that grows with every change the process publishes. A page
that gets its name fetches again what it already fetches (the htmx partial, the topology
graph, the floor plan's embedded data); nothing about a device, a link or a room travels
on the stream, so it can leak nothing the page would not show.

:class:`LiveHub` subscribes to the :class:`~lanscape_atlas.events.EventBus` and fans each
event out to the connected clients. The bus calls handlers on whatever thread published
(a worker thread for ingest and for the threadpool's sync handlers), so ``publish`` only
takes a lock and hands the work to each client's event loop with ``call_soon_threadsafe``.

Per client, state is the set of names not yet sent, each with its newest number: at most
one entry per name, so a burst of changes costs one frame per name and a client that
reads slowly cannot make the queue grow (it just sees fewer, later frames). The number of
clients is capped (``MAX_CLIENTS``, answered 503 beyond that); the page's script retries
later. A comment line goes out every ``HEARTBEAT_S`` seconds so a proxy does not drop an
idle stream and a dead peer is noticed.

A client that reconnects is not replayed: a frame may have been missed, so the script
refreshes everything on a re-open and ``Last-Event-ID`` is ignored.

``/events`` sits behind the same Host allow-list as every page. The response carries
``X-Accel-Buffering: no`` and ``Cache-Control: no-transform`` so nginx and other proxies
pass it through unbuffered and uncompressed.

Shutdown: uvicorn waits for open responses before it runs the lifespan shutdown, so an
open stream would hold the process until the client left. The lifespan calls
:meth:`LiveHub.close` (which ends every stream) for servers that order it the other way;
for uvicorn, ``timeout_graceful_shutdown`` (set by ``lanscape-atlas serve``) cancels the
streams, and the generator's ``finally`` frees each client either way.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from typing import Final

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from lanscape_atlas.events import (
    EVENT_CHANGE_APPLIED,
    EVENT_FIRST_SEEN,
    EVENT_OFFLINE,
    EVENT_ONLINE,
    Event,
    EventBus,
)

STREAMS: Final = ("devices", "topology", "floorplan", "find")
HEARTBEAT_S: Final = 15.0
MAX_CLIENTS: Final = 64
RETRY_MS: Final = 3000
RETRY_AFTER_S: Final = 30

# Bus event -> the streams whose pages may now show something different. A presence
# change or a new device touches the device-shaped pages; a committed change batch could
# be anything, so it names all four.
_PRESENCE: Final = ("devices", "topology", "floorplan")
_ROUTES: Final[dict[str, tuple[str, ...]]] = {
    EVENT_CHANGE_APPLIED: STREAMS,
    EVENT_FIRST_SEEN: _PRESENCE,
    EVENT_ONLINE: _PRESENCE,
    EVENT_OFFLINE: _PRESENCE,
}

_HEADERS: Final = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}


class Subscription:
    """One connected client's pending names. Touched only on its own event loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.closed = False
        self._pending: dict[str, int] = {}
        self._wake = asyncio.Event()

    def push(self, names: tuple[str, ...], event_id: int) -> None:
        for name in names:
            self._pending[name] = event_id
        self._wake.set()

    def close(self) -> None:
        self.closed = True
        self._wake.set()

    async def wait(self, timeout: float) -> list[tuple[str, int]] | None:
        """Pending ``(name, id)`` pairs, oldest first; ``None`` if ``timeout`` passed first."""
        if not self._pending and not self.closed:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout)
            except TimeoutError:
                return None
        self._wake.clear()
        items = sorted(self._pending.items(), key=lambda kv: kv[1])
        self._pending.clear()
        return items


class LiveHub:
    """The set of connected clients, fed by the event bus."""

    def __init__(self, *, heartbeat_s: float = HEARTBEAT_S, max_clients: int = MAX_CLIENTS) -> None:
        self.heartbeat_s = heartbeat_s
        self.max_clients = max_clients
        self._lock = threading.Lock()
        self._subs: list[Subscription] = []
        self._seq = 0

    @property
    def clients(self) -> int:
        with self._lock:
            return len(self._subs)

    @property
    def full(self) -> bool:
        return self.clients >= self.max_clients

    def attach(self, bus: EventBus) -> None:
        for name in _ROUTES:
            bus.subscribe(name, self._on_event)

    def _on_event(self, event: Event) -> None:
        names = _ROUTES.get(event.name)
        if names:
            self.publish(names)

    def publish(self, names: tuple[str, ...]) -> int:
        """Tell every client ``names`` changed; safe from any thread. Returns the number."""
        with self._lock:
            self._seq += 1
            event_id = self._seq
            subs = list(self._subs)
        for sub in subs:
            try:
                sub.loop.call_soon_threadsafe(sub.push, names, event_id)
            except RuntimeError:
                pass  # that client's loop is gone; its stream is already over
        return event_id

    def open(self) -> Subscription:
        """Register the calling task's client. Pair with :meth:`release`."""
        sub = Subscription(asyncio.get_running_loop())
        with self._lock:
            self._subs.append(sub)
        return sub

    def release(self, sub: Subscription) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)

    def close(self) -> None:
        """End every open stream (they free themselves). New clients may still connect."""
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            try:
                sub.loop.call_soon_threadsafe(sub.close)
            except RuntimeError:
                pass


def frame(name: str, event_id: int) -> str:
    return f"id: {event_id}\nevent: {name}\ndata: {event_id}\n\n"


async def _frames(hub: LiveHub) -> AsyncIterator[str]:
    # Subscribe on the first step so a response that is never read holds nothing, and
    # before the first frame so a client that has read it will get every later event.
    sub = hub.open()
    try:
        yield f"retry: {RETRY_MS}\n: connected\n\n"
        while not sub.closed:
            items = await sub.wait(hub.heartbeat_s)
            if items is None:
                yield ": keepalive\n\n"
                continue
            for name, event_id in items:
                yield frame(name, event_id)
    finally:
        hub.release(sub)


class _EventStream(StreamingResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except asyncio.CancelledError:
            # uvicorn cancels an open stream when its graceful-shutdown timeout runs out.
            # That is how a stream is meant to end on a stop, not an error to log: finish
            # the response so the server does not complain that it was left open.
            try:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            except Exception:  # noqa: BLE001 - the peer may be gone as well
                pass


router = APIRouter()


@router.get("/events", include_in_schema=False)
async def events(request: Request) -> Response:
    hub: LiveHub = request.app.state.live
    if hub.full:
        return PlainTextResponse(
            "too many open event streams\n",
            status_code=503,
            headers={"Retry-After": str(RETRY_AFTER_S), "Cache-Control": "no-store"},
        )
    return _EventStream(_frames(hub), media_type="text/event-stream", headers=_HEADERS)
