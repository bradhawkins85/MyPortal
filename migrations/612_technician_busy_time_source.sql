-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 612: record which calendar each imported busy block came from.
--
-- Technicians' busy time is now imported from Microsoft 365 and from Google
-- calendars they connect. Each import replaces only its own source's rows, so
-- one sync no longer wipes the other's. Existing rows came from Microsoft 365.

ALTER TABLE technician_busy_times ADD COLUMN IF NOT EXISTS source VARCHAR(16) NOT NULL DEFAULT 'm365';

CREATE INDEX IF NOT EXISTS idx_technician_busy_times_source ON technician_busy_times (technician_user_id, source, starts_at);
