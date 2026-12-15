"""A fake Hubitat hub that serves the two Z-Wave endpoints Atlas reads.

It serves the pinned fixtures (``tests/fixtures/hubitat_*.json``, firmware 2.5.3, generic
names) by default. A test changes what the hub does through attributes: ``status`` (per
path or for both), ``delay_s``, ``redirect_to``, and ``bodies`` (a JSON value, or raw
bytes, per path). Every request the hub receives is recorded in ``requests`` as
``(method, path)`` so a test can prove Atlas sent only the two GETs and nothing else.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
DETAILS_PATH = "/hub/zwaveDetails/json"
ROOMS_PATH = "/hub2/roomsList"


def fixture_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class FakeHubitat:
    def __init__(self) -> None:
        self.bodies: dict[str, Any] = {
            DETAILS_PATH: fixture_json("hubitat_zwave_details.json"),
            ROOMS_PATH: fixture_json("hubitat_rooms.json"),
        }
        self.status: dict[str, int] = {}  # path -> HTTP status (default 200)
        self.delay_s = 0.0
        self.redirect_to: str | None = None  # answer every request with a 302 to this
        self.requests: list[tuple[str, str]] = []
        self.server: TestServer | None = None

    @property
    def url(self) -> str:
        assert self.server is not None, "use `async with serve(hub)`"
        return f"http://{self.server.host}:{self.server.port}"

    def details(self) -> dict[str, Any]:
        """A deep copy of the served Z-Wave details, to edit and put back in ``bodies``."""
        out: dict[str, Any] = copy.deepcopy(self.bodies[DETAILS_PATH])
        return out

    def fail_all(self, status: int) -> None:
        self.status = {DETAILS_PATH: status, ROOMS_PATH: status}

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        self.requests.append((request.method, request.path))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.redirect_to is not None:
            raise web.HTTPFound(self.redirect_to)
        status = self.status.get(request.path, 200)
        body = self.bodies[request.path]
        if isinstance(body, bytes):
            return web.Response(status=status, body=body, content_type="text/html")
        return web.json_response(body, status=status)

    def app(self) -> web.Application:
        app = web.Application()
        # Any method, so a stray POST is recorded (and answered), never a silent 405.
        app.router.add_route("*", DETAILS_PATH, self._handle)
        app.router.add_route("*", ROOMS_PATH, self._handle)
        return app


@asynccontextmanager
async def serve(hub: FakeHubitat) -> AsyncIterator[FakeHubitat]:
    hub.server = TestServer(hub.app())
    await hub.server.start_server()
    try:
        yield hub
    finally:
        await hub.server.close()
        hub.server = None
