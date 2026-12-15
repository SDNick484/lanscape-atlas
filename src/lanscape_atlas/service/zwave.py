"""Z-Wave writes of the Service: Hubitat room mapping, placement ownership and history pruning.

Each Hubitat room is mapped once, by a person, to an Atlas place (``map_hubitat_room``). The
hubitat collector then places the Z-Wave devices it owns in their room's place on every poll
(``ingest.zwave.apply_placement``), until a person touches the device's placement
(``collector_owns_placement``). See spec section 5.3.
"""

from __future__ import annotations

from datetime import timedelta

from lanscape_atlas.clock import iso
from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.service.core import ServiceCore

# A person (or Claude, or an undo restoring their value) owns a device's placement once any of
# these was last set by someone other than a collector. place_id alone is not enough: a drag
# inside the collector's room writes only pos_x and pos_y.
_PLACEMENT_FIELDS = ("place_id", "pos_x", "pos_y", "roaming")


def _is_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class ZwaveMixin(ServiceCore):
    """Hubitat room mapping, collector placement ownership, and ``zwave_sample`` pruning."""

    def map_hubitat_room(self, actor: str, room_id: int, place_id: int | None) -> int:
        """Map Hubitat room ``room_id`` to Atlas place ``place_id`` (None clears it).

        One change on entity ``hubitat_room``, field ``place_id``, so History shows it and
        Undo reverts it. Devices follow the mapping on the next poll, not here. Returns the
        batch id, or 0 when the room already has that mapping (nothing is written).

        ``NotFound`` for an unknown room or place; ``Invalid`` for a bad actor or id.
        """
        self._check_actor(actor)
        if not _is_id(room_id):
            raise Invalid(f"room_id must be an int, got {room_id!r}")
        if place_id is not None and not _is_id(place_id):
            raise Invalid(f"place_id must be an int or None, got {place_id!r}")
        batch_id = 0
        with self._write_txn():
            row = self.conn.execute(
                "SELECT place_id FROM hubitat_room WHERE id = ?", (room_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"no Hubitat room with id {room_id}")
            if (
                place_id is not None
                and self.conn.execute("SELECT 1 FROM place WHERE id = ?", (place_id,)).fetchone()
                is None
            ):
                raise NotFound(f"no place with id {place_id}")
            if row[0] != place_id:
                batch_id = self.begin_batch(actor)
                self._write_field(
                    batch_id, "hubitat_room", room_id, "place_id", row[0], place_id, actor
                )
        self._publish(batch_id, actor)
        return batch_id

    def collector_owns_placement(self, device_id: int) -> bool:
        """True while no person has touched the device's placement (spec section 5.3).

        False when any of ``place_id``, ``pos_x``, ``pos_y`` or ``roaming`` has a
        ``field_source`` actor that is not a collector.
        """
        marks = ", ".join("?" for _ in _PLACEMENT_FIELDS)
        with self.lock:
            row = self.conn.execute(
                "SELECT 1 FROM field_source WHERE entity = 'device' AND entity_id = ?"
                f" AND field IN ({marks}) AND actor NOT LIKE 'collector:%' LIMIT 1",
                (device_id, *_PLACEMENT_FIELDS),
            ).fetchone()
        return row is None

    def prune_zwave(self, older_than_days: int) -> int:
        """Delete ``zwave_sample`` rows from before the cutoff; returns how many.

        ``0`` days means never. Not logged and not published: samples are collector data.
        ``zwave_state`` (the latest poll) is never pruned.
        """
        self._check_days(older_than_days)
        if older_than_days == 0:
            return 0
        cutoff = iso(self.clock() - timedelta(days=older_than_days))
        with self._write_txn():
            cur = self.conn.execute("DELETE FROM zwave_sample WHERE at < ?", (cutoff,))
        return cur.rowcount
