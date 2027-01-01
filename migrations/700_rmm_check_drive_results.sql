-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 700: each drive's own result for a disk space check, so the asset
-- page can list the drives separately. rmm_check_states still holds the
-- check's one result per device, which its actions and ticket follow;
-- drives_json is a list of {drive, status, value_text, problem_since,
-- changed_at}, filled in when the device next reports.

ALTER TABLE rmm_check_states ADD COLUMN IF NOT EXISTS drives_json MEDIUMTEXT NULL;
