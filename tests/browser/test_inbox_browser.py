"""Playwright pass over the Inbox: tick devices, act on them in one batch, claim by search."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")

T0 = "2026-01-01T00:00:00Z"


def _seed(db_path: Path) -> dict[str, int]:
    """Three new devices in the Inbox and one known tablet to claim an interface onto."""
    conn = sqlite3.connect(db_path, timeout=5.0)
    ids: dict[str, int] = {}
    try:
        with conn:
            for key, name, trust in (
                ("cam", "Camera", "new"),
                ("plug", "Plug", "new"),
                ("phone", "Phone", "new"),
                ("tablet", "Tablet", "known"),
            ):
                cur = conn.execute(
                    "INSERT INTO device(name, first_seen, last_seen, trust, online)"
                    " VALUES (?, ?, ?, ?, 1)",
                    (name, T0, T0, trust),
                )
                assert cur.lastrowid is not None
                ids[key] = cur.lastrowid
                conn.execute(
                    "INSERT INTO interface(device_id, kind, address, first_seen, last_seen)"
                    " VALUES (?, 'ethernet', ?, ?, ?)",
                    (cur.lastrowid, f"02:00:5e:00:53:{cur.lastrowid:02x}", T0, T0),
                )
        return ids
    finally:
        conn.close()


def _trust(db_path: Path, device_id: int) -> str:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        return str(
            conn.execute("SELECT trust FROM device WHERE id = ?", (device_id,)).fetchone()[0]
        )
    finally:
        conn.close()


@pytest.fixture
def nojs_page() -> Iterator[Any]:
    """A page in a browser context with JavaScript turned off (same skip rule as ``page``)."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:
            if os.environ.get("LANSCAPE_BROWSER_TESTS"):
                pytest.fail(f"Playwright browser unavailable (LANSCAPE_BROWSER_TESTS set): {exc}")
            pytest.skip(f"Playwright browser unavailable: {exc}")
        context = browser.new_context(java_script_enabled=False)
        yield context.new_page()
        browser.close()


def _boxes(page: Any) -> Any:
    return page.locator("input[type=checkbox][name=device_id][form=inbox-bulk]")


def test_select_all_and_bulk_mark(page: Any, live_server: str, tmp_path: Path) -> None:
    ids = _seed(tmp_path / "live.db")
    page.goto(f"{live_server}/inbox")
    assert _boxes(page).count() == 3
    bulk_buttons = page.locator("#inbox-bulk button[name=action]")
    page.wait_for_function("document.querySelector('#inbox-bulk button').disabled === true")
    page.click("a[data-select=all]")
    assert page.url.endswith("/inbox")  # JavaScript took the click: no reload
    assert all(_boxes(page).nth(i).is_checked() for i in range(3))
    assert "3 selected" in page.inner_text("#inbox-selected")
    assert not bulk_buttons.first.is_disabled()
    page.click("a[data-select=none]")
    assert not any(_boxes(page).nth(i).is_checked() for i in range(3))
    assert bulk_buttons.first.is_disabled()

    # Tick two by hand, keep them through a live refresh event, then mark them.
    page.check(f"#inbox-{ids['cam']} input[type=checkbox]")
    page.check(f"#inbox-{ids['plug']} input[type=checkbox]")
    page.evaluate(
        """(id) => {
          document.querySelector('#inbox-' + id + ' input[type=checkbox]').dataset.same = 'yes';
          document.body.dispatchEvent(new CustomEvent('atlas:devices', { bubbles: true }));
        }""",
        ids["cam"],
    )
    page.wait_for_timeout(500)
    assert (
        page.locator(f"#inbox-{ids['cam']} input[type=checkbox]").get_attribute("data-same")
        == "yes"
    )
    assert page.is_checked(f"#inbox-{ids['cam']} input[type=checkbox]")
    assert page.is_checked(f"#inbox-{ids['plug']} input[type=checkbox]")
    assert "2 selected" in page.inner_text("#inbox-selected")
    page.click("#inbox-bulk button[value=unwanted]")
    page.wait_for_url(f"{live_server}/inbox")
    assert _trust(tmp_path / "live.db", ids["cam"]) == "unwanted"
    assert _trust(tmp_path / "live.db", ids["plug"]) == "unwanted"
    assert _trust(tmp_path / "live.db", ids["phone"]) == "new"
    assert page.locator(".inbox-item").count() == 1
    page.goto(f"{live_server}/history")
    assert page.locator("form[action$='/undo']").count() == 1  # one batch, one Undo
    assert page.csp_violations == []


def test_claim_by_searching_for_a_device(page: Any, live_server: str, tmp_path: Path) -> None:
    ids = _seed(tmp_path / "live.db")
    page.goto(f"{live_server}/inbox")
    field = page.locator(f"#inbox-{ids['phone']} .claim-find input[name=q]")
    field.fill("tabl")
    option = page.locator(f"#inbox-{ids['phone']} .claim-list [role=option]")
    option.first.wait_for()
    assert option.count() == 1 and "Tablet" in option.first.inner_text()
    option.first.dispatch_event("mousedown")
    page.wait_for_url(f"{live_server}/inbox")
    page.wait_for_load_state("networkidle")
    # The phone's only interface moved, so the phone itself is gone from the Inbox.
    assert page.locator(f"#inbox-{ids['phone']}").count() == 0
    conn = sqlite3.connect(tmp_path / "live.db")
    try:
        owner = conn.execute(
            "SELECT device_id FROM interface WHERE address = ?",
            (f"02:00:5e:00:53:{ids['phone']:02x}",),
        ).fetchone()[0]
    finally:
        conn.close()
    assert owner == ids["tablet"]
    assert page.csp_violations == []


def test_everything_works_without_javascript(
    nojs_page: Any, live_server: str, tmp_path: Path
) -> None:
    ids = _seed(tmp_path / "live.db")
    page = nojs_page
    page.goto(f"{live_server}/inbox")
    page.fill(f"#inbox-{ids['phone']} .claim-find input[name=q]", "tabl")
    page.press(f"#inbox-{ids['phone']} .claim-find input[name=q]", "Enter")
    page.wait_for_load_state()
    page.click(f"#inbox-{ids['phone']} .claim-pick button")
    page.wait_for_load_state()
    assert page.locator(f"#inbox-{ids['phone']}").count() == 0
    page.goto(f"{live_server}/inbox?select=all")
    assert page.locator(".inbox-item").count() == 2
    page.click("#inbox-bulk button[value=known]")
    page.wait_for_load_state()
    assert page.locator(".inbox-item").count() == 0
    assert _trust(tmp_path / "live.db", ids["cam"]) == "known"
