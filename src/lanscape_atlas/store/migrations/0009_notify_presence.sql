-- Schema v9: per-device opt-in for online/offline notifications (lanscape_atlas.notify).
-- Off for every existing and new device; new-device notifications do not depend on it.
ALTER TABLE device ADD COLUMN notify_presence INTEGER NOT NULL DEFAULT 0
    CHECK (notify_presence IN (0, 1));
