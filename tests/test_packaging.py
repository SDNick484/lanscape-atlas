"""Every third-party module imported by src/ is a declared dependency (M6)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

from lanscape_atlas import __version__

ROOT = Path(__file__).resolve().parent.parent
# Imported directly but guaranteed by a declared dependency: name -> provider.
TRANSITIVE = {"starlette": "fastapi", "pydantic": "fastapi", "PIL": "pillow"}


def _declared() -> set[str]:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    return {re.split(r"[\[<>=!~ ]", d, maxsplit=1)[0].lower() for d in deps}


def _imported() -> set[str]:
    found: set[str] = set()
    for path in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return {m for m in found if m not in sys.stdlib_module_names and m != "lanscape_atlas"}


def test_third_party_imports_are_declared() -> None:
    declared = _declared()
    missing = {
        m for m in _imported() if m.lower() not in declared and TRANSITIVE.get(m) not in declared
    }
    assert not missing, f"undeclared dependencies: {sorted(missing)}"


def test_migration_files_are_packaged() -> None:
    """Hatch packages everything under src/lanscape_atlas; the migration must be there."""
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"][
        "wheel"
    ]
    assert cfg["packages"] == ["src/lanscape_atlas"]
    assert not cfg.get("exclude") and not cfg.get("only-include")
    assert (ROOT / "src/lanscape_atlas/store/migrations/0002_floor_plan.sql").is_file()
    assert (ROOT / "src/lanscape_atlas/store/migrations/0003_bluetooth.sql").is_file()
    assert (ROOT / "src/lanscape_atlas/store/migrations/0004_ble_hidden.sql").is_file()
    assert (ROOT / "src/lanscape_atlas/store/migrations/0005_plan_scale.sql").is_file()
    assert (ROOT / "src/lanscape_atlas/store/migrations/0006_plan_shape.sql").is_file()
    assert (ROOT / "src/lanscape_atlas/store/migrations/0007_hot_indexes.sql").is_file()
    assert (ROOT / "src/lanscape_atlas/store/migrations/0011_zwave.sql").is_file()


@pytest.fixture(scope="module")
def wheel_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A wheel built from this tree, as production would install it."""
    out = tmp_path_factory.mktemp("wheel")
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(ROOT), "--no-deps", "--no-build-isolation"]
        + ["--disable-pip-version-check", "-q", "-w", str(out)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        message = f"cannot build the wheel (is hatchling installed?): {proc.stderr[-800:]}"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    (wheel,) = out.glob("*.whl")
    return wheel


@pytest.fixture(scope="module")
def wheel_names(wheel_file: Path) -> set[str]:
    """File names inside the wheel."""
    with zipfile.ZipFile(wheel_file) as zf:
        return set(zf.namelist())


def _tracked_under(rel: str, suffixes: tuple[str, ...] | None = None) -> set[str]:
    base = ROOT / "src"
    found = {
        p.relative_to(base).as_posix()
        for p in (base / rel).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and (not suffixes or p.suffix in suffixes)
    }
    assert found, f"no source files found under src/{rel}"
    return found


def test_wheel_contains_templates_static_migrations_and_data(wheel_names: set[str]) -> None:
    expected = (
        _tracked_under("lanscape_atlas/web/templates")
        | _tracked_under("lanscape_atlas/web/static")
        | _tracked_under("lanscape_atlas/store/migrations", (".sql",))
        | _tracked_under("lanscape_atlas/data")
        | {"lanscape_atlas/store/schema.sql"}
    )
    assert (ROOT / "src/lanscape_atlas/store/schema.sql").is_file()
    missing = sorted(expected - wheel_names)
    assert not missing, f"missing from the built wheel: {missing}"
    assert "lanscape_atlas/web/templates/base.html" in wheel_names
    assert "lanscape_atlas/data/oui_sample.csv" in wheel_names


def test_version_is_single_sourced() -> None:
    """Hatch reads ``__version__``; nothing else spells the version out."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "version" in project["project"]["dynamic"]
    assert "version" not in project["project"]
    assert project["tool"]["hatch"]["version"]["path"] == "src/lanscape_atlas/__init__.py"
    for rel in ("src/lanscape_atlas/mcp_server.py", "src/lanscape_atlas/web/app.py"):
        source = (ROOT / rel).read_text()
        assert "__version__" in source, rel
        assert not re.search(r'version\s*=\s*"\d', source), f"literal version in {rel}"


def test_wheel_version_matches_package(wheel_file: Path) -> None:
    with zipfile.ZipFile(wheel_file) as zf:
        (metadata_name,) = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
        metadata = zf.read(metadata_name).decode()
    assert f"\nVersion: {__version__}\n" in metadata
    assert wheel_file.name.startswith(f"lanscape_atlas-{__version__}-")


def test_changelog_has_unreleased_section() -> None:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text.startswith("# Changelog\n")
    assert "## [Unreleased]" in text
    assert "Keep a Changelog" in text
    assert "Semantic Versioning" in text
