"""Shared machinery of the Service: write transaction, provenance, change log, row snapshots,
and the device, place, link and claim writes plus the retention prunes.

``ServiceCore`` is the base the other write modules (``floorplan``, ``bluetooth``, ``undo``)
build on; ``service.Service`` combines them. See ``service`` for the transaction and
change-log conventions every write follows.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from lanscape_atlas.bluetooth.match import Identity, hidden_digest
from lanscape_atlas.clock import Clock, iso
from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.events import EVENT_CHANGE_APPLIED, Event, EventBus
from lanscape_atlas.service import ble_queries

USER_FIELDS = frozenset(
    {"name", "type", "icon", "place_id", "pos_x", "pos_y", "owner", "notes", "trust", "scan_policy"}
) | {"notify_presence"}
PROVENANCE_FIELDS = frozenset({"name", "type", "icon"})
# Fields a collector may write through record_collector_field: the provenance fields, plus
# place_id for the hubitat collector's room placement (Phase 5 spec section 5.3).
COLLECTOR_FIELDS = PROVENANCE_FIELDS | {"place_id"}
# Curated fields a claim carries from a merged-away source onto its target (Ruling 42).
_MERGE_FIELDS = ("name", "type", "icon", "place_id", "owner", "notes", "pos_x", "pos_y")
_POINT_FIELDS = ("pos_x", "pos_y")

TRUST_VALUES = frozenset({"known", "new", "unwanted"})
# Most devices one ``set_trust`` call takes, so a batch (one change row per device) stays
# readable in History and the Undo conflict check stays cheap.
BULK_TRUST_MAX = 500
SCAN_POLICY_VALUES = frozenset({"normal", "never"})
LINK_KINDS = frozenset({"wired", "wifi", "mesh_backhaul"})
WRITE_ACTORS = frozenset({"user", "claude", "system"})

# Most devices one nightly expiry run forgets, so the batch (one change row per device,
# interface and service) cannot bury History; a backlog drains over the following nights.
EXPIRE_DEVICES_PER_RUN = 100
# Most batches ``prune_history`` deletes in one run, so a first run on a large log does
# not hold the write lock for long; the rest go on the following nights.
PRUNE_HISTORY_BATCHES_PER_RUN = 5000
# Devices expire_uncurated_devices may forget: never curated (nothing a person or Claude
# wrote, no placement) and not seen since the cutoff (bound twice, as ?). A saved topology
# position is deliberately not checked: the first drag in the topology view pins every node.
# A device with a Z-Wave interface never expires (Phase 5 spec section 5.5): a dead switch is
# the track-down and replace case, and its history would go with it by cascade.
_UNCURATED_SQL = (
    "SELECT d.id FROM device d WHERE d.trust = 'new' AND d.online = 0"
    " AND d.scan_policy = 'normal' AND d.last_seen < ?"
    " AND d.owner IS NULL AND d.notes IS NULL AND d.place_id IS NULL"
    " AND d.pos_x IS NULL AND d.pos_y IS NULL AND d.roaming = 0"
    " AND NOT EXISTS (SELECT 1 FROM field_source f WHERE f.entity = 'device'"
    "  AND f.entity_id = d.id AND f.actor NOT LIKE 'collector:%')"
    " AND NOT EXISTS (SELECT 1 FROM interface i WHERE i.device_id = d.id AND i.last_seen >= ?)"
    " AND NOT EXISTS (SELECT 1 FROM interface z WHERE z.device_id = d.id AND z.kind = 'zwave')"
    " ORDER BY d.id"
)

_PLACE_COLUMNS = ("id", "name", "floor", "polygon")
_TEXT_FIELDS = frozenset({"name", "type", "icon", "owner", "notes"})
# Longest accepted user-supplied text, in characters (Ruling: one place, so pages, API and
# MCP agree). Over-long input is refused, never truncated.
NOTES_MAX = 4000
SHORT_TEXT_MAX = 200
TEXT_LIMITS: dict[str, int] = {
    "name": SHORT_TEXT_MAX,
    "type": SHORT_TEXT_MAX,
    "icon": SHORT_TEXT_MAX,
    "owner": SHORT_TEXT_MAX,
    "notes": NOTES_MAX,
}
LINK_DETAIL_MAX = SHORT_TEXT_MAX
_LINK_COLUMNS = ("id", "a_device_id", "b_device_id", "kind", "detail", "source", "layout")
_SERVICE_COLUMNS = (
    "id",
    "device_id",
    "port",
    "proto",
    "name",
    "product",
    "version",
    "source",
    "first_seen",
    "last_seen",
)
_FLOOR_PLAN_COLUMNS = (
    "id",
    "width",
    "height",
    "sha256",
    "file_name",
    "updated_at",
    "width_mm",
    "units",
)
# Compatibility with change rows written by older versions (the pre-v5 plan upload below,
# floor_plan snapshots without these columns, device snapshots without ``roaming`` or
# ``notify_presence``) stays while such a batch can still be in History: a database that
# keeps its log (``history_retention_days = 0``) holds them for ever, and one that prunes
# holds them for that many days after the schema change reached it. Remove it with a
# migration that rewrites those rows, not by waiting.
# Columns added by schema v5: a floor_plan snapshot logged before v5 lacks them, so
# re-inserting one (redo of an undone pre-v5 upload) fills these in (cf. ``roaming``).
_FLOOR_PLAN_V5_DEFAULTS: dict[str, Any] = {"width_mm": None, "units": "imperial"}
# The pre-v5 first upload logged these fields one by one with a NULL old value; the
# ``sha256`` row is the creation marker. Since v5 a plan is created with a row-level
# ``'*'`` change and none of these fields is ever logged with a NULL old value again
# (width/height/updated_at are NOT NULL, and sha256/file_name only leave NULL in a
# row-level blank -> image replacement), so such a row can only be a pre-v5 creation.
_FLOOR_PLAN_LEGACY_CREATION = frozenset({"sha256", "width", "height", "file_name", "updated_at"})

_PLAN_SHAPE_COLUMNS = ("id", "kind", "geometry", "label", "created_at")

_BLE_IDENTITY_COLUMNS = ("id", "device_id", "kind", "value", "created_at")
_BLE_HIDDEN_COLUMNS = ("id", "digest", "label", "hidden_at")

_FIELD_SOURCE_KEY = "_field_source"
# A deleted device's saved topology position ({"x", "y"}), present only if it had one.
_LAYOUT_KEY = "_layout"
_INTERFACE_COLUMNS = (
    "id",
    "device_id",
    "kind",
    "address",
    "is_random",
    "vendor",
    "ap_node",
    "band",
    "hints",
    "first_seen",
    "last_seen",
)
_LEASE_COLUMNS = ("id", "interface_id", "ipv4", "first_seen", "last_seen", "closed")
# A deleted interface's ip_lease rows (list of dicts), present only if it had any.
_LEASES_KEY = "_leases"
_DEVICE_COLUMNS = (
    "id",
    "name",
    "type",
    "icon",
    "place_id",
    "pos_x",
    "pos_y",
    "owner",
    "notes",
    "trust",
    "scan_policy",
    "roaming",
    "online",
    "notify_presence",
    "first_seen",
    "last_seen",
)

_ROW_COLUMNS: dict[str, tuple[str, ...]] = {
    "device": _DEVICE_COLUMNS,
    "interface": _INTERFACE_COLUMNS,
    "link": _LINK_COLUMNS,
    "service": _SERVICE_COLUMNS,
    "floor_plan": _FLOOR_PLAN_COLUMNS,
    "ble_identity": _BLE_IDENTITY_COLUMNS,
    "ble_hidden": _BLE_HIDDEN_COLUMNS,
    "plan_shape": _PLAN_SHAPE_COLUMNS,
}


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _text(label: str, value: object, limit: int) -> str | None:
    """User text -> stored value: trimmed, empty becomes ``None``, over ``limit`` refused.

    ``Invalid`` names the field and the limit; the text is never truncated.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise Invalid(f"{label} must be a string or None, got {value!r}")
    value = value.strip()
    if len(value) > limit:
        raise Invalid(f"{label} must be at most {limit} characters, got {len(value)}")
    return value or None


def _required_text(label: str, value: object, limit: int) -> str:
    """As ``_text`` but blank is refused too."""
    if not isinstance(value, str):
        raise Invalid(f"{label} must be a non-empty string")
    cleaned = _text(label, value, limit)
    if cleaned is None:
        raise Invalid(f"{label} must be a non-empty string")
    return cleaned


class ServiceCore:
    """Connection, lock, event bus and the helpers every Service write is built from."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        events: EventBus,
        clock: Clock,
        *,
        ip_match_window_min: int = 10,
    ) -> None:
        self.conn = conn
        self.events = events
        self.clock = clock
        # Settings.ip_match_window_min; readers pass it to the queries that decide which
        # open lease is current (Ruling 44).
        self.ip_match_window_min = ip_match_window_min
        # Process-wide write lock; the Ingestor acquires the same lock.
        self.lock = threading.RLock()

    def _now(self) -> str:
        return iso(self.clock())

    @contextmanager
    def _write_txn(self) -> Iterator[None]:
        """Hold the write lock and one BEGIN IMMEDIATE transaction.

        IMMEDIATE takes the write lock up front so a concurrent writer makes us
        wait on ``busy_timeout`` instead of failing on a read->write upgrade.
        """
        with self.lock:
            if self.conn.in_transaction:
                raise RuntimeError("Service write called inside an open transaction")
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                # COMMIT inside the try: if it fails we roll back rather than
                # leaving the connection stuck in an open transaction.
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def _publish(self, batch_id: int, actor: str) -> None:
        if batch_id:
            self.events.publish(Event(EVENT_CHANGE_APPLIED, {"batch_id": batch_id, "actor": actor}))

    @staticmethod
    def _check_actor(actor: str) -> None:
        if actor not in WRITE_ACTORS:
            raise Invalid(f"actor must be one of {sorted(WRITE_ACTORS)}, got {actor!r}")

    def _device_row(self, device_id: int) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM device WHERE id = ?", (device_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no device with id {device_id}")
        return row

    def _source(self, entity: str, entity_id: int, field: str) -> tuple[str | None, str | None]:
        row = self.conn.execute(
            "SELECT actor, set_at FROM field_source WHERE entity = ? AND entity_id = ?"
            " AND field = ?",
            (entity, entity_id, field),
        ).fetchone()
        if row is None:
            return None, None
        return str(row[0]), str(row[1])

    def _log_change(
        self,
        batch_id: int,
        entity: str,
        entity_id: int,
        field: str,
        old: Any,
        new: Any,
        old_actor: str | None = None,
        old_set_at: str | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO change(batch_id, entity, entity_id, field, old_value, new_value,"
            " old_actor, old_set_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (batch_id, entity, entity_id, field, _dump(old), _dump(new), old_actor, old_set_at),
        )

    def _write_field(
        self,
        batch_id: int,
        entity: str,
        entity_id: int,
        field: str,
        old: Any,
        new: Any,
        actor: str,
    ) -> None:
        """Log the change (with prior provenance), write the value, upsert field_source.

        ``entity`` and ``field`` are always internal whitelisted identifiers.
        """
        old_actor, old_set_at = self._source(entity, entity_id, field)
        self._log_change(batch_id, entity, entity_id, field, old, new, old_actor, old_set_at)
        self.conn.execute(f"UPDATE {entity} SET {field} = ? WHERE id = ?", (new, entity_id))
        self.conn.execute(
            "INSERT INTO field_source(entity, entity_id, field, actor, set_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(entity, entity_id, field)"
            " DO UPDATE SET actor = excluded.actor, set_at = excluded.set_at",
            (entity, entity_id, field, actor, self._now()),
        )

    def _validate_device_fields(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        """Check ``fields`` and return them with the text fields normalised."""
        unknown = set(fields) - USER_FIELDS
        if unknown:
            raise Invalid(f"not user-editable device fields: {sorted(unknown)}")
        clean = dict(fields)
        for field, value in fields.items():
            if field == "trust" and value not in TRUST_VALUES:
                raise Invalid(f"trust must be one of {sorted(TRUST_VALUES)}, got {value!r}")
            if field == "scan_policy" and value not in SCAN_POLICY_VALUES:
                raise Invalid(
                    f"scan_policy must be one of {sorted(SCAN_POLICY_VALUES)}, got {value!r}"
                )
            if field in ("pos_x", "pos_y") and value is not None and not _is_number(value):
                raise Invalid(f"{field} must be a number or None, got {value!r}")
            if (
                field == "place_id"
                and value is not None
                and (not isinstance(value, int) or isinstance(value, bool))
            ):
                raise Invalid(f"place_id must be an int or None, got {value!r}")
            if field == "notify_presence":
                if not isinstance(value, bool):
                    raise Invalid(f"notify_presence must be true or false, got {value!r}")
                clean[field] = int(value)
            if field in _TEXT_FIELDS:
                clean[field] = _text(field, value, TEXT_LIMITS[field])
        return clean

    @staticmethod
    def _leaving_room(row: sqlite3.Row, new_place_id: int | None) -> dict[str, Any]:
        """Placement fields to clear when a device's ``place_id`` changes.

        The point belongs to the old room, so it is cleared. ``roaming`` is kept
        for another room and cleared when the device leaves every room.
        """
        clear: dict[str, Any] = {f: None for f in ("pos_x", "pos_y") if row[f] is not None}
        if new_place_id is None and row["roaming"]:
            clear["roaming"] = 0
        return clear

    def begin_batch(self, actor: str) -> int:
        """Insert a ``batch`` row and return its id. Caller owns the transaction."""
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO batch(actor, at) VALUES (?, ?)", (actor, self._now())
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def collector_may_set(self, device_id: int, field: str) -> bool:
        """True if the field has no owner yet or is owned by a collector."""
        actor, _ = self._source("device", device_id, field)
        return actor is None or actor.startswith("collector:")

    def record_collector_field(
        self, batch_id: int, device_id: int, field: str, value: Any, collector: str
    ) -> bool:
        """Write a collector-discovered ``name``/``type``/``icon``/``place_id`` into ``batch_id``.

        Returns True if it wrote; False if a user/claude owns the field or the
        value is unchanged. Does not open/commit a transaction or publish events:
        the caller (Ingestor) owns both and should hold ``self.lock``.
        """
        if field not in COLLECTOR_FIELDS:
            raise Invalid(f"collectors may only set {sorted(COLLECTOR_FIELDS)}, not {field!r}")
        with self.lock:
            if not self.collector_may_set(device_id, field):
                return False
            old = self._device_row(device_id)[field]
            if old == value:
                return False
            self._write_field(
                batch_id, "device", device_id, field, old, value, f"collector:{collector}"
            )
            return True

    def _ensure_place(self, actor: str, name: str) -> tuple[int, str | None, int]:
        """Find the place called ``name``, creating it (logged) if it does not exist.

        Returns ``(place_id, polygon, batch_id)``. ``polygon`` is the stored text (None for
        a new place). ``batch_id`` is the batch begun to log the creation, or 0 when the
        place already existed (the caller then begins its own batch if it writes anything).
        Caller owns the transaction.
        """
        prow = self.conn.execute("SELECT id, polygon FROM place WHERE name = ?", (name,)).fetchone()
        if prow is not None:
            return int(prow[0]), prow[1], 0
        batch_id = self.begin_batch(actor)
        cur = self.conn.execute("INSERT INTO place(name) VALUES (?)", (name,))
        assert cur.lastrowid is not None
        place_id = cur.lastrowid
        self._write_field(batch_id, "place", place_id, "name", None, name, actor)
        return place_id, None, batch_id

    def update_device(self, actor: str, device_id: int, fields: dict[str, Any]) -> int:
        """Set user-editable fields; returns the batch id, or 0 if nothing changed.

        ``pos_x``/``pos_y`` are refused (``Invalid``): points go through
        ``place_devices``, which checks containment. A ``place_id`` change
        clears the device's point in the same batch, and a change to ``None``
        also clears ``roaming`` (roaming needs a room).
        """
        self._check_actor(actor)
        if "pos_x" in fields or "pos_y" in fields:
            raise Invalid("pos_x and pos_y cannot be set here; set positions with place_devices")
        fields = self._validate_device_fields(fields)
        batch_id = 0
        with self._write_txn():
            row = self._device_row(device_id)
            place_id = fields.get("place_id")
            if (
                place_id is not None
                and self.conn.execute("SELECT 1 FROM place WHERE id = ?", (place_id,)).fetchone()
                is None
            ):
                raise Invalid(f"no place with id {place_id}")
            changed = {f: v for f, v in fields.items() if row[f] != v}
            if "place_id" in changed:
                changed.update(self._leaving_room(row, changed["place_id"]))
            if changed:
                batch_id = self.begin_batch(actor)
                for field, value in changed.items():
                    self._write_field(
                        batch_id, "device", device_id, field, row[field], value, actor
                    )
        self._publish(batch_id, actor)
        return batch_id

    def set_trust(self, actor: str, device_ids: Sequence[int], trust: str) -> int:
        """Set ``trust`` on several devices in one batch; returns the batch id, or 0.

        One ``BEGIN IMMEDIATE`` transaction, one ``batch`` (so History shows one entry
        and one Undo reverses all of it) and one ``change.applied`` event. Devices that
        already have ``trust`` are left alone; when none needs the change nothing is
        written and the result is 0. Duplicate ids count once.

        ``Invalid`` for an unknown ``trust`` value, no ids, a non-integer id, or more
        than ``BULK_TRUST_MAX`` distinct ids; ``NotFound`` for an unknown device. Nothing
        is written on refusal, even if only the last id is unknown.
        """
        self._check_actor(actor)
        if trust not in TRUST_VALUES:
            raise Invalid(f"trust must be one of {sorted(TRUST_VALUES)}, got {trust!r}")
        for device_id in device_ids:
            if not isinstance(device_id, int) or isinstance(device_id, bool):
                raise Invalid(f"device ids must be integers, got {device_id!r}")
        ids = list(dict.fromkeys(device_ids))
        if not ids:
            raise Invalid("choose at least one device")
        if len(ids) > BULK_TRUST_MAX:
            raise Invalid(f"at most {BULK_TRUST_MAX} devices at once, got {len(ids)}")
        batch_id = 0
        with self._write_txn():
            rows = [self._device_row(device_id) for device_id in ids]
            todo = [row for row in rows if row["trust"] != trust]
            if todo:
                batch_id = self.begin_batch(actor)
                for row in todo:
                    self._write_field(
                        batch_id, "device", row["id"], "trust", row["trust"], trust, actor
                    )
        self._publish(batch_id, actor)
        return batch_id

    def set_place(self, actor: str, device_id: int, place_name: str) -> int:
        """Assign a device to the named place, creating the place if needed.

        Moving to another place clears the device's point in the same batch;
        ``roaming`` is kept.
        """
        self._check_actor(actor)
        place_name = _required_text("place_name", place_name, SHORT_TEXT_MAX)
        with self._write_txn():
            row = self._device_row(device_id)
            place_id, _polygon, batch_id = self._ensure_place(actor, place_name)
            if row["place_id"] != place_id:
                if not batch_id:
                    batch_id = self.begin_batch(actor)
                self._write_field(
                    batch_id, "device", device_id, "place_id", row["place_id"], place_id, actor
                )
                # The point belonged to the old room; roaming stays (it has a room).
                for field, value in self._leaving_room(row, place_id).items():
                    self._write_field(
                        batch_id, "device", device_id, field, row[field], value, actor
                    )
        self._publish(batch_id, actor)
        return batch_id

    def add_link(
        self,
        actor: str,
        a_device_id: int,
        b_device_id: int,
        kind: str,
        detail: str | None = None,
    ) -> int:
        """Add a manual link between two devices; logged as ``entity='link', field='*'``."""
        self._check_actor(actor)
        if kind not in LINK_KINDS:
            raise Invalid(f"link kind must be one of {sorted(LINK_KINDS)}, got {kind!r}")
        if a_device_id == b_device_id:
            raise Invalid("a link needs two different devices")
        detail = _text("detail", detail, LINK_DETAIL_MAX)
        with self._write_txn():
            self._device_row(a_device_id)
            self._device_row(b_device_id)
            batch_id = self.begin_batch(actor)
            cur = self.conn.execute(
                "INSERT INTO link(a_device_id, b_device_id, kind, detail, source)"
                " VALUES (?, ?, ?, ?, 'manual')",
                (a_device_id, b_device_id, kind, detail),
            )
            assert cur.lastrowid is not None
            link_id = cur.lastrowid
            self._log_change(batch_id, "link", link_id, "*", None, self._link_dict(link_id))
        self._publish(batch_id, actor)
        return batch_id

    def remove_link(self, actor: str, link_id: int) -> int:
        """Delete a link; the change row keeps the full row as ``old_value``."""
        self._check_actor(actor)
        with self._write_txn():
            old = self._link_dict(link_id)
            batch_id = self.begin_batch(actor)
            self._log_change(batch_id, "link", link_id, "*", old, None)
            self._delete_entity("link", link_id)
        self._publish(batch_id, actor)
        return batch_id

    def _link_dict(self, link_id: int) -> dict[str, Any]:
        row = self.conn.execute(
            f"SELECT {', '.join(_LINK_COLUMNS)} FROM link WHERE id = ?", (link_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no link with id {link_id}")
        return {c: row[c] for c in _LINK_COLUMNS}

    def create_placeholder_device(self, actor: str, name: str, type: str) -> tuple[int, int]:
        """Create a ``trust='known'`` device with no interfaces (e.g. an unmanaged switch).

        Logged as a row-level ``field='*'`` creation change followed by owned
        ``name``/``type`` field changes, so collectors never rename it.
        """
        self._check_actor(actor)
        name, type = self._check_new_device(name, type)
        with self._write_txn():
            batch_id = self.begin_batch(actor)
            device_id = self._create_device(batch_id, actor, name, type)
        self._publish(batch_id, actor)
        return device_id, batch_id

    def save_topology_layout(self, positions: Mapping[int, tuple[float, float]]) -> int:
        """Upsert saved topology node positions in one transaction; returns how many.

        A layout preference, so not logged as a change and not published. A non-finite
        coordinate raises ``Invalid`` and an unknown device id raises ``NotFound``; either
        way nothing is written.
        """
        for device_id, (x, y) in positions.items():
            if not (math.isfinite(x) and math.isfinite(y)):
                raise Invalid(f"position for device {device_id} must be finite numbers")
        with self._write_txn():
            for device_id, (x, y) in positions.items():
                self._device_row(device_id)  # NotFound if it does not exist
                self.conn.execute(
                    "INSERT INTO topology_layout(device_id, x, y) VALUES (?, ?, ?)"
                    " ON CONFLICT(device_id) DO UPDATE SET x = excluded.x, y = excluded.y",
                    (device_id, float(x), float(y)),
                )
        return len(positions)

    @staticmethod
    def _check_new_device(name: object, type: object) -> tuple[str, str]:
        """Normalised ``(name, type)`` for a new device; ``Invalid`` if blank or too long."""
        return (
            _required_text("name", name, TEXT_LIMITS["name"]),
            _required_text("type", type, TEXT_LIMITS["type"]),
        )

    def _create_device(self, batch_id: int, actor: str, name: str, type: str) -> int:
        """Insert a ``trust='known'`` device into ``batch_id``; returns its id.

        Logs a row-level ``field='*'`` creation then owned ``name``/``type``
        field changes. Caller owns the transaction and validated the inputs.
        """
        now = self._now()
        cur = self.conn.execute(
            "INSERT INTO device(trust, first_seen, last_seen) VALUES ('known', ?, ?)",
            (now, now),
        )
        assert cur.lastrowid is not None
        device_id = cur.lastrowid
        created = self._device_row(device_id)
        self._log_change(
            batch_id, "device", device_id, "*", None, {c: created[c] for c in _DEVICE_COLUMNS}
        )
        self._write_field(batch_id, "device", device_id, "name", None, name, actor)
        self._write_field(batch_id, "device", device_id, "type", None, type, actor)
        return device_id

    def claim_interface(self, actor: str, interface_id: int, device_id: int) -> int:
        """Move an interface (e.g. a phone's random MAC) onto ``device_id``; returns the batch id.

        Leases and observations key on ``interface_id`` and so follow it. If
        the source device is left with no interfaces it is merged away in the
        same batch: its services move to the target (on a ``(port, proto)``
        collision the target's row is kept and the source's row is logged as
        deleted), then the source row is deleted with its full JSON (and
        provenance and any saved topology layout, Ruling 32) logged so undo
        re-inserts it with its original id. A saved layout never blocks a claim.

        Raises ``NotFound`` for an unknown interface or target, and
        ``Invalid`` if the target already owns the interface, or if the
        source would be deleted but still has links, Bluetooth identities, a
        linked Bluetooth scanner, or a non-null curated field
        (name, type, icon, place_id, owner, notes, pos_x, pos_y) whose value
        differs from the target's non-null value (Ruling 42). Curated source
        fields the target lacks are copied onto it, with their provenance, in
        the same batch so undo restores both devices exactly. ``trust`` and
        ``scan_policy`` never block. The source's point (``pos_x``/``pos_y``) is
        copied only as a pair together with its room, and never onto a roaming
        target (Ruling 23a). Nothing is written on refusal.
        """
        self._check_actor(actor)
        with self._write_txn():
            irow = self.conn.execute(
                "SELECT device_id FROM interface WHERE id = ?", (interface_id,)
            ).fetchone()
            if irow is None:
                raise NotFound(f"no interface with id {interface_id}")
            self._device_row(device_id)
            source = int(irow[0])
            if source == device_id:
                raise Invalid(f"interface {interface_id} already belongs to device {device_id}")
            remaining = self.conn.execute(
                "SELECT count(*) FROM interface WHERE device_id = ? AND id != ?",
                (source, interface_id),
            ).fetchone()[0]
            delete_source = remaining == 0
            to_copy = self._plan_merge(source, device_id) if delete_source else []
            batch_id = self.begin_batch(actor)
            self._log_change(batch_id, "interface", interface_id, "device_id", source, device_id)
            self.conn.execute(
                "UPDATE interface SET device_id = ? WHERE id = ?", (device_id, interface_id)
            )
            if delete_source:
                self._copy_fields(batch_id, source, device_id, to_copy)
                self._merge_services(batch_id, source, device_id)
                self._log_change(
                    batch_id, "device", source, "*", self._snapshot("device", source), None
                )
                self._delete_entity("device", source)
        self._publish(batch_id, actor)
        return batch_id

    def forget_device(self, actor: str, device_id: int) -> int:
        """Delete a device with its interfaces, leases and services; returns the batch id.

        One batch, so *History -> Undo* restores everything with the original ids,
        values and provenance. Usable by any write actor, including ``"system"``
        (the nightly expiry job).

        Cascades (each logged, so undo restores them): the device's interfaces
        and their ``ip_lease`` rows, its services, its placement (room, floor-plan
        point, roaming flag), its field provenance and its saved topology
        position. Not restored by undo: raw ``observation`` rows (detached from
        the interface, then pruned by retention) and Bluetooth sightings.

        Refuses, deleting nothing, with ``Invalid``: a device that has links
        (remove them first), Bluetooth identities (unclaim them) or a linked
        Bluetooth scanner (unlink it). ``NotFound`` for an unknown device.

        If the device is seen again afterwards it comes back as a new device
        (``trust='new'``), not as the one forgotten. Undo then raises
        ``UndoConflict`` if one of its interfaces (same kind and address) has
        reappeared on another device, or its room has since been deleted.
        """
        self._check_actor(actor)
        with self._write_txn():
            self._device_row(device_id)
            self._refuse_if_referenced(device_id, "forgetting")
            batch_id = self.begin_batch(actor)
            self._forget_rows(batch_id, device_id)
        self._publish(batch_id, actor)
        return batch_id

    def _forget_rows(self, batch_id: int, device_id: int) -> None:
        """Log and delete a device's interfaces, services and the device itself.

        The caller owns the transaction and has checked ``_refuse_if_referenced``.
        """
        for table in ("interface", "service"):
            for (row_id,) in self.conn.execute(
                f"SELECT id FROM {table} WHERE device_id = ? ORDER BY id", (device_id,)
            ).fetchall():
                self._log_change(batch_id, table, row_id, "*", self._snapshot(table, row_id), None)
                self._delete_entity(table, row_id)
        self._log_change(
            batch_id, "device", device_id, "*", self._snapshot("device", device_id), None
        )
        self._delete_entity("device", device_id)

    def expire_uncurated_devices(
        self, older_than_days: int, *, limit: int = EXPIRE_DEVICES_PER_RUN
    ) -> int:
        """Forget devices nobody curated that have not been seen for ``older_than_days``.

        Returns how many were forgotten. ``0`` days means never: nothing is touched.

        A device qualifies when it is ``trust='new'``, offline, ``scan_policy='normal'``,
        has no owner, notes, room, floor-plan point or roaming flag, has no field written by
        ``user``, ``claude`` or ``system`` (only collectors named it, if anything), and
        neither it nor any of its interfaces was seen since the cutoff. A saved topology
        position does not count as curation: the first drag pins every node.

        Devices ``forget_device`` would refuse (links, Bluetooth identities, a linked
        scanner) are skipped and tried again next run.

        Logged, but compactly: one batch for the whole run (actor ``system``), at most
        ``limit`` devices per run so a first run on a large backlog does not bury History
        (the rest go on later nights). *History -> Undo* on the batch restores them all.
        """
        self._check_days(older_than_days)
        if older_than_days == 0:
            return 0
        cutoff = iso(self.clock() - timedelta(days=older_than_days))
        forgotten = 0
        batch_id = 0
        with self._write_txn():
            ids = [int(r[0]) for r in self.conn.execute(_UNCURATED_SQL, (cutoff, cutoff))]
            for device_id in ids:
                if forgotten >= limit:
                    break
                try:
                    self._refuse_if_referenced(device_id, "forgetting")
                except ValueError:
                    continue
                if not batch_id:
                    batch_id = self.begin_batch("system")
                self._forget_rows(batch_id, device_id)
                forgotten += 1
        self._publish(batch_id, "system")
        return forgotten

    def _refuse_if_referenced(self, device_id: int, verb: str) -> None:
        """Refuse when links, Bluetooth identities or a linked scanner hang off the device."""
        if self.conn.execute(
            "SELECT 1 FROM link WHERE a_device_id = ? OR b_device_id = ?", (device_id, device_id)
        ).fetchone():
            raise Invalid(f"device {device_id} has links; remove them before {verb}")
        if self.conn.execute(
            "SELECT 1 FROM ble_identity WHERE device_id = ?", (device_id,)
        ).fetchone():
            raise Invalid(
                f"device {device_id} has Bluetooth identities; unclaim them before {verb}"
            )
        if self.conn.execute(
            "SELECT 1 FROM ble_scanner WHERE device_id = ?", (device_id,)
        ).fetchone():
            raise Invalid(
                f"device {device_id} is linked to a Bluetooth scanner; unlink it before {verb}"
            )

    def _plan_merge(self, source: int, target: int) -> list[str]:
        """Return the curated source fields to copy onto ``target`` (Ruling 42), or refuse.

        ``trust`` and ``scan_policy`` never block, nor does a curated field whose
        value is NULL. A remaining non-null curated field (user/claude-owned, or a
        ``place_id`` whatever its provenance) is copied when the target's value is
        NULL, skipped when equal, and refuses the claim when it differs. Links,
        Bluetooth identities and a linked Bluetooth scanner still refuse.

        The one exception (Phase 5 spec section 5.5): a source ``place_id`` a collector
        set yields to a target that has another room. It is copied when the target has
        none, never conflicts, and a point in that room goes with it, since a point
        belongs to its room. So a Z-Wave replacement the collector placed in another
        Hubitat room can still be claimed onto the device it replaces.
        """
        if self.conn.execute(
            "SELECT 1 FROM link WHERE a_device_id = ? OR b_device_id = ?", (source, source)
        ).fetchone():
            raise Invalid(f"device {source} has links; remove them before claiming")
        if self.conn.execute(
            "SELECT 1 FROM ble_identity WHERE device_id = ?", (source,)
        ).fetchone():
            raise Invalid(f"device {source} has Bluetooth identities; unclaim them before claiming")
        if self.conn.execute("SELECT 1 FROM ble_scanner WHERE device_id = ?", (source,)).fetchone():
            raise Invalid(
                f"device {source} is linked to a Bluetooth scanner; unlink it before claiming"
            )
        src = self._device_row(source)
        tgt = self._device_row(target)
        actors = {
            str(r[0]): str(r[1])
            for r in self.conn.execute(
                "SELECT field, actor FROM field_source WHERE entity = 'device' AND entity_id = ?",
                (source,),
            )
        }
        owned = {field for field, actor in actors.items() if not actor.startswith("collector:")}
        # A room only a collector chose yields to the target's own room, with its point.
        room_yields = (
            actors.get("place_id", "").startswith("collector:")
            and tgt["place_id"] is not None
            and tgt["place_id"] != src["place_id"]
        )
        copy: list[str] = []
        conflicts: list[str] = []
        for field in _MERGE_FIELDS:
            if src[field] is None or (field not in owned and field != "place_id"):
                continue
            if field in _POINT_FIELDS and tgt["roaming"]:
                continue  # a roaming device has no point; the source's point is dropped
            if room_yields and field in ("place_id", *_POINT_FIELDS):
                continue
            if tgt[field] is None:
                copy.append(field)
            elif tgt[field] != src[field]:
                conflicts.append(field)
        if conflicts:
            raise Invalid(
                f"claim would discard curated fields on device {source}: {', '.join(conflicts)}"
                " \u2014 rename or clear them first"
            )
        # A point travels only as a pair and only with its room: the copied
        # place_id, or a target already in the source's room.
        same_room = tgt["place_id"] is not None and tgt["place_id"] == src["place_id"]
        point = [f for f in copy if f in _POINT_FIELDS]
        if point and (len(point) != 2 or not ("place_id" in copy or same_room)):
            copy = [f for f in copy if f not in _POINT_FIELDS]
        return copy

    def _copy_fields(self, batch_id: int, source: int, target: int, fields: list[str]) -> None:
        """Copy values and their provenance from ``source`` onto ``target`` (logged)."""
        src = self._device_row(source)
        for field in fields:
            old_actor, old_set_at = self._source("device", target, field)
            self._log_change(
                batch_id, "device", target, field, None, src[field], old_actor, old_set_at
            )
            self.conn.execute(f"UPDATE device SET {field} = ? WHERE id = ?", (src[field], target))
            actor, set_at = self._source("device", source, field)
            self._restore_source("device", target, field, actor, set_at)

    def _merge_services(self, batch_id: int, source: int, target: int) -> None:
        for row in self.conn.execute(
            "SELECT id, port, proto FROM service WHERE device_id = ? ORDER BY id", (source,)
        ).fetchall():
            service_id = int(row["id"])
            if self.conn.execute(
                "SELECT 1 FROM service WHERE device_id = ? AND port = ? AND proto = ?",
                (target, row["port"], row["proto"]),
            ).fetchone():
                self._log_change(
                    batch_id,
                    "service",
                    service_id,
                    "*",
                    self._snapshot("service", service_id),
                    None,
                )
                self._delete_entity("service", service_id)
            else:
                self._log_change(batch_id, "service", service_id, "device_id", source, target)
                self.conn.execute(
                    "UPDATE service SET device_id = ? WHERE id = ?", (target, service_id)
                )

    def prune_closed_leases(self, older_than_days: int) -> int:
        """Delete closed ``ip_lease`` rows last seen before the cutoff; returns the count.

        ``0`` days means never. Not logged in ``change``: leases are collector data (a
        forgotten device's leases are logged with it, inside its interface snapshot).
        """
        self._check_days(older_than_days)
        if older_than_days == 0:
            return 0
        cutoff = iso(self.clock() - timedelta(days=older_than_days))
        with self._write_txn():
            cur = self.conn.execute(
                "DELETE FROM ip_lease WHERE closed = 1 AND last_seen < ?", (cutoff,)
            )
        return cur.rowcount

    def prune_services(self, older_than_days: int) -> int:
        """Delete ``service`` rows last seen before the cutoff; returns the count.

        ``0`` days means never. Not logged in ``change`` (collector data), except that a
        service named in the change log (a claim moved or merged it) is kept, so undoing
        that claim never meets a missing row.
        """
        self._check_days(older_than_days)
        if older_than_days == 0:
            return 0
        cutoff = iso(self.clock() - timedelta(days=older_than_days))
        with self._write_txn():
            cur = self.conn.execute(
                "DELETE FROM service WHERE last_seen < ? AND NOT EXISTS ("
                "SELECT 1 FROM change c WHERE c.entity = 'service' AND c.entity_id = service.id)",
                (cutoff,),
            )
        return cur.rowcount

    @staticmethod
    def _check_days(older_than_days: object) -> None:
        if (
            not isinstance(older_than_days, int)
            or isinstance(older_than_days, bool)
            or older_than_days < 0
        ):
            raise Invalid(f"older_than_days must be a non-negative int, got {older_than_days!r}")

    def prune_observations(self, older_than_days: int) -> int:
        """Delete observations with ``seen_at`` older than ``older_than_days``; returns the count.

        Not logged in ``change`` (observations are raw input, not curated state).
        """
        self._check_days(older_than_days)
        cutoff = iso(self.clock() - timedelta(days=older_than_days))
        with self._write_txn():
            cur = self.conn.execute("DELETE FROM observation WHERE seen_at < ?", (cutoff,))
        return cur.rowcount

    def prune_history(
        self, older_than_days: int, *, limit: int = PRUNE_HISTORY_BATCHES_PER_RUN
    ) -> int:
        """Delete change-log batches older than ``older_than_days``; returns how many.

        ``0`` days means keep everything. A batch goes whole (its ``change`` rows and the
        ``batch`` row), never half. Not logged and not published: it is the log itself.

        What may go, and why undo still behaves the same for what stays:

        * Only a prefix of the log, by batch id. Undoing batch T asks about batches
          *later* than T (``UndoConflict``, the live filter, the placement check); it never
          reads an earlier one. So deleting everything before the first batch that is
          inside the window cannot change what any remaining batch can or cannot do,
          whereas deleting a later batch could hide a conflict. The cut is the lowest id
          whose ``at`` is inside the window, not each batch's own age, so a clock that
          stepped back cannot leave a hole in the middle.
        * Never a batch that a remaining batch undoes, nor, transitively, one that batch
          undoes (``undoes_batch_id`` is a foreign key and the chain's depth and root
          decide whether the batch is live). Such a batch is already undone, so it is not
          undoable itself; it stays only as the target.
        * Never the newest batch, so a batch id is not reused: a client's ``based_on``
          token and an open History page compare ids.

        At most ``limit`` batches a run, oldest first; the rest go on later nights.
        """
        self._check_days(older_than_days)
        if older_than_days == 0:
            return 0
        cutoff = iso(self.clock() - timedelta(days=older_than_days))
        with self._write_txn():
            newest = self.conn.execute("SELECT MAX(id) FROM batch").fetchone()[0]
            if newest is None:
                return 0
            first_kept = self.conn.execute(
                "SELECT MIN(id) FROM batch WHERE at >= ?", (cutoff,)
            ).fetchone()[0]
            boundary = int(newest if first_kept is None else first_kept)
            ids = [
                int(r[0])
                for r in self.conn.execute(
                    "WITH RECURSIVE keep(id) AS ("
                    " SELECT undoes_batch_id FROM batch"
                    "  WHERE id >= :boundary AND undoes_batch_id IS NOT NULL"
                    " UNION"
                    " SELECT b.undoes_batch_id FROM batch b JOIN keep k ON b.id = k.id"
                    "  WHERE b.undoes_batch_id IS NOT NULL)"
                    " SELECT id FROM batch WHERE id < :boundary"
                    " AND id NOT IN (SELECT id FROM keep) ORDER BY id LIMIT :limit",
                    {"boundary": boundary, "limit": limit},
                )
            ]
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                self.conn.execute(f"DELETE FROM change WHERE batch_id IN ({marks})", chunk)
                self.conn.execute(f"DELETE FROM batch WHERE id IN ({marks})", chunk)
        return len(ids)

    def _restore_source(
        self, entity: str, entity_id: int, field: str, actor: str | None, set_at: str | None
    ) -> None:
        if actor is None:
            self.conn.execute(
                "DELETE FROM field_source WHERE entity = ? AND entity_id = ? AND field = ?",
                (entity, entity_id, field),
            )
        else:
            self.conn.execute(
                "INSERT INTO field_source(entity, entity_id, field, actor, set_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(entity, entity_id, field)"
                " DO UPDATE SET actor = excluded.actor, set_at = excluded.set_at",
                (entity, entity_id, field, actor, set_at),
            )

    def _snapshot(self, entity: str, entity_id: int) -> dict[str, Any]:
        """Full row as a dict, plus its ``field_source`` rows (if any) for a device,
        the floor plan or a drawn shape."""
        snap = self._row_dict(entity, entity_id)
        if entity in ("device", "floor_plan", "plan_shape"):
            sources = {
                str(r[0]): [str(r[1]), str(r[2])]
                for r in self.conn.execute(
                    "SELECT field, actor, set_at FROM field_source"
                    " WHERE entity = ? AND entity_id = ? ORDER BY field",
                    (entity, entity_id),
                )
            }
            if sources:
                snap[_FIELD_SOURCE_KEY] = sources
            layout = (
                self.conn.execute(
                    "SELECT x, y FROM topology_layout WHERE device_id = ?", (entity_id,)
                ).fetchone()
                if entity == "device"
                else None
            )
            if layout is not None:
                snap[_LAYOUT_KEY] = {"x": layout["x"], "y": layout["y"]}
        elif entity == "interface":
            leases = [
                {c: r[c] for c in _LEASE_COLUMNS}
                for r in self.conn.execute(
                    f"SELECT {', '.join(_LEASE_COLUMNS)} FROM ip_lease"
                    " WHERE interface_id = ? ORDER BY id",
                    (entity_id,),
                )
            ]
            if leases:
                snap[_LEASES_KEY] = leases
        return snap

    def _row_dict(self, entity: str, entity_id: int) -> dict[str, Any]:
        cols = _ROW_COLUMNS[entity]
        row = self.conn.execute(
            f"SELECT {', '.join(cols)} FROM {entity} WHERE id = ?", (entity_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no {entity} with id {entity_id}")
        return {c: row[c] for c in cols}

    def _insert_row(self, entity: str, values: dict[str, Any]) -> int:
        """Insert ``values`` (``id`` None = assign a fresh one); returns the row id."""
        cols = _ROW_COLUMNS[entity]
        cur = self.conn.execute(
            f"INSERT INTO {entity}({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            tuple(values[c] for c in cols),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def _delete_entity(self, entity: str, entity_id: int) -> None:
        """Delete a device/link/place/service/ble_identity and its field_source rows.

        Same transaction as the caller. Refuses to silently cascade: a device
        still referenced by links, interfaces, services, BLE identities or a
        linked BLE scanner, or a place still holding devices or a floor/polygon,
        raises ``Invalid``. (References written by later batches are reported
        earlier as ``UndoConflict``; these are references the change log does
        not cover, e.g. discovered data.) A device's ``topology_layout`` and
        ``ble_sighting`` rows are deleted with it.
        """
        if entity == "device":
            for table, where in (
                ("link", "a_device_id = ? OR b_device_id = ?"),
                ("interface", "device_id = ? OR device_id = ?"),
                ("service", "device_id = ? OR device_id = ?"),
                ("ble_identity", "device_id = ? OR device_id = ?"),
                # ON DELETE SET NULL would drop the link silently and undo could not restore it.
                ("ble_scanner", "device_id = ? OR device_id = ?"),
            ):
                if self.conn.execute(
                    f"SELECT 1 FROM {table} WHERE {where}", (entity_id, entity_id)
                ).fetchone():
                    raise Invalid(f"cannot delete device {entity_id}: referenced by {table}")
            # A layout is a preference; callers snapshot it (``_layout``) before deleting.
            self.conn.execute("DELETE FROM topology_layout WHERE device_id = ?", (entity_id,))
            # Sightings are collector data and are not restored by undo (spec section 7).
            self.conn.execute("DELETE FROM ble_sighting WHERE device_id = ?", (entity_id,))
        elif entity == "interface":
            # Leases go with the interface (logged in its snapshot); observations
            # are raw input and are detached by ON DELETE SET NULL.
            self.conn.execute("DELETE FROM ip_lease WHERE interface_id = ?", (entity_id,))
        elif entity == "place":
            if self.conn.execute(
                "SELECT 1 FROM device WHERE place_id = ?", (entity_id,)
            ).fetchone():
                raise Invalid(f"cannot delete place {entity_id}: devices are assigned to it")
            if self.conn.execute(
                "SELECT 1 FROM place WHERE id = ? AND (floor IS NOT NULL OR polygon IS NOT NULL)",
                (entity_id,),
            ).fetchone():
                raise Invalid(f"cannot delete place {entity_id}: it has a floor/polygon")
        self.conn.execute(f"DELETE FROM {entity} WHERE id = ?", (entity_id,))
        self.conn.execute(
            "DELETE FROM field_source WHERE entity = ? AND entity_id = ?", (entity, entity_id)
        )

    def _digest(self, identity: Identity) -> str:
        return hidden_digest(ble_queries.ble_salt(self.conn), identity)

    def _row_digest(self, entity: str, row: Mapping[str, Any]) -> str:
        """The identity digest a logged ``ble_identity``/``ble_hidden`` row stands for."""
        if entity == "ble_hidden":
            return str(row["digest"])
        return self._digest(Identity(row["kind"], row["value"]))
