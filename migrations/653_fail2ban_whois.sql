-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- WHOIS details (ISP, upstream network, country, abuse contact and the full
-- answer) for addresses on the Fail2ban page, plus a ledger of every WHOIS
-- query so MyPortal stays within each registry's daily query limits.
CREATE TABLE IF NOT EXISTS fail2ban_whois (
  id INT AUTO_INCREMENT PRIMARY KEY,
  ip_address VARCHAR(45) NOT NULL,
  ip_version TINYINT NOT NULL,
  status VARCHAR(16) NOT NULL,
  range_start VARCHAR(32) NULL,
  range_end VARCHAR(32) NULL,
  registry VARCHAR(32) NULL,
  server VARCHAR(128) NULL,
  summary_json MEDIUMTEXT NULL,
  raw_text MEDIUMTEXT NULL,
  source_ip VARCHAR(45) NULL,
  error VARCHAR(255) NULL,
  looked_up_at DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_fail2ban_whois_ip
  ON fail2ban_whois (ip_address);

CREATE INDEX IF NOT EXISTS ix_fail2ban_whois_range
  ON fail2ban_whois (ip_version, range_start, range_end);

CREATE TABLE IF NOT EXISTS fail2ban_whois_queries (
  id INT AUTO_INCREMENT PRIMARY KEY,
  server VARCHAR(128) NOT NULL,
  queried_at DATETIME(6) NOT NULL,
  ip_address VARCHAR(45) NULL,
  purpose VARCHAR(16) NOT NULL,
  outcome VARCHAR(16) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS ix_fail2ban_whois_queries_server
  ON fail2ban_whois_queries (server, queried_at);
