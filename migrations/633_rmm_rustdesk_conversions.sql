-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 633: track moving existing RustDesk installs under Chocolatey.
--
-- One row per Windows agent that has RustDesk. status is 'pending' (waiting for
-- next_attempt_at), 'running' (last_run_id is queued or running) or 'done'.
-- A failed attempt adds to attempts and pushes next_attempt_at out with backoff;
-- rows stay pending until the conversion succeeds.
CREATE TABLE IF NOT EXISTS rmm_rustdesk_conversions (
  agent_id INT NOT NULL PRIMARY KEY,
  status VARCHAR(16) NOT NULL DEFAULT 'pending',
  attempts INT NOT NULL DEFAULT 0,
  next_attempt_at DATETIME NOT NULL,
  last_run_id INT NULL,
  last_error VARCHAR(1024) NULL,
  outcome VARCHAR(16) NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_rmm_rustdesk_conversions_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_rmm_rustdesk_conversions_due ON rmm_rustdesk_conversions (status, next_attempt_at);
