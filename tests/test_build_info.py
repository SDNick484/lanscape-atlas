"""The release's COMMIT and the installer's stamp: read only if they name a commit, never raise."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from lanscape_atlas import build_info

SHA = "0123456789abcdef0123456789abcdef01234567"


def test_full_sha_is_read(tmp_path: Path) -> None:
    stamp = tmp_path / ".deployed-commit"
    stamp.write_text(SHA + "\n")
    assert build_info.deployed_commit(stamp) == SHA


def test_short_sha_is_accepted(tmp_path: Path) -> None:
    stamp = tmp_path / ".deployed-commit"
    stamp.write_text("0123456\n")
    assert build_info.deployed_commit(stamp) == "0123456"


@pytest.mark.parametrize(
    "content",
    ["", "   \n", "main\n", "v0.2.0\n", "0123456789ABCDEF0123456789ABCDEF01234567\n", "abc\n"],
    ids=["empty", "blank", "branch", "tag", "upper-case", "too-short"],
)
def test_unusable_content_is_unknown(tmp_path: Path, content: str) -> None:
    stamp = tmp_path / ".deployed-commit"
    stamp.write_text(content)
    assert build_info.deployed_commit(stamp) is None


def test_missing_file_is_unknown(tmp_path: Path) -> None:
    assert build_info.deployed_commit(tmp_path / "absent") is None


def test_directory_is_unknown(tmp_path: Path) -> None:
    assert build_info.deployed_commit(tmp_path) is None


def test_binary_file_is_unknown(tmp_path: Path) -> None:
    stamp = tmp_path / ".deployed-commit"
    stamp.write_bytes(b"\xff\xfe\x00 not text")
    assert build_info.deployed_commit(stamp) is None


def test_default_path_is_the_installer_stamp() -> None:
    assert build_info.DEPLOYED_COMMIT_FILE == Path("/opt/lanscape-atlas/.deployed-commit")


def test_default_release_file_is_beside_the_virtualenv() -> None:
    # A release is /opt/lanscape-atlas/releases/<sha>/{COMMIT,venv}; the service runs
    # venv/bin/python, so sys.prefix is the venv and COMMIT is next to it.
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from lanscape_atlas import build_info as b; print(b.RELEASE_COMMIT_FILE)",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out == str(Path(sys.prefix).parent / "COMMIT")


def test_release_commit_is_its_first_line_and_wins_over_the_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "COMMIT"
    release.write_text(SHA + "\nSDNick484/lanscape-atlas\n")
    stamp = tmp_path / ".deployed-commit"
    stamp.write_text("fedcba9876543210fedcba9876543210fedcba98\n")
    monkeypatch.setattr(build_info, "RELEASE_COMMIT_FILE", release)
    monkeypatch.setattr(build_info, "DEPLOYED_COMMIT_FILE", stamp)
    assert build_info.deployed_commit() == SHA


def test_release_commit_is_read_on_every_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "COMMIT"
    monkeypatch.setattr(build_info, "RELEASE_COMMIT_FILE", release)
    monkeypatch.setattr(build_info, "DEPLOYED_COMMIT_FILE", tmp_path / "absent")
    assert build_info.deployed_commit() is None
    release.write_text(SHA + "\n")
    assert build_info.deployed_commit() == SHA
    release.write_text("1" * 40 + "\n")
    assert build_info.deployed_commit() == "1" * 40


def test_without_a_usable_release_commit_the_stamp_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "COMMIT"
    release.write_text("not a commit\n")
    stamp = tmp_path / ".deployed-commit"
    stamp.write_text(SHA + "\n")
    monkeypatch.setattr(build_info, "RELEASE_COMMIT_FILE", release)
    monkeypatch.setattr(build_info, "DEPLOYED_COMMIT_FILE", stamp)
    assert build_info.deployed_commit() == SHA


def test_module_runs_the_cli() -> None:
    r = subprocess.run(
        [sys.executable, "-m", "lanscape_atlas", "--help"], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    assert "serve" in r.stdout
