"""Placing a device on the floor plan with the keyboard only (no pointer events)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from helpers.plan import png_bytes

pytest.importorskip("playwright.sync_api")

ROOM_B = [[0.6, 0.1], [0.9, 0.1], [0.9, 0.5], [0.6, 0.5]]


def _add_device(db_path: Path, name: str) -> int:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO device(name, first_seen, last_seen, trust, online)"
                " VALUES (?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'new', 1)",
                (name,),
            )
        assert cur.lastrowid is not None
        return cur.lastrowid
    finally:
        conn.close()


def _add_room_b(base: str) -> None:
    with httpx.Client(base_url=base) as c:
        c.get("/topology")
        h = {"X-CSRF-Token": c.cookies.get("atlas_csrf", "")}
        r = c.post(
            "/floorplan/rooms", data={"name": "Room B", "polygon": json.dumps(ROOM_B)}, headers=h
        )
        assert r.status_code in (200, 303)


def _centre(page: Any, selector: str) -> tuple[float, float]:
    box = page.locator(selector).first.bounding_box()
    assert box is not None
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def _inside(page: Any, selector: str, room_selector: str) -> bool:
    x, y = _centre(page, selector)
    room = page.locator(room_selector).first.bounding_box()
    assert room is not None
    return bool(
        room["x"] <= x <= room["x"] + room["width"] and room["y"] <= y <= room["y"] + room["height"]
    )


def _focused(page: Any) -> str:
    return str(
        page.evaluate(
            "(() => { const e = document.activeElement;"
            " return e.dataset.trayDevice ? 'tray:' + e.dataset.trayDevice :"
            " e.dataset.deviceId ? 'marker:' + e.dataset.deviceId : e.id; })()"
        )
    )


def test_tray_items_are_focusable(page: Any, synthetic_plan_and_room: str, tmp_path: Path) -> None:
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    li = page.locator(f"[data-tray-device='{dev}']")
    assert li.get_attribute("tabindex") == "0"
    assert "Device One" in (li.get_attribute("aria-label") or "")
    # Tab reaches it from the filter box without a pointer.
    page.focus("#tray-filter")
    page.keyboard.press("Tab")
    assert _focused(page) == f"tray:{dev}"


def test_pick_up_move_and_drop_with_the_keyboard(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    assert page.is_visible("#fp-carry")
    assert page.inner_text("#fp-carry-name") == "Placing Device One"
    assert page.locator(".fp-carry-pt").count() == 1
    assert "Picked up Device One in Room A" in page.inner_text("#fp-status")
    assert page.locator("#fp-status").get_attribute("aria-live") == "polite"
    assert page.locator(f"[data-device-id='{dev}']").count() == 0
    start = _centre(page, ".fp-carry-pt")
    assert _inside(page, ".fp-carry-pt", "polygon[data-room-id]")
    before = page.inner_text("#fp-carry-pos")
    for _ in range(3):
        page.keyboard.press("ArrowRight")
    page.keyboard.press("Shift+ArrowDown")
    moved = _centre(page, ".fp-carry-pt")
    assert moved[0] > start[0] and moved[1] > start[1]
    assert page.inner_text("#fp-carry-pos") != before
    page.keyboard.press("Enter")
    assert not page.is_visible("#fp-carry")
    assert page.locator(".fp-carry-pt").count() == 0
    assert page.locator(f"[data-device-id='{dev}']").count() == 1
    assert page.locator(f"[data-tray-device='{dev}']").count() == 0
    assert _inside(page, f"[data-device-id='{dev}']", "polygon[data-room-id]")
    status = page.inner_text("#fp-status")
    assert "Placed Device One in Room A" in status and "1 unsaved change" in status
    assert _focused(page) == f"marker:{dev}"
    # Save with the keyboard, then it is still there after a reload.
    page.focus("#save-changes")
    page.keyboard.press("Enter")
    page.wait_for_selector(".flash")
    assert page.locator(".flash").inner_text() == "Changes saved."
    page.reload()
    assert page.locator(f"[data-device-id='{dev}']").count() == 1


def test_space_also_picks_up(page: Any, synthetic_plan_and_room: str, tmp_path: Path) -> None:
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press(" ")
    assert page.is_visible("#fp-carry")


def test_escape_cancels_and_returns_focus(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Escape")
    assert not page.is_visible("#fp-carry")
    assert page.locator(".fp-carry-pt").count() == 0
    assert page.locator(f"[data-device-id='{dev}']").count() == 0
    assert page.locator(f"[data-tray-device='{dev}']").count() == 1
    assert "Cancelled" in page.inner_text("#fp-status")
    assert page.is_disabled("#save-changes")
    assert _focused(page) == f"tray:{dev}"


def test_arrow_keys_stop_at_the_room_edge(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    for _ in range(80):  # the room is 0.4 wide; a step is 0.005 and the start is central
        page.keyboard.press("ArrowRight")
    assert "That would leave Room A" in page.inner_text("#fp-status")
    assert _inside(page, ".fp-carry-pt", "polygon[data-room-id]")
    page.keyboard.press("Enter")
    assert page.locator(f"[data-device-id='{dev}']").count() == 1
    assert _inside(page, f"[data-device-id='{dev}']", "polygon[data-room-id]")


def test_page_down_and_the_room_list_choose_the_room(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    _add_room_b(synthetic_plan_and_room)
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    room_a = "polygon[data-room-id]:nth-of-type(1)"
    room_b = "polygon[data-room-id]:nth-of-type(2)"
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    assert page.input_value("#fp-carry-room") != ""
    assert page.locator("#fp-carry-room option").all_inner_texts() == ["Room A", "Room B"]
    assert _inside(page, ".fp-carry-pt", room_a)
    page.keyboard.press("PageDown")
    assert "In Room B" in page.inner_text("#fp-status")
    assert page.locator("#fp-carry-room option:checked").inner_text() == "Room B"
    assert _inside(page, ".fp-carry-pt", room_b)
    # The Room list: Tab to it from the device entry's neighbours, ArrowUp goes back to A.
    page.focus("#fp-carry-room")
    page.keyboard.press("ArrowUp")
    assert page.locator("#fp-carry-room option:checked").inner_text() == "Room A"
    assert _inside(page, ".fp-carry-pt", room_a)
    page.keyboard.press("ArrowDown")
    assert _inside(page, ".fp-carry-pt", room_b)
    # Enter on the list drops the device in the chosen room.
    page.keyboard.press("Enter")
    assert not page.is_visible("#fp-carry")
    assert _inside(page, f"[data-device-id='{dev}']", room_b)
    assert "in Room B" in page.inner_text("#fp-status")


def test_drop_and_cancel_buttons(page: Any, synthetic_plan_and_room: str, tmp_path: Path) -> None:
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    page.focus("#fp-carry-cancel")
    page.keyboard.press("Enter")  # a button keeps its own Enter: this cancels
    assert not page.is_visible("#fp-carry")
    assert page.locator(f"[data-device-id='{dev}']").count() == 0
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    page.focus("#fp-carry-drop")
    page.keyboard.press("Enter")
    assert page.locator(f"[data-device-id='{dev}']").count() == 1


def test_carrying_is_dropped_when_the_mode_changes(
    page: Any, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{synthetic_plan_and_room}/floorplan")
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    page.focus("#mode-layout")
    page.keyboard.press("Enter")
    assert not page.is_visible("#fp-carry")
    assert page.locator(".fp-carry-pt").count() == 0
    # Not in Place mode: the list entry is not a tab stop.
    assert page.locator(f"[data-tray-device='{dev}']").get_attribute("tabindex") is None


def test_a_plan_without_rooms_says_so(live_server: str, page: Any, tmp_path: Path) -> None:
    with httpx.Client(base_url=live_server) as c:
        c.get("/topology")
        h = {"X-CSRF-Token": c.cookies.get("atlas_csrf", "")}
        c.post("/floorplan/plan", files={"file": ("p.png", png_bytes(1600, 1200))}, headers=h)
    dev = _add_device(tmp_path / "live.db", "Device One")
    page.goto(f"{live_server}/floorplan")
    page.focus(f"[data-tray-device='{dev}']")
    page.keyboard.press("Enter")
    assert not page.is_visible("#fp-carry")
    assert "Draw a room first" in page.inner_text("#fp-status")
