-- Schema v10: the ingest counts of each collector's last successful run, for the Status page.
-- NULL until a collector has run ingest on this schema (and always for Bluetooth, which does
-- not go through the Ingestor).
ALTER TABLE collector_status ADD COLUMN run_at TEXT;
ALTER TABLE collector_status ADD COLUMN run_created INTEGER;
ALTER TABLE collector_status ADD COLUMN run_updated INTEGER;
ALTER TABLE collector_status ADD COLUMN run_unattached INTEGER;
ALTER TABLE collector_status ADD COLUMN run_dropped INTEGER;
