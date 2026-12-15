-- Schema v11: Z-Wave state, recent history, ghost nodes and Hubitat rooms (Phase 5).
-- Written by the hubitat collector through lanscape_atlas.ingest.zwave; the Z-Wave code never
-- writes device position or roaming. A Z-Wave device is an interface row (kind 'zwave') whose
-- address is 'hubitat:<deviceId>'; zwave_state is its latest poll, zwave_sample its history.
-- Nothing here touches existing tables, so migrations 0001 to 0010 stay as they are.

-- The latest successful poll for each Z-Wave interface. missing_polls counts successful polls
-- in a row without the device id; in_mesh drops to 0 at two, and back to 1 if it returns.
CREATE TABLE zwave_state (
    interface_id  INTEGER PRIMARY KEY REFERENCES interface(id) ON DELETE CASCADE,
    node_id       INTEGER NOT NULL,
    route         TEXT,
    speed         TEXT,
    rssi_db       INTEGER,
    per           INTEGER,
    neighbors     INTEGER,
    route_changes INTEGER,
    msg_count     INTEGER,
    node_state    TEXT,
    last_heard    TEXT,
    zwave_type    TEXT,
    security      TEXT,
    polled_at     TEXT NOT NULL,
    missing_polls INTEGER NOT NULL DEFAULT 0,
    in_mesh       INTEGER NOT NULL DEFAULT 1 CHECK (in_mesh IN (0, 1))
);

-- Recent history, keyed by interface so a replaced device keeps its own node's history.
-- A row is written when route, node_state or in_mesh changes, and otherwise at most hourly.
CREATE TABLE zwave_sample (
    interface_id  INTEGER NOT NULL REFERENCES interface(id) ON DELETE CASCADE,
    at            TEXT NOT NULL,
    node_id       INTEGER NOT NULL,
    route         TEXT,
    speed         TEXT,
    rssi_db       INTEGER,
    per           INTEGER,
    neighbors     INTEGER,
    route_changes INTEGER,
    msg_count     INTEGER,
    node_state    TEXT,
    last_heard    TEXT,
    in_mesh       INTEGER NOT NULL,
    PRIMARY KEY (interface_id, at)
) WITHOUT ROWID;
CREATE INDEX idx_zwave_sample_at ON zwave_sample(at);

-- Nodes the mesh lists without a Hubitat device id (ghosts). Replaced by each successful poll.
CREATE TABLE zwave_ghost (
    node_id    INTEGER PRIMARY KEY,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL
);

-- Hubitat's rooms. The name comes from Hubitat; place_id is the Atlas place it maps to, if any.
-- Deleting the place leaves the room in place with no place.
CREATE TABLE hubitat_room (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL,
    place_id  INTEGER REFERENCES place(id) ON DELETE SET NULL,
    last_seen TEXT NOT NULL
);
