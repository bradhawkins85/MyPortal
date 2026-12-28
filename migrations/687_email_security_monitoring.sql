-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 687: alert settings for Email domain security, and the lookalike
-- domains found for each company. A company without a settings row uses the
-- defaults: tickets on, lookalikes off. Times are UTC.

CREATE TABLE IF NOT EXISTS email_security_settings (
  company_id INT NOT NULL PRIMARY KEY,
  ticket_on_fail TINYINT(1) NOT NULL DEFAULT 1,
  watch_lookalikes TINYINT(1) NOT NULL DEFAULT 0,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_email_security_settings_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- One row per domain that has been scanned; its absence marks a first scan.
CREATE TABLE IF NOT EXISTS email_lookalike_scans (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  domain VARCHAR(255) NOT NULL,
  scanned_at DATETIME NOT NULL,
  CONSTRAINT fk_email_lookalike_scans_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_email_lookalike_scans_domain
  ON email_lookalike_scans (company_id, domain);

CREATE TABLE IF NOT EXISTS email_lookalike_domains (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  domain VARCHAR(255) NOT NULL,
  lookalike VARCHAR(255) NOT NULL,
  receives_mail TINYINT(1) NOT NULL DEFAULT 0,
  ignored TINYINT(1) NOT NULL DEFAULT 0,
  first_seen_at DATETIME NOT NULL,
  CONSTRAINT fk_email_lookalike_domains_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_email_lookalike_domains_lookalike
  ON email_lookalike_domains (company_id, domain, lookalike);
