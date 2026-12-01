"""Floor plan, room and drawn-shape writes of the Service, and the placement of devices."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.floorplan.geometry import (
    check_aspect,
    check_furniture_fits,
    parse_door,
    parse_furniture,
    parse_label,
    parse_polygon,
    parse_wall,
    point_in_polygon,
)
from lanscape_atlas.service import queries
from lanscape_atlas.service.core import (
    _FLOOR_PLAN_V5_DEFAULTS,
    SHORT_TEXT_MAX,
    ServiceCore,
    _is_number,
    _required_text,
)

PLAN_UNITS = frozenset({"imperial", "metric"})
# Each side of a blank plan, in mm (spec §5.2: 1 m to 300 m).
BLANK_MIN_MM = 1_000
BLANK_MAX_MM = 300_000
# Largest real-world plan width a scale may set (1 km): a typo guard, not a physical limit.
SCALE_MAX_MM = 1_000_000.0

# Every kind the schema allows (0006_plan_shape.sql); SHAPE_RULES says which are drawable.
SHAPE_KINDS = frozenset({"wall", "door", "furniture", "label"})
SHAPES_MAX = 5_000
SHAPE_LABEL_MAX = 80


class StaleWrite(Exception):
    """Raised when a device's placement changed after the batch the client last saw."""

    def __init__(self, conflicting: list[int]) -> None:
        super().__init__(f"placement changed since it was loaded for devices {conflicting}")
        self.conflicting = conflicting


class StaleShapes(StaleWrite):
    """Raised by ``save_shapes`` when a batch newer than ``based_on`` touched any shape.

    ``conflicting`` holds that newest batch id (not device ids, unlike ``StaleWrite``).
    """

    def __init__(self, conflicting: list[int]) -> None:
        Exception.__init__(
            self, f"the drawing changed since it was loaded (batch {conflicting[-1]})"
        )
        self.conflicting = conflicting


@dataclass(frozen=True)
class NewShape:
    """A shape for ``Service.save_shapes`` to create. ``geometry`` is validated by kind."""

    kind: str
    geometry: Any
    label: str | None = None


@dataclass(frozen=True)
class ShapeEdit:
    """A shape's new ``geometry`` and ``label`` for ``Service.save_shapes`` (kind is kept)."""

    id: int
    geometry: Any
    label: str | None = None


@dataclass(frozen=True)
class ShapeRule:
    """How ``save_shapes`` validates one kind of shape.

    ``parse`` takes the raw geometry and returns it canonical (or raises ``Invalid``).
    ``label`` is ``"none"`` (must be None), ``"optional"`` or ``"required"``; a label
    is stripped and at most ``SHAPE_LABEL_MAX`` characters.
    """

    parse: Callable[[object], dict[str, Any]]
    label: str = "none"
    # Checks that need the plan's pixel size (width, height) once it is known; raises
    # ValueError. Run inside the transaction, after the staleness check.
    fit: Callable[[dict[str, Any], int, int], None] | None = None


def _fit_furniture(geometry: dict[str, Any], width: int, height: int) -> None:
    check_furniture_fits(geometry, width=width, height=height)


# The drawable kinds; a kind in SHAPE_KINDS but not here is refused as "not supported yet".
SHAPE_RULES: dict[str, ShapeRule] = {
    "wall": ShapeRule(parse_wall),
    "door": ShapeRule(parse_door),
    "furniture": ShapeRule(parse_furniture, label="optional", fit=_fit_furniture),
    "label": ShapeRule(parse_label, label="required"),
}


@dataclass(frozen=True)
class Placement:
    """One device's requested placement for ``Service.place_devices``.

    ``roaming=True``: ``place_id`` set, ``x``/``y`` None. ``roaming=False``: a point
    (``x`` and ``y``) inside the room's polygon, a room with no point, or no
    ``place_id`` and no point (unplaced).
    """

    device_id: int
    place_id: int | None
    x: float | None
    y: float | None
    roaming: bool = False


class FloorPlanMixin(ServiceCore):
    """Rooms, the floor plan image or blank plan, drawn shapes and device placement."""

    def save_room(self, actor: str, name: str, polygon: object) -> int:
        """Create the named room (place) if new, and store its polygon; returns the batch id.

        The name is stripped of leading and trailing whitespace first.

        ``polygon`` is validated by ``parse_polygon`` (``Invalid``, nothing
        written) and stored as ``json.dumps`` of the point lists so the text is
        stable. Creation follows the ``set_place`` pattern, so undo deletes the
        place. Redrawing a room clears, in the same batch, the point of every
        device in it whose point falls outside the new polygon, so undo restores
        the old polygon and those points. Returns 0 if nothing changed.
        """
        self._check_actor(actor)
        name = _required_text("name", name, SHORT_TEXT_MAX)
        text = json.dumps([list(p) for p in parse_polygon(polygon)])
        with self._write_txn():
            place_id, old, batch_id = self._ensure_place(actor, name)
            if old != text:
                if not batch_id:
                    batch_id = self.begin_batch(actor)
                self._write_field(batch_id, "place", place_id, "polygon", old, text, actor)
                self._clear_stranded(batch_id, place_id, json.loads(text), actor)
        self._publish(batch_id, actor)
        return batch_id

    def _clear_stranded(
        self, batch_id: int, place_id: int, polygon_points: object, actor: str
    ) -> None:
        """Clear (logged) the point of each device in ``place_id`` now outside its polygon."""
        polygon = parse_polygon(polygon_points)
        for row in self.conn.execute(
            "SELECT id, pos_x, pos_y FROM device WHERE place_id = ?"
            " AND (pos_x IS NOT NULL OR pos_y IS NOT NULL) ORDER BY id",
            (place_id,),
        ).fetchall():
            x, y = row["pos_x"], row["pos_y"]
            if x is not None and y is not None and point_in_polygon(x, y, polygon):
                continue
            for field in ("pos_x", "pos_y"):
                if row[field] is not None:
                    self._write_field(
                        batch_id, "device", int(row["id"]), field, row[field], None, actor
                    )

    def rename_room(self, actor: str, place_id: int, new_name: str) -> int:
        """Rename a place, keeping its id (and so its devices); returns the batch id.

        ``NotFound`` for an unknown place; ``Invalid`` for a blank or taken name.
        Returns 0 if the name is unchanged.
        """
        self._check_actor(actor)
        new_name = _required_text("new_name", new_name, SHORT_TEXT_MAX)
        batch_id = 0
        with self._write_txn():
            row = self.conn.execute("SELECT name FROM place WHERE id = ?", (place_id,)).fetchone()
            if row is None:
                raise NotFound(f"no place with id {place_id}")
            if row[0] != new_name:
                if self.conn.execute("SELECT 1 FROM place WHERE name = ?", (new_name,)).fetchone():
                    raise Invalid(f"a place named {new_name!r} already exists")
                batch_id = self.begin_batch(actor)
                self._write_field(batch_id, "place", place_id, "name", row[0], new_name, actor)
        self._publish(batch_id, actor)
        return batch_id

    def set_floor_plan(
        self, actor: str, *, width: int, height: int, sha256: str, file_name: str
    ) -> int:
        """Create or replace the single floor plan image (row id 1); returns the batch id.

        - No plan: creates an image plan (no scale, imperial units), logged as a
          row-level ``'*'`` creation that undo answers by deleting the row.
        - A blank plan: turns it into an image plan, keeping ``width_mm`` and
          ``units`` (spec §5.2), logged as one row-level ``'*'`` replacement so undo
          restores the blank plan exactly. The new image must keep the plan's aspect
          ratio while any room polygon or drawn shape exists; with neither, any aspect
          is accepted.
        - An image plan: replaces the image field by field; the aspect ratio must match.

        ``Invalid`` (nothing written) for bad arguments or a refused aspect.
        """
        self._check_actor(actor)
        if (
            isinstance(width, bool)
            or isinstance(height, bool)
            or not isinstance(width, int)
            or not isinstance(height, int)
            or width <= 0
            or height <= 0
        ):
            raise Invalid("width and height must be positive integers")
        if not isinstance(sha256, str) or not sha256:
            raise Invalid("sha256 must be a non-empty string")
        if not isinstance(file_name, str) or not file_name:
            raise Invalid("file_name must be a non-empty string")
        with self._write_txn():
            cur = self.conn.execute("SELECT * FROM floor_plan WHERE id = 1").fetchone()
            image = {"width": width, "height": height, "sha256": sha256, "file_name": file_name}
            if cur is None:
                batch_id = self.begin_batch(actor)
                self._create_plan(batch_id, actor, image)
            elif cur["sha256"] is None:
                if self._plan_has_drawing():
                    try:
                        check_aspect(int(cur["width"]), int(cur["height"]), width, height)
                    except Invalid:
                        raise Invalid(
                            "aspect ratio differs from the blank plan, and rooms are drawn on"
                            " it: crop the image to the plan's proportions first"
                        ) from None
                batch_id = self.begin_batch(actor)
                self._replace_plan(batch_id, actor, image)
            else:
                check_aspect(int(cur["width"]), int(cur["height"]), width, height)
                batch_id = self.begin_batch(actor)
                now = self._now()
                for field, value in (*image.items(), ("updated_at", now)):
                    self._write_field(batch_id, "floor_plan", 1, field, cur[field], value, actor)
        self._publish(batch_id, actor)
        return batch_id

    def create_blank_plan(
        self, actor: str, *, width_mm: float, height_mm: float, units: str
    ) -> int:
        """Create a blank plan (no image) of ``width_mm`` x ``height_mm``; returns the batch id.

        Only when no plan exists. Each side must be 1,000 to 300,000 mm; both are
        stored rounded to whole mm as ``width``/``height``, with ``width_mm = width``.
        Logged as a row-level ``'*'`` creation (undo deletes the row, redo re-creates
        it). ``Invalid`` otherwise, with nothing written.
        """
        self._check_actor(actor)
        sides = []
        for name, value in (("width", width_mm), ("depth", height_mm)):
            if not _is_number(value) or not math.isfinite(value):
                raise Invalid(f"{name} must be a number of millimetres")
            if not BLANK_MIN_MM <= value <= BLANK_MAX_MM:
                raise Invalid(f"{name} must be between 1 m and 300 m (3.3 ft and 984 ft)")
            sides.append(round(value))
        self._check_units(units)
        with self._write_txn():
            if self.conn.execute("SELECT 1 FROM floor_plan WHERE id = 1").fetchone():
                raise Invalid("a floor plan already exists")
            batch_id = self.begin_batch(actor)
            self._create_plan(
                batch_id,
                actor,
                {
                    "width": sides[0],
                    "height": sides[1],
                    "width_mm": float(sides[0]),
                    "units": units,
                },
            )
        self._publish(batch_id, actor)
        return batch_id

    def set_plan_scale(self, actor: str, *, width_mm: float) -> int:
        """Set an image plan's real-world width in mm; returns the batch id (0 if unchanged).

        A logged field write on ``floor_plan.width_mm``. Refused (``Invalid``) with
        no plan, on a blank plan (its scale is its size), or for a width that is not
        a finite number in (0, 1,000,000] mm. Rooms and devices keep their
        normalized positions, so only displayed lengths change.
        """
        self._check_actor(actor)
        if (
            not _is_number(width_mm)
            or not math.isfinite(width_mm)
            or not 0 < width_mm <= SCALE_MAX_MM
        ):
            raise Invalid("width_mm must be a number of millimetres above 0 and up to 1 km")
        batch_id = 0
        with self._write_txn():
            cur = self._plan_row()
            if cur["sha256"] is None:
                raise Invalid("a blank plan's scale is its size; it cannot be set")
            value = float(width_mm)
            if cur["width_mm"] != value:
                batch_id = self.begin_batch(actor)
                self._write_field(
                    batch_id, "floor_plan", 1, "width_mm", cur["width_mm"], value, actor
                )
        self._publish(batch_id, actor)
        return batch_id

    def set_plan_units(self, actor: str, units: str) -> int:
        """Set the plan's display units ('imperial' or 'metric'); returns the batch id.

        A logged field write on ``floor_plan.units``; 0 if unchanged. ``Invalid``
        for other values or when there is no plan.
        """
        self._check_actor(actor)
        self._check_units(units)
        batch_id = 0
        with self._write_txn():
            cur = self._plan_row()
            if cur["units"] != units:
                batch_id = self.begin_batch(actor)
                self._write_field(batch_id, "floor_plan", 1, "units", cur["units"], units, actor)
        self._publish(batch_id, actor)
        return batch_id

    @staticmethod
    def _check_units(units: object) -> None:
        if units not in PLAN_UNITS:
            raise Invalid(f"units must be one of {sorted(PLAN_UNITS)}, got {units!r}")

    def _plan_row(self) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM floor_plan WHERE id = 1"
        ).fetchone()
        if row is None:
            raise Invalid("there is no floor plan yet")
        return row

    def _plan_has_drawing(self) -> bool:
        """True if any room polygon or drawn shape exists (the aspect rule then applies).

        Shapes are ``plan_shape`` rows (schema v6). The table check stays so this also
        works on a connection still at an older schema (tests build those).
        """
        if self.conn.execute("SELECT 1 FROM place WHERE polygon IS NOT NULL LIMIT 1").fetchone():
            return True
        if self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'plan_shape'"
        ).fetchone():
            return self.conn.execute("SELECT 1 FROM plan_shape LIMIT 1").fetchone() is not None
        return False

    def _create_plan(self, batch_id: int, actor: str, values: Mapping[str, Any]) -> None:
        """Insert floor_plan row 1 from ``values`` and log it as a row-level creation.

        Every column written gets ``field_source`` (actor, now); the logged snapshot
        carries those rows so redo restores provenance with the row.
        """
        now = self._now()
        row: dict[str, Any] = {
            "id": 1,
            "sha256": None,
            "file_name": None,
            **_FLOOR_PLAN_V5_DEFAULTS,
            **values,
            "updated_at": now,
        }
        self._insert_row("floor_plan", row)
        for field in (*values, "updated_at"):
            self._restore_source("floor_plan", 1, field, actor, now)
        self._log_change(batch_id, "floor_plan", 1, "*", None, self._snapshot("floor_plan", 1))

    def _replace_plan(self, batch_id: int, actor: str, values: Mapping[str, Any]) -> None:
        """Overwrite fields of floor_plan row 1, logged as one row-level replacement.

        Used where a field-by-field write (and its field-by-field undo) would pass
        through a row the CHECK refuses, e.g. a blank plan getting its image (sha256
        and file_name leave NULL together). Changed fields get ``field_source``.
        """
        old = self._snapshot("floor_plan", 1)
        now = self._now()
        changed = {**values, "updated_at": now}
        sets = ", ".join(f"{field} = ?" for field in changed)
        self.conn.execute(f"UPDATE floor_plan SET {sets} WHERE id = 1", tuple(changed.values()))
        for field in changed:
            self._restore_source("floor_plan", 1, field, actor, now)
        self._log_change(batch_id, "floor_plan", 1, "*", old, self._snapshot("floor_plan", 1))

    def place_devices(
        self, actor: str, placements: Sequence[Placement], based_on: Mapping[int, int]
    ) -> int:
        """Set ``place_id``/``pos_x``/``pos_y``/``roaming`` for several devices in one batch.

        ``based_on`` maps each device id to the last placement batch the client
        saw for it (0 if none; a missing entry counts as 0). In one transaction,
        and before anything is written: every placement is validated (shape,
        known device, known place, point inside the room's polygon:
        ``Invalid``, ``NotFound`` for an unknown device), then any device
        whose ``queries.last_placement_batch`` is newer than ``based_on`` raises
        ``StaleWrite`` listing all such ids. Only changed fields are logged.
        Returns the batch id, or 0 if nothing changed.
        """
        self._check_actor(actor)
        for p in placements:
            self._validate_placement(p)
        ids = [p.device_id for p in placements]
        dupes = sorted({d for d in ids if ids.count(d) > 1})
        if dupes:
            raise Invalid(f"devices listed more than once: {dupes}")
        for device_id, seen in based_on.items():
            if isinstance(seen, bool) or not isinstance(seen, int):
                raise Invalid(f"based_on[{device_id}] must be an int, got {seen!r}")
        batch_id = 0
        with self._write_txn():
            rows = {p.device_id: self._device_row(p.device_id) for p in placements}
            polygons: dict[int, list[tuple[float, float]] | None] = {}
            for p in placements:
                if p.place_id is None:
                    continue
                if p.place_id not in polygons:
                    prow = self.conn.execute(
                        "SELECT polygon FROM place WHERE id = ?", (p.place_id,)
                    ).fetchone()
                    if prow is None:
                        raise Invalid(f"no place with id {p.place_id}")
                    polygons[p.place_id] = (
                        None if prow[0] is None else parse_polygon(json.loads(prow[0]))
                    )
                if p.x is None or p.y is None:
                    continue
                polygon = polygons[p.place_id]
                if polygon is None:
                    raise Invalid(f"place {p.place_id} has no polygon; draw the room first")
                if not point_in_polygon(p.x, p.y, polygon):
                    raise Invalid(
                        f"point ({p.x}, {p.y}) for device {p.device_id} is outside"
                        f" place {p.place_id}"
                    )
            stale = sorted(
                d for d in rows if queries.last_placement_batch(self.conn, d) > based_on.get(d, 0)
            )
            if stale:
                raise StaleWrite(stale)
            for p in placements:
                row = rows[p.device_id]
                target = {
                    "place_id": p.place_id,
                    "pos_x": p.x,
                    "pos_y": p.y,
                    "roaming": 1 if p.roaming else 0,
                }
                for field, value in target.items():
                    if row[field] == value:
                        continue
                    if not batch_id:
                        batch_id = self.begin_batch(actor)
                    self._write_field(
                        batch_id, "device", p.device_id, field, row[field], value, actor
                    )
        self._publish(batch_id, actor)
        return batch_id

    @staticmethod
    def _validate_placement(p: Placement) -> None:
        """Shape checks for one Placement (no database access); ``Invalid`` on failure."""
        if not isinstance(p, Placement):
            raise Invalid(f"expected a Placement, got {p!r}")
        if isinstance(p.device_id, bool) or not isinstance(p.device_id, int):
            raise Invalid(f"device_id must be an int, got {p.device_id!r}")
        if p.place_id is not None and (
            isinstance(p.place_id, bool) or not isinstance(p.place_id, int)
        ):
            raise Invalid(f"place_id must be an int or None, got {p.place_id!r}")
        for label, value in (("x", p.x), ("y", p.y)):
            if value is not None and not _is_number(value):
                raise Invalid(f"{label} must be a number or None, got {value!r}")
        if not isinstance(p.roaming, bool):
            raise Invalid(f"roaming must be a bool, got {p.roaming!r}")
        has_x, has_y = p.x is not None, p.y is not None
        if p.roaming:
            if p.place_id is None or has_x or has_y:
                raise Invalid(f"device {p.device_id}: roaming needs a place_id and no point")
            return
        if has_x != has_y:
            raise Invalid(f"device {p.device_id}: x and y must both be set or both be None")
        if has_x and p.place_id is None:
            raise Invalid(f"device {p.device_id}: a point needs a place_id")

    def save_shapes(
        self,
        actor: str,
        *,
        creates: Sequence[NewShape],
        updates: Sequence[ShapeEdit],
        deletes: Sequence[int],
        based_on: int,
    ) -> int:
        """Create, edit and delete drawn shapes in one batch; returns the batch id (0 if none).

        Everything is checked before anything is written, in one transaction:
        - each shape against ``SHAPE_RULES`` for its kind (``Invalid``; kinds the
          schema allows but no rule covers yet are refused as "not supported yet");
          an edit keeps the shape's kind;
        - plan-size checks (``ShapeRule.fit``): a furniture rectangle whose rotated
          corners leave the plan is refused, not clamped (after the staleness check);
        - ``based_on``: the newest batch that touched any shape when the page loaded
          (``queries.last_shapes_batch``). A newer one raises ``StaleShapes`` before
          ids are looked up, so a shape deleted elsewhere reads as stale, not unknown;
        - ids: each listed once across ``updates`` and ``deletes``, and existing
          (``NotFound`` otherwise);
        - at most ``SHAPES_MAX`` shapes on the plan afterwards.
        Deletions, then edits (only changed fields are logged), then creations.
        """
        self._check_actor(actor)
        new = [
            (c.kind, self._check_shape(c.kind, c.geometry, c.label)) for c in self._news(creates)
        ]
        edits = self._edits(updates)
        gone = [self._shape_id(d) for d in deletes]
        if isinstance(based_on, bool) or not isinstance(based_on, int):
            raise Invalid(f"based_on must be an int, got {based_on!r}")
        ids = [e.id for e in edits] + gone
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise Invalid(f"shapes listed more than once: {dupes}")
        batch_id = 0
        with self._write_txn():
            self._plan_row()
            newest = queries.last_shapes_batch(self.conn)
            if newest > based_on:
                raise StaleShapes([newest])
            current = {i: self._row_dict("plan_shape", i) for i in ids}
            plan_row = self._plan_row()
            for kind, (geometry, _label) in new:
                self._check_fit(kind, geometry, plan_row)
            changed: list[tuple[int, dict[str, Any]]] = []
            for e in edits:
                row = current[e.id]
                geometry, label = self._check_shape(str(row["kind"]), e.geometry, e.label)
                self._check_fit(str(row["kind"]), geometry, plan_row)
                target = {"geometry": geometry, "label": label}
                diff = {f: v for f, v in target.items() if row[f] != v}
                if diff:
                    changed.append((e.id, diff))
            total = self.conn.execute("SELECT count(*) FROM plan_shape").fetchone()[0]
            if int(total) - len(gone) + len(new) > SHAPES_MAX:
                raise Invalid(f"a plan holds at most {SHAPES_MAX} shapes")
            if not (gone or changed or new):
                return 0
            batch_id = self.begin_batch(actor)
            for shape_id in gone:
                old = self._snapshot("plan_shape", shape_id)
                self._log_change(batch_id, "plan_shape", shape_id, "*", old, None)
                self._delete_entity("plan_shape", shape_id)
            for shape_id, diff in changed:
                for field, value in diff.items():
                    old_value = current[shape_id][field]
                    self._write_field(
                        batch_id, "plan_shape", shape_id, field, old_value, value, actor
                    )
            for kind, (geometry, label) in new:
                self._create_shape(batch_id, actor, kind, geometry, label)
        self._publish(batch_id, actor)
        return batch_id

    @staticmethod
    def _news(creates: Sequence[NewShape]) -> list[NewShape]:
        for c in creates:
            if not isinstance(c, NewShape):
                raise Invalid(f"expected a NewShape, got {c!r}")
        return list(creates)

    def _edits(self, updates: Sequence[ShapeEdit]) -> list[ShapeEdit]:
        for u in updates:
            if not isinstance(u, ShapeEdit):
                raise Invalid(f"expected a ShapeEdit, got {u!r}")
            self._shape_id(u.id)
        return list(updates)

    @staticmethod
    def _shape_id(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise Invalid(f"a shape id must be an int, got {value!r}")
        return value

    @staticmethod
    def _check_fit(kind: str, geometry: str, plan_row: sqlite3.Row) -> None:
        """Run the kind's plan-size check (``ShapeRule.fit``) on canonical geometry JSON."""
        fit = SHAPE_RULES[kind].fit
        if fit is not None:
            fit(json.loads(geometry), int(plan_row["width"]), int(plan_row["height"]))

    @staticmethod
    def _check_shape(kind: object, geometry: object, label: object) -> tuple[str, str | None]:
        """Validate one shape; returns its canonical geometry JSON text and label."""
        if not isinstance(kind, str) or kind not in SHAPE_KINDS:
            raise Invalid(f"shape kind must be one of {sorted(SHAPE_KINDS)}, got {kind!r}")
        rule = SHAPE_RULES.get(kind)
        if rule is None:
            raise Invalid(f"{kind} shapes are not supported yet")
        canonical = json.dumps(rule.parse(geometry), sort_keys=True, separators=(",", ":"))
        if label is not None and not isinstance(label, str):
            raise Invalid(f"a {kind} label must be a string or None")
        text = label.strip() if label is not None else None
        if rule.label == "none":
            if label is not None:
                raise Invalid(f"a {kind} has no label")
        elif text == "" or text is None:
            if rule.label == "required":
                raise Invalid(f"a {kind} needs a label")
            text = None
        if text is not None and len(text) > SHAPE_LABEL_MAX:
            raise Invalid(f"a {kind} label is at most {SHAPE_LABEL_MAX} characters")
        return canonical, text

    def _create_shape(
        self, batch_id: int, actor: str, kind: str, geometry: str, label: str | None
    ) -> int:
        """Insert a shape and log it as a row-level creation (with its field_source)."""
        now = self._now()
        shape_id = self._insert_row(
            "plan_shape",
            {"id": None, "kind": kind, "geometry": geometry, "label": label, "created_at": now},
        )
        for field in ("kind", "geometry") if label is None else ("kind", "geometry", "label"):
            self._restore_source("plan_shape", shape_id, field, actor, now)
        self._log_change(
            batch_id, "plan_shape", shape_id, "*", None, self._snapshot("plan_shape", shape_id)
        )
        return shape_id
