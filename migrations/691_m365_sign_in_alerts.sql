-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 691: Microsoft 365 sign-in alerts. A company without a settings row
-- uses the defaults: on, with tickets. Sign-ins themselves are never stored,
-- only alerts and the countries each person has used. Times are UTC.

CREATE TABLE IF NOT EXISTS m365_sign_in_settings (
  company_id INT NOT NULL PRIMARY KEY,
  enabled TINYINT(1) NOT NULL DEFAULT 1,
  open_tickets TINYINT(1) NOT NULL DEFAULT 1,
  expected_countries TEXT NULL,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_m365_sign_in_settings_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- One row per log. through_at is empty until the log has been read once.
CREATE TABLE IF NOT EXISTS m365_sign_in_checks (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  source VARCHAR(32) NOT NULL,
  state VARCHAR(16) NOT NULL,
  through_at DATETIME NULL,
  checked_at DATETIME NOT NULL,
  CONSTRAINT fk_m365_sign_in_checks_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_sign_in_checks_source
  ON m365_sign_in_checks (company_id, source);

CREATE TABLE IF NOT EXISTS m365_sign_in_countries (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  user_id VARCHAR(64) NOT NULL,
  principal_name VARCHAR(320) NOT NULL,
  country CHAR(2) NOT NULL,
  last_seen_at DATETIME NOT NULL,
  CONSTRAINT fk_m365_sign_in_countries_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_sign_in_countries_person
  ON m365_sign_in_countries (company_id, user_id, country);

-- reported_at is empty until a ticket or notification has been sent. ended_at is
-- set when forwarding that raised the alert is no longer there.
CREATE TABLE IF NOT EXISTS m365_sign_in_alerts (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  kind VARCHAR(32) NOT NULL,
  event_key VARCHAR(80) NOT NULL,
  user_id VARCHAR(320) NOT NULL,
  user_name VARCHAR(255) NOT NULL,
  principal_name VARCHAR(320) NOT NULL,
  summary VARCHAR(500) NOT NULL,
  details_json TEXT NULL,
  first_check TINYINT(1) NOT NULL DEFAULT 0,
  occurred_at DATETIME NOT NULL,
  last_seen_at DATETIME NOT NULL,
  ended_at DATETIME NULL,
  reported_at DATETIME NULL,
  ticket_id INT NULL,
  reviewed_at DATETIME NULL,
  reviewed_by INT NULL,
  CONSTRAINT fk_m365_sign_in_alerts_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_sign_in_alerts_event
  ON m365_sign_in_alerts (company_id, kind, event_key);

CREATE INDEX IF NOT EXISTS ix_m365_sign_in_alerts_list
  ON m365_sign_in_alerts (company_id, reviewed_at, occurred_at);
