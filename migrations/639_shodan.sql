-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Shodan integration: on/off switches, include/exclude address rules, cached
-- host lookups, the services seen on each company's public addresses, and a
-- ledger of every credit spent so the monthly plan allowance can be shared
-- between company scanning and Fail2ban reputation checks.
CREATE TABLE IF NOT EXISTS shodan_settings (
  id INT NOT NULL PRIMARY KEY,
  company_scanning_enabled TINYINT(1) NOT NULL DEFAULT 1,
  fail2ban_lookups_enabled TINYINT(1) NOT NULL DEFAULT 1,
  scope_mode VARCHAR(16) NOT NULL DEFAULT 'detected',
  ticket_new_services TINYINT(1) NOT NULL DEFAULT 0,
  updated_at DATETIME(6) NULL,
  updated_by INT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS shodan_ip_rules (
  id INT AUTO_INCREMENT PRIMARY KEY,
  action VARCHAR(8) NOT NULL,
  network VARCHAR(64) NOT NULL,
  company_id INT NULL,
  note VARCHAR(255) NULL,
  created_at DATETIME(6) NOT NULL,
  created_by INT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS shodan_host_results (
  id INT AUTO_INCREMENT PRIMARY KEY,
  ip_address VARCHAR(45) NOT NULL,
  status VARCHAR(16) NOT NULL,
  summary_json MEDIUMTEXT NULL,
  error VARCHAR(255) NULL,
  looked_up_at DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_shodan_host_results_ip
  ON shodan_host_results (ip_address);

CREATE TABLE IF NOT EXISTS shodan_company_services (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  ip_address VARCHAR(45) NOT NULL,
  port INT NOT NULL,
  transport VARCHAR(8) NOT NULL,
  product VARCHAR(255) NULL,
  version VARCHAR(128) NULL,
  first_seen_at DATETIME(6) NOT NULL,
  last_seen_at DATETIME(6) NOT NULL,
  active TINYINT(1) NOT NULL DEFAULT 1,
  ticket_id INT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_shodan_company_services
  ON shodan_company_services (company_id, ip_address, port, transport);

CREATE TABLE IF NOT EXISTS shodan_company_settings (
  company_id INT NOT NULL PRIMARY KEY,
  ticket_new_services TINYINT(1) NULL,
  updated_at DATETIME(6) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS shodan_usage (
  id INT AUTO_INCREMENT PRIMARY KEY,
  used_at DATETIME(6) NOT NULL,
  credit_type VARCHAR(8) NOT NULL,
  purpose VARCHAR(16) NOT NULL,
  ip_address VARCHAR(45) NULL,
  company_id INT NULL,
  user_id INT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS ix_shodan_usage_used_at
  ON shodan_usage (used_at, credit_type, purpose);
