-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 685: SMTP TLS reports (TLS-RPT, RFC 8460). They arrive in the same
-- mailbox as DMARC reports, so each report keeps its dmarc_imports row. A report
-- covers one or more policies, and each policy lists its failed connections.
-- Times are UTC.

CREATE TABLE IF NOT EXISTS tls_rpt_reports (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  import_id INT NOT NULL,
  reporter VARCHAR(255) NOT NULL,
  report_id VARCHAR(255) NOT NULL,
  date_begin DATETIME NOT NULL,
  date_end DATETIME NOT NULL,
  content_sha256 CHAR(64) NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_tls_rpt_reports_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_tls_rpt_reports_import FOREIGN KEY (import_id) REFERENCES dmarc_imports(id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS tls_rpt_policies (
  id INT AUTO_INCREMENT PRIMARY KEY,
  report_id INT NOT NULL,
  domain VARCHAR(255) NOT NULL,
  policy_type VARCHAR(32) NOT NULL,
  policy_mode VARCHAR(16) NULL,
  successful_sessions BIGINT NOT NULL DEFAULT 0,
  failed_sessions BIGINT NOT NULL DEFAULT 0,
  CONSTRAINT fk_tls_rpt_policies_report FOREIGN KEY (report_id) REFERENCES tls_rpt_reports(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS tls_rpt_failures (
  id INT AUTO_INCREMENT PRIMARY KEY,
  policy_id INT NOT NULL,
  result_type VARCHAR(64) NOT NULL,
  failed_sessions BIGINT NOT NULL DEFAULT 0,
  sending_mta_ip VARCHAR(45) NULL,
  receiving_mx_hostname VARCHAR(255) NULL,
  receiving_mx_helo VARCHAR(255) NULL,
  receiving_ip VARCHAR(45) NULL,
  failure_reason_code VARCHAR(255) NULL,
  additional_information VARCHAR(1000) NULL,
  CONSTRAINT fk_tls_rpt_failures_policy FOREIGN KEY (policy_id) REFERENCES tls_rpt_policies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_tls_rpt_reports_identity
  ON tls_rpt_reports (company_id, reporter, report_id);
CREATE INDEX IF NOT EXISTS idx_tls_rpt_reports_company_date
  ON tls_rpt_reports (company_id, date_begin);
CREATE INDEX IF NOT EXISTS idx_tls_rpt_reports_created
  ON tls_rpt_reports (created_at);
CREATE INDEX IF NOT EXISTS idx_tls_rpt_policies_domain
  ON tls_rpt_policies (domain);
