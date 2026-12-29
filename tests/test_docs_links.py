"""Every relative link in the README, the root checklists, and docs/*.md resolves."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGES = [
    ROOT / "README.md",
    ROOT / "CLAUDE.md",
    ROOT / "HARDWARE_VALIDATION.md",
    *sorted((ROOT / "docs").glob("*.md")),
]
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def _without_code(text: str) -> str:
    """The text with fenced code blocks and inline code spans removed."""
    out, fenced = [], False
    for line in text.split("\n"):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced:
            out.append(re.sub(r"`[^`]*`", "", line))
    return "\n".join(out)


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"[`*_~]", lambda m: m.group(0) if m.group(0) == "_" else "", heading.strip())
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text).lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchors(path: Path) -> set[str]:
    found: dict[str, int] = {}
    fenced = False
    for line in path.read_text(encoding="utf-8").split("\n"):
        if line.startswith("```"):
            fenced = not fenced
        match = None if fenced else re.match(r"#{1,6}\s+(.*?)\s*#*\s*$", line)
        if match:
            slug = _slug(match.group(1))
            n = found.get(slug, 0)
            found[slug] = n + 1
            if n:
                found[f"{slug}-{n}"] = 1
    return set(found)


def links(path: Path) -> list[str]:
    text = _without_code(path.read_text(encoding="utf-8"))
    return [m for m in LINK.findall(text) if not re.match(r"[a-z][a-z0-9+.-]*:", m)]


def test_the_pages_are_found_and_have_links() -> None:
    assert [p.name for p in PAGES[:1]] == ["README.md"]
    assert {"deploy.md", "floorplan.md", "bluetooth.md"} <= {p.name for p in PAGES}
    assert all(links(p) for p in PAGES)


def test_anchor_slugs_follow_github() -> None:
    assert _slug("HTTP API: health and metrics") == "http-api-health-and-metrics"
    assert _slug("`allowed_hosts`") == "allowed_hosts"
    assert _slug("Bluetooth (Find)") == "bluetooth-find"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_relative_links_resolve(page: Path) -> None:
    broken = []
    for link in links(page):
        target, _, fragment = link.partition("#")
        dest = page if not target else (page.parent / target).resolve()
        if not dest.exists():
            broken.append(f"{link}: no such file")
        elif fragment and dest.suffix == ".md" and fragment not in anchors(dest):
            broken.append(f"{link}: no heading with that anchor in {dest.relative_to(ROOT)}")
    assert not broken, f"{page.relative_to(ROOT)}: " + "; ".join(broken)
