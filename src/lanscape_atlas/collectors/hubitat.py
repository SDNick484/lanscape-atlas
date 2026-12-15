"""Hubitat collector: two read-only GETs against the hub's local Z-Wave endpoints.

Reads ``/hub/zwaveDetails/json`` and ``/hub2/roomsList`` (undocumented, no login while hub
security is off) and returns a parsed ``HubitatPoll``. It sends no other request: no POST,
no login, no other path. Redirects are not followed, so a hub (or something answering for
it) cannot send Atlas to another URL. This module never touches the database.

Error messages name the status and the path only. They never include the payload (device
names are personal data) or anything else the hub sent.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from lanscape_atlas.clock import Clock, utcnow
from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.config import HubitatSettings
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

DETAILS_PATH = "/hub/zwaveDetails/json"
ROOMS_PATH = "/hub2/roomsList"
_AUTH_HINT = "; hub security is on; turn it off to let Atlas read the Z-Wave details"


class HubitatCollector:
    name = "hubitat"

    def __init__(
        self, settings: HubitatSettings, *, timeout_s: float, clock: Clock = utcnow
    ) -> None:
        self._base = settings.url.rstrip("/")
        self.timeout_s = timeout_s
        self._clock = clock

    async def collect(self) -> HubitatPoll:
        try:
            # One budget for the whole run; the session timeout bounds each request too.
            async with asyncio.timeout(self.timeout_s):
                timeout = aiohttp.ClientTimeout(total=self.timeout_s)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    details = parse_details(await self._get_json(session, DETAILS_PATH))
                    rooms, room_of, driver_of = parse_rooms(
                        await self._get_json(session, ROOMS_PATH)
                    )
        except TimeoutError:
            raise CollectorError(f"hubitat: timed out after {self.timeout_s:g}s") from None
        except aiohttp.ClientError as e:
            # The exception text can carry the URL; the class name is enough.
            raise CollectorError(f"hubitat: could not reach the hub ({type(e).__name__})") from None
        return HubitatPoll(
            polled_at=self._clock(),
            nodes=details,
            rooms=rooms,
            room_of=room_of,
            driver_of=driver_of,
        )

    async def _get_json(self, session: aiohttp.ClientSession, path: str) -> Any:
        async with session.get(self._base + path, allow_redirects=False) as resp:
            if resp.status != 200:
                hint = _AUTH_HINT if resp.status in (401, 403) else ""
                raise CollectorError(f"hubitat: HTTP {resp.status} from {path}{hint}")
            body = await resp.read()
        try:
            return json.loads(body)
        except ValueError:  # JSONDecodeError and UnicodeDecodeError are both ValueErrors
            raise CollectorError(f"hubitat: the hub's answer from {path} is not JSON") from None
