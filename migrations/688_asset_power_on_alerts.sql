-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Power-on alerts: who to tell, and how, when an asset comes back online.
-- portal_uptime_periods records when MyPortal itself was running, so devices
-- reconnecting after it was down are not mistaken for devices turning on.
CREATE TABLE IF NOT EXISTS asset_power_on_alerts (
  asset_id INT NOT NULL PRIMARY KEY,
  mode VARCHAR(16) NOT NULL DEFAULT 'off',
  min_offline_minutes INT NOT NULL DEFAULT 15,
  channels VARCHAR(100) NOT NULL DEFAULT '',
  last_triggered_at DATETIME NULL,
  last_result_json TEXT NULL,
  updated_by_user_id INT NULL,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_asset_power_on_alerts_asset FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE CASCADE,
  CONSTRAINT fk_asset_power_on_alerts_user FOREIGN KEY (updated_by_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Exactly one of: a portal user, a company contact (staff_id), or typed details.
CREATE TABLE IF NOT EXISTS asset_power_on_alert_recipients (
  id INT AUTO_INCREMENT PRIMARY KEY,
  asset_id INT NOT NULL,
  user_id INT NULL,
  staff_id INT NULL,
  name VARCHAR(255) NULL,
  email VARCHAR(255) NULL,
  mobile VARCHAR(32) NULL,
  CONSTRAINT fk_asset_power_on_recipients_asset FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE CASCADE,
  CONSTRAINT fk_asset_power_on_recipients_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
  CONSTRAINT fk_asset_power_on_recipients_staff FOREIGN KEY (staff_id) REFERENCES staff(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS portal_uptime_periods (
  id INT AUTO_INCREMENT PRIMARY KEY,
  started_at DATETIME NOT NULL,
  last_tick_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS ix_portal_uptime_periods_started
  ON portal_uptime_periods (started_at);
