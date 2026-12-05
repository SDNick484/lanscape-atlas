"""Server-rendered web UI (Jinja2 + HTMX): devices, device page, inbox, history, status."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import sqlite3
import struct
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import FixedClock
from lanscape_atlas.bluetooth.aggregator import Candidate
from lanscape_atlas.bluetooth.match import Identity
from lanscape_atlas.collectors.base import CollectorError
from lanscape_atlas.config import Settings
from lanscape_atlas.observation import Observation
from lanscape_atlas.service import Service
from lanscape_atlas.service import queries as q
from lanscape_atlas.web.app import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "fake_house.json"
XSS = "<script>alert(1)</script>"
XSS_ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"
EDITABLE = ("name", "type", "icon", "place", "owner", "notes", "trust", "scan_policy")


def _observations() -> list[Observation]:
    raw = json.loads(FIXTURE.read_text())
    return [Observation.from_json(json.dumps(d)) for d in raw]


def _make_app(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock) -> FastAPI:
    # TestClient sends Host: testserver; LAN-only mode must allow it explicitly.
    settings = Settings(data_dir=tmp_path, allowed_hosts=("testserver",))
    app = create_app(settings, conn=db, clock=clock, start_background=False)
    assert app.state.ingestor.ingest(_observations()).dropped == 0
    return app


@pytest.fixture
def app(tmp_path: Path, db: sqlite3.Connection, clock: FixedClock) -> FastAPI:
    return _make_app(tmp_path, db, clock)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture
def service(app: FastAPI) -> Service:
    svc: Service = app.state.service
    return svc


def _token(client: TestClient) -> str:
    if "atlas_csrf" not in client.cookies:
        assert client.get("/").status_code == 200
    token = client.cookies.get("atlas_csrf")
    assert token
    return token


def _post(client: TestClient, url: str, data: dict[str, Any] | None = None) -> Any:
    body = {"csrf": _token(client), **(data or {})}
    return client.post(url, data=body, follow_redirects=False)


def _device(service: Service, name: str) -> q.DeviceSummary:
    with service.lock:
        return next(d for d in q.list_devices(service.conn, limit=1000) if d.name == name)


def _view(service: Service, device_id: int) -> q.DeviceView:
    with service.lock:
        return q.get_device(service.conn, device_id)


def _device_form(view: q.DeviceView, **changes: str) -> dict[str, str]:
    current = {
        "name": view.name or "",
        "type": view.type or "",
        "icon": view.icon or "",
        "place": view.place or "",
        "owner": view.owner or "",
        "notes": view.notes or "",
        "trust": view.trust,
        "scan_policy": view.scan_policy,
    }
    form = {**current, **changes}
    form.update({f"orig_{k}": v for k, v in current.items()})
    return form


def _is_html(r: Any) -> bool:
    return str(r.headers["content-type"]).startswith("text/html")


# ------------------------------------------------------------ brief tests


def test_devices_page_lists_fake_house(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200 and _is_html(r)
    html = r.text
    assert html.count('class="device-row') == 44
    for name in ("Thermostat", "nas-01", "Kids-Tablet"):
        assert name in html
    assert "192.0.2.80" in html and "00:00:5e:00:53:80" in html
    for label in ("Devices", "Inbox", "Topology", "History", "Status"):
        assert f">{label}</a>" in html
    assert "/static/htmx.min.js" in html and "/static/app.css" in html
    # The random CSRF token can contain "cdn" by chance; check the page without it.
    page = html.replace(client.cookies["atlas_csrf"], "")
    assert "unpkg" not in page and "cdn" not in page.lower()
    assert 'class="dot online"' in html
    assert client.get("/static/htmx.min.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200


def test_device_page_shows_set_by_user_after_edit(client: TestClient, service: Service) -> None:
    dev = _device(service, "nas-01")
    view = _view(service, dev.id)
    r = _post(client, f"/devices/{dev.id}", _device_form(view, name="Hall NAS", place="Office"))
    assert r.status_code == 303
    assert r.headers["location"].endswith(f"/devices/{dev.id}")
    after = _view(service, dev.id)
    assert after.name == "Hall NAS" and after.place == "Office"
    # Untouched fields were not written, so the user does not take them over.
    assert set(after.field_sources) == {"name", "place_id"}
    page = client.get(f"/devices/{dev.id}")
    assert page.status_code == 200
    assert "set by user · 2026-01-01" in page.text
    assert 'value="Hall NAS"' in page.text


def test_inbox_lists_new_devices(client: TestClient, service: Service) -> None:
    r = client.get("/inbox")
    assert r.status_code == 200 and _is_html(r)
    assert r.text.count('class="inbox-item') == 44
    thermo = _device(service, "Thermostat")
    plug = _device(service, "smart-plug-1")
    assert _post(client, f"/inbox/{thermo.id}/known").status_code == 303
    assert _post(client, f"/inbox/{plug.id}/unwanted").status_code == 303
    assert _view(service, thermo.id).trust == "known"
    assert _view(service, plug.id).trust == "unwanted"
    r = _post(client, f"/inbox/{plug.id}/name", {"name": "Porch plug", "type": "plug"})
    assert r.status_code == 303
    v = _view(service, plug.id)
    assert (v.name, v.type) == ("Porch plug", "plug")
    html = client.get("/inbox").text
    assert html.count('class="inbox-item') == 42
    assert f'id="inbox-{thermo.id}"' not in html
    # The claim targets are searched for, not listed in a select.
    assert "<option" not in html
    assert _post(client, f"/inbox/{plug.id}/maybe").status_code == 404


def test_history_undo_button_works(client: TestClient, service: Service) -> None:
    dev = _device(service, "pve-host")
    old = dev.name
    _post(client, f"/devices/{dev.id}", _device_form(_view(service, dev.id), name="Hypervisor"))
    with service.lock:
        batch = q.recent_changes(service.conn, limit=1)[0].batch_id
    html = client.get("/history").text
    assert f'id="batch-{batch}"' in html and "Hypervisor" in html
    assert f'action="/history/{batch}/undo"' in html
    r = _post(client, f"/history/{batch}/undo")
    assert r.status_code == 303 and r.headers["location"].endswith("/history")
    assert _view(service, dev.id).name == old
    html = client.get("/history").text
    original = html.split(f'id="batch-{batch}"', 1)[1].split("</section>", 1)[0]
    assert "disabled" in original and "undone" in original
    undo_batch = batch + 1
    undo_section = html.split(f'id="batch-{undo_batch}"', 1)[1].split("</section>", 1)[0]
    # Ruling 36a: an undo batch that is not itself undone can be undone (redo).
    assert f"undoes #{batch}" in undo_section and "disabled" not in undo_section
    # Undoing again: inline 422 message, not JSON.
    again = _post(client, f"/history/{batch}/undo")
    assert again.status_code == 422 and _is_html(again)
    assert "already undone" in again.text
    ids = [int(i) for i in re.findall(r'id="batch-(\d+)"', html)]
    assert ids == sorted(ids, reverse=True)
    # Redo: undoing the undo re-applies the edit; then the undo batch is disabled.
    assert _post(client, f"/history/{undo_batch}/undo").status_code == 303
    assert _view(service, dev.id).name == "Hypervisor"
    html = client.get("/history").text
    undo_section = html.split(f'id="batch-{undo_batch}"', 1)[1].split("</section>", 1)[0]
    assert "disabled" in undo_section
    # Actor filter.
    assert client.get("/history", params={"actor": "claude"}).text.count('class="batch') == 0


def test_history_error_keeps_actor_filter(client: TestClient, service: Service) -> None:
    dev = _device(service, "nas-01")
    b1 = service.update_device("user", dev.id, {"name": "A"})
    service.update_device("user", dev.id, {"name": "B"})
    # 409 conflict re-render keeps ?actor=user.
    r = client.post(
        f"/history/{b1}/undo",
        params={"actor": "user"},
        data={"csrf": _token(client), "actor": "user"},
        follow_redirects=False,
    )
    assert r.status_code == 409
    assert 'name="actor" value="user"' in r.text
    assert "collector:mdns" not in r.text  # still filtered
    # 422 (already undone) too; the form posts actor as a hidden field.
    b3 = service.update_device("user", dev.id, {"owner": "Sam"})
    service.undo("user", b3)
    html = client.get("/history", params={"actor": "user"}).text
    assert 'name="actor" value="user"' in html.split(f'action="/history/{b1}/undo"', 1)[1]
    r = _post(client, f"/history/{b3}/undo", {"actor": "user"})
    assert r.status_code == 422
    assert 'name="actor" value="user"' in r.text and "collector:mdns" not in r.text
    # Success redirects back to the filtered view.
    b4 = service.update_device("user", dev.id, {"notes": "n"})
    r = _post(client, f"/history/{b4}/undo", {"actor": "user"})
    assert r.status_code == 303 and r.headers["location"].endswith("/history?actor=user")


def test_deep_scan_button_disabled_for_never(client: TestClient, service: Service) -> None:
    dev = _device(service, "nas-01")
    html = client.get(f"/devices/{dev.id}").text
    assert re.search(r'<button[^>]*id="deep-scan"(?![^>]*disabled)[^>]*>', html)
    service.update_device("user", dev.id, {"scan_policy": "never"})
    html = client.get(f"/devices/{dev.id}").text
    assert re.search(r'<button[^>]*id="deep-scan"[^>]*disabled[^>]*>', html)
    r = _post(client, f"/devices/{dev.id}/deep-scan")
    assert r.status_code == 409 and _is_html(r)
    assert "scan_policy=never" in r.text


def test_status_shows_failing_collector(client: TestClient, db: sqlite3.Connection) -> None:
    with db:
        db.execute(
            "INSERT INTO collector_status(name, last_ok, last_error, consecutive_failures)"
            " VALUES ('arp', NULL, 'boom ***', 3), ('mdns', '2026-01-01T00:00:00Z', NULL, 0)"
        )
    r = client.get("/status")
    assert r.status_code == 200 and _is_html(r)
    arp = r.text.split('id="collector-arp"', 1)[1].split("</tr>", 1)[0]
    mdns = r.text.split('id="collector-mdns"', 1)[1].split("</tr>", 1)[0]
    assert "chip fail" in arp and "boom ***" in arp and ">3<" in arp
    assert "chip ok" in mdns and "chip fail" not in mdns
    assert "44" in r.text  # device count


# ------------------------------------------------------------------- CSRF


def test_csrf_cookie_attributes(client: TestClient, app: FastAPI) -> None:
    r = client.get("/")
    cookie = r.headers["set-cookie"].lower()
    assert "atlas_csrf=" in cookie and "samesite=strict" in cookie
    assert "httponly" in cookie and "path=/" in cookie and "secure" not in cookie
    token = client.cookies["atlas_csrf"]
    assert f'name="csrf" value="{token}"' in client.get("/inbox").text
    # Present cookie: not re-set.
    assert "set-cookie" not in client.get("/inbox").headers
    with TestClient(app, base_url="https://testserver") as tls:
        assert "secure" in tls.get("/").headers["set-cookie"].lower()


POST_ROUTES = (
    "device_save",
    "deep_scan",
    "inbox_known",
    "inbox_unwanted",
    "inbox_name",
    "claim",
    "undo",
    "find_claim",
    "ble_unclaim",
    "scanner_link",
    "find_hide",
    "ble_unhide",
)


class _NoopRunner:
    async def __call__(self, argv: list[str], timeout_s: float) -> str:
        return "<nmaprun/>"


def _post_case(name: str, service: Service, app: FastAPI) -> tuple[str, dict[str, str]]:
    """A valid (url, form) for each state-changing page POST, minus the token."""
    dev = _device(service, "Thermostat")
    if name == "device_save":
        return f"/devices/{dev.id}", _device_form(_view(service, dev.id), name="Renamed")
    if name == "deep_scan":
        app.state.deep_scan_runner = _NoopRunner()
        return f"/devices/{dev.id}/deep-scan", {}
    if name in ("inbox_known", "inbox_unwanted"):
        return f"/inbox/{dev.id}/{name.split('_')[1]}", {}
    if name == "inbox_name":
        return f"/inbox/{dev.id}/name", {"name": "Renamed"}
    if name == "claim":
        a, b = q.list_devices(service.conn, q="office-laptop", limit=10)
        iface = _view(service, b.id).interfaces[0].id
        return f"/interfaces/{iface}/claim", {"device_id": str(a.id)}
    if name == "scanner_link":
        service.upsert_scanners({"00:00:5e:00:53:aa": "proxy"}, service.clock())
        with service.lock:
            sid = int(service.conn.execute("SELECT id FROM ble_scanner").fetchone()[0])
        return f"/status/scanners/{sid}/link", {"device_id": str(dev.id)}
    if name in ("find_claim", "ble_unclaim", "find_hide", "ble_unhide"):
        return _ble_case(name, service, app, dev.id)
    assert name == "undo"
    batch = service.update_device("system", dev.id, {"owner": "Sam"})
    return f"/history/{batch}/undo", {}


def _ble_case(
    name: str, service: Service, app: FastAPI, device_id: int
) -> tuple[str, dict[str, str]]:
    ident = Identity("address", "00:00:5e:00:53:01")
    if name in ("find_claim", "find_hide"):

        class _Agg:
            def candidates(self) -> list[Candidate]:
                now = service.clock()
                return [Candidate(ident, "Tag", -50, "00:00:5e:00:53:aa", now, now, 1, None)]

        class _Runtime:
            aggregator = _Agg()

            def is_hidden(self, identity: Identity) -> bool:
                return False

            def vendor(self, address: str) -> str | None:
                return None

        app.state.bluetooth = _Runtime()
        if name == "find_hide":
            return "/find/hide", {"identity": ident.key()}
        return "/find/claim", {"identity": ident.key(), "device_id": str(device_id)}
    if name == "ble_unhide":
        hidden_id, _ = service.hide_ble("user", ident, "Tag")
        return f"/status/ble-hidden/{hidden_id}/unhide", {}
    service.claim_ble("user", ident, device_id=device_id)
    with service.lock:
        iid = int(service.conn.execute("SELECT id FROM ble_identity").fetchone()[0])
    return f"/devices/{device_id}/ble/{iid}/unclaim", {}


def _last_batch(service: Service) -> int:
    with service.lock:
        return int(service.conn.execute("SELECT coalesce(max(id), 0) FROM batch").fetchone()[0])


@pytest.mark.parametrize("route", POST_ROUTES)
def test_csrf_required_on_every_post(
    client: TestClient, service: Service, app: FastAPI, route: str
) -> None:
    url, data = _post_case(route, service, app)
    token = _token(client)
    before = _last_batch(service)
    tasks_before = len(app.state.deep_scan_tasks)
    # Missing token, wrong token: 403 HTML, nothing written.
    r = client.post(url, data=data, follow_redirects=False)
    assert r.status_code == 403 and _is_html(r)
    r = client.post(url, data={**data, "csrf": "wrong"}, follow_redirects=False)
    assert r.status_code == 403
    # A token with no cookie, or a short injected cookie, is refused too.
    client.cookies.clear()
    assert client.post(url, data={**data, "csrf": token}).status_code == 403
    client.cookies.set("atlas_csrf", "x")
    assert client.post(url, data={**data, "csrf": "x"}).status_code == 403
    assert _last_batch(service) == before
    assert len(app.state.deep_scan_tasks) == tasks_before
    client.cookies.clear()
    # With the token (hidden field): the write goes through.
    r = _post(client, url, data)
    assert r.status_code == 303, (route, r.text[:500])
    if route != "deep_scan":
        assert _last_batch(service) > before


def test_csrf_header_works(client: TestClient, service: Service) -> None:
    dev = _device(service, "Thermostat")
    token = _token(client)
    r = client.post(
        f"/inbox/{dev.id}/known", headers={"X-CSRF-Token": token}, follow_redirects=False
    )
    assert r.status_code == 303
    assert _view(service, dev.id).trust == "known"


# -------------------------------------------------------------------- XSS


def test_untrusted_names_are_escaped(client: TestClient, service: Service) -> None:
    dev = _device(service, "Thermostat")
    service.update_device("user", dev.id, {"name": XSS, "notes": XSS, "owner": XSS})
    service.set_place("user", dev.id, XSS)
    service.update_device("user", _device(service, "nas-01").id, {"trust": "known"})
    for url in ("/", "/partials/devices", f"/devices/{dev.id}", "/inbox", "/history"):
        html = client.get(url).text
        assert XSS not in html, url
        assert XSS_ESCAPED in html, url


# ----------------------------------------------------------------- errors


def test_page_errors_are_html(client: TestClient) -> None:
    for url, status in (
        ("/devices/999999", 404),
        ("/devices/abc", 422),
        ("/no-such-page", 404),
    ):
        r = client.get(url)
        assert r.status_code == status, url
        assert _is_html(r), url
        assert "<!doctype html>" in r.text.lower()
    assert _post(client, "/devices/999999", {"name": "x"}).status_code == 404
    assert _post(client, "/history/999999/undo").status_code == 404
    # The API keeps JSON.
    r = client.get("/api/v1/devices/999999")
    assert r.status_code == 404 and r.json() == {"detail": "no device with id 999999"}
    assert client.get("/api/v1/nope").json() == {"detail": "Not Found"}
    assert client.get("/api/v1/devices/abc").status_code == 422
    assert isinstance(client.get("/api/v1/devices/abc").json()["detail"], list)


def test_device_form_value_error_rerenders(client: TestClient, service: Service) -> None:
    dev = _device(service, "nas-01")
    form = _device_form(_view(service, dev.id), name="Typed name", trust="maybe")
    r = _post(client, f"/devices/{dev.id}", form)
    assert r.status_code == 422 and _is_html(r)
    assert "trust must be one of" in r.text
    assert 'value="Typed name"' in r.text  # the user's input is kept
    assert _view(service, dev.id).name == "nas-01"


def test_device_form_clears_place_and_text(client: TestClient, service: Service) -> None:
    dev = _device(service, "nas-01")
    service.set_place("user", dev.id, "Closet")
    service.update_device("user", dev.id, {"owner": "Sam"})
    r = _post(
        client, f"/devices/{dev.id}", _device_form(_view(service, dev.id), place="", owner="")
    )
    assert r.status_code == 303
    v = _view(service, dev.id)
    assert v.place is None and v.owner is None
    # Nothing changed: no new batch.
    with service.lock:
        before = q.recent_changes(service.conn, limit=1)[0].batch_id
    assert _post(client, f"/devices/{dev.id}", _device_form(v)).status_code == 303
    with service.lock:
        assert q.recent_changes(service.conn, limit=1)[0].batch_id == before


def test_undo_conflict_lists_batches(client: TestClient, service: Service) -> None:
    dev = _device(service, "nas-01")
    b1 = service.update_device("user", dev.id, {"name": "A"})
    b2 = service.update_device("user", dev.id, {"name": "B"})
    r = _post(client, f"/history/{b1}/undo")
    assert r.status_code == 409 and _is_html(r)
    msg = r.text.split('class="flash error"', 1)[1].split("</", 1)[0]
    assert f"#{b2}" in msg
    assert _view(service, dev.id).name == "B"


def test_claim_from_inbox(client: TestClient, service: Service) -> None:
    a, b = (d for d in q.list_devices(service.conn, q="office-laptop", limit=10))
    service.update_device("user", a.id, {"trust": "known"})
    iface = _view(service, b.id).interfaces[0].id
    html = client.get("/inbox").text
    assert f'action="/interfaces/{iface}/claim"' in html
    # Refusal: claiming onto the device that already owns it shows inline (422).
    r = _post(client, f"/interfaces/{iface}/claim", {"device_id": str(b.id)})
    assert r.status_code == 422 and _is_html(r)
    assert "already belongs" in r.text
    r = _post(client, f"/interfaces/{iface}/claim", {"device_id": str(a.id)})
    assert r.status_code == 303 and r.headers["location"].endswith("/inbox")
    assert iface in {i.id for i in _view(service, a.id).interfaces}
    assert _post(client, f"/interfaces/{iface}/claim", {"device_id": "999999"}).status_code == 404
    assert _post(client, f"/interfaces/{iface}/claim", {"device_id": "x"}).status_code == 422


# ---------------------------------------------------------------- filters


def test_search_box_finds_by_ip_and_mac(client: TestClient, service: Service) -> None:
    """Ruling 45: the device search box matches IPv4 and MAC too."""
    with service.lock:
        d = next(r for r in q.list_devices(service.conn, limit=1000) if r.ipv4 and r.macs)
    page = client.get("/", params={"q": d.ipv4})
    assert page.status_code == 200
    assert page.text.count('class="device-row') == 1
    assert f'href="/devices/{d.id}"' in page.text
    part = client.get("/partials/devices", params={"q": d.macs[0].upper()})
    assert f'href="/devices/{d.id}"' in part.text
    assert 'placeholder="Search name, IP, MAC, vendor"' in page.text


def test_partial_keeps_filters(client: TestClient, service: Service) -> None:
    page = client.get("/", params={"q": "cam", "trust": "new", "online": "true"})
    assert page.status_code == 200
    m = re.search(r'hx-get="([^"]*/partials/devices[^"]*)"', page.text)
    assert m is not None
    url = m.group(1).replace("&amp;", "&")
    assert "q=cam" in url and "trust=new" in url and "online=true" in url
    assert 'hx-trigger="atlas:devices from:body, every 60s"' in page.text
    assert page.text.count('class="device-row') == 4
    part = client.get(url)
    assert part.status_code == 200
    assert "<html" not in part.text and "<nav" not in part.text
    assert part.text.count('class="device-row') == 4
    assert all("cam" in n.lower() for n in re.findall(r'class="name">([^<]*)<', part.text))
    off = client.get("/partials/devices", params={"online": "false"})
    assert off.text.count('class="device-row') == 0
    # Empty filter values from the GET form are "no filter".
    blank = client.get("/", params={"q": "", "type": "", "online": "", "trust": ""})
    assert blank.text.count('class="device-row') == 44
    assert client.get("/", params={"online": "perhaps"}).status_code == 422


def test_device_page_tables_and_deep_scan_start(
    client: TestClient, service: Service, app: FastAPI
) -> None:
    class FakeRunner:
        calls: list[list[str]] = []

        async def __call__(self, argv: list[str], timeout_s: float) -> str:
            self.calls.append(argv)
            return "<nmaprun/>"

    runner = FakeRunner()
    app.state.deep_scan_runner = runner
    dev = _device(service, "nas-01")
    html = client.get(f"/devices/{dev.id}").text
    assert "Interfaces" in html and "IP history" in html and "Services" in html
    assert dev.ipv4 is not None and dev.ipv4 in html
    r = _post(client, f"/devices/{dev.id}/deep-scan")
    assert r.status_code == 303 and "scan=started" in r.headers["location"]
    deadline = time.monotonic() + 5
    while not runner.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert runner.calls and runner.calls[0][-1] == dev.ipv4
    assert "Deep scan started" in client.get(r.headers["location"]).text


def _wait_scan_done(app: FastAPI, device_id: int) -> Any:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = app.state.deep_scan_status.get(device_id)
        if status is not None and status.state != "running":
            return status
        time.sleep(0.01)
    raise AssertionError("deep scan did not finish")


def _scan_status_text(client: TestClient, device_id: int) -> str:
    html = client.get(f"/devices/{device_id}").text
    m = re.search(r'<p id="deep-scan-status"[^>]*>(.*?)</p>', html, re.S)
    assert m is not None
    return re.sub(r"<[^>]+>|\s+", " ", m.group(1)).strip()


def test_device_page_shows_deep_scan_running_then_finished(
    client: TestClient, service: Service, app: FastAPI
) -> None:
    release = threading.Event()

    async def runner(argv: list[str], timeout_s: float) -> str:
        while not release.is_set():
            await asyncio.sleep(0.01)
        ip = argv[-1]
        ports = "".join(
            f'<port protocol="tcp" portid="{n}"><state state="open"/>'
            f'<service name="http" product="nginx"/></port>'
            for n in (80, 8765)
        )
        return (
            f'<nmaprun><host><status state="up"/><address addr="{ip}" addrtype="ipv4"/>'
            f"<ports>{ports}</ports></host></nmaprun>"
        )

    app.state.deep_scan_runner = runner
    dev = _device(service, "nas-01")
    assert 'id="deep-scan-status"' not in client.get(f"/devices/{dev.id}").text
    assert _post(client, f"/devices/{dev.id}/deep-scan").status_code == 303
    assert _scan_status_text(client, dev.id).startswith("Running since")
    release.set()
    assert _wait_scan_done(app, dev.id).state == "finished"
    text = _scan_status_text(client, dev.id)
    assert text.startswith("Last scan finished") and "2 open ports" in text
    html = client.get(f"/devices/{dev.id}").text
    assert ">8765/tcp<" in html


def test_device_page_shows_deep_scan_failure(
    client: TestClient, service: Service, app: FastAPI
) -> None:
    async def runner(argv: list[str], timeout_s: float) -> str:
        raise CollectorError("nmap exited 1: NSE: failed to initialize the script engine: <x>")

    app.state.deep_scan_runner = runner
    dev = _device(service, "nas-01")
    _post(client, f"/devices/{dev.id}/deep-scan")
    assert _wait_scan_done(app, dev.id).state == "failed"
    html = client.get(f"/devices/{dev.id}").text
    assert 'class="error-text"' in html and "&lt;x&gt;" in html
    text = _scan_status_text(client, dev.id)
    assert text.startswith("Last scan failed")
    assert "CollectorError: nmap exited 1: NSE: failed to initialize the script engine" in text


# ------------------------------------------------------------------ AP node


def test_ap_node_shows_owning_device(
    client: TestClient, service: Service, db: sqlite3.Connection
) -> None:
    mesh = _device(service, "mesh-node-upstairs")
    thermo = _device(service, "Thermostat")
    assert thermo.ap_node == "00:00:5e:00:53:02"
    link = f'<a href="/devices/{mesh.id}" title="00:00:5e:00:53:02">mesh-node-upstairs</a>'
    page = client.get("/")
    row = page.text.split(f'id="device-{thermo.id}"', 1)[1].split("</tr>", 1)[0]
    assert link in row
    part = client.get("/partials/devices", params={"q": "thermostat"}).text
    assert link in part
    assert link in client.get(f"/devices/{thermo.id}").text
    # The ap_node filter still takes the MAC.
    f = client.get("/", params={"ap_node": "00:00:5e:00:53:02"}).text
    assert f'id="device-{thermo.id}"' in f
    assert 'value="00:00:5e:00:53:02"' in f
    # An AP MAC no device owns renders as plain text.
    with db:
        db.execute(
            "UPDATE interface SET ap_node = '00:00:5e:00:53:fe' WHERE device_id = ?", (thermo.id,)
        )
    row = client.get("/").text.split(f'id="device-{thermo.id}"', 1)[1].split("</tr>", 1)[0]
    assert "00:00:5e:00:53:fe" in row and 'title="00:00:5e:00:53:fe"' not in row
    dev_html = client.get(f"/devices/{thermo.id}").text
    assert "00:00:5e:00:53:fe" in dev_html and 'title="00:00:5e:00:53:fe"' not in dev_html


def test_arp_only_router_shows_mac(client: TestClient, service: Service) -> None:
    router = _device(service, "ICANN IANA .1")
    assert router.macs == ["00:00:5e:00:53:01"]
    row = client.get("/").text.split(f'id="device-{router.id}"', 1)[1].split("</tr>", 1)[0]
    assert "00:00:5e:00:53:01" in row


# ------------------------------------------------------------ forget device


def test_forget_confirmation_needs_no_javascript_and_forgets(
    client: TestClient, service: Service
) -> None:
    dev = _device(service, "Thermostat")
    page = client.get(f"/devices/{dev.id}")
    assert f'href="/devices/{dev.id}/forget"' in page.text
    confirm = client.get(f"/devices/{dev.id}/forget")
    assert confirm.status_code == 200
    assert "comes back as a new device" in confirm.text
    assert "confirm(" not in confirm.text and "onclick" not in confirm.text
    assert f'action="/devices/{dev.id}/forget"' in confirm.text
    # The GET changed nothing.
    assert _view(service, dev.id).name == "Thermostat"
    r = _post(client, f"/devices/{dev.id}/forget", {"next": "devices"})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get(f"/devices/{dev.id}").status_code == 404
    batch = service.conn.execute("select max(id) from batch").fetchone()[0]
    service.undo("user", batch)
    assert _view(service, dev.id).name == "Thermostat"


def test_forget_requires_csrf(client: TestClient, service: Service) -> None:
    dev = _device(service, "Thermostat")
    r = client.post(f"/devices/{dev.id}/forget", data={}, follow_redirects=False)
    assert r.status_code == 403
    assert _view(service, dev.id).name == "Thermostat"


def test_forget_from_inbox_returns_to_inbox_and_refusal_shows_error(
    client: TestClient, service: Service
) -> None:
    inbox = client.get("/inbox")
    ids = re.findall(r'href="/devices/(\d+)/forget\?next=inbox"', inbox.text)
    assert ids
    dev = int(ids[0])
    assert 'name="next" value="inbox"' in client.get(f"/devices/{dev}/forget?next=inbox").text
    other = _device(service, "Thermostat").id
    service.add_link("user", dev, other if other != dev else dev + 1, "wired")
    r = _post(client, f"/devices/{dev}/forget", {"next": "inbox"})
    assert r.status_code == 422 and "has links" in r.text
    service.remove_link("user", service.conn.execute("select id from link").fetchone()[0])
    r = _post(client, f"/devices/{dev}/forget", {"next": "inbox"})
    assert r.status_code == 303 and r.headers["location"] == "/inbox"


# ----------------------------------------------------- domain errors versus bugs


@pytest.mark.parametrize("exc", [KeyError("secret_column"), ValueError("secret_column")])
def test_bare_errors_on_a_page_are_a_logged_500(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(q, "get_device", boom)
    with caplog.at_level(logging.ERROR, logger="lanscape_atlas.errors"):
        r = client.get("/devices/1")
    assert r.status_code == 500 and _is_html(r)
    assert "internal error" in r.text and "secret_column" not in r.text
    records = [rec for rec in caplog.records if rec.name == "lanscape_atlas.errors"]
    assert len(records) == 1 and records[0].exc_info is not None


def test_bare_value_error_in_a_form_post_is_not_shown_inline(
    client: TestClient,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only Invalid renders inline as a 422; a bare ValueError from the service is a 500."""
    with service.lock:
        dev = q.list_devices(service.conn, limit=1)[0]

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("secret_column")

    monkeypatch.setattr(Service, "forget_device", boom)
    with caplog.at_level(logging.ERROR, logger="lanscape_atlas.errors"):
        r = _post(client, f"/devices/{dev.id}/forget")
    assert r.status_code == 500 and "secret_column" not in r.text
    assert any(rec.name == "lanscape_atlas.errors" for rec in caplog.records)


def test_known_domain_errors_keep_status_and_message_on_pages(client: TestClient) -> None:
    r = client.get("/devices/999999")
    assert r.status_code == 404 and "no device with id 999999" in r.text
    r = _post(client, "/devices/999999", {"name": "x"})
    assert r.status_code == 404 and "no device with id 999999" in r.text
    r = _post(client, "/status/scanners/1/link", {"device_id": "x"})
    assert r.status_code == 422 and "device_id must be a number or empty" in r.text


def test_status_shows_last_ingest_counts(client: TestClient, db: sqlite3.Connection) -> None:
    with db:
        db.execute(
            "INSERT INTO collector_status(name, last_ok, consecutive_failures, run_at,"
            " run_created, run_updated, run_unattached, run_dropped)"
            " VALUES ('arp', '2026-01-01T00:00:00Z', 0, '2026-01-01T00:00:00Z', 4, 5, 6, 7),"
            " ('mdns', '2026-01-01T00:00:00Z', 0, NULL, NULL, NULL, NULL, NULL)"
        )
    r = client.get("/status")
    assert r.status_code == 200 and _is_html(r)
    runs = r.text.split('id="collector-runs"', 1)[1].split("</table>", 1)[0]
    assert "run-arp" in runs and "run-mdns" not in runs
    arp = runs.split('id="run-arp"', 1)[1].split("</tr>", 1)[0]
    assert [int(n) for n in re.findall(r'class="num">(\d+)<', arp)] == [4, 5, 6, 7]


def test_status_has_no_run_block_before_any_ingest(
    client: TestClient, db: sqlite3.Connection
) -> None:
    with db:
        db.execute("INSERT INTO collector_status(name, consecutive_failures) VALUES ('arp', 0)")
    r = client.get("/status")
    assert r.status_code == 200 and 'id="collector-runs"' not in r.text


# ----------------------------------------------------------------- paging


def _row_ids(html: str) -> list[int]:
    return [int(i) for i in re.findall(r'id="device-(\d+)"', html)]


def _add_placeholders(service: Service, n: int) -> None:
    for i in range(n):
        service.create_placeholder_device("user", f"Extra {i:03d}", "other")


def test_devices_page_pages_through_every_row(
    client: TestClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import devices

    monkeypatch.setattr(devices, "DEVICE_PAGE_SIZE", 10)
    with service.lock:
        total = q.count_devices(service.conn)
    assert total > 25
    first = client.get("/")
    assert f'<span class="muted count">{total}</span>' in first.text
    assert f"Showing 1 to 10 of {total} devices" in first.text
    assert "Page 1 of" in first.text and 'rel="prev"' not in first.text
    assert 'rel="next" href="?page=2"' in first.text

    seen: list[int] = []
    page = 1
    while True:
        html = client.get("/", params={"page": page}).text
        seen += _row_ids(html)
        if 'rel="next"' not in html:
            break
        page += 1
    assert len(seen) == total == len(set(seen))
    # The last page says how many it holds and links back, not forward.
    assert f"to {total} of {total} devices" in html and 'rel="prev"' in html
    # A page past the end shows the last page; garbage is a 422, not a 500.
    assert client.get("/", params={"page": 9999}).text.count('class="device-row') == len(
        _row_ids(html)
    )
    assert client.get("/", params={"page": 0}).status_code == 422
    assert client.get("/", params={"page": "x"}).status_code == 422


def test_devices_paging_keeps_filter_and_sort(
    client: TestClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import devices

    monkeypatch.setattr(devices, "DEVICE_PAGE_SIZE", 10)
    _add_placeholders(service, 25)
    with service.lock:
        extras = q.count_devices(service.conn, q="Extra")
    assert extras == 25
    html = client.get("/", params={"q": "Extra", "sort": "name", "dir": "desc"}).text
    assert 'count">25<' in html and "Showing 1 to 10 of 25 devices" in html
    nxt = re.search(r'rel="next" href="([^"]+)"', html)
    assert nxt
    link = nxt.group(1).replace("&amp;", "&")
    assert "q=Extra" in link and "sort=name" in link and "dir=desc" in link and "page=2" in link
    # Sorted by name descending across pages, not within each page.
    names: list[str] = []
    for n in (1, 2, 3):
        html = client.get("/", params={"q": "Extra", "sort": "name", "dir": "desc", "page": n}).text
        names += re.findall(r'class="name"[^>]*>(Extra \d+)<', html)
    assert names == [f"Extra {i:03d}" for i in range(24, -1, -1)]
    # The sort links start over at page 1; the refresh keeps the page being shown.
    p2 = client.get("/", params={"q": "Extra", "page": 2}).text
    assert "page=" not in re.search(r'<th><a href="\?([^"]*sort=name[^"]*)"', p2).group(1)  # type: ignore[union-attr]
    assert "partials/devices?q=Extra&amp;page=2" in p2
    part = client.get("/partials/devices", params={"q": "Extra", "page": 3}).text
    assert part.count('class="device-row') == 5


def test_devices_page_small_list_has_no_pager(client: TestClient) -> None:
    html = client.get("/").text
    assert 'class="pager"' not in html
    assert 'class="device-row' in html


def test_devices_page_real_page_size_shows_true_total(client: TestClient, service: Service) -> None:
    from lanscape_atlas.web import devices

    with service.lock:
        have = q.count_devices(service.conn)
    _add_placeholders(service, devices.DEVICE_PAGE_SIZE + 5 - have)
    html = client.get("/").text
    n = devices.DEVICE_PAGE_SIZE + 5
    assert f'count">{n}<' in html
    assert len(_row_ids(html)) == devices.DEVICE_PAGE_SIZE
    assert f"Showing 1 to {devices.DEVICE_PAGE_SIZE} of {n} devices" in html
    assert len(_row_ids(client.get("/", params={"page": 2}).text)) == 5


def _first_devices(service: Service, n: int) -> list[int]:
    with service.lock:
        return [d.id for d in q.list_devices(service.conn, limit=n)]


def _edit_distinct_devices(service: Service, n: int) -> list[int]:
    """One user batch per device, so any of them can be undone on its own."""
    return [
        service.update_device("user", dev, {"notes": f"note {i}"})
        for i, dev in enumerate(_first_devices(service, n))
    ]


def _history_batches(html: str) -> list[int]:
    return [int(i) for i in re.findall(r'id="batch-(\d+)"', html)]


def test_history_pages_by_batch_and_never_splits_one(
    client: TestClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import history

    monkeypatch.setattr(history, "HISTORY_PAGE_SIZE", 3)
    dev = _device(service, "pve-host")
    batches = [service.update_device("user", dev.id, {"name": f"N{i}"}) for i in range(6)]
    wide = service.update_device("claude", dev.id, {"notes": "n", "owner": "o", "type": "t"})
    html1 = client.get("/history").text
    with service.lock:
        total, _ = q.history_batch_ids(service.conn, limit=1)
    assert f'count">{total}<' in html1
    assert f"Showing 1 to 3 of {total} batches" in html1
    shown = _history_batches(html1)
    assert shown[0] == wide and len(shown) == 3
    # The 3-change batch is on the page whole, even though it is one batch of three rows.
    section = html1.split(f'id="batch-{wide}"', 1)[1].split("</section>", 1)[0]
    assert section.count("<li>") == 3

    seen: list[int] = []
    n = 1
    while True:
        html = client.get("/history", params={"page": n}).text
        seen += _history_batches(html)
        if 'rel="next"' not in html:
            break
        n += 1
    assert seen == sorted(seen, reverse=True) and len(seen) == len(set(seen)) == total
    assert set(batches) <= set(seen)
    assert client.get("/history", params={"page": 999}).text.count('class="batch') == len(
        _history_batches(html)
    )
    assert client.get("/history", params={"page": 0}).status_code == 422


def test_history_paging_keeps_actor_and_undo_stays_on_the_page(
    client: TestClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import history

    monkeypatch.setattr(history, "HISTORY_PAGE_SIZE", 2)
    batches = _edit_distinct_devices(service, 5)
    service.update_device("claude", _first_devices(service, 1)[0], {"notes": "x"})
    html = client.get("/history", params={"actor": "user"}).text
    assert "Showing 1 to 2 of 5 batches" in html
    assert 'href="/history?actor=user&amp;page=2"' in html
    page2 = client.get("/history", params={"actor": "user", "page": 2}).text
    assert _history_batches(page2) == [batches[2], batches[1]]
    assert 'rel="prev" href="/history?actor=user&amp;page=1"' in page2
    # Undo from page 2 comes back to page 2 with the actor filter.
    form = page2.split(f'action="/history/{batches[2]}/undo"', 1)[1].split("</form>", 1)[0]
    assert 'name="page" value="2"' in form and 'name="actor" value="user"' in form
    r = _post(client, f"/history/{batches[2]}/undo", {"actor": "user", "page": "2"})
    assert r.status_code == 303 and r.headers["location"].endswith("/history?actor=user&page=2")
    # A refused undo (already undone) re-renders the page it came from.
    bad = _post(client, f"/history/{batches[2]}/undo", {"actor": "user", "page": "3"})
    assert bad.status_code == 422 and "Showing 5 to 6 of 6 batches" in bad.text


def test_history_page_only_loads_undo_links_for_shown_batches(
    client: TestClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import history

    monkeypatch.setattr(history, "HISTORY_PAGE_SIZE", 2)
    b = _edit_distinct_devices(service, 4)
    undo = service.undo("user", b[0])
    asked: list[Any] = []
    real = q.undo_links

    def spy(conn: Any, batch_ids: Any = None) -> Any:
        asked.append(None if batch_ids is None else list(batch_ids))
        return real(conn, batch_ids)

    monkeypatch.setattr(q, "undo_links", spy)
    html = client.get("/history").text
    assert asked == [[undo, b[3]]]  # never the whole table
    assert f"undoes #{b[0]}" in html
    # The undone batch lives on page 3 and still says so.
    assert (
        "undone"
        in client.get("/history", params={"page": 3})
        .text.split(f'id="batch-{b[0]}"', 1)[1]
        .split("</section>", 1)[0]
    )


# ------------------------------------------------- installable app and theme switch


def test_manifest_is_served_as_a_web_manifest(client: TestClient) -> None:
    html = client.get("/").text
    assert '<link rel="manifest" href="/static/manifest.webmanifest">' in html
    assert '<link rel="apple-touch-icon" href="/static/icon-180.png">' in html
    r = client.get("/static/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    manifest = r.json()
    assert manifest["name"] == "lanscape-atlas" and manifest["display"] == "standalone"
    # start_url and scope resolve against the manifest's URL, so they hold behind a path prefix.
    assert manifest["start_url"] == "../" and manifest["scope"] == "../"
    assert len(manifest["icons"]) == 2
    for icon in manifest["icons"]:
        # Icon paths are relative to the manifest too: they land under /static/.
        r = client.get(f"/static/{icon['src']}")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert r.content.startswith(b"\x89PNG\r\n\x1a\n")
        width, height = struct.unpack(">II", r.content[16:24])
        assert icon["sizes"] == f"{width}x{height}"


def test_app_icons_are_generated_and_only_sizes_we_serve(client: TestClient) -> None:
    for size in (180, 192, 512):
        r = client.get(f"/static/icon-{size}.png")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert r.headers["cache-control"] == "public, max-age=86400"
    assert client.get("/static/icon-64.png").status_code == 404


def test_icon_route_is_registered_before_the_static_mount(client: TestClient) -> None:
    """A Mount answers everything under its prefix, so the icon route must come first."""
    from lanscape_atlas.web import pages

    app = client.app
    assert isinstance(app, FastAPI)
    paths = [getattr(route, "path", None) for route in app.routes]
    assert paths.count(pages.ICON_ROUTE) == 1 and paths.count(pages.STATIC_MOUNT) == 1
    assert paths.index(pages.ICON_ROUTE) < paths.index(pages.STATIC_MOUNT)


def test_theme_script_is_synchronous_and_runs_before_the_stylesheet(client: TestClient) -> None:
    html = client.get("/").text
    # No defer or async: the saved choice must be on <html> before the stylesheet paints.
    assert '<script src="/static/theme.js"></script>' in html
    assert html.index('src="/static/theme.js"') < html.index('href="/static/app.css"')
    assert html.index('src="/static/theme.js"') < html.index('src="/static/htmx.min.js"')
    assert "<script>" not in html  # the policy forbids inline script
    for value in ("system", "light", "dark"):
        assert f'name="theme" value="{value}"' in html
    assert 'value="system" checked>' in html
    assert client.get("/static/theme.js").status_code == 200


# ------------------------------------------------------- Inbox: bulk and claim search


def _inbox_ids(client: TestClient) -> list[int]:
    html = client.get("/inbox").text
    return [int(m) for m in re.findall(r'<article class="inbox-item card" id="inbox-(\d+)"', html)]


def _ticked(html: str) -> int:
    boxes = re.findall(r'<input type="checkbox" form="inbox-bulk"[^>]*>', html)
    return sum(" checked" in b for b in boxes)


def _batch_count(service: Service) -> int:
    with service.lock:
        return int(service.conn.execute("SELECT count(*) FROM batch").fetchone()[0])


def _trust_of(service: Service, ids: list[int]) -> list[str]:
    return [_view(service, i).trust for i in ids]


def test_inbox_rows_have_checkboxes_tied_to_the_bulk_form(client: TestClient) -> None:
    html = client.get("/inbox").text
    ids = _inbox_ids(client)
    assert len(ids) == 44
    # The checkbox sits outside the bulk form (forms do not nest): it is tied by form=.
    assert html.count('type="checkbox" form="inbox-bulk" name="device_id"') == len(ids)
    assert 'id="inbox-bulk" class="inbox-bulk" method="post" action="/inbox/bulk"' in html
    assert 'name="action" value="known"' in html and 'name="action" value="unwanted"' in html
    assert _ticked(html) == 0
    # Without JavaScript, "Select all" is a link that renders every box ticked.
    assert 'href="/inbox?select=all"' in html
    ticked = client.get("/inbox", params={"select": "all"}).text
    assert _ticked(ticked) == len(ids)
    assert _ticked(client.get("/inbox", params={"select": "nope"}).text) == 0


def test_inbox_has_no_live_refresh_that_could_clear_ticked_boxes(client: TestClient) -> None:
    html = client.get("/inbox").text
    assert "hx-get" not in html and "hx-trigger" not in html and "atlas:devices" not in html
    js = client.get("/static/atlas-inbox.js").text
    assert "atlas:" not in js and "innerHTML" not in js


def test_inbox_bulk_marks_selected_in_one_batch_with_one_undo(
    client: TestClient, service: Service
) -> None:
    ids = _inbox_ids(client)
    chosen, others = ids[:3], ids[3:]
    before = _batch_count(service)
    r = _post(client, "/inbox/bulk", {"device_id": [str(i) for i in chosen], "action": "known"})
    assert r.status_code == 303 and r.headers["location"].endswith("/inbox")
    assert _batch_count(service) == before + 1
    assert _trust_of(service, chosen) == ["known"] * 3
    assert set(_trust_of(service, others)) == {"new"}
    assert _inbox_ids(client) == others
    with service.lock:
        batch = q.recent_changes(service.conn, limit=1)[0].batch_id
        assert {c.entity_id for c in q.recent_changes(service.conn, limit=10)} >= set(chosen)
    history = client.get("/history").text
    assert history.count(f'action="/history/{batch}/undo"') == 1  # one entry, one Undo
    assert _post(client, f"/history/{batch}/undo").status_code in (200, 303)
    assert _trust_of(service, chosen) == ["new"] * 3
    assert _inbox_ids(client) == ids


def test_inbox_bulk_unwanted_and_repeated_ids(client: TestClient, service: Service) -> None:
    ids = _inbox_ids(client)[:2]
    r = _post(
        client,
        "/inbox/bulk",
        {"device_id": [str(ids[0]), str(ids[0]), str(ids[1])], "action": "unwanted"},
    )
    assert r.status_code == 303
    assert _trust_of(service, ids) == ["unwanted"] * 2


def test_inbox_bulk_refusals_render_inline_and_write_nothing(
    client: TestClient, service: Service
) -> None:
    ids = _inbox_ids(client)
    before = _batch_count(service)
    cases: list[tuple[dict[str, Any], int, str]] = [
        ({"action": "known"}, 422, "tick at least one device"),
        ({"device_id": [str(ids[0])]}, 422, "choose Mark known or Mark unwanted"),
        ({"device_id": [str(ids[0])], "action": "forget"}, 422, "choose Mark known"),
        ({"device_id": [str(ids[0]), "x"], "action": "known"}, 422, "not a device id"),
        ({"device_id": [str(ids[0]), "0"], "action": "known"}, 422, "not a device id"),
        ({"device_id": [str(ids[0]), str(2**63)], "action": "known"}, 422, "not a device id"),
        (
            {"device_id": [str(ids[0]), "999999"], "action": "known"},
            404,
            "no device with id 999999",
        ),
    ]
    for data, status, message in cases:
        r = _post(client, "/inbox/bulk", data)
        assert r.status_code == status and _is_html(r), data
        assert 'class="flash error"' in r.text and message in r.text, data
        assert 'class="inbox-item' in r.text  # the page is still the Inbox
    too_many = [str(i) for i in range(1, 502)]
    r = _post(client, "/inbox/bulk", {"device_id": too_many, "action": "known"})
    assert r.status_code == 422 and "at most 500 devices" in r.text
    assert _batch_count(service) == before
    assert _view(service, ids[0]).trust == "new"


def test_inbox_bulk_needs_the_csrf_token(client: TestClient, service: Service) -> None:
    ids = _inbox_ids(client)
    _token(client)
    r = client.post("/inbox/bulk", data={"device_id": [str(ids[0])], "action": "known"})
    assert r.status_code == 403
    assert _view(service, ids[0]).trust == "new"


def _random_mac_pair(service: Service) -> tuple[q.DeviceSummary, q.DeviceSummary, int]:
    a, b = q.list_devices(service.conn, q="office-laptop", limit=10)
    return a, b, _view(service, b.id).interfaces[0].id


def test_inbox_claim_search_without_javascript(client: TestClient, service: Service) -> None:
    a, b, iface = _random_mac_pair(service)
    assert "<select" not in client.get("/inbox").text
    html = client.get("/inbox", params={"claim": iface, "q": "OFFICE"}).text
    # The field keeps what was typed and the ranked match is a button that POSTs the claim.
    assert 'name="q" value="OFFICE"' in html
    claim_form = html.split(f'action="/interfaces/{iface}/claim"', 1)[1].split("</form>", 1)[0]
    assert "Claim onto" in claim_form and f'name="device_id" value="{a.id}"' in claim_form
    assert f'value="{b.id}"' not in claim_form  # not the interface's own device
    r = _post(client, f"/interfaces/{iface}/claim", {"device_id": str(a.id)})
    assert r.status_code == 303
    assert iface in {i.id for i in _view(service, a.id).interfaces}


def test_inbox_claim_search_edge_cases(client: TestClient, service: Service) -> None:
    _a, _b, iface = _random_mac_pair(service)
    none = client.get("/inbox", params={"claim": iface, "q": "zzz-no-such-device"}).text
    assert "No other device matches" in none and "Claim onto" not in none
    quoted = client.get("/inbox", params={"claim": iface, "q": XSS}).text
    assert XSS not in quoted and XSS_ESCAPED in quoted
    # An interface that is not in the Inbox, or a blank query, shows no results.
    assert "Claim onto" not in client.get("/inbox", params={"claim": 999999, "q": "a"}).text
    assert "Claim onto" not in client.get("/inbox", params={"claim": iface, "q": "  "}).text
    assert client.get("/inbox", params={"claim": iface, "q": "x" * 101}).status_code == 422
    assert client.get("/inbox", params={"claim": "0", "q": "a"}).status_code == 422


def test_inbox_search_endpoint_ranks_like_the_other_search_boxes(
    client: TestClient, service: Service
) -> None:
    from lanscape_atlas.web.search import search_devices

    r = client.get("/inbox/search", params={"q": "office"})
    assert r.status_code == 200
    with service.lock:
        want = search_devices(service.conn, "office", window_min=service.ip_match_window_min)
    assert r.json() == want and want
    assert client.get("/inbox/search").json() == []
    assert client.get("/inbox/search", params={"q": "x" * 101}).status_code == 422
    assert set(r.json()[0]) == {"device_id", "name", "type"}


def test_inbox_page_loads_only_static_scripts(client: TestClient) -> None:
    html = client.get("/inbox").text
    assert "<script>" not in html and " onclick=" not in html
    for name in ("atlas-common", "atlas-http", "atlas-search", "atlas-inbox"):
        assert f'src="/static/{name}.js"' in html
        assert client.get(f"/static/{name}.js").status_code == 200


SHA = "0123456789abcdef0123456789abcdef01234567"


def test_status_shows_version_and_deployed_commit(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas import __version__, build_info

    stamp = tmp_path / ".deployed-commit"
    stamp.write_text(SHA + "\n")
    monkeypatch.setattr(build_info, "DEPLOYED_COMMIT_FILE", stamp)
    r = client.get("/status")
    assert r.status_code == 200
    assert f'<span class="mono">{__version__}</span>' in r.text
    assert f'<span class="mono">{SHA[:12]}</span>' in r.text
    assert "commit not recorded" not in r.text


def test_status_says_commit_not_recorded_without_stamp(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas import __version__, build_info

    monkeypatch.setattr(build_info, "DEPLOYED_COMMIT_FILE", tmp_path / "absent")
    r = client.get("/status")
    assert r.status_code == 200
    assert 'id="build"' in r.text and "lanscape-atlas" in r.text
    assert f'<span class="mono">{__version__}</span>, commit not recorded' in r.text


def test_openapi_version_is_the_package_version(client: TestClient) -> None:
    from lanscape_atlas import __version__

    spec = client.get("/api/openapi.json").json()
    assert spec["info"]["version"] == __version__


# ----------------------------------------------------------- devices export

EXPORT_HEADER = [
    "id", "name", "trust", "online", "type", "icon", "ipv4", "macs", "vendor", "place",
    "ap_node", "band", "services", "last_seen",
]  # fmt: skip


def _csv_rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def test_devices_export_csv_respects_the_filter(client: TestClient, service: Service) -> None:
    dev = _device(service, "Thermostat")
    service.update_device("user", dev.id, {"trust": "unwanted"})
    r = client.get("/devices/export.csv", params={"trust": "unwanted"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    assert r.headers["content-disposition"] == 'attachment; filename="devices.csv"'
    rows = _csv_rows(r.text)
    assert rows[0] == EXPORT_HEADER
    assert [row[0] for row in rows[1:]] == [str(dev.id)]
    assert rows[1][2] == "unwanted"
    # The same filters on the JSON export give the same devices.
    data = client.get("/devices/export.json", params={"trust": "unwanted"}).json()
    assert [d["id"] for d in data] == [dev.id]


def test_devices_export_is_not_capped_at_the_page_size(
    client: TestClient, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lanscape_atlas.web import devices

    monkeypatch.setattr(devices, "DEVICE_PAGE_SIZE", 10)
    _add_placeholders(service, 25)
    with service.lock:
        total = q.count_devices(service.conn)
    assert total > 25
    assert len(_row_ids(client.get("/").text)) == 10
    assert len(_csv_rows(client.get("/devices/export.csv").text)) - 1 == total
    assert len(client.get("/devices/export.json").json()) == total


def test_devices_export_keeps_the_sort(client: TestClient, service: Service) -> None:
    _add_placeholders(service, 3)
    params = {"q": "Extra", "sort": "name", "dir": "desc"}
    rows = _csv_rows(client.get("/devices/export.csv", params=params).text)
    assert [row[1] for row in rows[1:]] == ["Extra 002", "Extra 001", "Extra 000"]
    data = client.get("/devices/export.json", params=params).json()
    assert [d["name"] for d in data] == ["Extra 002", "Extra 001", "Extra 000"]


def test_devices_export_neutralises_spreadsheet_formulas(
    client: TestClient, service: Service
) -> None:
    hostile = ['=HYPERLINK("http://192.0.2.1")', "+SUM(1)", "-2+3", "@cmd"]
    for name in hostile:
        service.create_placeholder_device("user", name, "other")
    rows = _csv_rows(client.get("/devices/export.csv").text)
    names = {row[1] for row in rows[1:]}
    for name in hostile:
        assert "'" + name in names, name
    # Every cell that opens with an apostrophe defuses a formula; no other cell starts with one.
    for row in rows[1:]:
        for cell in row:
            assert not cell.startswith(("=", "+", "-", "@")), cell
    # JSON is not opened by a spreadsheet, so its values stay as they are.
    data = client.get("/devices/export.json", params={"q": "HYPERLINK"}).json()
    assert [d["name"] for d in data] == [hostile[0]]


def test_devices_export_json_shape_and_filename(client: TestClient) -> None:
    r = client.get("/devices/export.json")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/json"
    assert r.headers["content-disposition"] == 'attachment; filename="devices.json"'
    data = r.json()
    assert len(data) == 44
    assert list(data[0]) == EXPORT_HEADER
    assert isinstance(data[0]["macs"], list) and isinstance(data[0]["online"], bool)


def test_devices_export_bad_filter_is_422(client: TestClient) -> None:
    assert client.get("/devices/export.csv", params={"online": "maybe"}).status_code == 422
    assert client.get("/devices/export.json", params={"online": "maybe"}).status_code == 422


def test_devices_page_links_to_the_export_with_the_filters(client: TestClient) -> None:
    html = client.get("/", params={"q": "nas", "sort": "name", "dir": "desc"}).text
    assert 'href="/devices/export.csv?q=nas&amp;sort=name&amp;dir=desc"' in html
    assert 'href="/devices/export.json?q=nas&amp;sort=name&amp;dir=desc"' in html
    bare = client.get("/").text
    assert 'href="/devices/export.csv"' in bare
    export = html.split('class="muted export"')[1].split("</p>")[0]
    assert "<script" not in export and "onclick" not in export
