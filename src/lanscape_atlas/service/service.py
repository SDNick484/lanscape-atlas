"""The Service: the only path for user/Claude writes.

Every write records per-field provenance in ``field_source`` and an undoable
``change`` row (grouped into a ``batch``). ``old_actor``/``old_set_at`` on each
change capture the ``field_source`` row as it was *before* the write so undo
(Task 6) can restore provenance as well as values. Values are stored as JSON
text so ``None`` and numbers round-trip.

Transactions: the public user-facing writes (``update_device``, ``set_trust``, ``set_place``,
``add_link``, ``remove_link``, ``create_placeholder_device``, ``claim_interface``,
``forget_device``, ``claim_ble``, ``unclaim_ble``, ``hide_ble``, ``unhide_ble``, ``link_scanner``,
``place_devices``, ``save_shapes``, ``map_hubitat_room``, ``undo``) each own one
``BEGIN IMMEDIATE`` transaction, hold ``self.lock`` for its duration, and publish
``change.applied`` after commit. The Bluetooth collector writes (``record_ble_minutes``,
``upsert_scanners``), the topology layout save (``save_topology_layout``) and the prunes
(``prune_observations``, ``prune_ble``, ``prune_closed_leases``, ``prune_services``,
``prune_zwave``) also own
one transaction each but are not change-logged and publish nothing. The nightly expiry of
never-curated devices (``expire_uncurated_devices``) is logged: one ``system`` batch per run.
``begin_batch`` and ``record_collector_field`` do NOT open or commit a transaction: the caller
(the Ingestor) owns the transaction, should hold ``self.lock`` around it, and
publishes any events itself.

Row-level change shapes (``field='*'``): ``old_value`` null = creation,
``new_value`` null = deletion, the other side holding the full row as JSON. A
deleted device's JSON also carries its ``field_source`` rows under
``"_field_source"`` (and its ``topology_layout`` position under ``"_layout"``,
if any) so undo restores provenance and layout with the row. A claim logs
``interface.device_id`` and ``service.device_id`` moves as plain field changes
(``old_actor``/``old_set_at`` NULL: those columns have no ``field_source``).
``forget_device`` logs each of the device's interfaces and services as a row-level
deletion too (an interface's JSON carries its ip_lease rows under ``"_leases"``),
then the device itself, in one batch.

Floor plan (schema v5): creating the plan (blank or first image) logs a row-level
creation; turning a blank plan into an image plan logs a row-level **replacement**
(``old_value`` and ``new_value`` both full rows with their ``field_source``), which only
``floor_plan`` uses, because sha256/file_name must leave NULL together (CHECK) and a
field-by-field undo would pass through a refused row. Scale, units and image
replacement are plain field changes. A pre-v5 first upload (per-field rows with NULL
old values, ``sha256`` the marker) still undoes by deleting the row.

Drawn shapes (schema v6): ``save_shapes`` logs a created ``plan_shape`` as a row-level
creation and a deleted one as a row-level deletion (each snapshot carries the row's
``field_source``, so undo re-inserts it with the same id and provenance); an edit logs
``geometry``/``label`` field changes. ``geometry`` is canonical JSON text and is logged
as that text. A ``plan_shape`` batch also blocks undoing the plan's creation (see
``_Change.reshapes_plan``).

Bluetooth: a BLE claim logs the ``ble_identity`` row as a row-level creation
(after the new device's creation and owned ``name``/``type`` when it claims as a
new device); an unclaim logs it as a row-level deletion, so undo re-inserts it
with the same id. ``link_scanner`` is a plain owned field change on
``ble_scanner.device_id``. ``ble_sighting`` rows are collector data: deleting a
device (e.g. undoing a claim that created it) deletes its sightings, and undo
never brings them back.

"Not mine": ``hide_ble`` logs a ``ble_hidden`` row (salted digest and label, never
the raw identity) as a row-level creation, ``unhide_ble`` as a row-level deletion.
Claiming a hidden identity deletes its ``ble_hidden`` row in the claim's batch, so
one undo restores both. A digest names one identity, so undo treats a later claim,
unclaim, hide or unhide of the same identity as a conflict: a hidden identity is
never claimed and never hidden twice.

Z-Wave: ``map_hubitat_room`` logs a plain owned field change on ``hubitat_room.place_id``.
The hubitat collector writes ``name``, ``type`` and ``place_id`` through
``record_collector_field`` in one ``collector:hubitat`` batch per poll, and places a device
only while ``collector_owns_placement`` says no person has touched its placement. A claim
treats a source ``place_id`` a collector set as yielding to the target's own room.

Layout: ``Service`` is assembled from one base and four mixins, each in its own module.
``core`` holds the transaction, provenance and row-snapshot helpers with the device, place,
link and claim writes and the retention prunes; ``floorplan`` the rooms, plan and shapes and
device placement; ``bluetooth`` the BLE identity, scanner and sighting writes; ``zwave`` the
Hubitat room mapping, placement ownership and Z-Wave history prune; ``undo`` the undo
engine. Every public name is importable from ``lanscape_atlas.service``.
"""

from __future__ import annotations

from lanscape_atlas.service.bluetooth import BluetoothMixin
from lanscape_atlas.service.floorplan import FloorPlanMixin
from lanscape_atlas.service.undo import UndoMixin
from lanscape_atlas.service.zwave import ZwaveMixin


class Service(FloorPlanMixin, BluetoothMixin, ZwaveMixin, UndoMixin):
    """The only writer of user and Claude data; see the module docstring for the rules."""
