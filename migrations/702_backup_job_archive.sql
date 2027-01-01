-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 702: archive a backup job. An archived job is also turned off (is_active = 0), so nothing monitors it,
-- and active_before_archive remembers what to go back to when it's restored. archived_at is UTC.
ALTER TABLE backup_jobs
  ADD COLUMN IF NOT EXISTS archived_at DATETIME NULL DEFAULT NULL;
ALTER TABLE backup_jobs
  ADD COLUMN IF NOT EXISTS active_before_archive TINYINT(1) NULL DEFAULT NULL;
