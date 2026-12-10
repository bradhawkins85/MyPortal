-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 636: "Run now/next" on a queued script run. run_next_at records when
-- a technician moved the run to the front of its device's queue (and cleared any
-- run-later time); the newest such run is dispatched before other queued runs.
ALTER TABLE rmm_script_runs ADD COLUMN IF NOT EXISTS run_next_at DATETIME NULL;
