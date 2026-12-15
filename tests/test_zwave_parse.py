from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.zwave.parse import (
    HubitatRoom,
    PayloadError,
    parse_details,
    parse_last_time,
    parse_rooms,
    parse_route,
    parse_rssi,
)

FIX = Path(__file__).parent / "fixtures"
DETAILS: dict[str, Any] = json.loads((FIX / "hubitat_zwave_details.json").read_text())
ROOMS: dict[str, Any] = json.loads((FIX / "hubitat_rooms.json").read_text())


def _details(**changes: Any) -> dict[str, Any]:
    d = copy.deepcopy(DETAILS)
    d.update(changes)
    return d


def test_payload_error_is_a_collector_error() -> None:
    assert issubclass(PayloadError, CollectorError)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("01 -> 18 -> 16 -> 14 100kbps", ((1, 24, 22, 20), "100kbps")),
        ("01 -> 0A 100kbps", ((1, 10), "100kbps")),
        ("01 -> 18 9.6kbps/40kbps", ((1, 24), "9.6kbps/40kbps")),
        ("01 -> 02", ((1, 2), None)),
        ("  01 ->  02   100kbps ", ((1, 2), "100kbps")),
        ("01 -> 0a 100kbps", ((1, 10), "100kbps")),
        ("", ((), None)),
        ("   ", ((), None)),
        (None, ((), None)),
        ("garbage", ((), None)),
        ("01 -> ZZ 100kbps", ((), None)),
        ("01 -> -> 14 100kbps", ((), None)),
        ("01 -> 18 100kbps -> 14", ((), None)),
        ("01 ->", ((), None)),
        ("->", ((), None)),
    ],
)
def test_parse_route_direct_multihop_empty_malformed(
    text: str | None, expected: tuple[tuple[int, ...], str | None]
) -> None:
    assert parse_route(text) == expected


def test_parse_route_non_string_is_empty() -> None:
    assert parse_route(5) == ((), None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-20dB", -20),
        ("-20", -20),
        ("-20 dB", -20),
        ("-6DB", -6),
        (" -15dB ", -15),
        ("", None),
        (None, None),
        ("N/A", None),
        ("--", None),
    ],
)
def test_parse_rssi_with_and_without_unit(text: str | None, expected: int | None) -> None:
    assert parse_rssi(text) == expected


def test_parse_last_time_utc() -> None:
    got = parse_last_time("2026-12-05T05:53:48+0000")
    assert got == datetime(2026, 12, 5, 5, 53, 48, tzinfo=UTC)
    assert got is not None and got.utcoffset() is not None
    # A non-UTC offset is converted, a naive time is taken as UTC.
    assert parse_last_time("2026-12-05T07:53:48+0200") == got
    assert parse_last_time("2026-12-05T05:53:48") == got


@pytest.mark.parametrize("text", [None, "", "  ", "yesterday", "2026-13-45T00:00:00+0000"])
def test_parse_last_time_unknown(text: str | None) -> None:
    assert parse_last_time(text) is None


def test_parse_details_fixture() -> None:
    nodes = parse_details(DETAILS)
    assert len(nodes) == 11
    by_id = {n.node_id: n for n in nodes}
    ghost = by_id[9]
    assert ghost.device_id is None
    assert ghost.route == () and ghost.speed is None and ghost.rssi_db is None
    assert ghost.last_heard is None and ghost.node_state is None
    far = by_id[20]
    assert far.route == (1, 24, 22, 20)
    assert far.rssi_db == -20
    assert far.speed == "100kbps"
    assert far.device_id == 110
    assert far.name == "Light 10"
    assert far.node_state == "OK"
    assert far.zwave_type == "POWER_SWITCH_MULTILEVEL"
    assert far.last_heard is not None and far.last_heard.tzinfo is not None
    assert isinstance(far.per, int) and isinstance(far.neighbors, int)
    assert isinstance(far.route_changes, int) and isinstance(far.msg_count, int)
    # Node 24 is the repeater: seven devices route through it.
    assert by_id[24].route == (1, 24)
    relayed = [n for n in nodes if 24 in n.route[1:-1]]
    assert len(relayed) == 7


def test_empty_strings_are_none() -> None:
    entry = {
        "nodeId": 7,
        "deviceId": "",
        "deviceName": "",
        "route": "",
        "lwrRssi": "",
        "per": "",
        "neighbors": "",
        "routeChanges": "",
        "msgCount": "",
        "lastTime": "",
        "nodeState": "",
        "zwaveType": "",
        "security": "",
    }
    (node,) = parse_details({"nodes": [entry]})
    assert node.node_id == 7
    assert node.device_id is None and node.name is None
    assert node.route == () and node.speed is None
    assert node.rssi_db is None and node.per is None and node.neighbors is None
    assert node.route_changes is None and node.msg_count is None
    assert node.node_state is None and node.last_heard is None
    assert node.zwave_type is None and node.security is None


def test_missing_fields_are_none() -> None:
    (node,) = parse_details({"nodes": [{"nodeId": 7}]})
    assert node.device_id is None and node.name is None and node.route == ()
    assert node.rssi_db is None and node.last_heard is None and node.node_state is None


def test_name_falls_back_to_zwdevices() -> None:
    raw = {
        "nodes": [
            {"nodeId": 5, "deviceId": 105, "deviceName": ""},
            {"nodeId": 6, "deviceId": 106},
            {"nodeId": 7, "deviceId": 107, "deviceName": "Own Name"},
            {"nodeId": 8, "deviceId": 108, "deviceName": ""},
        ],
        "zwDevices": {
            "5": {"displayName": "Light 5"},
            "6": {"displayName": "Light 6"},
            "7": {"displayName": "Other"},
            "8": {"displayName": ""},
        },
    }
    names = {n.node_id: n.name for n in parse_details(raw)}
    assert names == {5: "Light 5", 6: "Light 6", 7: "Own Name", 8: None}


@pytest.mark.parametrize("zw", [None, [], "x", {"5": "not a dict"}, {}])
def test_bad_zwdevices_is_tolerated(zw: Any) -> None:
    (node,) = parse_details({"nodes": [{"nodeId": 5}], "zwDevices": zw})
    assert node.name is None


def test_node_state_kept_raw() -> None:
    raw = {
        "nodes": [
            {"nodeId": 2, "nodeState": "INITIALIZING"},
            {"nodeId": 3, "nodeState": "ok"},
            {"nodeId": 4, "nodeState": "OK"},
        ]
    }
    states = [n.node_state for n in parse_details(raw)]
    assert states == ["INITIALIZING", "ok", "OK"]


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(None, id="none"),
        pytest.param([], id="list"),
        pytest.param("nodes", id="string"),
        pytest.param({"enabled": True, "healthy": True}, id="no-nodes"),
        pytest.param({"nodes": None}, id="nodes-none"),
        pytest.param({"nodes": {"2": {"nodeId": 2}}}, id="nodes-dict"),
        pytest.param(_details(enabled=False), id="enabled-false"),
        pytest.param(_details(healthy=False), id="healthy-false"),
    ],
)
def test_parse_details_rejects(raw: Any) -> None:
    with pytest.raises(PayloadError):
        parse_details(raw)


def test_payload_error_never_contains_the_payload() -> None:
    with pytest.raises(PayloadError) as exc:
        parse_details(_details(healthy=False))
    assert "Light" not in str(exc.value)


def test_missing_enabled_and_healthy_are_accepted() -> None:
    assert parse_details({"nodes": []}) == ()


def test_bad_node_entries_skipped() -> None:
    raw = {
        "nodes": [
            "not a dict",
            None,
            7,
            [],
            {"deviceId": 101},
            {"nodeId": None},
            {"nodeId": "5"},
            {"nodeId": 5.0},
            {"nodeId": True},
            {"nodeId": 12, "deviceId": 112},
        ]
    }
    nodes = parse_details(raw)
    assert [n.node_id for n in nodes] == [12]


def test_numeric_strings_are_accepted_for_counts() -> None:
    (node,) = parse_details(
        {"nodes": [{"nodeId": 3, "per": "2", "neighbors": " 4 ", "deviceId": "103"}]}
    )
    assert (node.per, node.neighbors, node.device_id) == (2, 4, 103)


def test_parse_rooms_fixture() -> None:
    rooms, room_of, driver_of = parse_rooms(ROOMS)
    assert rooms == (
        HubitatRoom(1, "Room A"),
        HubitatRoom(2, "Room B"),
        HubitatRoom(3, "Room C"),
        HubitatRoom(4, "Room D"),
    )
    assert room_of[101] == 1 and room_of[105] == 2 and room_of[108] == 3 and room_of[109] == 4
    assert len(room_of) == 9
    assert 110 not in room_of and 110 not in driver_of  # the one device in no room
    assert driver_of[101] == "Zooz Zen76 S2 Switch"
    assert driver_of[102] == "Zooz Zen77 S2 Dimmer"
    assert set(driver_of) == set(room_of)


def test_parse_rooms_rejects_missing_roomnodes() -> None:
    for raw in (None, [], {}, {"roomNodes": None}, {"roomNodes": {"a": 1}}, "rooms"):
        with pytest.raises(PayloadError):
            parse_rooms(raw)


def test_parse_rooms_empty_list_is_valid() -> None:
    assert parse_rooms({"roomNodes": []}) == ((), {}, {})


def test_parse_rooms_skips_bad_entries() -> None:
    raw = {
        "roomNodes": [
            "junk",
            {"data": None},
            {"data": {"id": 1}},
            {"data": {"id": "x", "name": "Bad Id"}},
            {
                "data": {"id": 5, "name": "Room E"},
                "children": [
                    {"key": "APP-9", "data": {"id": 9, "type": "An App"}},
                    {"key": "DEV-201", "data": {"id": 201, "type": "Driver X"}},
                    {"key": "DEV-202", "data": {"id": 202}},
                    {"key": "DEV-203", "data": {"id": "", "type": "No Id"}},
                    {"key": "DEV-204", "data": "nope"},
                    "junk",
                ],
            },
            {"data": {"id": 6, "name": "Room F"}, "children": "nope"},
            {
                "data": {"id": 7, "name": "Room G"},
                "children": [{"key": "DEV-201", "data": {"id": 201, "type": "Driver Y"}}],
            },
        ]
    }
    rooms, room_of, driver_of = parse_rooms(raw)
    assert [r.room_id for r in rooms] == [5, 6, 7]
    assert room_of == {201: 5, 202: 5}  # the first room wins
    assert driver_of == {201: "Driver X"}
