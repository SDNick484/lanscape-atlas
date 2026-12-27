"""Command-line entry point (``lanscape-atlas``). Subcommands are added task by task."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from urllib.request import Request, urlopen

from lanscape_atlas import backup
from lanscape_atlas.clock import utcnow
from lanscape_atlas.config import load_settings
from lanscape_atlas.events import EventBus
from lanscape_atlas.ingest import Ingestor, IngestResult
from lanscape_atlas.observation import Observation
from lanscape_atlas.oui import OuiDB
from lanscape_atlas.presence import presence_timing
from lanscape_atlas.service import Service
from lanscape_atlas.store.db import migrate, open_db

OUI_URL = "https://standards-oui.ieee.org/oui/oui.csv"
OUI_MIN_ROWS = 1000
_OUI_HEADER = ("registry", "assignment", "organization name")


def load_observations(path: Path) -> list[Observation]:
    """Read a JSON list of serialized observations (objects, as ``Observation.to_json`` makes)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not all(isinstance(d, dict) for d in raw):
        raise ValueError(f"{path}: expected a JSON list of observation objects")
    return [Observation.from_json(json.dumps(d)) for d in raw]


def ingest_file(path: Path) -> IngestResult:
    settings = load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    observations = load_observations(path)
    conn = open_db(settings.data_dir / "atlas.db")
    try:
        migrate(conn)
        events = EventBus()
        service = Service(conn, events, utcnow, ip_match_window_min=settings.ip_match_window_min)
        timing = presence_timing(settings)
        ingestor = Ingestor(
            conn,
            service,
            events,
            OuiDB.load_data_dir(settings.data_dir),
            utcnow,
            ip_match_window=timedelta(minutes=settings.ip_match_window_min),
            grace=timing.grace,
            mobile_grace=timing.mobile_grace,
        )
        return ingestor.ingest(observations)
    finally:
        conn.close()


def init_data_dir() -> Path:
    """Create the data dir (mode 0700) and the migrated database; return the DB path."""
    settings = load_settings()
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_path = settings.data_dir / "atlas.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()
    return db_path


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


# apscheduler logs two INFO lines per job run (thousands a day); WARNING keeps missed runs,
# "maximum number of running instances reached" and job exceptions (ERROR).
QUIET_LOGGERS = {"apscheduler": logging.WARNING}

# On stop, uvicorn waits this long for open requests (the /events streams) before it
# cancels them.
GRACEFUL_SHUTDOWN_S = 3


def configure_logging() -> None:
    """INFO-level logging with time, level and logger name, unless already configured.

    The loggers in ``QUIET_LOGGERS`` are set to their level so routine chatter does not bury
    real warnings.
    """
    root = logging.getLogger()
    if root.handlers:
        return
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    for name, level in QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(level)


def serve(host: str | None, port: int | None) -> None:
    import uvicorn

    from lanscape_atlas.web.app import create_app

    configure_logging()
    settings = load_settings()
    uvicorn.run(
        create_app(settings),
        host=host or settings.bind_host,
        port=port if port is not None else settings.bind_port,
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("LANSCAPE_FORWARDED_ALLOW_IPS", "127.0.0.1"),
        # Open /events streams never finish on their own: cancel them after this long.
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
    )


def _validate_oui(path: Path) -> None:
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header or tuple(c.strip().lower() for c in header[:3]) != _OUI_HEADER:
            raise ValueError("downloaded file does not look like the IEEE OUI CSV")
        rows = sum(1 for r in reader if len(r) >= 3)
    if rows < OUI_MIN_ROWS:
        raise ValueError(f"downloaded OUI file has only {rows} rows (need {OUI_MIN_ROWS})")
    OuiDB.load(path)


def update_oui() -> Path:
    """Download the IEEE MA-L CSV and atomically replace ``oui.csv`` once it validates."""
    settings = load_settings()
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = settings.data_dir / "oui.csv"
    req = Request(OUI_URL, headers={"User-Agent": "lanscape-atlas (oui updater)"})  # noqa: S310
    fd, tmp_name = tempfile.mkstemp(dir=settings.data_dir, prefix="oui.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, urlopen(req, timeout=60) as resp:  # noqa: S310
            while chunk := resp.read(65536):
                out.write(chunk)
        _validate_oui(tmp)
        tmp.chmod(0o644)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def router_fingerprint() -> int:
    """Print the certificate fingerprint of the configured router, for router.tls_sha256."""
    import asyncio

    from lanscape_atlas.collectors.asusrouter import async_fetch_fingerprint

    try:
        router = load_settings().router
        if router is None:
            raise ValueError("no router is configured: [router] host is empty")
        if not router.use_ssl:
            raise ValueError("router.use_ssl is false, so there is no certificate to read")
        digest = asyncio.run(async_fetch_fingerprint(router.host))
    except (OSError, ValueError) as exc:
        reason = str(exc) or "timed out"  # TimeoutError has no message
        print(f"lanscape-atlas: router-fingerprint failed: {reason}", file=sys.stderr)
        return 1
    # As browsers show it, so the two can be compared; the setting takes it as printed.
    print(":".join(digest[n : n + 2] for n in range(0, len(digest), 2)).upper())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lanscape-atlas")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("ingest-file", help="ingest a JSON file of serialized observations")
    p.add_argument("path", type=Path)
    sub.add_parser("migrate", help="create the data directory and database")
    p = sub.add_parser("serve", help="run the web app, API and MCP server")
    p.add_argument("--host", help="bind address (default: bind_host from config)")
    p.add_argument("--port", type=int, help="bind port (default: bind_port from config)")
    sub.add_parser("update-oui", help="download the IEEE OUI vendor list")
    sub.add_parser(
        "router-fingerprint",
        help="print the SHA-256 of the router's certificate (TLS handshake only, no login)",
    )
    p = sub.add_parser(
        "backup", help="archive the database and floor plan images (safe while serving)"
    )
    p.add_argument(
        "--out",
        type=Path,
        help="archive file, or directory for a timestamped name (default: DATA_DIR/backups/)",
    )
    p.add_argument(
        "--keep",
        type=int,
        default=backup.DEFAULT_KEEP,
        help=f"keep the newest N archives there (default {backup.DEFAULT_KEEP}, 0 = all)",
    )
    p = sub.add_parser("restore", help="restore a backup archive (the service must be stopped)")
    p.add_argument("path", type=Path)
    return parser


def _restore(path: Path) -> int:
    try:
        settings = load_settings()
        if backup.service_running(settings):
            raise backup.BackupError(
                f"the service is running ({settings.bind_host}:{settings.bind_port} accepts "
                "connections); stop it first, e.g. rc-service lanscape-atlas stop"
            )
        replaced = backup.restore_backup(settings, path)
    except (OSError, ValueError, backup.BackupError) as exc:
        print(f"lanscape-atlas: restore refused: {exc}", file=sys.stderr)
        return 1
    print(f"restored {path}; the previous data was kept in {replaced}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "ingest-file":
        try:
            result = ingest_file(args.path)
        except (OSError, ValueError, KeyError) as exc:
            print(f"lanscape-atlas: {exc}", file=sys.stderr)
            return 1
        print(
            f"created={result.created} updated={result.updated} "
            f"unattached={result.unattached} dropped={result.dropped}"
        )
        return 0
    if args.command == "migrate":
        try:
            print(init_data_dir())
        except (OSError, ValueError) as exc:
            print(f"lanscape-atlas: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "update-oui":
        try:
            print(update_oui())
        except (OSError, ValueError) as exc:
            print(f"lanscape-atlas: update-oui failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "router-fingerprint":
        return router_fingerprint()
    if args.command == "serve":
        try:
            serve(args.host, args.port)
        except (OSError, ValueError) as exc:
            print(f"lanscape-atlas: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "backup":
        try:
            print(backup.create_backup(load_settings(), args.out, args.keep))
        except (OSError, ValueError, backup.BackupError) as exc:
            print(f"lanscape-atlas: backup failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "restore":
        return _restore(args.path)
    return 2  # pragma: no cover - argparse enforces a known subcommand


if __name__ == "__main__":
    sys.exit(main())
