"""What is running: the package version and the commit that was deployed.

The version is ``__version__``. The commit comes from one of two files, read on every call:

- ``COMMIT`` at the top of the release, which ha-deploy's release mode writes
  (``/opt/lanscape-atlas/releases/<sha>/COMMIT``, its first line is the full SHA). The release
  holds the virtualenv the service runs (``venv/``), so the file is beside ``sys.prefix``.
- else the stamp the installer writes (``deploy/setup-alpine.sh``, ``STAMP``).

Both are optional: a source checkout, a dev machine or a host the service user cannot read
has neither, and then the commit is ``None``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

DEPLOYED_COMMIT_FILE = Path("/opt/lanscape-atlas/.deployed-commit")
RELEASE_COMMIT_FILE = Path(sys.prefix).parent / "COMMIT"
_FULL_OR_SHORT_SHA = re.compile(r"[0-9a-f]{7,40}")


def _first_line(path: Path) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    text = lines[0].strip() if lines else ""
    return text if _FULL_OR_SHORT_SHA.fullmatch(text) else None


def deployed_commit(path: Path | None = None) -> str | None:
    """The commit that is running, or ``None`` if it is not recorded or unusable.

    With ``path``, only that stamp file is read. Otherwise the release's ``COMMIT`` wins over
    the installer's stamp. Never raises: a missing, unreadable, non-text or malformed file
    just means "unknown".
    """
    if path is not None:
        return _first_line(path)
    return _first_line(RELEASE_COMMIT_FILE) or _first_line(DEPLOYED_COMMIT_FILE)
