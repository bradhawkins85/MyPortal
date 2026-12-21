-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Record when MyPortal first saw each asset (UTC), so the Assets table can
-- show a "First seen" column. first_seen_estimated marks dates worked out
-- afterwards from other records rather than captured when the asset arrived.
ALTER TABLE assets ADD COLUMN IF NOT EXISTS first_seen_at DATETIME NULL;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS first_seen_estimated TINYINT(1) NOT NULL DEFAULT 0;
