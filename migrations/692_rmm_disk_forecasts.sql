-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 692: disk space forecasts. One free-space reading per drive per day
-- from each RMM agent's daily snapshot, and the forecast worked out from them.
-- Mount points are case sensitive, so these tables are too. Days are UTC.

CREATE TABLE IF NOT EXISTS rmm_disk_days (
  id INT AUTO_INCREMENT PRIMARY KEY,
  agent_id INT NOT NULL,
  drive VARCHAR(128) NOT NULL,
  day DATE NOT NULL,
  total_bytes BIGINT NOT NULL,
  free_bytes BIGINT NOT NULL,
  CONSTRAINT fk_rmm_disk_days_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE UNIQUE INDEX IF NOT EXISTS uq_rmm_disk_days_day
  ON rmm_disk_days (agent_id, drive, day);

CREATE INDEX IF NOT EXISTS idx_rmm_disk_days_day
  ON rmm_disk_days (day);

-- status is learning, steady, varies or filling; only filling has full_on.
CREATE TABLE IF NOT EXISTS rmm_disk_forecasts (
  id INT AUTO_INCREMENT PRIMARY KEY,
  agent_id INT NOT NULL,
  drive VARCHAR(128) NOT NULL,
  total_bytes BIGINT NOT NULL,
  free_bytes BIGINT NOT NULL,
  status VARCHAR(16) NOT NULL,
  readings INT NOT NULL DEFAULT 0,
  daily_loss_bytes BIGINT NULL,
  full_on DATE NULL,
  read_on DATE NOT NULL,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_rmm_disk_forecasts_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE UNIQUE INDEX IF NOT EXISTS uq_rmm_disk_forecasts_drive
  ON rmm_disk_forecasts (agent_id, drive);
