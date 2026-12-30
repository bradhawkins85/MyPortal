-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 694: local administrator passwords. The passwords themselves are versions of a
-- credential vault secret; these tables track which version each device uses.

CREATE TABLE IF NOT EXISTS rmm_admin_password_settings (
  company_id INT NOT NULL PRIMARY KEY,
  is_enabled TINYINT(1) NOT NULL DEFAULT 0,
  account_kind VARCHAR(16) NOT NULL DEFAULT 'managed',
  account_name VARCHAR(20) NOT NULL DEFAULT 'MyPortalAdmin',
  change_days INT NOT NULL DEFAULT 30,
  after_view_hours INT NOT NULL DEFAULT 8,
  include_servers TINYINT(1) NOT NULL DEFAULT 0,
  updated_by_user_id INT NULL,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_rmm_admin_pw_settings_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_rmm_admin_pw_settings_user FOREIGN KEY (updated_by_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- account_key is 'builtin' or the managed account's name in lower case.
-- confirmed_version is the vault version the device last said it's using.
-- last_result is set, unchanged, skipped or unknown.
CREATE TABLE IF NOT EXISTS rmm_admin_accounts (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  agent_id INT NULL,
  asset_id INT NULL,
  device_name VARCHAR(255) NOT NULL,
  account_key VARCHAR(20) NOT NULL,
  account_name VARCHAR(64) NOT NULL,
  is_disabled TINYINT(1) NOT NULL DEFAULT 0,
  credential_id BIGINT NULL,
  confirmed_version INT NULL,
  changed_at DATETIME NULL,
  change_after DATETIME NULL,
  next_try_at DATETIME NULL,
  last_result VARCHAR(16) NULL,
  problem VARCHAR(500) NULL,
  last_viewed_at DATETIME NULL,
  last_viewed_by_user_id INT NULL,
  CONSTRAINT fk_rmm_admin_accounts_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_rmm_admin_accounts_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE SET NULL,
  CONSTRAINT fk_rmm_admin_accounts_asset FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE SET NULL,
  CONSTRAINT fk_rmm_admin_accounts_credential FOREIGN KEY (credential_id) REFERENCES credentials(id) ON DELETE SET NULL,
  CONSTRAINT fk_rmm_admin_accounts_viewer FOREIGN KEY (last_viewed_by_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_rmm_admin_accounts_account
  ON rmm_admin_accounts (company_id, agent_id, account_key);

-- Passwords sent to a device that it hasn't confirmed. Cleared once one is.
CREATE TABLE IF NOT EXISTS rmm_admin_password_attempts (
  id INT AUTO_INCREMENT PRIMARY KEY,
  account_id INT NOT NULL,
  version INT NOT NULL,
  run_id INT NULL,
  created_at DATETIME NOT NULL,
  CONSTRAINT fk_rmm_admin_pw_attempts_account FOREIGN KEY (account_id) REFERENCES rmm_admin_accounts(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_rmm_admin_pw_attempts_account
  ON rmm_admin_password_attempts (account_id);
