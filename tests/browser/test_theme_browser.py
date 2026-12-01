"""The header theme switch: it changes the page at once, the choice survives a reload, and
an explicit light or dark choice wins over the system setting."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")

# The body backgrounds from app.css: the light --bg and the dark --bg.
BG_LIGHT = "rgb(247, 247, 245)"
BG_DARK = "rgb(20, 20, 22)"


def _background(page: Any) -> str:
    return str(page.evaluate("getComputedStyle(document.body).backgroundColor"))


def _choose(page: Any, label: str) -> None:
    page.locator(".theme-switch label", has_text=label).click()


def test_switch_changes_theme_and_survives_reload(page: Any, live_server: str) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{live_server}/")
    assert not page.evaluate("document.documentElement.hasAttribute('data-theme')")
    assert page.is_checked("input[name=theme][value=system]")

    _choose(page, "Dark")
    assert page.get_attribute("html", "data-theme") == "dark"
    assert _background(page) == BG_DARK
    assert page.evaluate("localStorage.getItem('atlas-theme')") == "dark"

    page.goto(f"{live_server}/inbox")
    assert page.get_attribute("html", "data-theme") == "dark"
    assert _background(page) == BG_DARK
    assert page.is_checked("input[name=theme][value=dark]")

    _choose(page, "Light")
    assert page.get_attribute("html", "data-theme") == "light"
    assert _background(page) == BG_LIGHT

    _choose(page, "System")
    assert not page.evaluate("document.documentElement.hasAttribute('data-theme')")
    assert page.evaluate("localStorage.getItem('atlas-theme')") == "system"
    assert errors == []


def test_explicit_choice_wins_over_the_system_setting(page: Any, live_server: str) -> None:
    page.emulate_media(color_scheme="dark")
    page.goto(f"{live_server}/")
    assert _background(page) == BG_DARK  # follows the system until a choice is made

    _choose(page, "Light")
    page.goto(f"{live_server}/status")
    assert _background(page) == BG_LIGHT  # saved, and it beats the dark system setting

    _choose(page, "System")
    assert _background(page) == BG_DARK
