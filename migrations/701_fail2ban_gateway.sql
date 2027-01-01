-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- UniFi gateway blocking for Fail2ban: the result of the last update with what
-- was on the gateway then, and the addresses kept blocked after Fail2ban
-- released them. Blocks asked for on the Fail2ban page: the ISPs to block and
-- every address or range for the server's root job to block.
CREATE TABLE IF NOT EXISTS fail2ban_gateway_state (
  id INT NOT NULL PRIMARY KEY,
  active TINYINT(1) NOT NULL DEFAULT 0,
  last_attempt_at DATETIME(6) NULL,
  last_success_at DATETIME(6) NULL,
  last_error VARCHAR(500) NULL,
  last_note VARCHAR(500) NULL,
  ipv4_count INT NOT NULL DEFAULT 0,
  ipv6_count INT NOT NULL DEFAULT 0,
  entries_json MEDIUMTEXT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS fail2ban_gateway_kept (
  id INT AUTO_INCREMENT PRIMARY KEY,
  network VARCHAR(64) NOT NULL,
  jail VARCHAR(64) NOT NULL,
  first_blocked_at DATETIME(6) NOT NULL,
  released_at DATETIME(6) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_fail2ban_gateway_kept
  ON fail2ban_gateway_kept (network, jail);

CREATE TABLE IF NOT EXISTS fail2ban_isp_blocks (
  id INT AUTO_INCREMENT PRIMARY KEY,
  isp_key VARCHAR(191) NOT NULL,
  isp_name VARCHAR(255) NOT NULL,
  active TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME(6) NOT NULL,
  created_by INT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_fail2ban_isp_blocks_key
  ON fail2ban_isp_blocks (isp_key);

CREATE TABLE IF NOT EXISTS fail2ban_block_requests (
  id INT AUTO_INCREMENT PRIMARY KEY,
  network VARCHAR(64) NOT NULL,
  isp_block_id INT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'pending',
  error VARCHAR(255) NULL,
  requested_at DATETIME(6) NOT NULL,
  requested_by INT NULL,
  completed_at DATETIME(6) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS ix_fail2ban_block_requests_status
  ON fail2ban_block_requests (status);

CREATE INDEX IF NOT EXISTS ix_fail2ban_block_requests_isp
  ON fail2ban_block_requests (isp_block_id);
