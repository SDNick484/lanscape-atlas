"""Nightly expiry (issue #22): never-curated devices, closed leases and stale services."""

from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import dump_state
from helpers.plan import save_square_room
from lanscape_atlas.clock import iso
from lanscape_atlas.events import EVENT_CHANGE_APPLIED

DAYS = 30


@pytest.fixture
def old(clock):
    """ISO time ``DAYS + 1`` days before the clock: past the cutoff."""
    return iso(clock() - timedelta(days=DAYS + 1))


@pytest.fixture
def recent(clock):
    """ISO time ``DAYS - 1`` days before the clock: inside the retention window."""
    return iso(clock() - timedelta(days=DAYS - 1))


@pytest.fixture
def stale(make_device, db, old):
    """A device that qualifies for expiry: new, unseen for 31 days, with an interface,
    a closed and an open lease and a service."""
    return add_stale(make_device, db, old, "02:00:5e:00:53:01")


def add_stale(make_device, db, seen: str, mac: str, **device_cols) -> int:
    device_id = make_device(first_seen=seen, last_seen=seen, **device_cols)
    with db:
        cur = db.execute(
            "insert into interface(device_id, kind, address, is_random, first_seen, last_seen)"
            " values (?, 'wifi', ?, 1, ?, ?)",
            (device_id, mac, seen, seen),
        )
        db.execute(
            "insert into ip_lease(interface_id, ipv4, first_seen, last_seen, closed)"
            " values (?, '192.0.2.50', ?, ?, 1)",
            (cur.lastrowid, seen, seen),
        )
        db.execute(
            "insert into service(device_id, port, proto, source, first_seen, last_seen)"
            " values (?, 80, 'tcp', 'nmap_light', ?, ?)",
            (device_id, seen, seen),
        )
    return device_id


def device_ids(db) -> list[int]:
    return [r[0] for r in db.execute("select id from device order by id")]


# ----------------------------------------------------------- uncurated devices


def test_expires_stale_never_curated_device_in_one_system_batch(svc, db, events, make_device, old):
    a = add_stale(make_device, db, old, "02:00:5e:00:53:01")
    b = add_stale(make_device, db, old, "02:00:5e:00:53:02")
    assert svc.expire_uncurated_devices(DAYS) == 2
    assert device_ids(db) == []
    for table in ("interface", "ip_lease", "service"):
        assert db.execute(f"select count(*) from {table}").fetchone()[0] == 0
    batches = db.execute("select id, actor from batch").fetchall()
    assert len(batches) == 1 and batches[0]["actor"] == "system"
    logged = {
        (r["entity"], r["entity_id"])
        for r in db.execute("select entity, entity_id from change where field = '*'")
        if r["entity"] == "device"
    }
    assert logged == {("device", a), ("device", b)}
    assert events.recorded[-1].name == EVENT_CHANGE_APPLIED
    assert events.recorded[-1].payload == {"batch_id": batches[0]["id"], "actor": "system"}


def test_expiry_batch_undo_restores_everything(svc, db, make_device, old):
    add_stale(make_device, db, old, "02:00:5e:00:53:01")
    add_stale(make_device, db, old, "02:00:5e:00:53:02")
    before = dump_state(db)
    svc.expire_uncurated_devices(DAYS)
    (batch_id,) = [r[0] for r in db.execute("select id from batch")]
    svc.undo("user", batch_id)
    after = dump_state(db)
    for table in ("device", "interface", "ip_lease", "service", "field_source"):
        assert after[table] == before[table], table


def test_zero_days_never_expires_and_writes_nothing(svc, db, stale):
    before = dump_state(db)
    assert svc.expire_uncurated_devices(0) == 0
    assert dump_state(db) == before


def test_nothing_to_expire_creates_no_batch(svc, db, make_device, recent):
    add_stale(make_device, db, recent, "02:00:5e:00:53:01")
    assert svc.expire_uncurated_devices(DAYS) == 0
    assert db.execute("select count(*) from batch").fetchone()[0] == 0


def test_recently_seen_device_is_kept(svc, db, make_device, recent):
    add_stale(make_device, db, recent, "02:00:5e:00:53:01")
    assert svc.expire_uncurated_devices(DAYS) == 0


def test_device_with_recently_seen_interface_is_kept(svc, db, stale, recent):
    with db:
        db.execute("update interface set last_seen = ?", (recent,))
    assert svc.expire_uncurated_devices(DAYS) == 0


def test_cutoff_is_exclusive_of_devices_seen_exactly_at_it(svc, db, make_device, clock):
    seen = iso(clock() - timedelta(days=DAYS))
    add_stale(make_device, db, seen, "02:00:5e:00:53:01")
    assert svc.expire_uncurated_devices(DAYS) == 0
    clock.advance(seconds=1)
    assert svc.expire_uncurated_devices(DAYS) == 1


@pytest.mark.parametrize(
    "cols",
    [
        {"trust": "known"},
        {"trust": "unwanted"},
        {"scan_policy": "never"},
        {"online": 1},
        {"owner": "Sam"},
        {"notes": "the garage one"},
        {"roaming": 1},
        {"pos_x": 0.5, "pos_y": 0.5},
    ],
    ids=lambda c: next(iter(c)) + "=" + str(next(iter(c.values()))),
)
def test_curated_device_is_never_expired(svc, db, make_device, old, cols):
    add_stale(make_device, db, old, "02:00:5e:00:53:01", **cols)
    assert svc.expire_uncurated_devices(DAYS) == 0
    assert len(device_ids(db)) == 1


@pytest.mark.parametrize("actor", ["user", "claude", "system"])
def test_device_with_a_field_set_by_a_person_or_claude_is_kept(svc, db, stale, actor):
    with db:
        db.execute(
            "insert into field_source(entity, entity_id, field, actor, set_at)"
            " values ('device', ?, 'name', ?, 'x')",
            (stale, actor),
        )
    assert svc.expire_uncurated_devices(DAYS) == 0


def test_update_device_through_the_service_makes_it_curated(svc, db, stale):
    svc.update_device("user", stale, {"name": "Sam's phone"})
    svc.update_device("user", stale, {"name": None})  # cleared again: provenance stays
    assert svc.expire_uncurated_devices(DAYS) == 0


def test_room_makes_it_curated(svc, db, stale):
    svc.update_device("user", stale, {"place_id": save_square_room(svc)})
    assert svc.expire_uncurated_devices(DAYS) == 0


def test_collector_named_device_still_expires(svc, db, stale):
    with db:
        db.execute("update device set name = 'android-host' where id = ?", (stale,))
        db.execute(
            "insert into field_source(entity, entity_id, field, actor, set_at)"
            " values ('device', ?, 'name', 'collector:mdns', 'x')",
            (stale,),
        )
    assert svc.expire_uncurated_devices(DAYS) == 1


def test_saved_topology_position_alone_does_not_keep_a_device(svc, db, stale):
    with db:
        db.execute("insert into topology_layout(device_id, x, y) values (?, 1, 2)", (stale,))
    assert svc.expire_uncurated_devices(DAYS) == 1


def test_device_forget_would_refuse_is_skipped_not_fatal(svc, db, make_device, old):
    linked = add_stale(make_device, db, old, "02:00:5e:00:53:01")
    blegged = add_stale(make_device, db, old, "02:00:5e:00:53:02")
    scanned = add_stale(make_device, db, old, "02:00:5e:00:53:03")
    free = add_stale(make_device, db, old, "02:00:5e:00:53:04")
    other = make_device(name="Switch", trust="known")
    with db:
        db.execute(
            "insert into link(a_device_id, b_device_id, kind, source) values (?, ?, 'wifi',"
            " 'discovered')",
            (linked, other),
        )
        db.execute(
            "insert into ble_identity(device_id, kind, value, created_at) values (?, 'address',"
            " '00:00:5e:00:53:01', 'x')",
            (blegged,),
        )
        db.execute(
            "insert into ble_scanner(source, name, device_id, first_seen, last_seen) values"
            " ('00:00:5e:00:53:aa', 'p', ?, 'x', 'x')",
            (scanned,),
        )
    assert svc.expire_uncurated_devices(DAYS) == 1
    assert free not in device_ids(db)
    assert {linked, blegged, scanned, other} <= set(device_ids(db))


def test_limit_caps_one_run_and_the_rest_go_next_time(svc, db, make_device, old):
    for i in range(5):
        add_stale(make_device, db, old, f"02:00:5e:00:53:{i + 1:02x}")
    assert svc.expire_uncurated_devices(DAYS, limit=2) == 2
    assert len(device_ids(db)) == 3
    assert svc.expire_uncurated_devices(DAYS, limit=2) == 2
    assert svc.expire_uncurated_devices(DAYS, limit=2) == 1
    assert db.execute("select count(*) from batch").fetchone()[0] == 3


@pytest.mark.parametrize("bad", [-1, 1.5, "30", True, None])
def test_expire_devices_rejects_bad_days(svc, bad):
    with pytest.raises(ValueError, match="older_than_days"):
        svc.expire_uncurated_devices(bad)


# -------------------------------------------------------------- closed leases


def test_prune_closed_leases_drops_old_closed_only(svc, db, stale, old, recent):
    with db:
        iface = db.execute("select id from interface").fetchone()[0]
        db.executemany(
            "insert into ip_lease(interface_id, ipv4, first_seen, last_seen, closed)"
            " values (?, ?, ?, ?, ?)",
            [
                (iface, "192.0.2.51", recent, recent, 1),  # closed, recent: kept
                (iface, "192.0.2.52", old, old, 0),  # open, old: kept (open is never pruned)
                (iface, "192.0.2.53", old, old, 1),  # closed, old: dropped (plus the fixture's)
            ],
        )
    assert svc.prune_closed_leases(DAYS) == 2
    left = {r[0] for r in db.execute("select ipv4 from ip_lease")}
    assert left == {"192.0.2.51", "192.0.2.52"}


def test_prune_closed_leases_zero_is_never(svc, db, stale):
    before = dump_state(db)
    assert svc.prune_closed_leases(0) == 0
    assert dump_state(db) == before


def test_prune_closed_leases_is_not_logged(svc, db, stale, events):
    svc.prune_closed_leases(DAYS)
    assert db.execute("select count(*) from change").fetchone()[0] == 0
    assert db.execute("select count(*) from batch").fetchone()[0] == 0
    assert events.recorded == []


def test_prune_closed_leases_rejects_bad_days(svc):
    with pytest.raises(ValueError, match="older_than_days"):
        svc.prune_closed_leases(-1)


# ------------------------------------------------------------------- services


def test_prune_services_drops_old_rows_for_any_device(svc, db, make_device, old, recent):
    curated = make_device(name="Printer", trust="known")
    with db:
        db.executemany(
            "insert into service(device_id, port, proto, source, first_seen, last_seen)"
            " values (?, ?, 'tcp', 'nmap_light', ?, ?)",
            [(curated, 631, old, old), (curated, 9100, recent, recent)],
        )
    assert svc.prune_services(DAYS) == 1
    assert [r[0] for r in db.execute("select port from service")] == [9100]
    assert db.execute("select name, trust from device").fetchone()["trust"] == "known"


def test_prune_services_zero_is_never(svc, db, stale):
    assert svc.prune_services(0) == 0
    assert db.execute("select count(*) from service").fetchone()[0] == 1


def test_prune_services_is_not_logged(svc, db, stale, events):
    assert svc.prune_services(DAYS) == 1
    assert db.execute("select count(*) from change").fetchone()[0] == 0
    assert events.recorded == []


def test_prune_services_keeps_a_service_a_claim_moved_so_undo_still_works(
    svc, db, make_device, old, clock
):
    source = add_stale(make_device, db, old, "02:00:5e:00:53:01")
    target = make_device(name="Laptop", trust="known")
    iface = db.execute("select id from interface").fetchone()[0]
    claim = svc.claim_interface("user", iface, target)
    moved = db.execute("select id from service where device_id = ?", (target,)).fetchone()[0]
    with db:
        db.execute("update service set last_seen = ?", (old,))
    assert svc.prune_services(DAYS) == 0
    svc.undo("user", claim)
    assert db.execute("select device_id from service where id = ?", (moved,)).fetchone()[0] == (
        source
    )


def test_prune_services_rejects_bad_days(svc):
    with pytest.raises(ValueError, match="older_than_days"):
        svc.prune_services(-1)


# ----------------------------------------------------------- Z-Wave (Phase 5 Task 6)


def add_zwave(make_device, db, seen: str, hubitat_id: int) -> tuple[int, int]:
    """A never-curated, long-unseen device whose one interface is a Z-Wave node."""
    device_id = make_device(first_seen=seen, last_seen=seen)
    with db:
        cur = db.execute(
            "insert into interface(device_id, kind, address, is_random, first_seen, last_seen)"
            " values (?, 'zwave', ?, 0, ?, ?)",
            (device_id, f"hubitat:{hubitat_id}", seen, seen),
        )
    assert cur.lastrowid is not None
    return device_id, cur.lastrowid


def add_sample(db, iface: int, at: str) -> None:
    with db:
        db.execute(
            "insert into zwave_sample(interface_id, at, node_id, in_mesh) values (?, ?, 5, 1)",
            (iface, at),
        )


def test_zwave_devices_never_expire(svc, db, make_device, old):
    """A dead switch is the track-down and replace case: it stays until the owner forgets it."""
    dead, _ = add_zwave(make_device, db, old, 101)
    gone = add_stale(make_device, db, old, "02:00:5e:00:53:01")
    # A device with a MAC and a Z-Wave interface is exempt too.
    both, _ = add_zwave(make_device, db, old, 102)
    with db:
        db.execute(
            "insert into interface(device_id, kind, address, is_random, first_seen, last_seen)"
            " values (?, 'wifi', '02:00:5e:00:53:02', 1, ?, ?)",
            (both, old, old),
        )
    assert svc.expire_uncurated_devices(DAYS) == 1
    assert gone not in device_ids(db)
    assert {dead, both} <= set(device_ids(db))


def test_prune_zwave_respects_cutoff(svc, db, make_device, events, clock, old, recent):
    _, iface = add_zwave(make_device, db, recent, 101)
    cutoff = iso(clock() - timedelta(days=DAYS))
    for at in (old, cutoff, recent):
        add_sample(db, iface, at)
    before = dump_state(db)
    assert svc.prune_zwave(0) == 0  # 0 is never
    assert dump_state(db) == before
    assert svc.prune_zwave(DAYS) == 1
    kept = [r[0] for r in db.execute("select at from zwave_sample order by at")]
    assert kept == [cutoff, recent]
    # Collector data: not logged, nothing published.
    assert db.execute("select count(*) from batch").fetchone()[0] == 0
    assert events.recorded == []
    with pytest.raises(ValueError, match="older_than_days"):
        svc.prune_zwave(-1)
