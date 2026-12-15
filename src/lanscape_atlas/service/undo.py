"""The undo engine of the Service: conflict detection and inverse application."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.floorplan.geometry import (
    check_aspect,
    parse_polygon,
    point_in_polygon,
)
from lanscape_atlas.service.core import (
    _BLE_HIDDEN_COLUMNS,
    _DEVICE_COLUMNS,
    _FIELD_SOURCE_KEY,
    _FLOOR_PLAN_COLUMNS,
    _FLOOR_PLAN_LEGACY_CREATION,
    _FLOOR_PLAN_V5_DEFAULTS,
    _LAYOUT_KEY,
    _LEASE_COLUMNS,
    _LEASES_KEY,
    _LINK_COLUMNS,
    _PLACE_COLUMNS,
    _PLAN_SHAPE_COLUMNS,
    _ROW_COLUMNS,
    ServiceCore,
    _dump,
)
from lanscape_atlas.service.queries import _PLACEMENT_FIELDS


class UndoConflict(Exception):
    """Raised when a later, still-live batch changed something the undone batch touched.

    ``conflicting`` may be empty when the obstacle is not in the change log (e.g. a
    device the undo would reference no longer exists); ``reason`` then says why.
    """

    def __init__(self, conflicting: list[int], reason: str | None = None) -> None:
        super().__init__(reason or f"undo conflicts with later batches {conflicting}")
        self.conflicting = conflicting
        self.reason = reason


# Row-level entities that stand for one BLE identity (compared by salted digest in undo).
_BLE_ROW_ENTITIES = ("ble_identity", "ble_hidden")
# Entities whose ``device_id`` field is logged as a plain field change.
_DEVICE_REF_ENTITIES = frozenset({"interface", "service", "ble_scanner"})

_ENTITY_COLUMNS: dict[str, frozenset[str]] = {
    "device": frozenset(_DEVICE_COLUMNS) - {"id"},
    "link": frozenset(_LINK_COLUMNS) - {"id"},
    "place": frozenset(_PLACE_COLUMNS) - {"id"},
    # Only claim_interface writes these; device_id is their one undoable field.
    "interface": frozenset({"device_id"}),
    "service": frozenset({"device_id"}),
    "floor_plan": frozenset(_FLOOR_PLAN_COLUMNS) - {"id"},
    # claim_ble/unclaim_ble write these rows whole (field='*').
    "ble_identity": frozenset({"device_id", "kind", "value", "created_at"}),
    # hide_ble/unhide_ble (and claim_ble of a hidden identity) write these rows whole.
    "ble_hidden": frozenset(_BLE_HIDDEN_COLUMNS) - {"id"},
    # Only link_scanner writes this; name/last_seen are collector data, not logged.
    "ble_scanner": frozenset({"device_id"}),
    # save_shapes writes rows whole and edits geometry/label.
    "plan_shape": frozenset(_PLAN_SHAPE_COLUMNS) - {"id"},
    # Only map_hubitat_room writes this; name/last_seen are collector data, not logged.
    "hubitat_room": frozenset({"place_id"}),
}


@dataclass(frozen=True)
class _Change:
    entity: str
    entity_id: int
    field: str
    old: Any
    new: Any
    old_actor: str | None
    old_set_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> _Change:
        def load(raw: str | None) -> Any:
            return None if raw is None else json.loads(raw)

        return cls(
            entity=str(row["entity"]),
            entity_id=int(row["entity_id"]),
            field=str(row["field"]),
            old=load(row["old_value"]),
            new=load(row["new_value"]),
            old_actor=row["old_actor"],
            old_set_at=row["old_set_at"],
        )

    @property
    def is_place_existence(self) -> bool:
        """``place.name`` going to/from null encodes creation/deletion of the place."""
        return (
            self.entity == "place"
            and self.field == "name"
            and (self.old is None or self.new is None)
        )

    @property
    def is_legacy_floor_plan_creation(self) -> bool:
        """One of the per-field rows of a pre-v5 first upload (NULL old value).

        See ``_FLOOR_PLAN_LEGACY_CREATION``: since v5 these fields are never logged
        one by one with a NULL old value, so this cannot match a later write.
        """
        return (
            self.entity == "floor_plan"
            and self.field in _FLOOR_PLAN_LEGACY_CREATION
            and self.old is None
        )

    @property
    def is_floor_plan_creation(self) -> bool:
        """The marker of a pre-v5 first upload: ``sha256`` logged with a NULL old value.

        A plan created since v5 logs a row-level ``'*'`` creation instead.
        """
        return self.is_legacy_floor_plan_creation and self.field == "sha256"

    @property
    def creates(self) -> bool:
        return (
            self.field == "*" or self.is_place_existence or self.is_floor_plan_creation
        ) and self.old is None

    @property
    def reshapes_plan(self) -> bool:
        """Undoing this would remove the floor plan or change its aspect ratio.

        True for a plan creation (row-level or the pre-v5 marker) and for a row-level
        replacement whose two sides differ in aspect (an image of any aspect over a
        blank plan with nothing drawn on it).
        """
        if self.entity != "floor_plan":
            return False
        if self.creates:
            return True
        if self.field != "*" or not isinstance(self.old, dict) or not isinstance(self.new, dict):
            return False
        try:
            check_aspect(
                self.old["width"], self.old["height"], self.new["width"], self.new["height"]
            )
        except Invalid:
            return True
        return False


class UndoMixin(ServiceCore):
    """Revert a batch exactly, refusing when a later live batch touched the same things."""

    def undo(self, actor: str, batch_id: int) -> int:
        """Revert ``batch_id`` exactly; returns the new batch id.

        The new batch has ``undoes_batch_id = batch_id`` and logs every inverse
        write as an ordinary change row, so undoing it re-applies the original.
        Values *and* ``field_source`` provenance are restored to what they were
        before the batch. Raises ``NotFound`` (unknown batch), ``Invalid``
        ("already undone") or ``UndoConflict`` (a later, still-live batch
        touched something this batch changed, or now references an entity it
        created).
        """
        self._check_actor(actor)
        with self._write_txn():
            if (
                self.conn.execute("SELECT 1 FROM batch WHERE id = ?", (batch_id,)).fetchone()
                is None
            ):
                raise NotFound(f"no batch with id {batch_id}")
            if (
                self.conn.execute(
                    "SELECT 1 FROM batch WHERE undoes_batch_id = ?", (batch_id,)
                ).fetchone()
                is not None
            ):
                raise Invalid("already undone")
            rows = [
                _Change.from_row(r)
                for r in self.conn.execute(
                    "SELECT * FROM change WHERE batch_id = ? ORDER BY id", (batch_id,)
                )
            ]
            conflicting = self._undo_conflicts(batch_id, rows)
            if conflicting:
                raise UndoConflict(conflicting)
            for device_id in sorted(self._referenced_devices(rows)):
                if (
                    self.conn.execute("SELECT 1 FROM device WHERE id = ?", (device_id,)).fetchone()
                    is None
                ):
                    # Gone without a live batch to blame (deleted outside the change log).
                    raise UndoConflict([], f"cannot undo: device {device_id} no longer exists")
            self._check_undo_reinserts(rows)
            cur = self.conn.execute(
                "INSERT INTO batch(actor, at, undoes_batch_id) VALUES (?, ?, ?)",
                (actor, self._now(), batch_id),
            )
            assert cur.lastrowid is not None
            new_batch = cur.lastrowid
            for ch in reversed(rows):
                self._apply_inverse(new_batch, ch)
            # Raising here rolls the whole undo back.
            self._check_undo_placements(batch_id, new_batch, rows)
        self._publish(new_batch, actor)
        return new_batch

    def _check_undo_reinserts(self, rows: list[_Change]) -> None:
        """Refuse an undo whose re-inserted rows would collide with data seen since.

        An interface is unique by (kind, address): if the collectors have seen the
        address again, it now belongs to a new device. A restored device's room
        must still exist, as must the place a restored Hubitat room mapping names.
        None of these is in the change log (discovery is not logged, and a room's
        deletion is only found by name), so ``conflicting`` is empty.
        """
        for ch in rows:
            if ch.entity == "hubitat_room" and ch.field == "place_id" and ch.old is not None:
                if not self.conn.execute("SELECT 1 FROM place WHERE id = ?", (ch.old,)).fetchone():
                    raise UndoConflict(
                        [],
                        f"cannot undo: the place Hubitat room {ch.entity_id} was mapped to"
                        " no longer exists",
                    )
            if ch.field != "*" or ch.old is None or ch.new is not None:
                continue
            if ch.entity == "interface":
                owner = self.conn.execute(
                    "SELECT device_id FROM interface WHERE kind = ? AND address = ?",
                    (ch.old["kind"], ch.old["address"]),
                ).fetchone()
                if owner is not None:
                    raise UndoConflict(
                        [],
                        f"cannot undo: an interface of device {ch.old['device_id']} was seen"
                        f" again and now belongs to device {owner[0]}",
                    )
            elif ch.entity == "device" and ch.old.get("place_id") is not None:
                if not self.conn.execute(
                    "SELECT 1 FROM place WHERE id = ?", (ch.old["place_id"],)
                ).fetchone():
                    raise UndoConflict(
                        [], f"cannot undo: the room of device {ch.entity_id} no longer exists"
                    )

    def _check_undo_placements(self, batch_id: int, new_batch: int, rows: list[_Change]) -> None:
        """After an undo's inverses are applied, refuse a placement that breaks spec section 3.

        Checked: devices whose placement the undone batch touched, and devices in
        a place whose polygon it touched. A point must have a place whose
        *current* polygon contains it, and a roaming device must have a room and
        no point. A violation raises ``UndoConflict`` naming the later live
        batches that redrew that room or changed that device's placement
        (Ruling 23c). With no such batch the undo restores exactly the state
        from before ``batch_id`` (e.g. pre-Phase 2 data), so it is allowed.
        """
        devices = {
            ch.entity_id
            for ch in rows
            if ch.entity == "device" and (ch.field == "*" or ch.field in _PLACEMENT_FIELDS)
        }
        places = {ch.entity_id for ch in rows if ch.entity == "place" and ch.field == "polygon"}
        for pid in places:
            devices.update(
                int(r[0])
                for r in self.conn.execute("SELECT id FROM device WHERE place_id = ?", (pid,))
            )
        live = self._live_filter(batch_id)
        conflicting: set[int] = set()
        for device_id in sorted(devices):
            row = self.conn.execute(
                "SELECT place_id, pos_x, pos_y, roaming FROM device WHERE id = ?", (device_id,)
            ).fetchone()
            if row is None or self._placement_ok(row):
                continue
            found = {
                int(r[0])
                for r in self.conn.execute(
                    "SELECT DISTINCT batch_id FROM change WHERE batch_id > ?"
                    " AND entity = 'device' AND entity_id = ?"
                    f" AND field IN ('*', {', '.join('?' for _ in _PLACEMENT_FIELDS)})",
                    (batch_id, device_id, *_PLACEMENT_FIELDS),
                )
            }
            if row["place_id"] is not None:
                found.update(
                    int(r[0])
                    for r in self.conn.execute(
                        "SELECT DISTINCT batch_id FROM change WHERE batch_id > ?"
                        " AND entity = 'place' AND entity_id = ? AND field = 'polygon'",
                        (batch_id, row["place_id"]),
                    )
                )
            conflicting |= {b for b in found if b != new_batch and live(b)}
        if conflicting:
            raise UndoConflict(sorted(conflicting))

    def _placement_ok(self, row: sqlite3.Row) -> bool:
        """Spec section 3 invariants for one device's (place_id, pos_x, pos_y, roaming)."""
        x, y, place_id = row["pos_x"], row["pos_y"], row["place_id"]
        if row["roaming"]:
            return place_id is not None and x is None and y is None
        if x is None and y is None:
            return True
        if x is None or y is None or place_id is None:
            return False
        prow = self.conn.execute("SELECT polygon FROM place WHERE id = ?", (place_id,)).fetchone()
        if prow is None or prow[0] is None:
            return False
        return point_in_polygon(x, y, parse_polygon(json.loads(prow[0])))

    def _live_filter(self, batch_id: int) -> Callable[[int], bool]:
        """Return a predicate: is later batch L a conflict source for undoing ``batch_id``?

        L is excluded only when its effect provably nets out entirely after
        ``batch_id``:

        (i) L has itself been undone (its undoer is later than L, hence later
        than ``batch_id``, so the pair cancels out after the target); or
        (ii) L is an odd-depth undo batch (it cancels its chain root R) and
        R > ``batch_id``, so the cancelled write and its cancellation both lie
        after the target.

        Everything else is live, in particular an undo whose chain root is at
        or before ``batch_id``: it rewrote state *on top of* the target and
        undoing the target would clobber it. Even-depth undo tails (re-applying
        R) are live too; undoing them is how the user clears the conflict.
        """
        parent: dict[int, int] = {}
        for bid, target in self.conn.execute(
            "SELECT id, undoes_batch_id FROM batch WHERE undoes_batch_id IS NOT NULL"
        ):
            parent[int(bid)] = int(target)
        undone = set(parent.values())

        def live(bid: int) -> bool:
            if bid in undone:
                return False
            depth, root = 0, bid
            while root in parent:
                root = parent[root]
                depth += 1
            return not (depth % 2 == 1 and root > batch_id)

        return live

    def _undo_conflicts(self, batch_id: int, rows: list[_Change]) -> list[int]:
        live = self._live_filter(batch_id)
        found: set[int] = set()

        def collect(sql: str, params: tuple[Any, ...]) -> None:
            for (bid,) in self.conn.execute(sql, params):
                if live(int(bid)):
                    found.add(int(bid))

        for ch in rows:
            whole = ch.field == "*" or ch.is_place_existence or ch.is_floor_plan_creation
            # Same entity: same field, or any field when either side is row-level.
            collect(
                "SELECT DISTINCT batch_id FROM change WHERE batch_id > ? AND entity = ?"
                " AND entity_id = ? AND (field = ? OR field = '*' OR ? OR"
                " (entity = 'place' AND field = 'name'"
                "  AND (old_value = 'null' OR new_value = 'null')))",
                (batch_id, ch.entity, ch.entity_id, ch.field, whole),
            )
            # References to an entity this batch created (undo would delete it): a device
            # in the place, or a Hubitat room mapped to it.
            if ch.creates and ch.entity == "place":
                ref = _dump(ch.entity_id)
                collect(
                    "SELECT DISTINCT batch_id FROM change WHERE batch_id > ?"
                    " AND entity IN ('device', 'hubitat_room') AND field = 'place_id'"
                    " AND (old_value = ? OR new_value = ?)",
                    (batch_id, ref, ref),
                )
            # Undo would delete the plan (or change its aspect) under room polygons or
            # drawn shapes written after it: refuse rather than strand or distort them.
            # plan_shape (schema v6, issue #10) is matched in the change log, which works
            # before that table exists.
            if ch.reshapes_plan:
                collect(
                    "SELECT DISTINCT batch_id FROM change WHERE batch_id > ?"
                    " AND ((entity = 'place' AND field = 'polygon') OR entity = 'plan_shape')",
                    (batch_id,),
                )
            if ch.creates and ch.entity == "device":
                ref = _dump(ch.entity_id)
                collect(
                    "SELECT DISTINCT batch_id FROM change WHERE batch_id > ?"
                    " AND entity IN ('interface', 'service', 'ble_scanner')"
                    " AND field = 'device_id' AND (old_value = ? OR new_value = ?)",
                    (batch_id, ref, ref),
                )
                for bid, row in self._later_rows(batch_id, "link"):
                    if ch.entity_id in (row["a_device_id"], row["b_device_id"]) and live(bid):
                        found.add(bid)
                for bid, row in self._later_rows(batch_id, "ble_identity"):
                    if row["device_id"] == ch.entity_id and live(bid):
                        found.add(bid)
            # A BLE identity is claimed or hidden at most once, across row ids: a later
            # claim, unclaim, hide or unhide of the same identity (same salted digest)
            # blocks undoing this row.
            if ch.entity in _BLE_ROW_ENTITIES and ch.field == "*":
                mine = self._row_digest(ch.entity, ch.old if ch.old is not None else ch.new)
                for entity in _BLE_ROW_ENTITIES:
                    for bid, row in self._later_rows(batch_id, entity):
                        if live(bid) and self._row_digest(entity, row) == mine:
                            found.add(bid)
        # Undo would re-point a row at a device a later live batch deleted.
        for device_id in sorted(self._referenced_devices(rows)):
            collect(
                "SELECT DISTINCT batch_id FROM change WHERE batch_id > ? AND entity = 'device'"
                " AND entity_id = ? AND field = '*' AND new_value = 'null'",
                (batch_id, device_id),
            )
        return sorted(found)

    @staticmethod
    def _referenced_devices(rows: list[_Change]) -> set[int]:
        """Device ids the inverses of ``rows`` would point rows at.

        A re-inserted ``link``/``service``/``ble_identity`` row references its
        devices; a restored ``device_id`` field references its old value. Devices
        the same batch deleted are excluded: its undo re-inserts them first.
        """
        restored = {
            ch.entity_id
            for ch in rows
            if ch.entity == "device" and ch.field == "*" and ch.old is not None
        }
        refs: set[int] = set()
        for ch in rows:
            if ch.field == "*" and isinstance(ch.old, dict):
                if ch.entity == "link":
                    refs.update((ch.old["a_device_id"], ch.old["b_device_id"]))
                elif ch.entity in ("service", "ble_identity", "interface"):
                    refs.add(ch.old["device_id"])
            elif (
                ch.field == "device_id"
                and ch.entity in _DEVICE_REF_ENTITIES
                and isinstance(ch.old, int)
            ):
                refs.add(ch.old)
        return {int(d) for d in refs if d is not None} - restored

    def _later_rows(self, batch_id: int, entity: str) -> Iterator[tuple[int, dict[str, Any]]]:
        """Yield ``(batch_id, row)`` for each side of later row-level changes on ``entity``."""
        for bid, old_v, new_v in self.conn.execute(
            "SELECT batch_id, old_value, new_value FROM change WHERE batch_id > ?"
            " AND entity = ? AND field = '*'",
            (batch_id, entity),
        ).fetchall():
            for raw in (old_v, new_v):
                row = json.loads(raw) if raw is not None else None
                if row:
                    yield int(bid), row

    def _apply_inverse(self, batch_id: int, ch: _Change) -> None:
        if ch.entity not in _ENTITY_COLUMNS:
            raise RuntimeError(f"cannot undo change on unknown entity {ch.entity!r}")
        if ch.field == "*":
            if ch.old is None:  # creation -> delete
                current = self._snapshot(ch.entity, ch.entity_id)
                self._log_change(batch_id, ch.entity, ch.entity_id, "*", current, None)
                self._delete_entity(ch.entity, ch.entity_id)
            elif ch.new is not None:  # whole-row replacement (floor_plan) -> put old back
                self._restore_row(batch_id, ch)
            else:  # removal -> re-insert (original id unless discovered data reused it)
                row = dict(ch.old)
                entity_id = ch.entity_id
                if (
                    ch.entity == "service"
                    and self.conn.execute(
                        "SELECT 1 FROM service WHERE id = ?", (entity_id,)
                    ).fetchone()
                ):
                    # service ids are not AUTOINCREMENT; a later discovery may
                    # have taken it. Re-insert under a fresh id and log that id.
                    row["id"] = None
                if (
                    ch.entity == "interface"
                    and self.conn.execute(
                        "SELECT 1 FROM interface WHERE id = ?", (entity_id,)
                    ).fetchone()
                ):
                    # interface ids are not AUTOINCREMENT either; take a fresh one.
                    row["id"] = None
                if ch.entity == "device":
                    # Snapshots logged before schema v2 have no roaming key, before v9
                    # no notify_presence key.
                    row.setdefault("roaming", 0)
                    row.setdefault("notify_presence", 0)
                if ch.entity == "floor_plan":
                    # Snapshots logged before schema v5 have no width_mm/units keys.
                    for key, default in _FLOOR_PLAN_V5_DEFAULTS.items():
                        row.setdefault(key, default)
                entity_id = self._insert_row(ch.entity, row)
                row["id"] = entity_id
                for field, (src_actor, src_set_at) in sorted(
                    row.get(_FIELD_SOURCE_KEY, {}).items()
                ):
                    self._restore_source(ch.entity, entity_id, field, src_actor, src_set_at)
                if ch.entity == "interface":
                    self._restore_leases(entity_id, row.get(_LEASES_KEY, []))
                layout = row.get(_LAYOUT_KEY)
                if ch.entity == "device" and isinstance(layout, dict):
                    self.conn.execute(
                        "INSERT INTO topology_layout(device_id, x, y) VALUES (?, ?, ?)",
                        (entity_id, layout.get("x"), layout.get("y")),
                    )
                self._log_change(batch_id, ch.entity, entity_id, "*", None, row)
            return
        if ch.field not in _ENTITY_COLUMNS[ch.entity]:
            raise RuntimeError(f"cannot undo change on unknown field {ch.entity}.{ch.field}")
        if ch.is_legacy_floor_plan_creation:
            # Pre-v5 first upload: the sha256 marker deletes the whole row; the sibling
            # per-field creation changes are covered by that deletion.
            if ch.field == "sha256":
                current = self._snapshot("floor_plan", ch.entity_id)
                self._log_change(batch_id, "floor_plan", ch.entity_id, "*", current, None)
                self._delete_entity("floor_plan", ch.entity_id)
            return
        if ch.is_place_existence:
            cur_actor, cur_set_at = self._source("place", ch.entity_id, "name")
            if ch.old is None:  # place creation -> delete
                self._log_change(
                    batch_id, "place", ch.entity_id, "name", ch.new, None, cur_actor, cur_set_at
                )
                self._delete_entity("place", ch.entity_id)
            else:  # place deletion (by an earlier undo) -> re-create with same id
                self.conn.execute(
                    "INSERT INTO place(id, name) VALUES (?, ?)", (ch.entity_id, ch.old)
                )
                self._log_change(
                    batch_id, "place", ch.entity_id, "name", None, ch.old, cur_actor, cur_set_at
                )
                self._restore_source("place", ch.entity_id, "name", ch.old_actor, ch.old_set_at)
            return
        cur_actor, cur_set_at = self._source(ch.entity, ch.entity_id, ch.field)
        row = self.conn.execute(
            f"SELECT {ch.field} FROM {ch.entity} WHERE id = ?", (ch.entity_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no {ch.entity} with id {ch.entity_id}")
        self._log_change(
            batch_id, ch.entity, ch.entity_id, ch.field, row[0], ch.old, cur_actor, cur_set_at
        )
        self.conn.execute(
            f"UPDATE {ch.entity} SET {ch.field} = ? WHERE id = ?", (ch.old, ch.entity_id)
        )
        self._restore_source(ch.entity, ch.entity_id, ch.field, ch.old_actor, ch.old_set_at)

    def _restore_leases(self, interface_id: int, leases: list[dict[str, Any]]) -> None:
        """Re-insert a deleted interface's leases (original ids unless discovery took them)."""
        cols = [c for c in _LEASE_COLUMNS if c not in ("id", "interface_id")]
        for lease in leases:
            lease_id = lease["id"]
            if self.conn.execute("SELECT 1 FROM ip_lease WHERE id = ?", (lease_id,)).fetchone():
                lease_id = None
            self.conn.execute(
                f"INSERT INTO ip_lease(id, interface_id, {', '.join(cols)})"
                f" VALUES (?, ?, {', '.join('?' for _ in cols)})",
                (lease_id, interface_id, *(lease[c] for c in cols)),
            )

    def _restore_row(self, batch_id: int, ch: _Change) -> None:
        """Undo a row-level replacement: write ``ch.old``'s columns and provenance back.

        Logs the inverse as another replacement (current -> restored), so undoing the
        undo replaces it again. Only ``floor_plan`` is ever replaced whole.
        """
        if ch.entity != "floor_plan":
            raise RuntimeError(f"cannot undo a row replacement on {ch.entity!r}")
        current = self._snapshot(ch.entity, ch.entity_id)
        row = ch.old  # a replacement exists only since v5, so the snapshot has every column
        cols = [c for c in _ROW_COLUMNS[ch.entity] if c != "id"]
        self.conn.execute(
            f"UPDATE {ch.entity} SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
            (*(row[c] for c in cols), ch.entity_id),
        )
        self.conn.execute(
            "DELETE FROM field_source WHERE entity = ? AND entity_id = ?",
            (ch.entity, ch.entity_id),
        )
        for field, (src_actor, src_set_at) in sorted(row.get(_FIELD_SOURCE_KEY, {}).items()):
            self._restore_source(ch.entity, ch.entity_id, field, src_actor, src_set_at)
        restored = self._snapshot(ch.entity, ch.entity_id)
        self._log_change(batch_id, ch.entity, ch.entity_id, "*", current, restored)
