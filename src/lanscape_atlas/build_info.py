"""What is running: the package version and the commit the installer deployed.

The version is ``__version__``. The commit comes from the file the installer writes
(``deploy/setup-alpine.sh``, ``STAMP``). It is optional: a source checkout, a dev machine or
a host the service user cannot read has no such file, and then the commit is ``None``.
"""

from __future__ import annotations

import re
from pathlib import Path

DEPLOYED_COMMIT_FILE = Path("/opt/lanscape-atlas/.deployed-commit")
_FULL_OR_SHORT_SHA = re.compile(r"[0-9a-f]{7,40}")


def deployed_commit(path: Path | None = None) -> str | None:
    """The commit named in the installer's stamp file, or ``None`` if it is missing or unusable.

    Never raises: a missing, unreadable, non-text or malformed file just means "unknown".
    """
    try:
        text = (path or DEPLOYED_COMMIT_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text if _FULL_OR_SHORT_SHA.fullmatch(text) else None
