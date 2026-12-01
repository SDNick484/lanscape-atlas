"""Immutable record returned by collectors and consumed by the ingestor."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from lanscape_atlas.clock import iso, parse_iso

DIGEST_BYTES = 16


def payload_digest(payload: str) -> bytes:
    """First 16 bytes of the SHA-256 of a stored payload: the observation dedup key.

    The unique index on ``observation`` is ``(source, seen_at, digest)`` instead of the
    whole payload, so the index holds 16 bytes per row rather than a second copy of the
    JSON. Migration 0008 computes the same value for existing rows through a registered
    SQL function; changing this function means a new migration.
    """
    return hashlib.sha256(payload.encode("utf-8")).digest()[:DIGEST_BYTES]


@dataclass(frozen=True)
class Observation:
    source: str
    seen_at: datetime  # UTC, tz-aware
    iface_kind: str | None
    mac: str | None
    ipv4: str | None
    hostname: str | None
    attrs: dict[str, Any]

    def to_json(self) -> str:
        """Deterministic JSON (sorted keys) so observations can be deduped."""
        return json.dumps(
            {
                "source": self.source,
                "seen_at": iso(self.seen_at),
                "iface_kind": self.iface_kind,
                "mac": self.mac,
                "ipv4": self.ipv4,
                "hostname": self.hostname,
                "attrs": self.attrs,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, s: str) -> Observation:
        d = json.loads(s)
        return cls(
            source=d["source"],
            seen_at=parse_iso(d["seen_at"]),
            iface_kind=d.get("iface_kind"),
            mac=d.get("mac"),
            ipv4=d.get("ipv4"),
            hostname=d.get("hostname"),
            attrs=d.get("attrs") or {},
        )
