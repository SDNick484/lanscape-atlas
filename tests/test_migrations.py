from __future__ import annotations

import sqlite3

import pytest

from helpers.plan import schema_sql_v1
from lanscape_atlas.observation import payload_digest
from lanscape_atlas.store import db
from lanscape_atlas.store.db import migrate, open_db


def test_fresh_database_reaches_v9(tmp_path):
    conn = open_db(tmp_path / "a.db")
    assert migrate(conn) == 11
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='floor_plan'").fetchone()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(device)")}
    assert "roaming" in cols


def test_v1_database_upgrades_and_keeps_rows(tmp_path):
    conn = open_db(tmp_path / "b.db")
    conn.executescript(schema_sql_v1())
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO device(first_seen,last_seen) "
        "VALUES('2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.commit()
    assert migrate(conn) == 11
    row = conn.execute("SELECT roaming FROM device").fetchone()
    assert row[0] == 0
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 11


def test_migrate_is_idempotent_at_v6(tmp_path):
    conn = open_db(tmp_path / "e.db")
    assert migrate(conn) == 11
    assert migrate(conn) == 11
    assert conn.execute("SELECT count(*) FROM ble_salt").fetchone()[0] == 1


def test_newer_database_is_refused(tmp_path):
    conn = open_db(tmp_path / "c.db")
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError, match="newer than supported"):
        migrate(conn)


def test_failed_migration_leaves_version_at_1(tmp_path, monkeypatch):
    conn = open_db(tmp_path / "d.db")
    conn.executescript(schema_sql_v1())
    conn.execute("PRAGMA user_version = 1")
    monkeypatch.setattr(db, "_load_migration", lambda n: "ALTER TABLE nope ADD COLUMN x INT;")
    with pytest.raises(sqlite3.Error):
        migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert not conn.in_transaction


def test_load_migration_returns_sql():
    assert "floor_plan" in db._load_migration(2)


BLE_TABLES = ("ble_identity", "ble_scanner", "ble_sighting")


def _v2_db(path):
    conn = open_db(path)
    conn.executescript(schema_sql_v1())
    conn.executescript(db._load_migration(2))
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    return conn


def test_v2_to_v3_keeps_data(tmp_path):
    conn = _v2_db(tmp_path / "f.db")
    conn.execute("INSERT INTO place(name) VALUES('Room A')")
    conn.execute(
        "INSERT INTO device(first_seen,last_seen) "
        "VALUES('2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.commit()
    assert migrate(conn) == 11
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
    assert conn.execute("SELECT name FROM place").fetchall()[0][0] == "Room A"
    assert conn.execute("SELECT count(*) FROM device").fetchone()[0] == 1
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(BLE_TABLES) <= names


def test_fresh_equals_upgraded_v3(tmp_path):
    fresh = open_db(tmp_path / "g.db")
    migrate(fresh)
    upgraded = _v2_db(tmp_path / "h.db")
    migrate(upgraded)
    q = (
        "SELECT name, sql FROM sqlite_master WHERE name IN "
        "('ble_identity','ble_scanner','ble_sighting') "
        "OR tbl_name IN ('ble_identity','ble_scanner','ble_sighting') ORDER BY name"
    )
    got = fresh.execute(q).fetchall()
    assert got == upgraded.execute(q).fetchall()
    assert {r[0] for r in got} >= set(BLE_TABLES)


def test_sighting_cascades_with_device(db, make_device):
    dev = make_device()
    db.execute("PRAGMA foreign_keys = ON")
    with db:
        db.execute(
            "INSERT INTO ble_scanner(source,first_seen,last_seen) "
            "VALUES('00:00:5e:00:53:01','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        db.execute(
            "INSERT INTO ble_sighting VALUES"
            "(?,1,'2026-01-01T00:00Z',NULL,-60,3,'2026-01-01T00:00:10Z')",
            (dev,),
        )
    assert db.execute("SELECT count(*) FROM ble_sighting").fetchone()[0] == 1
    with db:
        db.execute("DELETE FROM device WHERE id=?", (dev,))
    assert db.execute("SELECT count(*) FROM ble_sighting").fetchone()[0] == 0


HIDDEN_TABLES = ("ble_salt", "ble_hidden")


def _v3_db(path):
    conn = _v2_db(path)
    conn.executescript(db._load_migration(3))
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    return conn


def test_v3_to_v4_keeps_data_and_creates_one_salt(tmp_path):
    conn = _v3_db(tmp_path / "i.db")
    conn.execute(
        "INSERT INTO device(first_seen,last_seen) "
        "VALUES('2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO ble_identity(device_id,kind,value,created_at) "
        "VALUES(1,'address','00:00:5e:00:53:01','2026-10-01T00:00:00Z')"
    )
    conn.commit()
    assert migrate(conn) == 11
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
    assert conn.execute("SELECT count(*) FROM device").fetchone()[0] == 1
    assert conn.execute("SELECT value FROM ble_identity").fetchone()[0] == "00:00:5e:00:53:01"
    salts = conn.execute("SELECT id, salt FROM ble_salt").fetchall()
    assert len(salts) == 1 and salts[0][0] == 1
    assert isinstance(salts[0][1], bytes) and len(salts[0][1]) == 32
    assert conn.execute("SELECT count(*) FROM ble_hidden").fetchone()[0] == 0
    assert migrate(conn) == 11  # idempotent: still one salt
    assert conn.execute("SELECT count(*) FROM ble_salt").fetchone()[0] == 1


def test_salt_is_single_row_and_random(tmp_path):
    a = open_db(tmp_path / "j.db")
    b = open_db(tmp_path / "k.db")
    migrate(a)
    migrate(b)
    salt = a.execute("SELECT salt FROM ble_salt").fetchone()[0]
    assert salt != b.execute("SELECT salt FROM ble_salt").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        a.execute("INSERT INTO ble_salt VALUES (2, x'00')")


def test_hidden_digest_is_unique(db):
    db.execute("INSERT INTO ble_hidden(digest,label,hidden_at) VALUES('ab','Tag','t')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO ble_hidden(digest,label,hidden_at) VALUES('ab','Other','t')")


def test_fresh_equals_upgraded_v4(tmp_path):
    fresh = open_db(tmp_path / "l.db")
    migrate(fresh)
    upgraded = _v3_db(tmp_path / "m.db")
    migrate(upgraded)
    q = (
        "SELECT name, sql FROM sqlite_master WHERE tbl_name IN ('ble_salt','ble_hidden')"
        " ORDER BY name"
    )
    got = fresh.execute(q).fetchall()
    assert got == upgraded.execute(q).fetchall()
    assert {r[0] for r in got} >= set(HIDDEN_TABLES)


# ------------------------------------------------------------ v5: plan scale


def _v4_db(path):
    conn = _v3_db(path)
    conn.executescript(db._load_migration(4))
    conn.execute("PRAGMA user_version = 4")
    conn.commit()
    return conn


def test_v4_plan_migrates_to_v5_with_values_intact(tmp_path):
    conn = _v4_db(tmp_path / "n.db")
    conn.execute(
        "INSERT INTO floor_plan(id, width, height, sha256, file_name, updated_at)"
        " VALUES (1, 1600, 1200, ?, ?, '2026-10-01T00:00:00Z')",
        ("a" * 64, "a" * 64 + ".png"),
    )
    conn.execute(
        "INSERT INTO field_source(entity, entity_id, field, actor, set_at)"
        " VALUES ('floor_plan', 1, 'sha256', 'user', '2026-10-01T00:00:00Z')"
    )
    conn.commit()
    assert migrate(conn) == 11
    row = conn.execute("SELECT * FROM floor_plan").fetchone()
    assert dict(row) == {
        "id": 1,
        "width": 1600,
        "height": 1200,
        "sha256": "a" * 64,
        "file_name": "a" * 64 + ".png",
        "updated_at": "2026-10-01T00:00:00Z",
        "width_mm": None,
        "units": "imperial",
    }
    assert conn.execute("SELECT count(*) FROM field_source").fetchone()[0] == 1
    assert not conn.in_transaction


def test_v4_without_plan_migrates_to_v5(tmp_path):
    conn = _v4_db(tmp_path / "o.db")
    assert migrate(conn) == 11
    assert conn.execute("SELECT count(*) FROM floor_plan").fetchone()[0] == 0
    cols = {r[1] for r in conn.execute("PRAGMA table_info(floor_plan)")}
    assert {"width_mm", "units"} <= cols


def test_fresh_equals_upgraded_v5(tmp_path):
    fresh = open_db(tmp_path / "p.db")
    migrate(fresh)
    upgraded = _v4_db(tmp_path / "q.db")
    migrate(upgraded)
    q = "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'floor_plan' ORDER BY name"
    assert fresh.execute(q).fetchall() == upgraded.execute(q).fetchall()


def _plan_insert(conn, **cols):
    row = {"id": 1, "width": 10, "height": 10, "updated_at": "t", **cols}
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO floor_plan({names}) VALUES ({marks})", tuple(row.values()))


@pytest.mark.parametrize(
    "cols",
    [
        {"sha256": "a" * 64},
        {"file_name": "x.png"},
        {"sha256": "a" * 64, "file_name": "x.png", "width_mm": 0},
        {"sha256": "a" * 64, "file_name": "x.png", "width_mm": -5.0},
        {"sha256": "a" * 64, "file_name": "x.png", "units": "furlongs"},
        {"units": None},
    ],
)
def test_v5_checks_refuse_bad_rows(db, cols):
    with pytest.raises(sqlite3.IntegrityError):
        _plan_insert(db, **cols)


def test_v5_accepts_blank_and_image_rows(db):
    _plan_insert(db, width_mm=10.0, units="metric")
    db.execute("DELETE FROM floor_plan")
    _plan_insert(db, sha256="a" * 64, file_name="x.png")
    assert db.execute("SELECT units, width_mm FROM floor_plan").fetchone()[:] == ("imperial", None)


# ------------------------------------------------------------ v6: plan shapes


def _v5_db(path):
    conn = _v4_db(path)
    conn.executescript(db._load_migration(5))
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    return conn


def test_v5_migrates_to_v6_with_plan_intact(tmp_path):
    conn = _v5_db(tmp_path / "r.db")
    _plan_insert(conn, width_mm=12_000.0, units="metric")
    conn.commit()
    assert migrate(conn) == 11
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
    assert conn.execute("SELECT width_mm, units FROM floor_plan").fetchone()[:] == (
        12_000.0,
        "metric",
    )
    cols = [r[1] for r in conn.execute("PRAGMA table_info(plan_shape)")]
    assert cols == ["id", "kind", "geometry", "label", "created_at"]
    assert not conn.in_transaction


def test_fresh_equals_upgraded_v6(tmp_path):
    fresh = open_db(tmp_path / "s.db")
    migrate(fresh)
    upgraded = _v5_db(tmp_path / "t.db")
    migrate(upgraded)
    q = "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'plan_shape' ORDER BY name"
    assert fresh.execute(q).fetchall() == upgraded.execute(q).fetchall()
    assert fresh.execute(q).fetchall()


@pytest.mark.parametrize("kind", ["wall", "door", "furniture", "label"])
def test_v6_accepts_every_kind(db, kind):
    db.execute("INSERT INTO plan_shape(kind, geometry, created_at) VALUES (?, '{}', 't')", (kind,))


@pytest.mark.parametrize(
    ("kind", "geometry", "created_at"),
    [("window", "{}", "t"), (None, "{}", "t"), ("wall", None, "t"), ("wall", "{}", None)],
)
def test_v6_checks_refuse_bad_rows(db, kind, geometry, created_at):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO plan_shape(kind, geometry, created_at) VALUES (?, ?, ?)",
            (kind, geometry, created_at),
        )


def test_v6_ids_are_never_reused(db):
    ins = "INSERT INTO plan_shape(kind, geometry, created_at) VALUES ('wall', '{}', 't')"
    first = db.execute(ins).lastrowid
    db.execute("DELETE FROM plan_shape")
    assert db.execute(ins).lastrowid == first + 1


# ------------------------------------------------------------ v7: hot indexes

HOT_INDEXES = ("idx_interface_address", "idx_batch_undoes", "idx_device_place")

# The three hot queries exactly as the code issues them.
HOT_QUERIES = {
    "idx_interface_address": (
        "SELECT id, device_id, kind, vendor FROM interface WHERE address = ? ORDER BY id LIMIT 1",
        ("00:00:5e:00:53:01",),
    ),
    "idx_batch_undoes": ("SELECT 1 FROM batch WHERE undoes_batch_id = ?", (1,)),
    "idx_device_place": ("SELECT id FROM device WHERE place_id = ?", (1,)),
}


def _at_version(path, n):
    """A database migrated to exactly version ``n`` (1..7) through the real migrations."""
    conn = open_db(path)
    # migrate() registers this before running migrations; 0008 calls it.
    conn.create_function("atlas_payload_digest", 1, payload_digest, deterministic=True)
    conn.executescript(schema_sql_v1())
    for v in range(2, n + 1):
        conn.executescript(db._load_migration(v))
    conn.execute(f"PRAGMA user_version = {n}")
    conn.commit()
    return conn


def _index_names(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6, 7])
def test_every_earlier_version_upgrades_to_v8(tmp_path, version):
    conn = _at_version(tmp_path / f"v{version}.db", version)
    if version >= 2:
        conn.execute(
            "INSERT INTO device(first_seen,last_seen) "
            "VALUES('2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
        )
        conn.commit()
    assert migrate(conn) == 11
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
    assert HOT_INDEXES[0] in _index_names(conn)
    assert HOT_INDEXES[1] in _index_names(conn)
    assert HOT_INDEXES[2] in _index_names(conn)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not conn.in_transaction


def test_v6_to_v7_keeps_rows(tmp_path):
    conn = _at_version(tmp_path / "w.db", 6)
    conn.execute("INSERT INTO place(name) VALUES('Room A')")
    conn.execute(
        "INSERT INTO device(place_id,first_seen,last_seen) "
        "VALUES(1,'2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.commit()
    assert migrate(conn) == 11
    assert conn.execute("SELECT count(*) FROM device").fetchone()[0] == 1
    assert conn.execute("SELECT name FROM place").fetchone()[0] == "Room A"


def test_fresh_equals_upgraded_v7(tmp_path):
    fresh = open_db(tmp_path / "x.db")
    migrate(fresh)
    upgraded = _at_version(tmp_path / "y.db", 6)
    migrate(upgraded)
    q = (
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index'"
        " AND name IN (?, ?, ?) ORDER BY name"
    )
    got = fresh.execute(q, HOT_INDEXES).fetchall()
    assert len(got) == 3
    assert got == upgraded.execute(q, HOT_INDEXES).fetchall()


@pytest.mark.parametrize("index", HOT_INDEXES)
def test_hot_query_plans_use_the_index(db, index):
    sql, params = HOT_QUERIES[index]
    plan = " ".join(r[3] for r in db.execute(f"EXPLAIN QUERY PLAN {sql}", params))
    assert index in plan, plan


def test_hot_query_plans_were_full_scans_before_v7(tmp_path):
    conn = _at_version(tmp_path / "z.db", 6)
    for sql, params in HOT_QUERIES.values():
        plan = " ".join(r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))
        assert "SCAN" in plan and "USING INDEX" not in plan, plan


def test_close_runs_optimize_and_persists_statistics(tmp_path):
    path = tmp_path / "opt.db"
    conn = open_db(path)
    migrate(conn)
    conn.execute("INSERT INTO device(first_seen,last_seen) VALUES('t','t')")
    device_id = conn.execute("SELECT max(id) FROM device").fetchone()[0]
    conn.execute(
        "INSERT INTO interface(device_id, kind, address, first_seen, last_seen)"
        " VALUES (?, 'wifi', '02:00:5e:00:53:01', 't', 't')",
        (device_id,),
    )
    conn.commit()
    # Querying the table is what makes PRAGMA optimize analyze it on close.
    conn.execute("SELECT id FROM interface WHERE address = ?", ("02:00:5e:00:53:01",)).fetchall()
    conn.close()
    reopened = open_db(path)
    try:
        stats = reopened.execute(
            "SELECT count(*) FROM sqlite_stat1 WHERE tbl = 'interface'"
        ).fetchone()[0]
    finally:
        reopened.close()
    assert stats >= 1


# ------------------------------------------------------------ v8: observation digest

OLD_DEDUP = "CREATE UNIQUE INDEX idx_observation_dedup ON observation(source, seen_at, payload)"


def _payload(n: int) -> str:
    return (
        f'{{"source":"arp","seen_at":"2026-11-01T00:00:{n:02d}Z","mac":"00:00:5e:00:53:{n:02x}"}}'
    )


def _v7_with_observations(path, count=3):
    conn = _at_version(path, 7)
    conn.execute(
        "INSERT INTO device(first_seen,last_seen) "
        "VALUES('2026-11-01T00:00:00Z','2026-11-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO interface(device_id,kind,address,first_seen,last_seen)"
        " VALUES(1,'wifi','00:00:5e:00:53:01','2026-11-01T00:00:00Z','2026-11-01T00:00:00Z')"
    )
    for n in range(count):
        conn.execute(
            "INSERT INTO observation(source, seen_at, payload, interface_id, attached)"
            " VALUES ('arp', ?, ?, ?, ?)",
            (f"2026-11-01T00:00:{n:02d}Z", _payload(n), 1 if n else None, 1 if n else 0),
        )
    conn.commit()
    return conn


def test_v7_has_the_payload_index(tmp_path):
    conn = _at_version(tmp_path / "v7.db", 7)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='idx_observation_dedup'")
    assert sql.fetchone()[0] == OLD_DEDUP


def test_v7_to_v8_keeps_rows_and_fills_digest(tmp_path):
    conn = _v7_with_observations(tmp_path / "ob.db")
    before = conn.execute(
        "SELECT id, source, seen_at, payload, interface_id, attached FROM observation ORDER BY id"
    ).fetchall()
    assert migrate(conn) == 11
    after = conn.execute(
        "SELECT id, source, seen_at, payload, interface_id, attached FROM observation ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before]
    for row in conn.execute("SELECT payload, digest FROM observation"):
        assert row["digest"] == payload_digest(row["payload"])
        assert len(row["digest"]) == 16
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert not conn.in_transaction


def test_v8_dedup_index_is_over_the_digest_not_the_payload(tmp_path):
    conn = open_db(tmp_path / "idx.db")
    migrate(conn)
    cols = [r["name"] for r in conn.execute("PRAGMA index_info(idx_observation_dedup)")]
    assert cols == ["source", "seen_at", "digest"]
    assert conn.execute("PRAGMA index_list(observation)").fetchall()
    unique = {r["name"]: r["unique"] for r in conn.execute("PRAGMA index_list(observation)")}
    assert unique["idx_observation_dedup"] == 1
    assert {"idx_observation_seen_at", "idx_observation_interface"} <= set(unique)


def test_v8_replay_of_migrated_rows_stores_nothing(tmp_path):
    conn = _v7_with_observations(tmp_path / "replay.db")
    migrate(conn)
    for n in range(3):
        payload = _payload(n)
        cur = conn.execute(
            "INSERT OR IGNORE INTO observation(source, seen_at, payload, digest)"
            " VALUES ('arp', ?, ?, ?)",
            (f"2026-11-01T00:00:{n:02d}Z", payload, payload_digest(payload)),
        )
        assert cur.rowcount == 0
    assert conn.execute("SELECT count(*) FROM observation").fetchone()[0] == 3


def test_v8_digest_is_required_and_unique_per_source_and_time(db):
    ins = "INSERT INTO observation(source, seen_at, payload, digest) VALUES ('arp', 't', ?, ?)"
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO observation(source, seen_at, payload) VALUES ('arp', 't', 'p')")
    db.execute(ins, ("a", payload_digest("a")))
    db.execute(ins, ("b", payload_digest("b")))  # same source and time, other payload
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(ins, ("a", payload_digest("a")))


def test_v8_migration_is_rolled_back_whole_on_failure(tmp_path, monkeypatch):
    conn = _v7_with_observations(tmp_path / "rb.db")
    real = db._load_migration
    monkeypatch.setattr(
        db, "_load_migration", lambda n: real(n) + "\nSELECT * FROM nope;" if n == 8 else real(n)
    )
    with pytest.raises(sqlite3.Error):
        migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert (
        conn.execute("SELECT sql FROM sqlite_master WHERE name='idx_observation_dedup'").fetchone()[
            0
        ]
        == OLD_DEDUP
    )
    assert conn.execute("SELECT count(*) FROM observation").fetchone()[0] == 3
    assert not conn.in_transaction


def test_fresh_equals_upgraded_v8(tmp_path):
    fresh = open_db(tmp_path / "f8.db")
    migrate(fresh)
    upgraded = _at_version(tmp_path / "u8.db", 7)
    migrate(upgraded)
    q = "SELECT name, tbl_name, sql FROM sqlite_master WHERE tbl_name = 'observation' ORDER BY name"
    got = fresh.execute(q).fetchall()
    assert len(got) == 4  # table and three indexes
    assert [tuple(r) for r in got] == [tuple(r) for r in upgraded.execute(q).fetchall()]


def test_dedup_lookup_uses_the_index(db):
    plan = " ".join(
        r[3]
        for r in db.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM observation"
            " WHERE source = ? AND seen_at = ? AND digest = ?",
            ("arp", "t", b"x"),
        )
    )
    assert "idx_observation_dedup" in plan, plan


def test_v8_to_v9_adds_notify_presence_off(tmp_path):
    conn = open_db(tmp_path / "n.db")
    conn.create_function("atlas_payload_digest", 1, payload_digest, deterministic=True)
    conn.executescript(schema_sql_v1())
    for n in range(2, 9):
        conn.executescript(db._load_migration(n))
    conn.execute("PRAGMA user_version = 8")
    conn.execute(
        "INSERT INTO device(first_seen,last_seen) "
        "VALUES('2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.commit()
    assert migrate(conn) == 11
    assert conn.execute("SELECT notify_presence FROM device").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE device SET notify_presence = 2")


ZWAVE_TABLES = ("zwave_state", "zwave_sample", "zwave_ghost", "hubitat_room")


def test_v10_to_v11_keeps_data(tmp_path):
    conn = _at_version(tmp_path / "z11.db", 10)
    conn.execute("INSERT INTO place(name) VALUES('Room A')")
    conn.execute(
        "INSERT INTO device(place_id,first_seen,last_seen) "
        "VALUES(1,'2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO interface(device_id,kind,address,first_seen,last_seen) "
        "VALUES(1,'ethernet','00:00:5e:00:53:01','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.commit()
    assert migrate(conn) == 11
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
    assert conn.execute("SELECT name FROM place").fetchone()[0] == "Room A"
    assert conn.execute("SELECT count(*) FROM device").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM interface").fetchone()[0] == 1
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(ZWAVE_TABLES) <= names
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_fresh_equals_upgraded_v11(tmp_path):
    fresh = open_db(tmp_path / "zf.db")
    migrate(fresh)
    upgraded = _at_version(tmp_path / "zu.db", 10)
    migrate(upgraded)
    q = "SELECT name, tbl_name, sql FROM sqlite_master WHERE name IN (?, ?, ?, ?, ?) ORDER BY name"
    params = (*ZWAVE_TABLES, "idx_zwave_sample_at")
    got = fresh.execute(q, params).fetchall()
    assert len(got) == 5
    assert got == upgraded.execute(q, params).fetchall()


def _zwave_interface(conn):
    conn.execute(
        "INSERT INTO device(first_seen,last_seen) "
        "VALUES('2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO interface(device_id,kind,address,first_seen,last_seen) "
        "VALUES(1,'zwave','hubitat:101','2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')"
    )
    conn.commit()


def test_zwave_rows_cascade_with_interface(tmp_path):
    conn = open_db(tmp_path / "zc.db")
    migrate(conn)
    _zwave_interface(conn)
    conn.execute(
        "INSERT INTO zwave_state(interface_id,node_id,polled_at) "
        "VALUES(1,20,'2026-10-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO zwave_sample(interface_id,at,node_id,in_mesh) "
        "VALUES(1,'2026-10-01T00:00:00Z',20,1)"
    )
    conn.commit()
    conn.execute("DELETE FROM interface WHERE id = 1")
    conn.commit()
    assert conn.execute("SELECT count(*) FROM zwave_state").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM zwave_sample").fetchone()[0] == 0


def test_zwave_state_in_mesh_is_0_or_1(tmp_path):
    conn = open_db(tmp_path / "zm.db")
    migrate(conn)
    _zwave_interface(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO zwave_state(interface_id,node_id,polled_at,in_mesh) "
            "VALUES(1,20,'2026-10-01T00:00:00Z',2)"
        )


def test_hubitat_room_place_set_null_on_place_delete(tmp_path):
    conn = open_db(tmp_path / "zr.db")
    migrate(conn)
    conn.execute("INSERT INTO place(name) VALUES('Room A')")
    conn.execute(
        "INSERT INTO hubitat_room(id,name,place_id,last_seen) "
        "VALUES(7,'Room A',1,'2026-10-01T00:00:00Z')"
    )
    conn.commit()
    conn.execute("DELETE FROM place WHERE id = 1")
    conn.commit()
    row = conn.execute("SELECT name, place_id FROM hubitat_room WHERE id = 7").fetchone()
    assert tuple(row) == ("Room A", None)
