-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- UniFi gateway blocking for Fail2ban: the on/off switch with the result of
-- the last update and what was on the gateway then, the addresses that are never sent or always unblocked
-- automatically, and the addresses kept blocked after Fail2ban released them.
CREATE TABLE IF NOT EXISTS fail2ban_gateway_state (
  id INT NOT NULL PRIMARY KEY,
  enabled TINYINT(1) NOT NULL DEFAULT 0,
  clear_pending TINYINT(1) NOT NULL DEFAULT 0,
  last_attempt_at DATETIME(6) NULL,
  last_success_at DATETIME(6) NULL,
  last_error VARCHAR(500) NULL,
  last_note VARCHAR(500) NULL,
  ipv4_count INT NOT NULL DEFAULT 0,
  ipv6_count INT NOT NULL DEFAULT 0,
  entries_json MEDIUMTEXT NULL,
  updated_at DATETIME(6) NULL,
  updated_by INT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS fail2ban_gateway_rules (
  id INT AUTO_INCREMENT PRIMARY KEY,
  action VARCHAR(16) NOT NULL,
  network VARCHAR(64) NOT NULL,
  note VARCHAR(255) NULL,
  created_at DATETIME(6) NOT NULL,
  created_by INT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_fail2ban_gateway_rules
  ON fail2ban_gateway_rules (action, network);

CREATE TABLE IF NOT EXISTS fail2ban_gateway_kept (
  id INT AUTO_INCREMENT PRIMARY KEY,
  network VARCHAR(64) NOT NULL,
  jail VARCHAR(64) NOT NULL,
  first_blocked_at DATETIME(6) NOT NULL,
  released_at DATETIME(6) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_fail2ban_gateway_kept
  ON fail2ban_gateway_kept (network, jail);
