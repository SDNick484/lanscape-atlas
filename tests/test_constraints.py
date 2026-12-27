"""constraints.txt pins the dependency versions CI tests and the installer deploys."""

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
CONSTRAINTS = ROOT / "constraints.txt"


def pins() -> dict[str, Version]:
    found: dict[str, Version] = {}
    for line in CONSTRAINTS.read_text().splitlines():
        if not line or line[0] in "# ":
            continue
        req = Requirement(line)
        specs = list(req.specifier)
        assert len(specs) == 1 and specs[0].operator == "==", f"not an exact pin: {line}"
        # A package may carry several pins, each under its own marker; keep the newest.
        name = canonicalize_name(req.name)
        found[name] = max(found.get(name, Version("0")), Version(specs[0].version))
    return found


def direct_requirements() -> list[Requirement]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    specs = list(project["dependencies"])
    for extra in project["optional-dependencies"].values():
        specs += extra
    return [Requirement(spec) for spec in specs]


def test_every_direct_dependency_is_pinned_inside_its_range() -> None:
    pinned = pins()
    for req in direct_requirements():
        name = canonicalize_name(req.name)
        assert name in pinned, f"{req.name} is in pyproject.toml but not in constraints.txt"
        assert req.specifier.contains(pinned[name], prereleases=True), (
            f"constraints.txt pins {req.name}=={pinned[name]}, outside {req.specifier}; "
            "regenerate it (the command is in its header)"
        )


def test_header_records_the_command_that_regenerates_it() -> None:
    header = CONSTRAINTS.read_text().splitlines()[:2]
    assert "uv pip compile pyproject.toml" in " ".join(header)
    assert "--universal" in header[1]  # one file for Python 3.12, 3.13 and 3.14


def test_uvicorn_is_plain_so_no_compiled_extras_reach_musl() -> None:
    names = {canonicalize_name(r.name): r for r in direct_requirements()}
    assert not names["uvicorn"].extras
    pinned = pins()
    for compiled in ("uvloop", "httptools", "watchfiles"):
        assert compiled not in pinned


def test_every_ci_install_uses_the_constraints() -> None:
    lines = (ROOT / ".github" / "workflows" / "ci.yml").read_text().splitlines()
    installs = [ln.strip() for ln in lines if re.search(r"\bpip install\b", ln)]
    assert len(installs) >= 5
    for line in installs:
        if "pip-audit" in line:  # the audit tool itself is not part of the application
            continue
        assert "-c constraints.txt" in line, line


def test_the_audit_job_checks_the_pinned_set() -> None:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "pip-audit --requirement constraints.txt" in text


def test_smoke_script_installs_the_wheel_with_the_constraints() -> None:
    text = (ROOT / "scripts" / "smoke-wheel.sh").read_text()
    assert re.search(r'pip" install .*-c "\$constraints" "\$wheel"', text)


# The ignore for the Pillow advisory has no fixed release to wait for, so it is limited by event:
# it stays only while constraints.txt still pins the Pillow it was reviewed against.
PILLOW_ADVISORY_IGNORE = "--ignore-vuln CVE-2026-137940"
REVIEWED_PILLOW = Version("13.0.0")


def test_the_pillow_advisory_ignore_ends_when_pillow_moves() -> None:
    audit_ignores = (
        PILLOW_ADVISORY_IGNORE in (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    )
    pillow = pins().get("pillow")
    moved = pillow != REVIEWED_PILLOW
    assert not (audit_ignores and moved), (
        f"constraints.txt now pins Pillow {pillow}, so the audit no longer needs the "
        f"'{PILLOW_ADVISORY_IGNORE}' ignore in .github/workflows/ci.yml. Delete that ignore "
        "and the comment above it."
    )
