"""Bluetooth writes of the Service: identity claims, hidden identities, scanners, sightings."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta

from lanscape_atlas.bluetooth.aggregator import BLE_MINUTE_FMT, HIDDEN_LABEL_MAX, MinuteRow
from lanscape_atlas.bluetooth.match import Identity, check_canonical
from lanscape_atlas.clock import iso
from lanscape_atlas.errors import Invalid, NotFound
from lanscape_atlas.service.core import ServiceCore


class BluetoothMixin(ServiceCore):
    """BLE identity claims, "Not mine" hiding, scanner links and sighting storage."""

    def claim_ble(
        self,
        actor: str,
        identity: Identity,
        *,
        device_id: int | None = None,
        new_name: str | None = None,
        new_type: str | None = None,
    ) -> tuple[int, int]:
        """Attach a BLE identity to a device; returns ``(device_id, batch_id)``.

        Exactly one of ``device_id`` (an existing device) or ``new_name`` (with a
        non-empty ``new_type``: create the device, logged as
        ``create_placeholder_device`` logs it, in the same batch). The identity
        row is logged as a row-level ``field='*'`` creation after the device, so
        undo deletes the identity before the device. A hidden ("Not mine")
        identity is unhidden in the same batch (its ``ble_hidden`` row logged as a
        row-level deletion), so one undo restores both. Raises ``Invalid`` for a
        bad actor, a non-canonical identity, a bad target combination or an
        identity that is already claimed (nothing is written), and ``NotFound``
        for an unknown ``device_id``.
        """
        self._check_actor(actor)
        check_canonical(identity)
        if (device_id is None) == (new_name is None):
            raise Invalid("claim needs exactly one of device_id or new_name")
        if device_id is None:
            new_name, new_type = self._check_new_device(new_name, new_type)
        elif new_type is not None:
            raise Invalid("new_type is only valid with new_name")
        elif not isinstance(device_id, int) or isinstance(device_id, bool):
            raise Invalid(f"device_id must be an int, got {device_id!r}")
        with self._write_txn():
            claimed = self.conn.execute(
                "SELECT id, device_id FROM ble_identity WHERE kind = ? AND value = ?",
                (identity.kind, identity.value),
            ).fetchone()
            if claimed is not None:
                raise Invalid(
                    f"{identity.key()} is already claimed by device {claimed['device_id']}"
                )
            if device_id is not None:
                self._device_row(device_id)
            batch_id = self.begin_batch(actor)
            if device_id is None:
                assert new_name is not None and new_type is not None
                device_id = self._create_device(batch_id, actor, new_name, new_type)
            cur = self.conn.execute(
                "INSERT INTO ble_identity(device_id, kind, value, created_at) VALUES (?, ?, ?, ?)",
                (device_id, identity.kind, identity.value, self._now()),
            )
            assert cur.lastrowid is not None
            identity_id = cur.lastrowid
            self._log_change(
                batch_id,
                "ble_identity",
                identity_id,
                "*",
                None,
                self._row_dict("ble_identity", identity_id),
            )
            hidden = self.conn.execute(
                "SELECT id FROM ble_hidden WHERE digest = ?", (self._digest(identity),)
            ).fetchone()
            if hidden is not None:
                old = self._row_dict("ble_hidden", hidden["id"])
                self._log_change(batch_id, "ble_hidden", hidden["id"], "*", old, None)
                self._delete_entity("ble_hidden", hidden["id"])
        self._publish(batch_id, actor)
        return device_id, batch_id

    def unclaim_ble(self, actor: str, identity_id: int) -> int:
        """Delete a BLE identity; returns the batch id. The device and its sightings stay.

        Logged as a row-level deletion holding the full row, so undo re-inserts
        it with the same id. Raises ``NotFound`` for an unknown identity.
        """
        self._check_actor(actor)
        with self._write_txn():
            old = self._row_dict("ble_identity", identity_id)
            batch_id = self.begin_batch(actor)
            self._log_change(batch_id, "ble_identity", identity_id, "*", old, None)
            self._delete_entity("ble_identity", identity_id)
        self._publish(batch_id, actor)
        return batch_id

    def hide_ble(self, actor: str, identity: Identity, label: str) -> tuple[int, int]:
        """Hide an unclaimed identity ("Not mine"); returns ``(hidden_id, batch_id)``.

        Stores the salted digest (``match.hidden_digest``) and ``label`` (trimmed, at
        most ``HIDDEN_LABEL_MAX`` characters), never the identity itself, logged as a
        row-level creation. Raises ``Invalid`` for a bad actor, a non-canonical
        identity, an empty label, a claimed identity or one already hidden.
        """
        self._check_actor(actor)
        check_canonical(identity)
        if not isinstance(label, str) or not label.strip():
            raise Invalid("label must be a non-empty string")
        label = label.strip()[:HIDDEN_LABEL_MAX]
        with self._write_txn():
            claimed = self.conn.execute(
                "SELECT device_id FROM ble_identity WHERE kind = ? AND value = ?",
                (identity.kind, identity.value),
            ).fetchone()
            if claimed is not None:
                raise Invalid(
                    f"claimed by device {claimed['device_id']}; unclaim it before hiding it"
                )
            digest = self._digest(identity)
            if self.conn.execute("SELECT 1 FROM ble_hidden WHERE digest = ?", (digest,)).fetchone():
                raise Invalid("already hidden")
            batch_id = self.begin_batch(actor)
            cur = self.conn.execute(
                "INSERT INTO ble_hidden(digest, label, hidden_at) VALUES (?, ?, ?)",
                (digest, label, self._now()),
            )
            assert cur.lastrowid is not None
            hidden_id = cur.lastrowid
            self._log_change(
                batch_id,
                "ble_hidden",
                hidden_id,
                "*",
                None,
                self._row_dict("ble_hidden", hidden_id),
            )
        self._publish(batch_id, actor)
        return hidden_id, batch_id

    def unhide_ble(self, actor: str, hidden_id: int) -> int:
        """Delete a hidden row so the identity is listed again; returns the batch id.

        Logged as a row-level deletion, so undo re-inserts it with the same id.
        Raises ``NotFound`` for an unknown id.
        """
        self._check_actor(actor)
        with self._write_txn():
            old = self._row_dict("ble_hidden", hidden_id)
            batch_id = self.begin_batch(actor)
            self._log_change(batch_id, "ble_hidden", hidden_id, "*", old, None)
            self._delete_entity("ble_hidden", hidden_id)
        self._publish(batch_id, actor)
        return batch_id

    def link_scanner(self, actor: str, scanner_id: int, device_id: int | None) -> int:
        """Link a BLE scanner to the atlas device it runs on (None unlinks).

        A plain owned field change on ``ble_scanner.device_id``; returns the
        batch id, or 0 if unchanged. Raises ``NotFound`` for an unknown scanner
        or device.
        """
        self._check_actor(actor)
        if device_id is not None and (
            not isinstance(device_id, int) or isinstance(device_id, bool)
        ):
            raise Invalid(f"device_id must be an int or None, got {device_id!r}")
        with self._write_txn():
            row = self.conn.execute(
                "SELECT device_id FROM ble_scanner WHERE id = ?", (scanner_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"no ble_scanner with id {scanner_id}")
            if device_id is not None:
                self._device_row(device_id)
            old = row["device_id"]
            if old == device_id:
                return 0
            batch_id = self.begin_batch(actor)
            self._write_field(
                batch_id, "ble_scanner", scanner_id, "device_id", old, device_id, actor
            )
        self._publish(batch_id, actor)
        return batch_id

    def upsert_scanners(self, scanners: Mapping[str, str | None], seen_at: datetime) -> None:
        """Record scanners HA reports (source -> name). Not change-logged.

        Creates unknown sources; for known ones updates ``name`` (a None name
        keeps the stored one) and moves ``last_seen`` forward.
        """
        if not scanners:
            return
        at = iso(seen_at)
        with self._write_txn():
            for source, name in scanners.items():
                self.conn.execute(
                    "INSERT INTO ble_scanner(source, name, first_seen, last_seen)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(source) DO UPDATE SET"
                    " name = coalesce(excluded.name, name),"
                    " last_seen = max(last_seen, excluded.last_seen)",
                    (source, name, at, at),
                )

    def record_ble_minutes(self, rows: Sequence[MinuteRow]) -> int:
        """Upsert per-minute sightings in one transaction; returns rows written.

        Not change-logged and publishes nothing. Each row's ``source`` resolves
        to a ``ble_scanner`` (created with ``name`` NULL if unknown; ``last_seen``
        moves forward). On the ``(device, scanner, minute)`` key: ``max_rssi`` is
        the max, ``adverts`` the sum, ``last_at`` the max, and ``place_id`` keeps
        the first snapshot of the scanner's linked device's room. Rows whose
        device no longer exists (a claim undone since the minute was drained)
        are skipped.
        """
        if not rows:
            return 0
        written = 0
        with self._write_txn():
            for r in rows:
                if (
                    self.conn.execute(
                        "SELECT 1 FROM device WHERE id = ?", (r.device_id,)
                    ).fetchone()
                    is None
                ):
                    continue
                last_at = iso(r.last_at)
                self.conn.execute(
                    "INSERT INTO ble_scanner(source, first_seen, last_seen) VALUES (?, ?, ?)"
                    " ON CONFLICT(source) DO UPDATE SET"
                    " last_seen = max(last_seen, excluded.last_seen)",
                    (r.source, last_at, last_at),
                )
                scanner = self.conn.execute(
                    "SELECT s.id, d.place_id FROM ble_scanner s"
                    " LEFT JOIN device d ON d.id = s.device_id WHERE s.source = ?",
                    (r.source,),
                ).fetchone()
                self.conn.execute(
                    "INSERT INTO ble_sighting(device_id, scanner_id, minute, place_id,"
                    " max_rssi, adverts, last_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(device_id, scanner_id, minute) DO UPDATE SET"
                    " max_rssi = max(max_rssi, excluded.max_rssi),"
                    " adverts = adverts + excluded.adverts,"
                    " last_at = max(last_at, excluded.last_at)",
                    (
                        r.device_id,
                        scanner["id"],
                        r.minute,
                        scanner["place_id"],
                        r.max_rssi,
                        r.adverts,
                        last_at,
                    ),
                )
                written += 1
        return written

    def prune_ble(self, older_than_days: int) -> int:
        """Delete ``ble_sighting`` rows whose minute is older than the cutoff; returns the count.

        Not logged in ``change`` (sightings are collector data).
        """
        self._check_days(older_than_days)
        cutoff = (
            (self.clock() - timedelta(days=older_than_days))
            .astimezone(UTC)
            .strftime(BLE_MINUTE_FMT)
        )
        with self._write_txn():
            cur = self.conn.execute("DELETE FROM ble_sighting WHERE minute < ?", (cutoff,))
        return cur.rowcount
