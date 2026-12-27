"""ASUS router (AsusWRT / AiMesh) collector built on the ``asusrouter`` library.

Field mapping (checked against asusrouter 2.0.3, where fetching ``ARClientsSourceUniversal``
returns ``{source: {MacAddress: ARClient}}``). The library's MAC and IP values are its own
types, not ``str`` subclasses, so they are converted with ``str()``:

* ``mac``                           -> ``mac`` (normalized; missing -> record skipped)
* ``name``                          -> ``hostname`` (raw)
* ``connection.ip``                 -> ``ipv4`` (none, or IPv6 -> None)
* ``connection.type``               -> ``iface_kind`` (``wired`` or ``wireless``)
* ``connection.links[n].frequency`` -> ``attrs.band`` (``2g``, ``5g``, ``6g``, or ``unknown``)
* ``connection.links[n].rssi``      -> ``attrs.rssi`` (wireless only)
* ``connection.node``               -> ``attrs.ap_node`` (the AiMesh node's MAC, or the main
  router's when the client names no node)

A Wi-Fi 7 client can have several links: band and RSSI both come from the link with the
strongest known RSSI, else from the first link with a known frequency.

Which clients count as online: ``client.online``, the router's own ``isOnline`` flag, and
nothing else. Up to asusrouter 1.21 a client also needed an IP address and, on AiMesh, a
node, so some clients that were left out then are reported now, mostly wired ones.

The list comes from the ``get_clientlist`` hook of the router's ``appGet.cgi``, merged with
the router's database of known clients. The library raises nothing when the router answers
neither: it returns an empty dict, so ``collect`` treats a list with no clients at all as a
failed read. A list where every client is offline is a valid run. That is also what the
library returns when only the database hook is answered, and the two cannot be told apart.

The library does not verify the router's certificate. With ``[router] tls_sha256`` set, the
session's connector accepts only the certificate with that SHA-256 fingerprint, and checks it
on each new connection, after the TLS handshake and before anything is sent. The library's
fallback to plain HTTP (off by default) is switched off as well, so a closed HTTPS port
cannot get the password sent unencrypted.
"""

from __future__ import annotations

import asyncio
import hashlib
import ssl
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import aiohttp

from lanscape_atlas.clock import utcnow
from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.config import RouterSettings
from lanscape_atlas.netutil import normalize_mac, valid_ipv4
from lanscape_atlas.observation import Observation

if TYPE_CHECKING:
    # Types only: at run time the library is imported inside collect().
    from asusrouter.modules.clients import ARClient, ARClientLink

SOURCE = "asusrouter"

_KINDS = {"wired": "ethernet", "wireless": "wifi"}
_BANDS = {"2g": "2.4", "5g": "5", "6g": "6"}

PIN_MISMATCH = (
    "asusrouter: the router's certificate does not match the pinned one (router.tls_sha256)."
    " Nothing was sent to it. Run `lanscape-atlas router-fingerprint` to see what it presents."
)


def _norm_mac(raw: Any) -> str | None:
    """Normalize a library ``MacAddress`` (or a string); None if it is missing or invalid."""
    if raw is None:
        return None
    try:
        return normalize_mac(str(raw))
    except ValueError:
        return None


def _best_link(links: Sequence[ARClientLink]) -> ARClientLink | None:
    """The link with the strongest known RSSI, else the first with a known frequency."""
    known = [link for link in links if link.rssi is not None]
    if known:
        return max(known, key=lambda link: link.rssi or 0)
    return next((link for link in links if link.frequency in _BANDS), None)


def client_to_observation(client: ARClient, seen_at: datetime) -> Observation | None:
    """Map one library client to an Observation (None if it has no usable MAC)."""
    mac = _norm_mac(client.mac)
    if mac is None:
        return None
    conn = client.connection
    iface_kind = _KINDS.get(conn.type) if conn else None
    link = _best_link(conn.links) if conn and iface_kind == "wifi" else None

    return Observation(
        source=SOURCE,
        seen_at=seen_at,
        iface_kind=iface_kind,
        mac=mac,
        ipv4=valid_ipv4(str(conn.ip)) if conn and conn.ip is not None else None,
        hostname=client.name or None,
        attrs={
            "ap_node": _norm_mac(conn.node) if conn else None,
            "band": _BANDS.get(link.frequency) if link else None,
            "rssi": link.rssi if link else None,
        },
    )


def _new_session(timeout_s: float, tls_sha256: str | None = None) -> aiohttp.ClientSession:
    # The library asks for no verification on each request (ssl=False), which leaves the
    # connector's fingerprint in force.
    connector = None
    if tls_sha256:
        connector = aiohttp.TCPConnector(ssl=aiohttp.Fingerprint(bytes.fromhex(tls_sha256)))
    return aiohttp.ClientSession(
        connector=connector, timeout=aiohttp.ClientTimeout(total=timeout_s)
    )


def _is_pin_mismatch(ex: BaseException | None) -> bool:
    """Whether ``aiohttp.ServerFingerprintMismatch`` is in the chain (the library wraps it)."""
    seen: set[int] = set()
    while ex is not None and id(ex) not in seen:
        if isinstance(ex, aiohttp.ServerFingerprintMismatch):
            return True
        seen.add(id(ex))
        ex = ex.__cause__ or ex.__context__
    return False


async def async_fetch_fingerprint(host: str, timeout_s: float = 10) -> str:
    """The SHA-256 fingerprint (hex) of the certificate the router's HTTPS port presents.

    Only the TLS handshake is made, without verification: no HTTP request, no credentials.
    The port is the one the library uses for ``use_ssl`` when it is given none.
    """
    from asusrouter.const import DEFAULT_PORT_HTTPS

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # reading the certificate is the whole point
    async with asyncio.timeout(timeout_s):
        _, writer = await asyncio.open_connection(
            host.removeprefix("[").removesuffix("]"), DEFAULT_PORT_HTTPS, ssl=context
        )
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.transport.abort()  # nothing to flush, and no wait for the router's goodbye
    return hashlib.sha256(der).hexdigest()


class AsusRouterCollector:
    name = SOURCE

    def __init__(self, settings: RouterSettings, timeout_s: float = 30) -> None:
        self._settings = settings
        self.timeout_s = timeout_s

    def _redact(self, text: str) -> str:
        pw = self._settings.password
        return text.replace(pw, "***") if pw else text

    async def collect(self) -> list[Observation]:
        # The library's modules can change between releases, so they are imported here: an
        # incompatible release fails this collector's run (recorded on the Status page)
        # rather than the import of the whole application.
        try:
            from asusrouter import AsusRouter
            from asusrouter.modules.clients import ARClientsSourceUniversal
        except ImportError as ex:
            raise CollectorError(f"asusrouter library unavailable: {ex}"[:300]) from None
        s = self._settings
        session = _new_session(self.timeout_s, s.tls_sha256)
        pinned: dict[str, Any] = {}
        if s.tls_sha256:
            from asusrouter.config.connection import ARConnectionConfigKey as Key

            # Never plain HTTP when pinned, whatever a later release makes the default.
            pinned["connection_config"] = {Key.ALLOW_FALLBACK: False, Key.STRICT_SSL: True}
        router = AsusRouter(
            hostname=s.host,
            username=s.username,
            password=s.password,
            use_ssl=s.use_ssl,
            session=session,
            **pinned,
        )
        try:
            if not await router.async_connect():
                raise CollectorError(f"asusrouter: could not connect to {s.host}")
            data = await router.async_fetch_data(ARClientsSourceUniversal)
            clients = data.get(ARClientsSourceUniversal) if data else None
            if not clients:
                # The library reports a failed read this way. Returning [] would record a
                # good run and let every device go offline.
                raise CollectorError(
                    "asusrouter: the router returned no client list, or an empty one"
                    " (its firmware may not answer the get_clientlist hook)"
                )
            now = utcnow()
            out: list[Observation] = []
            for client in clients.values():
                if not client.online:
                    continue  # the router also lists known-but-offline clients
                obs = client_to_observation(client, now)
                if obs is not None:
                    out.append(obs)
            return out
        except CollectorError:
            raise
        except Exception as ex:
            if _is_pin_mismatch(ex):
                raise CollectorError(PIN_MISMATCH) from None
            msg = self._redact(str(ex))
            raise CollectorError(f"asusrouter: {type(ex).__name__}: {msg}"[:300]) from None
        finally:
            try:
                await router.async_disconnect()
            except Exception:  # noqa: BLE001, S110 - best-effort cleanup
                pass
            await session.close()
