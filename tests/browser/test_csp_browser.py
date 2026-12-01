"""Playwright pass over every page under the Content-Security-Policy.

A policy mistake only shows in a browser: a blocked script, stylesheet, image or form
post is silent to the test client. Every page here is loaded and used a little, and the
test fails on any ``securitypolicyviolation`` event or console error.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from helpers.floorplan_fixtures import dev_position, drag_to_room_centre

pytest.importorskip("playwright.sync_api")

MARKUP = "<img src=x onerror=alert(1)>"


def _seed(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        with conn:
            ids = {}
            for key, name, online in (("a", f"Camera {MARKUP}", 1), ("b", "Printer", 0)):
                cur = conn.execute(
                    "INSERT INTO device(name, first_seen, last_seen, trust, online)"
                    " VALUES (?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'new', ?)",
                    (name, online),
                )
                assert cur.lastrowid is not None
                ids[key] = cur.lastrowid
                conn.execute(
                    "INSERT INTO interface(device_id, kind, address, first_seen, last_seen)"
                    " VALUES (?, 'ethernet', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (cur.lastrowid, f"00:00:5e:00:53:{cur.lastrowid:02x}"),
                )
        return ids
    finally:
        conn.close()


class Watched:
    """A page plus everything the browser reported about it."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.console: list[str] = []
        page.on("console", self._on_console)
        page.on("pageerror", lambda e: self.console.append(f"pageerror: {e}"))

    def _on_console(self, msg: Any) -> None:
        # Errors, and any warning that names the policy. (Cytoscape's own warning about
        # the wheel sensitivity is a deliberate choice in topology.js, not a policy matter.)
        if msg.type == "error" or "Content Security Policy" in msg.text:
            self.console.append(f"{msg.type}: {msg.text}")

    def violations(self) -> list[str]:
        """Each ``securitypolicyviolation`` so far, reported by the shared ``page`` fixture."""
        self.page.wait_for_timeout(50)  # the report crosses from the page through a binding
        return list(self.page.csp_violations)

    def check(self) -> None:
        assert self.violations() == []
        assert self.console == []


@pytest.fixture
def watched(page: Any) -> Watched:
    return Watched(page)


def test_policy_is_enforced_in_this_browser(watched: Watched, live_server: str) -> None:
    """Negative control: an inline script and an inline style are blocked, not run."""
    page = watched.page
    page.goto(f"{live_server}/status")
    page.evaluate(
        """() => {
          window.__ran = false;
          const s = document.createElement('script');
          s.textContent = 'window.__ran = true';
          document.head.appendChild(s);
          const st = document.createElement('style');
          st.textContent = 'body { outline: 5px solid red }';
          document.head.appendChild(st);
        }"""
    )
    page.wait_for_function("window.__ran === false")
    deadline = time.monotonic() + 5
    while len(page.csp_violations) < 2 and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    assert page.evaluate("window.__ran") is False
    assert page.evaluate("getComputedStyle(document.body).outlineStyle") == "none"
    assert any(v.startswith("script-src") for v in watched.violations())
    assert any(v.startswith("style-src") for v in watched.violations())
    page.csp_violations.clear()  # expected here; the fixture fails a test that has any left


def test_every_page_loads_clean(
    watched: Watched, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    base = synthetic_plan_and_room
    ids = _seed(tmp_path / "live.db")
    page = watched.page
    paths = [
        "/",
        "/inbox",
        "/topology",
        "/floorplan",
        "/find",
        "/history",
        "/status",
        f"/devices/{ids['a']}",
        f"/devices/{ids['b']}/forget",
        "/no-such-page",
        "/docs",
    ]
    for path in paths:
        page.goto(f"{base}{path}")
        page.wait_for_load_state("networkidle")
        # The plan image and the vendored CSS/JS arrived (no blocked or broken resource).
        if path == "/floorplan":
            assert page.evaluate("document.getElementById('plan-img').naturalWidth") > 0
            assert page.locator("[data-tray-device]").count() == 2
        if path == "/topology":
            page.wait_for_selector("#cy canvas, canvas", state="attached")
        if path == "/docs":
            page.wait_for_selector(".swagger-ui .opblock", timeout=15000)
        assert watched.violations() == [], path
        if path == "/no-such-page":  # the browser logs the 404 of the page itself
            assert len(watched.console) == 1 and "404" in watched.console[0]
            assert page.evaluate("getComputedStyle(document.body).fontFamily") != ""
            watched.console.clear()
        assert watched.console == [], (path, watched.console)
    # No markup from a name ever became an element.
    page.goto(f"{base}/")
    assert page.locator("main img").count() == 0


def test_htmx_partials_and_form_posts_stay_inside_the_policy(
    watched: Watched, live_server: str, tmp_path: Path
) -> None:
    ids = _seed(tmp_path / "live.db")
    page = watched.page
    page.goto(f"{live_server}/find")
    page.fill("input[name=q]", "Printer")
    page.wait_for_load_state("networkidle")
    page.goto(f"{live_server}/")
    page.wait_for_load_state("networkidle")
    watched.check()
    # A form post and its same-origin redirect (form-action 'self').
    page.goto(f"{live_server}/inbox")
    page.locator("form[action$='/known'] button").first.click()
    page.wait_for_load_state("networkidle")
    assert page.url.startswith(live_server)
    watched.check()
    page.goto(f"{live_server}/devices/{ids['b']}")
    page.fill("form.edit input[name=name]", "Printer (hall)")
    page.locator("form.edit button[type=submit]").first.click()
    page.wait_for_load_state("networkidle")
    assert "Printer (hall)" in page.content()
    watched.check()


def test_floorplan_and_topology_work_under_the_policy(
    watched: Watched, synthetic_plan_and_room: str, tmp_path: Path
) -> None:
    base = synthetic_plan_and_room
    ids = _seed(tmp_path / "live.db")
    page = watched.page
    page.goto(f"{base}/floorplan")
    tray = page.locator(f"[data-tray-device='{ids['b']}']")
    tray.scroll_into_view_if_needed()
    drag_to_room_centre(page, tray)
    assert dev_position(page, ids["b"]) is not None
    page.click("#save-changes")
    page.wait_for_selector(".flash")
    page.fill("#fp-search", "Printer")
    page.keyboard.press("Enter")
    watched.check()
    page.goto(f"{base}/topology")
    page.wait_for_load_state("networkidle")
    page.fill("#topo-search", "Printer")
    page.keyboard.press("Enter")
    page.click("#topo-zoom-in")
    watched.check()
