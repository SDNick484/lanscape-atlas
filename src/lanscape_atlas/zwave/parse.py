"""Tolerant parsing of Hubitat's undocumented Z-Wave details and rooms JSON.

Pure functions, no I/O. Hubitat's ``/hub/zwaveDetails/json`` and ``/hub2/roomsList``
can change with a firmware update, so every field is read defensively: an empty
string, a missing key, or an unexpected type becomes ``None`` rather than an error.
Only a payload that cannot be trusted at all raises ``PayloadError``. Messages name
the problem and never include the payload (device names are personal data).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from lanscape_atlas.collectors.base import CollectorError

_HEX_ID = re.compile(r"[0-9A-Fa-f]{1,4}")
_RSSI = re.compile(r"([+-]?\d+)\s*(?:dB)?", re.IGNORECASE)
_DIGITS = re.compile(r"\d+")


class PayloadError(CollectorError):
    """The hub answered, but the payload cannot be trusted. Never contains the payload."""


@dataclass(frozen=True)
class ZwaveNode:
    node_id: int
    device_id: int | None
    name: str | None
    route: tuple[int, ...]
    speed: str | None
    rssi_db: int | None
    per: int | None
    neighbors: int | None
    route_changes: int | None
    msg_count: int | None
    node_state: str | None
    last_heard: datetime | None
    zwave_type: str | None
    security: str | None


@dataclass(frozen=True)
class HubitatRoom:
    room_id: int
    name: str


@dataclass(frozen=True)
class HubitatPoll:
    polled_at: datetime
    nodes: tuple[ZwaveNode, ...]
    rooms: tuple[HubitatRoom, ...]
    # Both are keyed by Hubitat device id.
    room_of: Mapping[int, int]
    driver_of: Mapping[int, str]


def _text(value: Any) -> str | None:
    """A non-empty stripped string, else None (Hubitat uses "" for unknown)."""
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return None


def _int(value: Any) -> int | None:
    """An int, or a string of digits, else None. A bool is not a number here."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        value = value.strip()
        if _DIGITS.fullmatch(value):
            return int(value)
    return None


def parse_route(text: str | None) -> tuple[tuple[int, ...], str | None]:
    """Parse ``"01 -> 18 -> 16 -> 14 100kbps"`` into ``((1, 24, 22, 20), "100kbps")``.

    Node ids are hex, hub first; the last hop is the node itself, followed by the
    speed. Empty, None, or anything malformed gives ``((), None)``.
    """
    if not isinstance(text, str) or not text.strip():
        return (), None
    parts = [p.strip() for p in text.split("->")]
    last = parts[-1].split(None, 1)
    if not last:
        return (), None
    tokens = [*parts[:-1], last[0]]
    if not all(_HEX_ID.fullmatch(t) for t in tokens):
        return (), None
    speed = last[1].strip() if len(last) > 1 else ""
    return tuple(int(t, 16) for t in tokens), (speed or None)


def parse_rssi(text: str | None) -> int | None:
    """``"-20dB"`` and ``"-20"`` give ``-20``; anything else gives None."""
    if isinstance(text, bool):
        return None
    if isinstance(text, int):
        return text
    if not isinstance(text, str):
        return None
    m = _RSSI.fullmatch(text.strip())
    return int(m.group(1)) if m else None


def parse_last_time(text: str | None) -> datetime | None:
    """``"2026-12-05T05:53:48+0000"`` to an aware UTC datetime, else None."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        dt = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_node(entry: Any, zw_devices: Mapping[str, Any]) -> ZwaveNode | None:
    if not isinstance(entry, dict):
        return None
    node_id = entry.get("nodeId")
    if isinstance(node_id, bool) or not isinstance(node_id, int):
        return None
    name = _text(entry.get("deviceName"))
    if name is None:
        record = zw_devices.get(str(node_id))
        if isinstance(record, dict):
            name = _text(record.get("displayName"))
    route, speed = parse_route(entry.get("route"))
    return ZwaveNode(
        node_id=node_id,
        device_id=_int(entry.get("deviceId")),
        name=name,
        route=route,
        speed=speed,
        rssi_db=parse_rssi(entry.get("lwrRssi")),
        per=_int(entry.get("per")),
        neighbors=_int(entry.get("neighbors")),
        route_changes=_int(entry.get("routeChanges")),
        msg_count=_int(entry.get("msgCount")),
        node_state=_text(entry.get("nodeState")),
        last_heard=parse_last_time(entry.get("lastTime")),
        zwave_type=_text(entry.get("zwaveType")),
        security=_text(entry.get("security")),
    )


def parse_details(raw: Any) -> tuple[ZwaveNode, ...]:
    """Parse the ``/hub/zwaveDetails/json`` payload.

    Raises ``PayloadError`` when it is not a dict, ``nodes`` is missing or not a list,
    or ``enabled`` or ``healthy`` is false (a hub that is restarting its Z-Wave stack).
    A node entry that is not a dict or has no integer ``nodeId`` is skipped.
    """
    if not isinstance(raw, dict):
        raise PayloadError("hubitat: Z-Wave details are not a JSON object")
    if raw.get("enabled") is False:
        raise PayloadError("hubitat: Z-Wave is not enabled on the hub")
    if raw.get("healthy") is False:
        raise PayloadError("hubitat: the hub reports its Z-Wave stack is not healthy")
    nodes = raw.get("nodes")
    if not isinstance(nodes, list):
        raise PayloadError("hubitat: Z-Wave details have no node list")
    zw_devices = raw.get("zwDevices")
    if not isinstance(zw_devices, dict):
        zw_devices = {}
    parsed = (_parse_node(entry, zw_devices) for entry in nodes)
    return tuple(n for n in parsed if n is not None)


def parse_rooms(
    raw: Any,
) -> tuple[tuple[HubitatRoom, ...], dict[int, int], dict[int, str]]:
    """Parse the ``/hub2/roomsList`` payload.

    Returns the rooms, ``room_of`` (Hubitat device id to room id), and ``driver_of``
    (Hubitat device id to driver name). Children whose key does not start ``DEV-``
    are not devices and are skipped, as is a room without an integer id and a name.
    A device listed in two rooms keeps the first. Raises ``PayloadError`` when
    ``roomNodes`` is missing or not a list.
    """
    room_nodes = raw.get("roomNodes") if isinstance(raw, dict) else None
    if not isinstance(room_nodes, list):
        raise PayloadError("hubitat: rooms list has no roomNodes")
    rooms: list[HubitatRoom] = []
    room_of: dict[int, int] = {}
    driver_of: dict[int, str] = {}
    for node in room_nodes:
        data = node.get("data") if isinstance(node, dict) else None
        if not isinstance(data, dict):
            continue
        room_id = _int(data.get("id"))
        name = _text(data.get("name"))
        if room_id is None or name is None:
            continue
        rooms.append(HubitatRoom(room_id, name))
        children = node.get("children")
        if not isinstance(children, list):
            continue
        for child in children:
            if not isinstance(child, dict):
                continue
            key = child.get("key")
            if isinstance(key, str) and not key.startswith("DEV-"):
                continue
            cdata = child.get("data")
            if not isinstance(cdata, dict):
                continue
            device_id = _int(cdata.get("id"))
            if device_id is None or device_id in room_of:
                continue
            room_of[device_id] = room_id
            driver = _text(cdata.get("type"))
            if driver is not None:
                driver_of[device_id] = driver
    return tuple(rooms), room_of, driver_of
