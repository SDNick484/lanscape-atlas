"""Task 8: IP reuse, online/offline presence and observation pruning; the Z-Wave freeze."""

from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import T0, dump_state
from helpers.fake_hubitat import fixture_json
from lanscape_atlas.clock import iso
from lanscape_atlas.events import EVENT_OFFLINE, EVENT_ONLINE
from lanscape_atlas.observation import Observation
from lanscape_atlas.zwave.parse import HubitatPoll, parse_details, parse_rooms

MAC_A = "00:00:5e:00:53:0a"
MAC_B = "00:00:5e:00:53:0b"
IP = "192.0.2.20"
IP2 = "192.0.2.21"


def obs(**kw):
    base = dict(
        source="arp", seen_at=T0, iface_kind=None, mac=None, ipv4=None, hostname=None, attrs={}
    )
    return Observation(**{**base, **kw})


def leases(db):
    return [
        (r["address"], r["ipv4"], r["first_seen"], r["last_seen"], r["closed"])
        for r in db.execute(
            "select i.address, l.ipv4, l.first_seen, l.last_seen, l.closed"
            " from ip_lease l join interface i on i.id = l.interface_id order by l.id"
        )
    ]


def open_owner(db, ipv4=IP):
    rows = db.execute(
        "select i.address from ip_lease l join interface i on i.id = l.interface_id"
        " where l.ipv4 = ? and l.closed = 0",
        (ipv4,),
    ).fetchall()
    assert len(rows) <= 1, rows
    return rows[0][0] if rows else None


def presence_events(bus):
    return [(e.name, e.payload) for e in bus.recorded if e.name in (EVENT_ONLINE, EVENT_OFFLINE)]


def online(db, device_id):
    return db.execute("select online from device where id = ?", (device_id,)).fetchone()[0]


# ------------------------------------------------------------------ IP reuse


def test_ip_moves_to_new_mac_closes_old_lease(ing, db, clock):
    ing.ingest([obs(mac=MAC_A, ipv4=IP)])
    t1 = T0 + timedelta(hours=1)
    clock.now = t1
    ing.ingest([obs(mac=MAC_B, ipv4=IP, seen_at=t1)])
    assert leases(db) == [
        (MAC_A, IP, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", 1),  # last_seen kept
        (MAC_B, IP, "2026-01-01T01:00:00Z", "2026-01-01T01:00:00Z", 0),
    ]
    # No merge: two devices.
    assert db.execute("select count(*) from device").fetchone()[0] == 2


def test_same_run_conflict_latest_seen_wins(ing, db):
    # Router (later) listed first; ARP (earlier) second: processing is by seen_at.
    router = obs(source="asusrouter", mac=MAC_B, ipv4=IP, seen_at=T0 + timedelta(seconds=30))
    arp = obs(source="arp", mac=MAC_A, ipv4=IP, seen_at=T0)
    ing.ingest([router, arp])
    assert open_owner(db) == MAC_B
    assert (MAC_A, IP, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", 1) in leases(db)


def test_same_seen_at_ties_keep_input_order(ing, db):
    ing.ingest([obs(mac=MAC_A, ipv4=IP), obs(source="asusrouter", mac=MAC_B, ipv4=IP)])
    assert open_owner(db) == MAC_B
    ing2 = [obs(source="x", mac=MAC_B, ipv4=IP2), obs(source="y", mac=MAC_A, ipv4=IP2)]
    ing.ingest(ing2)
    assert open_owner(db, IP2) == MAC_A


def test_older_observation_does_not_steal_lease_back(ing, db, clock):
    t1 = T0 + timedelta(minutes=5)
    clock.now = t1
    ing.ingest([obs(source="asusrouter", mac=MAC_B, ipv4=IP, seen_at=t1)])
    # A late ARP report from before B took the address.
    ing.ingest([obs(source="arp", mac=MAC_A, ipv4=IP, seen_at=T0)])
    assert open_owner(db) == MAC_B
    assert leases(db) == [
        (MAC_B, IP, "2026-01-01T00:05:00Z", "2026-01-01T00:05:00Z", 0),
        (MAC_A, IP, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", 1),  # history only
    ]


def test_owner_seen_again_reopens_its_lease(ing, db, clock):
    ing.ingest([obs(mac=MAC_A, ipv4=IP)])
    clock.advance(minutes=5)
    ing.ingest([obs(mac=MAC_B, ipv4=IP, seen_at=clock())])
    clock.advance(minutes=5)
    ing.ingest([obs(mac=MAC_A, ipv4=IP, seen_at=clock())])
    assert open_owner(db) == MAC_A
    # A's earlier lease is reopened rather than a third row inserted (issue #23).
    assert [row[4] for row in leases(db)] == [0, 1]


def test_ip_only_observation_attaches_to_current_owner(ing, db):
    ing.ingest(
        [
            obs(mac=MAC_A, ipv4=IP),
            obs(source="asusrouter", mac=MAC_B, ipv4=IP, seen_at=T0 + timedelta(seconds=30)),
            obs(source="mdns", ipv4=IP, hostname="Kitchen", seen_at=T0 + timedelta(seconds=40)),
        ]
    )
    iface = db.execute(
        "select i.address from observation o join interface i on i.id = o.interface_id"
        " where o.source = 'mdns'"
    ).fetchone()[0]
    assert iface == MAC_B


# ------------------------------------------------------------------ presence


def test_new_device_goes_online(ing, db, bus):
    ing.ingest([obs(mac=MAC_A)])
    assert online(db, 1) == 1
    assert presence_events(bus) == [(EVENT_ONLINE, {"device_id": 1})]


def test_goes_offline_after_grace(ing, db, bus, clock):
    ing.ingest([obs(mac=MAC_A)])
    ing.refresh_presence(T0 + timedelta(minutes=10))  # boundary: still online
    assert online(db, 1) == 1
    clock.now = T0 + timedelta(minutes=10, seconds=1)
    ing.refresh_presence()
    assert online(db, 1) == 0
    assert presence_events(bus) == [
        (EVENT_ONLINE, {"device_id": 1}),
        (EVENT_OFFLINE, {"device_id": 1}),
    ]


def test_phone_grace_is_30_min(ing, db, svc, clock):
    ing.ingest([obs(mac=MAC_A), obs(mac=MAC_B)])
    svc.update_device("user", 1, {"type": "phone"})
    clock.now = T0 + timedelta(minutes=29)
    ing.refresh_presence()
    assert (online(db, 1), online(db, 2)) == (1, 0)
    clock.now = T0 + timedelta(minutes=31)
    ing.refresh_presence()
    assert online(db, 1) == 0


@pytest.mark.parametrize("dtype", ["tablet", "laptop"])
def test_tablet_and_laptop_grace_is_30_min(ing, db, svc, dtype):
    ing.ingest([obs(mac=MAC_A)])
    svc.update_device("user", 1, {"type": dtype})
    ing.refresh_presence(T0 + timedelta(minutes=29))
    assert online(db, 1) == 1


def test_online_event_only_on_transition(ing, db, bus, clock):
    ing.ingest([obs(mac=MAC_A)])
    clock.advance(minutes=1)
    ing.ingest([obs(mac=MAC_A, seen_at=clock())])
    ing.refresh_presence()
    ing.refresh_presence()
    assert presence_events(bus) == [(EVENT_ONLINE, {"device_id": 1})]
    clock.advance(minutes=30)
    ing.refresh_presence()
    ing.refresh_presence()
    clock.advance(minutes=1)
    ing.ingest([obs(mac=MAC_A, seen_at=clock())])
    assert presence_events(bus) == [
        (EVENT_ONLINE, {"device_id": 1}),
        (EVENT_OFFLINE, {"device_id": 1}),
        (EVENT_ONLINE, {"device_id": 1}),
    ]


def test_presence_uses_max_interface_last_seen(ing, db, svc, clock):
    ing.ingest([obs(mac=MAC_A), obs(mac=MAC_B, seen_at=T0 + timedelta(minutes=8))])
    svc.claim_interface("user", 2, 1)
    clock.now = T0 + timedelta(minutes=15)
    ing.refresh_presence()
    assert online(db, 1) == 1  # MAC_B, seen at +8 min, is within 10 min


def test_placeholder_never_online_no_events(ing, db, svc, bus, make_device):
    dev, _ = svc.create_placeholder_device("user", "Switch", "switch")
    stale = make_device(online=1)  # interface-less but marked online
    bus.recorded.clear()
    ing.refresh_presence()
    assert (online(db, dev), online(db, stale)) == (0, 0)
    assert presence_events(bus) == []


def test_presence_not_logged_in_change(ing, db, clock):
    ing.ingest([obs(mac=MAC_A)])
    before = db.execute("select count(*) from change").fetchone()[0]
    clock.advance(hours=1)
    ing.refresh_presence()
    assert online(db, 1) == 0
    assert db.execute("select count(*) from change").fetchone()[0] == before
    assert db.execute("select count(*) from field_source where field = 'online'").fetchone()[0] == 0


def test_presence_events_published_after_commit(ing, db, bus, clock):
    seen = []
    bus.subscribe(EVENT_ONLINE, lambda e: seen.append((db.in_transaction, online(db, 1))))
    bus.subscribe(EVENT_OFFLINE, lambda e: seen.append((db.in_transaction, online(db, 1))))
    ing.ingest([obs(mac=MAC_A)])
    clock.advance(hours=1)
    ing.refresh_presence()
    assert seen == [(False, 1), (False, 0)]


def test_refresh_presence_rejects_open_transaction(ing, db):
    db.execute("BEGIN")
    try:
        with pytest.raises(RuntimeError):
            ing.refresh_presence()
    finally:
        db.rollback()


def test_reingest_is_still_idempotent_with_presence(ing, db):
    batch = [obs(mac=MAC_A, ipv4=IP), obs(source="asusrouter", mac=MAC_B, ipv4=IP)]
    ing.ingest(batch)
    snap = dump_state(db)
    ing.ingest(batch)
    assert dump_state(db) == snap


# ------------------------------------------------------------------ pruning


def test_prune_observations(ing, svc, db, clock):
    ing.ingest(
        [
            obs(mac=MAC_A, seen_at=T0),
            obs(mac=MAC_A, seen_at=T0 + timedelta(days=5)),
            obs(mac=MAC_B, seen_at=T0 + timedelta(days=9)),
        ]
    )
    clock.now = T0 + timedelta(days=10)
    changes = db.execute("select count(*) from change").fetchone()[0]
    assert svc.prune_observations(6) == 1  # only the day-0 one is older than day 4
    remaining = [r[0] for r in db.execute("select seen_at from observation order by seen_at")]
    assert remaining == ["2026-01-06T00:00:00Z", "2026-01-10T00:00:00Z"]
    assert svc.prune_observations(6) == 0
    assert db.execute("select count(*) from change").fetchone()[0] == changes
    assert not db.in_transaction


def test_prune_observations_rejects_negative(svc):
    with pytest.raises(ValueError):
        svc.prune_observations(-1)


# ------------------------------------------------- grace follows collector intervals


def _timing(tmp_path, **collectors):
    from lanscape_atlas.config import Settings, default_collectors
    from lanscape_atlas.presence import presence_timing

    cols = default_collectors()
    extra = {
        k: v
        for k, v in collectors.items()
        if k in ("presence_grace_min", "mobile_presence_grace_min")
    }
    for name, cs in collectors.items():
        if name not in extra:
            cols[name] = cs
    return presence_timing(Settings(data_dir=tmp_path, collectors=cols, **extra))


def _cs(interval_s=None, *, enabled=True, cron=None):
    from lanscape_atlas.config import CollectorSettings

    return CollectorSettings(enabled, interval_s, cron, 30)


def test_default_timing_matches_the_old_constants(tmp_path):
    t = _timing(tmp_path)
    assert (t.grace, t.mobile_grace) == (timedelta(minutes=10), timedelta(minutes=30))


def test_grace_is_twice_the_slowest_presence_interval(tmp_path):
    t = _timing(tmp_path, arp=_cs(1200))
    assert (t.grace, t.mobile_grace) == (timedelta(minutes=40), timedelta(minutes=120))


def test_grace_never_drops_below_the_defaults(tmp_path):
    t = _timing(tmp_path, arp=_cs(60), asusrouter=_cs(30))
    assert (t.grace, t.mobile_grace) == (timedelta(minutes=10), timedelta(minutes=30))


def test_router_interval_counts_when_enabled(tmp_path):
    assert _timing(tmp_path, asusrouter=_cs(900)).grace == timedelta(minutes=30)
    assert _timing(tmp_path, asusrouter=_cs(900, enabled=False)).grace == timedelta(minutes=10)


def test_disabled_and_cron_collectors_and_ip_only_ones_are_ignored(tmp_path):
    t = _timing(
        tmp_path,
        arp=_cs(None, enabled=False),
        ssdp=_cs(7200),  # IP-only: refreshes known devices, does not find them
        mdns=_cs(7200),
        nmap_light=_cs(None, cron="17 3 * * *"),
    )
    assert t.grace == timedelta(minutes=10)
    assert _timing(tmp_path, arp=_cs(None, cron="0 * * * *")).grace == timedelta(minutes=10)


def test_explicit_override_wins_in_both_directions(tmp_path):
    t = _timing(tmp_path, arp=_cs(1200), presence_grace_min=5, mobile_presence_grace_min=7)
    assert (t.grace, t.mobile_grace) == (timedelta(minutes=5), timedelta(minutes=7))
    # Only the grace set: the mobile one is derived from it.
    t = _timing(tmp_path, presence_grace_min=20)
    assert (t.grace, t.mobile_grace) == (timedelta(minutes=20), timedelta(minutes=60))


def _scan_every_20_min(ing, clock, bus, rounds=6):
    for _ in range(rounds):
        ing.ingest([obs(mac=MAC_A, seen_at=clock())])
        clock.advance(minutes=20)
        ing.refresh_presence()  # the 60 s job, a few minutes before the next scan
    return presence_events(bus)


def test_slow_collector_config_does_not_flap(tmp_path, db, svc, bus, oui, clock):
    from lanscape_atlas.ingest import Ingestor

    t = _timing(tmp_path, arp=_cs(1200))
    ing = Ingestor(db, svc, bus, oui, clock, grace=t.grace, mobile_grace=t.mobile_grace)
    assert _scan_every_20_min(ing, clock, bus) == [(EVENT_ONLINE, {"device_id": 1})]


def test_default_grace_does_flap_with_that_scan_interval(ing, clock, bus):
    # The control: what the fixed 10 minute grace did to a 20 minute scan.
    events = _scan_every_20_min(ing, clock, bus)
    assert (EVENT_OFFLINE, {"device_id": 1}) in events


def test_grace_for_picks_by_device_type(ing):
    assert ing.grace_for(None) == ing.grace
    assert ing.grace_for("switch") == ing.grace
    assert ing.grace_for("phone") == ing.mobile_grace


# ------------------------------------------------------- startup offline sweep


def _after_downtime(ing, clock, bus):
    """Two devices seen before a restart, the clock two hours later (a long downtime)."""
    ing.ingest([obs(mac=MAC_A), obs(mac=MAC_B)])
    clock.advance(hours=2)
    bus.recorded.clear()


def test_no_hold_means_ready(ing):
    assert ing.offline_sweep_ready
    assert ing.offline_sweep_waiting == frozenset()


def test_restart_after_downtime_publishes_no_offline_for_devices_seen_in_first_run(
    ing, db, clock, bus
):
    _after_downtime(ing, clock, bus)
    ing.hold_offline_sweep(["arp", "mdns"])
    assert not ing.offline_sweep_ready
    ing.refresh_presence()  # the presence job fires before any collector has reported
    assert presence_events(bus) == []
    assert (online(db, 1), online(db, 2)) == (1, 1)
    ing.ingest([obs(mac=MAC_A, seen_at=clock())])  # arp's first run
    ing.note_collector_run("arp")
    assert ing.offline_sweep_waiting == {"mdns"}
    ing.refresh_presence()
    assert presence_events(bus) == []
    ing.note_collector_run("mdns")
    assert ing.offline_sweep_ready
    ing.refresh_presence()
    assert presence_events(bus) == [(EVENT_OFFLINE, {"device_id": 2})]  # never seen again
    assert (online(db, 1), online(db, 2)) == (1, 0)


def test_without_the_hold_a_restart_marks_everything_offline(ing, db, clock, bus):
    _after_downtime(ing, clock, bus)
    ing.refresh_presence()
    assert presence_events(bus) == [
        (EVENT_OFFLINE, {"device_id": 1}),
        (EVENT_OFFLINE, {"device_id": 2}),
    ]


def test_hold_ends_after_one_grace_even_if_a_collector_never_runs(ing, db, clock, bus):
    _after_downtime(ing, clock, bus)
    ing.hold_offline_sweep(["arp"])
    clock.advance(minutes=9)
    ing.refresh_presence()
    assert not ing.offline_sweep_ready and presence_events(bus) == []
    clock.advance(minutes=1)  # grace is 10 minutes
    assert ing.offline_sweep_ready and ing.offline_sweep_waiting == frozenset()
    ing.refresh_presence()
    assert [e[0] for e in presence_events(bus)] == [EVENT_OFFLINE, EVENT_OFFLINE]


def test_hold_bound_can_be_given(ing, clock):
    ing.hold_offline_sweep(["arp"], within=timedelta(minutes=3))
    clock.advance(minutes=2)
    assert not ing.offline_sweep_ready
    clock.advance(minutes=1)
    assert ing.offline_sweep_ready


def test_hold_with_no_collectors_is_ready_and_a_new_hold_replaces_the_old(ing):
    ing.hold_offline_sweep(["arp"])
    ing.hold_offline_sweep([])
    assert ing.offline_sweep_ready
    ing.hold_offline_sweep(["arp"])
    ing.note_collector_run("not-held")  # harmless
    assert ing.offline_sweep_waiting == {"arp"}


def test_devices_still_go_online_while_the_sweep_is_held(ing, db, clock, bus):
    ing.ingest([obs(mac=MAC_A)])
    clock.advance(hours=1)
    ing.refresh_presence()
    assert online(db, 1) == 0
    bus.recorded.clear()
    ing.hold_offline_sweep(["arp"])
    ing.ingest([obs(mac=MAC_A, seen_at=clock())])
    assert presence_events(bus) == [(EVENT_ONLINE, {"device_id": 1})]


# ------------------------------------------------- Z-Wave presence freeze (Phase 5)


def _hub_poll(at):
    """The Hubitat fixture poll (ten Z-Wave devices) at ``at``."""
    nodes = parse_details(fixture_json("hubitat_zwave_details.json"))
    rooms, room_of, driver_of = parse_rooms(fixture_json("hubitat_rooms.json"))
    return HubitatPoll(at, nodes, rooms, room_of, driver_of)


def _zwave_device(db, hubitat_id):
    return db.execute(
        "select device_id from interface where kind = 'zwave' and address = ?",
        (f"hubitat:{hubitat_id}",),
    ).fetchone()[0]


def _zwave_and_mac_devices(ing, db, clock):
    """Ten Z-Wave devices, a MAC device, and Z-Wave device 101 also given a Wi-Fi interface.

    Returns (Z-Wave-only device ids, the MAC device id, the mixed device id).
    """
    ing.ingest_zwave(_hub_poll(clock()))
    ing.ingest([obs(mac=MAC_A, seen_at=clock())])
    mac_device = db.execute(
        "select device_id from interface where address = ?", (MAC_A,)
    ).fetchone()[0]
    mixed = _zwave_device(db, 101)
    with db:
        db.execute(
            "insert into interface(device_id, kind, address, is_random, first_seen, last_seen)"
            " values (?, 'wifi', ?, 0, ?, ?)",
            (mixed, MAC_B, iso(clock()), iso(clock())),
        )
    zwave_only = [_zwave_device(db, h) for h in range(102, 111)]
    return zwave_only, mac_device, mixed


def test_zwave_freeze_defaults_off_and_follows_the_setter(ing):
    assert not ing.zwave_frozen
    ing.set_zwave_frozen(True)
    assert ing.zwave_frozen
    ing.set_zwave_frozen(False)
    assert not ing.zwave_frozen


@pytest.mark.parametrize("path", ["refresh_presence", "ingest"])
def test_frozen_keeps_zwave_only_devices_online(ing, db, clock, bus, path):
    """Spec 5.4: while the hub's polls fail, devices whose only interfaces are Z-Wave are
    skipped by the offline sweep, in ``refresh_presence`` and in ``ingest`` alike. A device
    with any other interface, even one that is also Z-Wave, goes offline as usual."""
    zwave_only, mac_device, mixed = _zwave_and_mac_devices(ing, db, clock)
    ing.set_zwave_frozen(True)
    clock.advance(hours=3)
    bus.recorded.clear()
    if path == "ingest":
        ing.ingest([])
    else:
        ing.refresh_presence()
    assert presence_events(bus) == [
        (EVENT_OFFLINE, {"device_id": d}) for d in sorted((mac_device, mixed))
    ]
    assert {online(db, d) for d in zwave_only} == {1}
    # Thawed, the next sweep marks them offline.
    ing.set_zwave_frozen(False)
    ing.refresh_presence()
    assert {online(db, d) for d in zwave_only} == {0}
    assert sorted(p["device_id"] for _, p in presence_events(bus)[2:]) == sorted(zwave_only)


def test_frozen_still_lets_zwave_devices_come_online(ing, db, clock, bus):
    ing.ingest_zwave(_hub_poll(clock()))
    clock.advance(hours=1)
    ing.refresh_presence()
    light1 = _zwave_device(db, 101)
    assert online(db, light1) == 0
    ing.set_zwave_frozen(True)
    bus.recorded.clear()
    ing.ingest_zwave(_hub_poll(clock()))
    assert online(db, light1) == 1
    assert (EVENT_ONLINE, {"device_id": light1}) in presence_events(bus)
    assert not [e for e in presence_events(bus) if e[0] == EVENT_OFFLINE]


def test_freeze_and_startup_hold_are_independent(ing, db, clock, bus):
    """The startup hold holds every device; thawing Z-Wave does not end it."""
    zwave_only, mac_device, mixed = _zwave_and_mac_devices(ing, db, clock)
    clock.advance(hours=3)
    bus.recorded.clear()
    ing.hold_offline_sweep(["hubitat"])
    ing.set_zwave_frozen(False)
    ing.refresh_presence()
    assert presence_events(bus) == []
    ing.set_zwave_frozen(True)
    ing.note_collector_run("hubitat")
    ing.refresh_presence()
    assert [p["device_id"] for _, p in presence_events(bus)] == sorted((mac_device, mixed))
