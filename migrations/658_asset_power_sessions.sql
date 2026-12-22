-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Power and sign-in history for each asset, like MeshCentral's power state
-- view. Each row is one stretch of time (UTC) the device's agents were
-- checking in, with the person signed in at the console during it ('' when
-- nobody was). Only on/off and the signed-in user are kept, never activity.
CREATE TABLE IF NOT EXISTS asset_power_sessions (
  id INT AUTO_INCREMENT PRIMARY KEY,
  asset_id INT NOT NULL,
  started_at DATETIME NOT NULL,
  ended_at DATETIME NOT NULL,
  console_user VARCHAR(255) NOT NULL DEFAULT '',
  CONSTRAINT fk_asset_power_sessions_asset FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS ix_asset_power_sessions_asset_end
  ON asset_power_sessions (asset_id, ended_at);
