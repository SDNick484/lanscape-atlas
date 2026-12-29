"""HARDWARE_VALIDATION.md stays consistent: its IDs, its steps, and the files it names."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / "HARDWARE_VALIDATION.md").read_text(encoding="utf-8")
STATUSES = {"fixture-only", "confirmed", "contradicted"}
KINDS = {"run now", "needs a physical action", "deferred"}
ID = re.compile(r"H-[A-Z0-9]+(?:-[A-Z0-9]+)*")

# | ID | Claim | Where the code relies on it | Status | Step |
ROWS = [
    [cell.strip() for cell in line.strip().strip("|").split("|")]
    for line in TEXT.splitlines()
    if line.startswith("| H-")
]
# (number, body) for every "### Step N: title" section.
STEPS = [
    (int(m[1]), m[2])
    for m in re.finditer(r"^### Step (\d+): [^\n]+\n(.*?)(?=^##|\Z)", TEXT, re.M | re.S)
]


def field(body: str, name: str) -> str:
    found = re.findall(rf"^- \*\*{name}:\*\*(.*)$", body, re.M)
    assert len(found) == 1, f"a step needs exactly one {name} line: {body[:200]!r}"
    return str(found[0]).strip()


def test_the_table_and_steps_are_found() -> None:
    assert ROWS and STEPS
    assert all(len(row) == 5 for row in ROWS)
    assert len(STEPS) == len(re.findall(r"^### ", TEXT, re.M))


def test_ids_are_well_formed_and_unique() -> None:
    ids = [row[0] for row in ROWS]
    assert all(ID.fullmatch(i) for i in ids)
    assert len(ids) == len(set(ids))


def test_every_id_has_its_step_and_every_checked_id_is_in_the_table() -> None:
    in_table = sorted((row[0], int(row[4])) for row in ROWS)
    in_steps = sorted((i, n) for n, body in STEPS for i in field(body, "Checks").split(", "))
    assert in_table == in_steps


def test_step_numbers_run_from_one_without_gaps() -> None:
    assert [n for n, _ in STEPS] == list(range(1, len(STEPS) + 1))


def test_every_step_is_complete() -> None:
    for _, body in STEPS:
        assert field(body, "Kind") in KINDS
        for name in ("Checks", "Do", "Confirms", "Contradicts"):
            assert field(body, name), name
        field(body, "Result")  # present; empty until someone runs the step


def test_every_status_is_known() -> None:
    assert {row[3] for row in ROWS} <= STATUSES


def test_every_file_named_in_the_table_exists() -> None:
    for row in ROWS:
        files = [t for t in re.findall(r"`([^`]+)`", row[2]) if "/" in t]
        assert files, f"{row[0]} names no file"
        assert [f for f in files if not (ROOT / f).is_file()] == [], row[0]
