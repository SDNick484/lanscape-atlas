"""How long a device may go unseen before it is marked offline.

The grace follows how often the collectors that see every device by MAC address (and the
Hubitat poll, for Z-Wave nodes) run, so a slow scan cannot make devices flap offline between
runs. The result feeds
:class:`lanscape_atlas.ingest.Ingestor` (``grace`` and ``mobile_grace``); code that needs the
effective values reads them from the ingestor, not from the settings.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from lanscape_atlas.config import Settings

# Interval collectors whose sightings carry a MAC address and so keep every device's
# presence fresh, and ``hubitat``, whose Z-Wave nodes are seen only by that poll (a slow
# hubitat interval then lengthens the grace for every device). ``mdns`` and ``ssdp`` are
# IP-only and only add sightings to devices these already found; ``nmap_light`` runs nightly
# by cron.
PRESENCE_COLLECTORS = ("asusrouter", "arp", "hubitat")

DEFAULT_GRACE = timedelta(minutes=10)
DEFAULT_MOBILE_GRACE = timedelta(minutes=30)
# A device must miss this many runs of the slowest presence collector to count as gone.
GRACE_INTERVALS = 2
# Phones, tablets and laptops sleep and miss scans: their grace is this many times the grace.
MOBILE_GRACE_FACTOR = 3


@dataclass(frozen=True)
class PresenceTiming:
    grace: timedelta
    mobile_grace: timedelta


def slowest_presence_interval_s(settings: Settings) -> int | None:
    """Longest ``interval_s`` among enabled, interval-scheduled presence collectors."""
    intervals = [
        cs.interval_s
        for name in PRESENCE_COLLECTORS
        if (cs := settings.collectors.get(name)) is not None
        and cs.enabled
        and cs.interval_s is not None
    ]
    return max(intervals) if intervals else None


def presence_timing(settings: Settings) -> PresenceTiming:
    """Effective grace: an explicit setting wins, else derived from the collector intervals.

    Derived: ``max(10 min, 2 x slowest presence interval)``, and for mobile devices
    ``max(30 min, 3 x grace)``, so the defaults (arp every 300 s) stay 10 and 30 minutes.
    """
    if settings.presence_grace_min is not None:
        grace = timedelta(minutes=settings.presence_grace_min)
    else:
        grace = DEFAULT_GRACE
        slowest = slowest_presence_interval_s(settings)
        if slowest is not None:
            grace = max(grace, timedelta(seconds=GRACE_INTERVALS * slowest))
    if settings.mobile_presence_grace_min is not None:
        mobile = timedelta(minutes=settings.mobile_presence_grace_min)
    else:
        mobile = max(DEFAULT_MOBILE_GRACE, MOBILE_GRACE_FACTOR * grace)
    return PresenceTiming(grace=grace, mobile_grace=mobile)
