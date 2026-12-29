from __future__ import annotations

import json
import re
import socket
import ssl
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import aiohttp
import pytest
from aiohttp import web
from aiohttp.abc import AbstractResolver, ResolveResult
from asusrouter.config.connection import CONNECTION_CONFIG_DEFAULT, ARConnectionConfigKey
from asusrouter.connection import Connection
from asusrouter.modules.clients import (
    ARClient,
    ARClientConnection,
    ARClientLink,
    ARClientsSourceUniversal,
)
from asusrouter.modules.common.connection import ARConnectionType
from asusrouter.modules.wifi import ARWiFiFrequency
from asusrouter.tools.identifiers import IpAddress, MacAddress

from helpers.tls import RecordingServer, server_context
from lanscape_atlas.collectors import asusrouter as mod
from lanscape_atlas.collectors import build_collectors
from lanscape_atlas.collectors.asusrouter import AsusRouterCollector, client_to_observation
from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.config import CollectorSettings, RouterSettings, Settings

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)
FIX = json.loads((Path(__file__).parent / "fixtures" / "asus_clients.json").read_text())

ROUTER_MAC = "00:00:5e:00:53:01"
NODE_MAC = "00:00:5e:00:53:02"


def link(frequency: str, rssi: int | None) -> ARClientLink:
    return ARClientLink(frequency=ARWiFiFrequency(frequency), rssi=rssi)


def record(key: str) -> ARClient:
    """One fixture record as the object the library really returns."""
    r = FIX["records"][key]
    c = r["connection"]
    return ARClient(
        mac=MacAddress(r["mac"]),
        online=r["online"],
        name=r["name"],
        connection=c
        and ARClientConnection(
            type=ARConnectionType(c["type"]),
            ip=IpAddress.from_value_safe(c["ip"]),
            node=MacAddress.from_value_safe(c["node"]),
            links=[link(x["frequency"], x["rssi"]) for x in c["links"]],
        ),
    )


# --- client_to_observation() on real library objects ---------------------------------------


def test_library_addresses_are_not_strings() -> None:
    """Why the collector converts with str(): an isinstance(..., str) check drops them all."""
    c = record("wifi_5g")
    assert c.connection is not None
    assert not isinstance(c.mac, str)
    assert not isinstance(c.connection.ip, str) and not isinstance(c.connection.node, str)


def test_client_to_observation_wifi() -> None:
    o = client_to_observation(record("wifi_5g"), NOW)
    assert o is not None
    assert (o.source, o.iface_kind, o.mac, o.ipv4, o.hostname) == (
        "asusrouter",
        "wifi",
        "02:00:5e:00:53:10",
        "192.0.2.50",
        "Pixel-Phone",
    )
    assert o.seen_at == NOW
    assert o.attrs == {"ap_node": NODE_MAC, "band": "5", "rssi": -61}
    # Plain strings, not the library's types: they go into SQLite and JSON.
    assert type(o.mac) is type(o.ipv4) is type(o.attrs["ap_node"]) is type(o.attrs["band"]) is str


def test_client_to_observation_wired() -> None:
    o = client_to_observation(record("wired"), NOW)
    assert o is not None
    assert o.iface_kind == "ethernet" and o.mac == "00:00:5e:00:53:12"
    assert o.attrs == {"ap_node": ROUTER_MAC, "band": None, "rssi": None}


@pytest.mark.parametrize(
    ("key", "band", "rssi"),
    [
        ("wifi_2g", "2.4", -72),
        ("wifi_5g", "5", -61),
        ("wifi_6g", "6", -50),
        ("wifi_unknown_band", None, -66),
    ],
)
def test_band_and_rssi(key: str, band: str | None, rssi: int) -> None:
    o = client_to_observation(record(key), NOW)
    assert o is not None and o.iface_kind == "wifi"
    assert (o.attrs["band"], o.attrs["rssi"]) == (band, rssi)


def test_no_ip_and_no_node_keep_the_client() -> None:
    no_ip = client_to_observation(record("no_ip"), NOW)
    assert no_ip is not None and no_ip.ipv4 is None and no_ip.mac == "00:00:5e:00:53:13"
    no_node = client_to_observation(record("no_node"), NOW)
    assert no_node is not None and no_node.attrs["ap_node"] is None
    assert no_node.ipv4 == "192.0.2.57"


def test_ipv6_address_is_not_an_ipv4() -> None:
    c = ARClient(
        mac=MacAddress("00:00:5e:00:53:20"),
        connection=ARClientConnection(ip=IpAddress("2001:db8::1")),
    )
    o = client_to_observation(c, NOW)
    assert o is not None and o.ipv4 is None


@pytest.mark.parametrize("mac", [None, "zz"])
def test_client_without_mac_skipped(mac: Any) -> None:
    assert client_to_observation(ARClient(mac=mac, online=True), NOW) is None


def test_missing_connection_tolerated() -> None:
    o = client_to_observation(ARClient(mac=MacAddress("00:00:5e:00:53:20")), NOW)
    assert o is not None and o.iface_kind is None and o.ipv4 is None and o.hostname is None
    assert o.attrs == {"ap_node": None, "band": None, "rssi": None}


@pytest.mark.parametrize(
    ("links", "band", "rssi"),
    [
        # The strongest known RSSI wins, wherever it is in the list.
        ([("5g", -70), ("6g", -55), ("2g", -80)], "6", -55),
        ([("6g", None), ("5g", -70)], "5", -70),
        # No RSSI at all: the first link with a known frequency.
        ([("unknown", None), ("6g", None), ("5g", None)], "6", None),
        ([("unknown", None)], None, None),
        ([], None, None),
    ],
)
def test_several_links(
    links: list[tuple[str, int | None]], band: str | None, rssi: int | None
) -> None:
    c = record("wifi_5g")
    assert c.connection is not None
    c.connection.links = [link(f, r) for f, r in links]
    o = client_to_observation(c, NOW)
    assert o is not None and o.iface_kind == "wifi"
    assert (o.attrs["band"], o.attrs["rssi"]) == (band, rssi)


# --- collect() with a fake library ---------------------------------------------------------

SETTINGS = RouterSettings(host="192.0.2.1", username="admin", password="s3cret-pw")


class FakeSession:
    closed = False

    async def close(self) -> None:
        self.closed = True


def install_fake(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail: Exception | None = None,
    result: Any = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"disconnected": False, "session": None}

    class FakeRouter:
        def __init__(self, hostname: str, username: str, password: str, **kw: Any) -> None:
            state["args"] = (hostname, username, password, kw)
            state["session"] = kw.get("session")

        async def async_connect(self) -> bool:
            if fail:
                raise fail
            return True

        async def async_fetch_data(self, source: Any, **kw: Any) -> Any:
            state["source"] = source
            return result

        async def async_disconnect(self) -> bool:
            state["disconnected"] = True
            return True

    # collect() imports the library at call time, so the patch goes on the library module.
    monkeypatch.setattr("asusrouter.AsusRouter", FakeRouter)
    monkeypatch.setattr(mod, "_new_session", lambda timeout_s, tls_sha256=None: _mk(state))
    return state


def _mk(state: dict[str, Any]) -> FakeSession:
    s = FakeSession()
    state["fs"] = s
    return s


def fetched(*keys: str) -> dict[Any, dict[MacAddress, ARClient]]:
    """What async_fetch_data returns: the clients by MAC, under the requested source."""
    clients = [record(k) for k in keys]
    return {ARClientsSourceUniversal: {c.mac: c for c in clients}}


async def test_collect_maps_real_dataclasses_and_skips_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st = install_fake(monkeypatch, result=fetched("wifi_5g", "offline"))
    c = AsusRouterCollector(SETTINGS, timeout_s=5)
    obs = await c.collect()
    assert len(obs) == 1
    assert obs[0].mac == "02:00:5e:00:53:10" and obs[0].attrs["band"] == "5"
    assert obs[0].attrs["ap_node"] == NODE_MAC
    assert st["source"] == ARClientsSourceUniversal
    assert st["disconnected"] and st["fs"].closed
    assert st["args"][3]["use_ssl"] is True and c.name == "asusrouter" and c.timeout_s == 5


async def test_online_flag_alone_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """1.21 left out clients with no address or no node. 2.0.3's flag is taken as it is."""
    install_fake(monkeypatch, result=fetched("no_ip", "no_node", "offline"))
    obs = await AsusRouterCollector(SETTINGS).collect()
    assert [o.mac for o in obs] == ["00:00:5e:00:53:13", "00:00:5e:00:53:16"]


async def test_everybody_offline_is_a_valid_run(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake(monkeypatch, result=fetched("offline"))
    assert await AsusRouterCollector(SETTINGS).collect() == []


@pytest.mark.parametrize(
    "result",
    [None, {}, {"another source": {"x": 1}}, {ARClientsSourceUniversal: None}, fetched()],
    ids=["none", "empty", "missing-source", "source-none", "no-clients"],
)
async def test_failed_read_is_an_error_not_an_empty_network(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> None:
    st = install_fake(monkeypatch, result=result)
    with pytest.raises(CollectorError, match="client list"):
        await AsusRouterCollector(SETTINGS).collect()
    assert st["disconnected"] and st["fs"].closed


async def test_collect_failure_wrapped_without_password(monkeypatch: pytest.MonkeyPatch) -> None:
    st = install_fake(monkeypatch, fail=RuntimeError("login failed for pw s3cret-pw"))
    with pytest.raises(CollectorError) as ei:
        await AsusRouterCollector(SETTINGS).collect()
    assert "s3cret-pw" not in str(ei.value)
    assert ei.value.__cause__ is None or "s3cret-pw" not in repr(ei.value)
    assert st["disconnected"] and st["fs"].closed


async def test_library_import_failure_is_a_collector_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release the code cannot import fails this collector's run, not the module import."""
    monkeypatch.setitem(sys.modules, "asusrouter", None)
    with pytest.raises(CollectorError, match="asusrouter library unavailable"):
        await AsusRouterCollector(SETTINGS).collect()


async def test_connect_false_is_error(monkeypatch: pytest.MonkeyPatch) -> None:
    st = install_fake(monkeypatch)

    async def no(self: Any) -> bool:
        return False

    monkeypatch.setattr("asusrouter.AsusRouter.async_connect", no)
    with pytest.raises(CollectorError):
        await AsusRouterCollector(SETTINGS).collect()
    assert st["fs"].closed


# --- collect() through the real library, against a router played on loopback ---------------

LOOPBACK = RouterSettings(
    host="router.example.com", username="admin", password="s3cret-pw", use_ssl=False
)
_HOOK = re.compile(r"(\w+)\(([^)]*)\)")


class FakeRouterServer:
    """Answers the login, the appGet.cgi hooks and the logout; records every request path."""

    def __init__(self, hooks: dict[str, Any], *, aimesh: bool = False) -> None:
        self.hooks = dict(hooks)
        if aimesh:
            self.hooks["get_ui_support"] = {**hooks["get_ui_support"], "amas": 1}
        self.aimesh = aimesh
        self.paths: list[str] = []
        self.hooks_read: set[str] = set()

    async def handle(self, request: web.Request) -> web.Response:
        self.paths.append(request.path)
        if request.path == "/login.cgi":
            return web.json_response({"asus_token": "test-token"})
        if request.cookies.get("asus_token") != "test-token":
            return web.json_response({"error_status": "2"})
        if request.path == "/Logout.asp":
            return web.json_response({"error_status": "8"})
        if request.path == "/ajax_onboarding.asp" and self.aimesh:
            nodes = json.dumps(FIX["cfg_clientlist"])
            return web.Response(text=f"get_cfg_clientlist = [{nodes}][0];")
        if request.path != "/appGet.cgi":
            return web.Response(status=404)
        reply: dict[str, Any] = {}
        for hook, arg in _HOOK.findall(unquote(await request.text())):
            self.hooks_read.add(hook)
            key = arg if hook == "nvram_get" else hook
            # nvram_get answers "" for an unset name; a hook the firmware lacks is left out.
            if key in self.hooks:
                reply[key] = self.hooks[key]
            elif hook == "nvram_get":
                reply[key] = ""
        return web.json_response(reply)


class LoopbackResolver(AbstractResolver):
    """Send every host name to a test server, whose port the library cannot be told.

    Given a table, the port the library asked for chooses the server.
    """

    def __init__(self, port: int | dict[int, int]) -> None:
        self.port = port

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        return [
            ResolveResult(
                hostname=host,
                host="127.0.0.1",
                port=self.port if isinstance(self.port, int) else self.port[port],
                family=socket.AF_INET,
                proto=0,
                flags=0,
            )
        ]

    async def close(self) -> None:
        pass


Serve = Callable[[FakeRouterServer], Any]


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Serve:
    @asynccontextmanager
    async def run(router: FakeRouterServer) -> AsyncIterator[None]:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", router.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            port = runner.addresses[0][1]
            monkeypatch.setattr(
                mod,
                "_new_session",
                lambda timeout_s, tls_sha256=None: aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(resolver=LoopbackResolver(port)),
                    timeout=aiohttp.ClientTimeout(total=timeout_s),
                ),
            )
            yield
        finally:
            await runner.cleanup()

    return run


def assert_one_login_then_one_logout(router: FakeRouterServer) -> None:
    assert router.paths[0] == "/login.cgi" and router.paths[-1] == "/Logout.asp"
    assert router.paths.count("/login.cgi") == router.paths.count("/Logout.asp") == 1


async def test_real_library_against_a_loopback_router(serve: Serve) -> None:
    router = FakeRouterServer(FIX["hooks"])
    async with serve(router):
        obs = await AsusRouterCollector(LOOPBACK, timeout_s=10).collect()
    seen = {
        o.mac: (o.iface_kind, o.ipv4, o.hostname, o.attrs["ap_node"], o.attrs["band"]) for o in obs
    }
    # Left out: the AiMesh node, which is not a client, and the offline client.
    assert seen == {
        "00:00:5e:00:53:12": ("ethernet", "192.0.2.52", "nas", ROUTER_MAC, None),
        # No address: 1.21 left this one out.
        "00:00:5e:00:53:13": ("ethernet", None, "printer", ROUTER_MAC, None),
        "02:00:5e:00:53:10": ("wifi", "192.0.2.50", "Pixel-Phone", NODE_MAC, "5"),
        # Wi-Fi 7, two links: the 6 GHz one has the stronger signal.
        "02:00:5e:00:53:17": ("wifi", "192.0.2.58", "mlo-laptop", ROUTER_MAC, "6"),
    }
    assert {o.mac: o.attrs["rssi"] for o in obs if o.iface_kind == "wifi"} == {
        "02:00:5e:00:53:10": -61,
        "02:00:5e:00:53:17": -55,
    }
    assert "get_clientlist" in router.hooks_read
    assert_one_login_then_one_logout(router)
    # Exact on purpose: a library update that calls anything else, above all a page that
    # writes to the router, must fail here and be looked at.
    assert set(router.paths) == {"/login.cgi", "/appGet.cgi", "/Logout.asp"}


async def test_aimesh_router_adds_one_page_that_is_only_read(serve: Serve) -> None:
    """With the ``amas`` support flag, connecting also reads the mesh topology page.

    The library does this inside async_connect(), to know which clients are its own nodes.
    ajax_onboarding.asp is in the library's list of read endpoints; 1.21 read it as well.
    """
    router = FakeRouterServer(FIX["hooks"], aimesh=True)
    async with serve(router):
        obs = await AsusRouterCollector(LOOPBACK, timeout_s=10).collect()
    assert len(obs) == 4 and NODE_MAC not in {o.mac for o in obs}
    assert_one_login_then_one_logout(router)
    assert router.paths.count("/ajax_onboarding.asp") == 1
    assert set(router.paths) - {"/ajax_onboarding.asp"} == {
        "/login.cgi",
        "/appGet.cgi",
        "/Logout.asp",
    }


async def test_router_without_the_client_hook_is_an_error(serve: Serve) -> None:
    """The library returns an empty dict and raises nothing; the run must still fail."""
    hooks = {k: v for k, v in FIX["hooks"].items() if not k.startswith("get_clientlist")}
    router = FakeRouterServer(hooks)
    async with serve(router):
        with pytest.raises(CollectorError, match="client list"):
            await AsusRouterCollector(LOOPBACK, timeout_s=10).collect()
    assert "get_clientlist" in router.hooks_read
    assert_one_login_then_one_logout(router)


# --- the pinned certificate, through the real library over TLS on loopback -----------------

PINNED_HOST = "router.example.com"
Ports = Callable[[dict[int, int]], None]


def pinned(sha256: str, **kw: Any) -> RouterSettings:
    return RouterSettings(
        host=PINNED_HOST, username="admin", password="s3cret-pw", tls_sha256=sha256, **kw
    )


@pytest.fixture
def ports(monkeypatch: pytest.MonkeyPatch) -> Iterator[Ports]:
    """Route the library's ports (8443, 80) to test servers; _new_session stays the real one.

    Also fails the test if the library makes a session of its own, which would have no pin.
    """
    own_sessions: list[str] = []

    def create_session(self: Connection) -> aiohttp.ClientSession:
        own_sessions.append("created")
        raise AssertionError("the library made a session of its own")

    monkeypatch.setattr(Connection, "_create_session", create_session)
    real = aiohttp.TCPConnector

    def route(table: dict[int, int]) -> None:
        class Routed(real):  # type: ignore[misc, valid-type]
            def __init__(self, **kw: Any) -> None:
                super().__init__(resolver=LoopbackResolver(table), **kw)

        monkeypatch.setattr(aiohttp, "TCPConnector", Routed)

    yield route
    assert not own_sessions


@asynccontextmanager
async def tls_router(
    router: FakeRouterServer, context: ssl.SSLContext, **middleware: Any
) -> AsyncIterator[int]:
    """The fake router over HTTPS; one request to a connection, so each one handshakes."""

    async def handle(request: web.Request) -> web.Response:
        response = await router.handle(request)
        response.force_close()
        if "after_request" in middleware:
            middleware["after_request"](router)
        return response

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context).start()
        yield runner.addresses[0][1]
    finally:
        await runner.cleanup()


async def test_right_pin_collects(ports: Ports, tmp_path: Path) -> None:
    context, sha256 = server_context(tmp_path)
    router = FakeRouterServer(FIX["hooks"])
    async with tls_router(router, context) as port:
        ports({8443: port})
        obs = await AsusRouterCollector(pinned(sha256), timeout_s=10).collect()
    assert len(obs) == 4
    assert_one_login_then_one_logout(router)


async def test_wrong_pin_sends_nothing(ports: Ports, tmp_path: Path) -> None:
    context, _ = server_context(tmp_path)
    _, other = server_context(tmp_path, "other")
    async with RecordingServer(context) as server:
        ports({8443: server.port})
        with pytest.raises(CollectorError) as ei:
            await AsusRouterCollector(pinned(other), timeout_s=10).collect()
    assert str(ei.value) == mod.PIN_MISMATCH
    assert "does not match" in str(ei.value) and "router-fingerprint" in str(ei.value)
    assert "s3cret-pw" not in str(ei.value) and ei.value.__cause__ is None
    # The handshake happened, so the check really ran; not one byte of HTTP followed.
    assert server.connections >= 1
    assert server.received == b""


@pytest.mark.parametrize("genuine_requests", ["login-only", "all-but-logout"])
async def test_certificate_that_changes_during_a_run_gets_nothing_more(
    genuine_requests: str, ports: Ports, tmp_path: Path
) -> None:
    """Someone takes over the address mid-run: no later request, the logout included, is sent."""
    context, sha256 = server_context(tmp_path)
    impostor, _ = server_context(tmp_path, "impostor")
    counting = FakeRouterServer(FIX["hooks"])
    async with tls_router(counting, context) as port:
        ports({8443: port})
        await AsusRouterCollector(pinned(sha256), timeout_s=10).collect()
    limit = 1 if genuine_requests == "login-only" else len(counting.paths) - 1

    taken_over: list[str] = []
    handshakes: list[str] = []

    def take_over(router: FakeRouterServer) -> None:
        if len(router.paths) >= limit:
            taken_over.append("yes")

    def choose(obj: ssl.SSLObject, name: str, ctx: ssl.SSLContext) -> None:
        if taken_over:
            handshakes.append(name)
            obj.context = impostor

    context.sni_callback = choose  # type: ignore[assignment]
    router = FakeRouterServer(FIX["hooks"])
    async with tls_router(router, context, after_request=take_over) as port:
        ports({8443: port})
        collector = AsusRouterCollector(pinned(sha256), timeout_s=10)
        if genuine_requests == "login-only":
            with pytest.raises(CollectorError) as ei:
                await collector.collect()
            assert "s3cret-pw" not in str(ei.value)
        else:  # only the logout is refused, which does not spoil the run
            assert len(await collector.collect()) == 4
    assert handshakes, "the impostor was never asked: this test proved nothing"
    assert len(router.paths) == limit
    assert "/Logout.asp" not in router.paths


async def test_pinned_never_falls_back_to_plain_http(
    ports: Ports, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A closed HTTPS port must not move the login to port 80, even if the library's default did."""
    monkeypatch.setitem(CONNECTION_CONFIG_DEFAULT, ARConnectionConfigKey.ALLOW_FALLBACK, True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    async with RecordingServer() as plain:
        ports({8443: closed, 80: plain.port})
        with pytest.raises(CollectorError, match="Cannot connect"):
            await AsusRouterCollector(pinned("ab" * 32), timeout_s=10).collect()
    assert plain.connections == 0 and plain.received == b""


async def test_fetch_fingerprint_is_a_handshake_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, sha256 = server_context(tmp_path)
    async with RecordingServer(context) as server:
        monkeypatch.setattr("asusrouter.const.DEFAULT_PORT_HTTPS", server.port)
        assert await mod.async_fetch_fingerprint("127.0.0.1", timeout_s=10) == sha256
    assert server.connections == 1 and server.received == b""


@pytest.mark.parametrize(
    ("settings", "warned"),
    [
        (RouterSettings("192.0.2.1", "admin", "s3cret-pw"), True),
        (RouterSettings("192.0.2.1", "admin", "s3cret-pw", tls_sha256="ab" * 32), False),
        (RouterSettings("192.0.2.1", "admin", "s3cret-pw", use_ssl=False), False),
    ],
    ids=["unpinned", "pinned", "plain-http"],
)
def test_startup_warns_once_about_an_unchecked_certificate(
    settings: RouterSettings, warned: bool, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    app = Settings(
        data_dir=tmp_path,
        router=settings,
        collectors={"asusrouter": CollectorSettings(True, 120, None, 30)},
    )
    assert len(build_collectors(app, None)) == 1  # type: ignore[arg-type]
    lines = [r.getMessage() for r in caplog.records if "certificate is not checked" in r.message]
    assert len(lines) == (1 if warned else 0)
    if warned:
        assert "router.tls_sha256" in lines[0] and "s3cret-pw" not in lines[0]
