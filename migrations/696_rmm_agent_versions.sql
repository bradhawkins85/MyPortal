-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 696: Published RMM agent versions. The RMM agent no longer follows the tray app's version, so it is
-- published on its own (Admin > Tray > Versions). The newest row applies; rollout_percent stages it.
-- One release carries the agent for every platform. Times are UTC.

CREATE TABLE IF NOT EXISTS rmm_agent_versions (
  id INT AUTO_INCREMENT PRIMARY KEY,
  version VARCHAR(32) NOT NULL,
  rollout_percent INT NOT NULL DEFAULT 100,
  published_by_user_id INT NULL,
  published_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
