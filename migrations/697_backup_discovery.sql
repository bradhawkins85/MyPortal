-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 697: backup jobs found by the RMM agent. backup_job_sources links a job in backup_jobs to the
-- device and backup product it was found on. Times are UTC.

-- external_key is the SHA-256 of the product's own job ID. awaiting_enable is set while MyPortal keeps a job
-- disabled only because it's off in the backup software; an admin's own choice clears it. run_key tells one run from
-- the next. Days without a success are counted from last_success_at or watched_since, whichever is later.
CREATE TABLE IF NOT EXISTS backup_job_sources (
  backup_job_id INT NOT NULL PRIMARY KEY,
  company_id INT NOT NULL,
  agent_id INT NULL,
  asset_id INT NULL,
  device_name VARCHAR(255) NOT NULL,
  product VARCHAR(32) NOT NULL,
  external_key CHAR(64) NOT NULL,
  job_name VARCHAR(255) NOT NULL,
  job_type VARCHAR(100) NULL,
  is_enabled TINYINT(1) NOT NULL DEFAULT 1,
  is_running TINYINT(1) NOT NULL DEFAULT 0,
  awaiting_enable TINYINT(1) NOT NULL DEFAULT 0,
  problem VARCHAR(500) NULL,
  run_key VARCHAR(64) NULL,
  last_run_at DATETIME NULL,
  last_result VARCHAR(16) NULL,
  last_message TEXT NULL,
  last_success_at DATETIME NULL,
  watched_since DATETIME NOT NULL,
  last_seen_at DATETIME NOT NULL,
  missing_since DATETIME NULL,
  CONSTRAINT fk_backup_job_sources_job FOREIGN KEY (backup_job_id) REFERENCES backup_jobs(id) ON DELETE CASCADE,
  CONSTRAINT fk_backup_job_sources_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_backup_job_sources_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE SET NULL,
  CONSTRAINT fk_backup_job_sources_asset FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_backup_job_sources_agent_job
  ON backup_job_sources (agent_id, product, external_key);

-- The latest check of each device.
CREATE TABLE IF NOT EXISTS rmm_backup_scans (
  agent_id INT NOT NULL PRIMARY KEY,
  company_id INT NOT NULL,
  requested_at DATETIME NULL,
  received_at DATETIME NULL,
  products_json TEXT NULL,
  problem VARCHAR(500) NULL,
  CONSTRAINT fk_rmm_backup_scans_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE CASCADE,
  CONSTRAINT fk_rmm_backup_scans_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- One row, id 1. Without it, discovery is on and new jobs alert after 3 days.
CREATE TABLE IF NOT EXISTS backup_discovery_settings (
  id INT NOT NULL PRIMARY KEY,
  is_enabled TINYINT(1) NOT NULL DEFAULT 1,
  alert_no_success_days INT NULL,
  updated_by_user_id INT NULL,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_backup_discovery_settings_user FOREIGN KEY (updated_by_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
