-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 686: latest email security result (MX, SPF, DKIM, DMARC, MTA-STS and
-- TLS-RPT) for each company email domain, shown on Email domain security. Each
-- check replaces the previous result. Times are UTC.

CREATE TABLE IF NOT EXISTS email_domain_checks (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  domain VARCHAR(255) NOT NULL,
  status VARCHAR(16) NOT NULL,
  result_json MEDIUMTEXT NOT NULL,
  checked_at DATETIME NOT NULL,
  CONSTRAINT fk_email_domain_checks_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_email_domain_checks_domain
  ON email_domain_checks (company_id, domain);
CREATE INDEX IF NOT EXISTS idx_email_domain_checks_checked
  ON email_domain_checks (checked_at);
