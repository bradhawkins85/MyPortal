-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- The unusual-activity alert looks for people who queued runs in the last hour.
CREATE INDEX IF NOT EXISTS idx_rmm_runs_queued ON rmm_script_runs (queued_at, requested_by_user_id);
