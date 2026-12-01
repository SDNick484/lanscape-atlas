"""The installer's commit stamp is read only if it is a plain commit name, and never raises."""

from __future__ import annotations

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
