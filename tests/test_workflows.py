"""Every `uses:` in .github/workflows/ runs a full commit hash, with its version as a comment.

A moving tag such as `actions/checkout@v7` can be moved by whoever can push to the action's
repository; a 40-digit hash cannot. The comment (`# v7.0.1`) tells a reader, and Dependabot,
which release the hash is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"

# A `uses:` line, either a list item (`- uses: x`) or under a named step (`  uses: x`). The
# value may be quoted; the comment after it is optional.
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<value>\S+?)\s*(?:#\s*(?P<comment>\S.*?))?\s*$")
PINNED = re.compile(r"^[\w.-]+/[\w.-]+(?:/[\w./-]+)?@[0-9a-f]{40}$")
VERSION = re.compile(r"^v\d+\.\d+\.\d+$")


@dataclass(frozen=True)
class Use:
    file: str
    line: int
    value: str
    comment: str | None


def scan(text: str, file: str = "sample.yml") -> list[Use]:
    found: list[Use] = []
    for number, line in enumerate(text.splitlines(), start=1):
        match = USES.match(line)
        if match:
            value = match.group("value").strip("'\"")
            found.append(Use(file, number, value, match.group("comment")))
    return found


def collect(directory: Path) -> list[Use]:
    uses: list[Use] = []
    for path in sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")]):
        uses.extend(scan(path.read_text(encoding="utf-8"), path.name))
    assert uses, f"no `uses:` found in {directory}; the check would pass without testing anything"
    return uses


def check(use: Use) -> str | None:
    """Return the problem with one `uses:`, or None when it is pinned and documented."""
    if use.value.startswith("./"):  # a local action lives in this repository
        return None
    where = f"{use.file}:{use.line}: {use.value}"
    if not PINNED.match(use.value):
        return f"{where} is not pinned to a 40-digit commit hash"
    if not use.comment or not VERSION.match(use.comment):
        return f"{where} has no version comment such as '# v7.0.1'"
    return None


def test_the_workflows_have_uses_to_check() -> None:
    files = {use.file for use in collect(WORKFLOWS)}
    assert {"ci.yml", "constraints.yml"} <= files


def test_every_workflow_action_is_pinned_to_a_hash() -> None:
    problems = [p for p in (check(use) for use in collect(WORKFLOWS)) if p]
    assert not problems, "\n".join(problems)


def test_a_directory_without_uses_fails_the_check(tmp_path: Path) -> None:
    (tmp_path / "ci.yml").write_text("name: ci\non: push\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="no `uses:` found"):
        collect(tmp_path)


def test_list_items_and_named_steps_are_both_read() -> None:
    text = (
        "jobs:\n"
        "  test:\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "      - name: Set up Python\n"
        "        uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0\n"
    )
    uses = scan(text)
    assert [use.value.split("@")[0] for use in uses] == [
        "actions/checkout",
        "actions/setup-python",
    ]
    assert [check(use) for use in uses] == [None, None]


def test_a_tag_is_reported() -> None:
    (use,) = scan("      - uses: actions/checkout@v7\n")
    problem = check(use)
    assert problem is not None
    assert "not pinned to a 40-digit commit hash" in problem


def test_a_hash_without_a_version_comment_is_reported() -> None:
    sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
    (use,) = scan(f"      - uses: actions/checkout@{sha}\n")
    problem = check(use)
    assert problem is not None
    assert "no version comment" in problem


def test_a_local_action_is_not_checked() -> None:
    (use,) = scan("      - uses: ./.github/actions/setup\n")
    assert check(use) is None


def test_a_quoted_value_is_read() -> None:
    sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
    (use,) = scan(f"      - uses: 'actions/checkout@{sha}' # v7.0.1\n")
    assert use.value == f"actions/checkout@{sha}"
    assert check(use) is None
