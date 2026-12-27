"""Static checks on what ha-deploy's release mode reads from this repo (no Alpine, no deployer).

deploy/app.toml is the manifest, deploy/build.sh builds one release, and
deploy/openrc/lanscape-atlas is the init script. The real adopt, deploy, and rollback run in
deploy/rehearse.sh (the CI `release` job), and the installer's upgrade and --restore in
deploy/rehearse-upgrade.sh (the CI `rehearse-upgrade` job); these tests keep the files
in step with the installer, which stays the way to install the app by hand.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = tomllib.loads((ROOT / "deploy" / "app.toml").read_text(encoding="utf-8"))
SETUP = (ROOT / "deploy" / "setup-alpine.sh").read_text(encoding="utf-8")
INIT = (ROOT / "deploy" / "openrc" / "lanscape-atlas").read_text(encoding="utf-8")
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
REHEARSE = (ROOT / "deploy" / "rehearse.sh").read_text(encoding="utf-8")
REHEARSE_UPGRADE = (ROOT / "deploy" / "rehearse-upgrade.sh").read_text(encoding="utf-8")


def test_manifest_names_the_service_user_and_data() -> None:
    assert MANIFEST["schema"] == 1
    assert MANIFEST["service_user"] == "lanscape"
    assert re.search(r"^SVC_USER=lanscape$", SETUP, re.M)
    assert MANIFEST["services"] == ["lanscape-atlas"]
    assert MANIFEST["init_scripts"] == {"lanscape-atlas": "deploy/openrc/lanscape-atlas"}
    assert MANIFEST["data_dirs"] == ["/var/lib/lanscape-atlas"]
    assert MANIFEST["snapshot_exclude"] == ["/var/lib/lanscape-atlas/backups"]
    assert MANIFEST["build"] == ["sh", "deploy/build.sh"]
    # the app migrates when it starts; the weekly update-oui job is the installer's
    assert "migrate" not in MANIFEST and "cron" not in MANIFEST
    assert set(MANIFEST) <= {
        "schema", "service_user", "services", "init_scripts", "apk_packages", "data_dirs",
        "snapshot_exclude", "build", "migrate", "cron", "health_timeout_s", "ignore_paths",
    }  # fmt: skip
    assert 5 <= MANIFEST["health_timeout_s"] <= 600


def test_manifest_packages_are_the_ones_the_installer_installs() -> None:
    loop = re.search(r"^\tfor p in (.+); do$", SETUP, re.M)
    assert loop is not None
    assert MANIFEST["apk_packages"] == loop.group(1).split()
    assert {"nmap", "arp-scan", "nmap-nselibs", "nmap-scripts"} <= set(MANIFEST["apk_packages"])


def test_manifest_ignores_only_paths_that_exist_and_that_nothing_runs() -> None:
    shipped = {"src", "pyproject.toml", "constraints.txt", "config.example.toml", "LICENSE"}
    for path in MANIFEST["ignore_paths"]:
        assert (ROOT / path).exists(), path
        assert path not in shipped, path
        assert not path.startswith(("deploy/openrc", "deploy/logrotate", "deploy/build.sh")), path
        assert path != "deploy" and "deploy/app.toml" != path


def test_init_script_runs_the_module_from_current() -> None:
    assert "if [ -e /opt/lanscape-atlas/current ]; then" in INIT
    assert 'command="$lanscape_dir/venv/bin/python"' in INIT
    assert 'command_args="-m lanscape_atlas serve"' in INIT
    assert 'directory="$lanscape_dir"' in INIT
    assert not re.search(r"^command=.*bin/lanscape-atlas", INIT, re.M)  # never the console script
    assert '"$lanscape_dir/venv/bin/python" -I -c' in INIT  # the health check too
    assert 'capabilities="^cap_net_raw,^cap_net_admin"' in INIT


def _build(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    out = tmp_path / "out"
    out.mkdir()
    # The build's python3 is the one this test runs under (the deploy host's is apk's).
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HADEPLOY_OUT": str(out),
        "HADEPLOY_SHA": "0" * 40,
    }
    return subprocess.run(
        ["sh", "deploy/build.sh"], cwd=ROOT, capture_output=True, text=True, env=env, timeout=900
    )


@pytest.mark.skipif(
    not os.environ.get("CI") and not os.environ.get("LANSCAPE_BUILD_TESTS"),
    reason="builds a venv from the package index; runs in CI (or with LANSCAPE_BUILD_TESTS=1)",
)
def test_release_build_is_relocatable_and_leaves_commit_to_the_deployer(tmp_path: Path) -> None:
    r = _build(tmp_path)
    assert r.returncode == 0, r.stderr
    out = tmp_path / "out"
    assert not (out / "COMMIT").exists() and not (out / ".ha-deploy").exists()
    for name in ("config.example.toml", "deploy/logrotate/lanscape-atlas"):
        assert (out / name).is_file(), name
    # ha-deploy refuses a link that leaves the tree; --copies means the interpreter is a file
    for p in out.rglob("*"):
        if p.is_symlink():
            target = Path(os.path.normpath(p.parent / os.readlink(p)))
            assert not os.path.isabs(os.readlink(p)) and out in target.parents, p
    assert not (out / "venv" / "bin" / "python").is_symlink()
    # moved elsewhere, it still runs the package
    moved = tmp_path / "moved"
    shutil.move(out, moved)
    run = subprocess.run(
        [str(moved / "venv" / "bin" / "python"), "-m", "lanscape_atlas", "--help"],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert "serve" in run.stdout


def test_release_build_refuses_to_run_without_an_output_directory(tmp_path: Path) -> None:
    r = subprocess.run(
        ["sh", "deploy/build.sh"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert r.returncode != 0 and "HADEPLOY_OUT" in r.stderr


def test_ci_has_the_release_job() -> None:
    job = CI.split("\n  release:\n", 1)[1].split("\n  # ", 1)[0]
    assert "timeout-minutes: 30" in job
    caps = "--cap-add NET_ADMIN --cap-add SYS_PTRACE"
    run = f'docker run --rm {caps} -v "$PWD:/src:ro" alpine:3.24 sh /src/deploy/rehearse.sh'
    assert run in job
    assert re.search(r"^HA_DEPLOY_SHA=[0-9a-f]{40}$", REHEARSE, re.M)
    assert "ha-deploy manifest-check $CHECKOUT/deploy/app.toml" in REHEARSE
    assert REHEARSE.rstrip().endswith("printf '\\nALL OK\\n'")


def test_ci_has_the_upgrade_rehearsal_job() -> None:
    job = CI.split("\n  rehearse-upgrade:\n", 1)[1].split("\n  # ", 1)[0]
    assert "timeout-minutes: 30" in job
    assert "fetch-depth: 0" in job  # the older commit is installed from the history
    caps = "--cap-add NET_ADMIN --cap-add SYS_PTRACE"
    script = "sh /src/deploy/rehearse-upgrade.sh"
    assert f'docker run --rm {caps} -v "$PWD:/src:ro" alpine:3.24 {script}' in job


def test_the_upgrade_rehearsal_starts_from_a_fixed_commit_and_rolls_back() -> None:
    assert re.search(r"^OLD=[0-9a-f]{40}$", REHEARSE_UPGRADE, re.M)
    assert "setup-alpine.sh --ref $OLD" in REHEARSE_UPGRADE
    assert "setup-alpine.sh --restore --dry-run" in REHEARSE_UPGRADE
    assert re.search(r"setup-alpine\.sh --restore$", REHEARSE_UPGRADE, re.M)
    assert REHEARSE_UPGRADE.rstrip().endswith("printf '\\nALL OK\\n'")


@pytest.mark.parametrize("name", ["rehearse.sh", "rehearse-upgrade.sh"])
def test_the_rehearsals_are_shellcheck_clean(name: str) -> None:
    if not shutil.which("shellcheck"):
        if os.environ.get("CI"):
            pytest.fail("shellcheck is not installed but CI is set")
        pytest.skip("shellcheck not installed")
    # -x follows the source line into deploy/rehearse-lib.sh.
    proc = subprocess.run(
        ["shellcheck", "-x", "--shell=sh", str(ROOT / "deploy" / name)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout
