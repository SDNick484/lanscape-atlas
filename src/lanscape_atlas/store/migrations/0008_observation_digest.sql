-- Schema v8: dedup observations by a 16-byte digest instead of an index over the payload.
--   idx_observation_dedup was UNIQUE(source, seen_at, payload), a second full copy of
--   every payload (measured: the index was larger than the table). It is now
--   UNIQUE(source, seen_at, digest), where digest is the first 16 bytes of the SHA-256 of
--   the payload (lanscape_atlas.observation.payload_digest). INSERT OR IGNORE replays
--   still store nothing: the same observation has the same source, seen_at and digest.
--
-- Existing rows are kept and their digest is computed, not discarded: store.db.migrate
-- registers atlas_payload_digest() on the connection before running migrations, so this
-- script and the ingestor share one implementation. The old unique index guarantees
-- (source, seen_at, payload) is unique, so the new index cannot hit a duplicate here
-- short of a 128-bit hash collision.
--
-- The table is rebuilt (not ALTERed) so that digest can be NOT NULL with no default, and
-- so the rows are rewritten compactly. Nothing references observation, so the drop is safe
-- with foreign keys on. Row ids are preserved. Free pages go back to the file's freelist;
-- run VACUUM to shrink the file on disk.
CREATE TABLE observation_new (
    id           INTEGER PRIMARY KEY,
    source       TEXT NOT NULL,
    seen_at      TEXT NOT NULL,
    payload      TEXT NOT NULL,
    digest       BLOB NOT NULL,
    interface_id INTEGER REFERENCES interface(id) ON DELETE SET NULL,
    attached     INTEGER NOT NULL DEFAULT 0
);
INSERT INTO observation_new(id, source, seen_at, payload, digest, interface_id, attached)
    SELECT id, source, seen_at, payload, atlas_payload_digest(payload), interface_id, attached
    FROM observation;
DROP TABLE observation;
ALTER TABLE observation_new RENAME TO observation;
CREATE INDEX idx_observation_seen_at ON observation(seen_at);
-- Re-ingesting the same observation stores nothing new.
CREATE UNIQUE INDEX idx_observation_dedup ON observation(source, seen_at, digest);
CREATE INDEX idx_observation_interface ON observation(interface_id);
