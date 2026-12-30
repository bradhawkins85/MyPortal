-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 693: BitLocker recovery keys. The keys themselves are credential vault
-- secrets; these tables hold only what is needed to list and find them.

CREATE TABLE IF NOT EXISTS rmm_recovery_key_settings (
  company_id INT NOT NULL PRIMARY KEY,
  is_enabled TINYINT(1) NOT NULL DEFAULT 0,
  updated_by_user_id INT NULL,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_rmm_recovery_settings_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_rmm_recovery_settings_user FOREIGN KEY (updated_by_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- The latest scan of each device: its drives, without any keys.
CREATE TABLE IF NOT EXISTS rmm_recovery_scans (
  agent_id INT NOT NULL PRIMARY KEY,
  company_id INT NOT NULL,
  drives_json TEXT NULL,
  problem VARCHAR(500) NULL,
  scan_requested_at DATETIME NULL,
  received_at DATETIME NULL,
  CONSTRAINT fk_rmm_recovery_scans_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE CASCADE,
  CONSTRAINT fk_rmm_recovery_scans_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Kept when the device goes, because the key may still be needed for its disk.
CREATE TABLE IF NOT EXISTS rmm_recovery_keys (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  agent_id INT NULL,
  asset_id INT NULL,
  device_name VARCHAR(255) NOT NULL,
  drive VARCHAR(64) NOT NULL,
  protector_id CHAR(36) NOT NULL,
  credential_id BIGINT NOT NULL,
  is_current TINYINT(1) NOT NULL DEFAULT 1,
  saved_at DATETIME NOT NULL,
  last_seen_at DATETIME NOT NULL,
  last_viewed_at DATETIME NULL,
  last_viewed_by_user_id INT NULL,
  CONSTRAINT fk_rmm_recovery_keys_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_rmm_recovery_keys_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE SET NULL,
  CONSTRAINT fk_rmm_recovery_keys_asset FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE SET NULL,
  CONSTRAINT fk_rmm_recovery_keys_credential FOREIGN KEY (credential_id) REFERENCES credentials(id) ON DELETE CASCADE,
  CONSTRAINT fk_rmm_recovery_keys_viewer FOREIGN KEY (last_viewed_by_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_rmm_recovery_keys_protector
  ON rmm_recovery_keys (company_id, agent_id, protector_id);
