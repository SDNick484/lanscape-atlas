"""Connection setup and schema migration."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from importlib import resources
from pathlib import Path
from typing import Any

from lanscape_atlas.observation import payload_digest

SCHEMA_VERSION = 10


class _Connection(sqlite3.Connection):
    """Runs ``PRAGMA optimize`` before every close, so planner statistics stay current.

    The pragma only analyzes tables this connection queried, and the results persist in
    the database, so the short-lived and long-lived connections both feed the planner.
    """

    def close(self) -> None:
        try:
            self.execute("PRAGMA optimize")
        except sqlite3.Error:
            pass  # optimize is advisory; a failure must never keep the connection open
        super().close()


def open_db(path: Path | str) -> sqlite3.Connection:
    """Open the database with WAL, foreign keys and a busy timeout."""
    conn = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False, factory=_Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def write_transaction(
    conn: sqlite3.Connection, lock: AbstractContextManager[Any]
) -> Iterator[sqlite3.Connection]:
    """Hold ``lock`` and run the body in one ``BEGIN IMMEDIATE`` transaction.

    ``lock`` is the lock that guards ``conn`` (``Service.lock``). The body commits when it
    finishes; any exception rolls the transaction back and is re-raised. Raises
    RuntimeError, before taking any write lock, when ``conn`` already has a transaction open.
    Events and other side effects belong after the ``with`` block, once the commit has happened.
    """
    with lock:
        if conn.in_transaction:
            raise RuntimeError("write_transaction called inside an open transaction")
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _load_migration(n: int) -> str:
    """SQL text of migration ``n`` (``migrations/000n_*.sql``)."""
    folder = resources.files("lanscape_atlas.store").joinpath("migrations")
    for item in folder.iterdir():
        if item.name.startswith(f"{n:04d}_") and item.name.endswith(".sql"):
            return item.read_text("utf-8")
    raise RuntimeError(f"missing migration {n}")


def _apply(conn: sqlite3.Connection, script: str, version: int) -> None:
    """Run ``script`` and set user_version in one transaction; roll back on failure."""
    # executescript commits first and runs outside a transaction; wrap it so a
    # failure leaves no partial schema and user_version is set atomically.
    try:
        conn.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version={version};\nCOMMIT;")
    except sqlite3.Error:
        if conn.in_transaction:
            conn.rollback()
        raise


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the schema up to SCHEMA_VERSION; safe to call on every startup."""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema version {current} is newer than supported {SCHEMA_VERSION}: this "
            "code is older than the database it found. Run the newer version again, or go back "
            "with a backup from before the upgrade (setup-alpine.sh --restore; README, "
            '"Upgrade and rollback")'
        )
    # Migration 0008 fills observation.digest in SQL, which has no SHA-256 of its own.
    conn.create_function("atlas_payload_digest", 1, payload_digest, deterministic=True)
    if current == 0:
        script = resources.files("lanscape_atlas.store").joinpath("schema.sql").read_text("utf-8")
        _apply(conn, script, 1)
        current = 1
    for n in range(current + 1, SCHEMA_VERSION + 1):
        _apply(conn, _load_migration(n), n)
        current = n
    return current
