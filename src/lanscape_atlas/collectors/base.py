"""Collector protocol and shared error type."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from lanscape_atlas.observation import Observation

if TYPE_CHECKING:
    # parse.py imports CollectorError from here, so this stays a type-only import.
    from lanscape_atlas.zwave.parse import HubitatPoll

# Most collectors return observations for ``Ingestor.ingest``; Hubitat returns a parsed
# poll for ``Ingestor.ingest_zwave`` (observations cannot carry Z-Wave state). A PEP 695
# alias is evaluated lazily, so the type-only import above is enough.
type CollectResult = list[Observation] | HubitatPoll


class CollectorError(Exception):
    """A collector failed to gather data (message must never contain secrets)."""


class Collector(Protocol):
    name: str
    timeout_s: float

    async def collect(self) -> CollectResult: ...
