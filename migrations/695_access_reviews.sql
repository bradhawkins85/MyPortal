-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 695: Access reviews. A customer's reviewer regularly confirms who should keep their accounts, groups
-- and shared mailboxes. Names are copied into the review, so it stays as evidence after the lists change.
-- Times are UTC.

-- A company without a row has never set this up: it is off, because it emails the customer.
CREATE TABLE IF NOT EXISTS access_review_settings (
  company_id INT NOT NULL PRIMARY KEY,
  enabled TINYINT(1) NOT NULL DEFAULT 0,
  months INT NOT NULL DEFAULT 3,
  next_on DATE NULL,
  reviewer_staff_id INT NULL,
  include_groups TINYINT(1) NOT NULL DEFAULT 1,
  include_mailboxes TINYINT(1) NOT NULL DEFAULT 1,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_access_review_settings_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_access_review_settings_reviewer FOREIGN KEY (reviewer_staff_id) REFERENCES staff(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- active_company_id is set only while a review is being prepared or is open, so a company has one at a time.
-- busy_until is held while one step (reading the lists, an email, the ticket) is being done.
CREATE TABLE IF NOT EXISTS access_reviews (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  active_company_id INT NULL,
  status VARCHAR(16) NOT NULL,
  token VARCHAR(64) NOT NULL,
  reviewer_staff_id INT NULL,
  reviewer_name VARCHAR(255) NULL,
  reviewer_email VARCHAR(255) NULL,
  include_groups TINYINT(1) NOT NULL DEFAULT 1,
  include_mailboxes TINYINT(1) NOT NULL DEFAULT 1,
  source VARCHAR(16) NULL,
  note TEXT NULL,
  error VARCHAR(500) NULL,
  prepare_attempts INT NOT NULL DEFAULT 0,
  busy_until DATETIME NULL,
  created_at DATETIME NOT NULL,
  created_by INT NULL,
  opened_at DATETIME NULL,
  due_at DATETIME NULL,
  emailed_at DATETIME NULL,
  reminders_sent INT NOT NULL DEFAULT 0,
  code_hash CHAR(64) NULL,
  code_expires_at DATETIME NULL,
  code_attempts INT NOT NULL DEFAULT 0,
  codes_sent INT NOT NULL DEFAULT 0,
  code_window_at DATETIME NULL,
  completed_at DATETIME NULL,
  completed_ip VARCHAR(64) NULL,
  reviewer_comment TEXT NULL,
  reported_at DATETIME NULL,
  ticket_id INT NULL,
  CONSTRAINT fk_access_reviews_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_access_reviews_active ON access_reviews (active_company_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_access_reviews_token ON access_reviews (token);
CREATE INDEX IF NOT EXISTS ix_access_reviews_company ON access_reviews (company_id, id);
CREATE INDEX IF NOT EXISTS ix_access_reviews_status ON access_reviews (status, busy_until);

-- One list to check: the accounts, one group or one shared mailbox. revision counts how often it was saved.
CREATE TABLE IF NOT EXISTS access_review_sections (
  id INT AUTO_INCREMENT PRIMARY KEY,
  review_id INT NOT NULL,
  kind VARCHAR(16) NOT NULL,
  name VARCHAR(255) NOT NULL,
  detail VARCHAR(255) NULL,
  position INT NOT NULL,
  checked_at DATETIME NULL,
  revision INT NOT NULL DEFAULT 0,
  CONSTRAINT fk_access_review_sections_review FOREIGN KEY (review_id) REFERENCES access_reviews(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS ix_access_review_sections_review ON access_review_sections (review_id, position);

CREATE TABLE IF NOT EXISTS access_review_people (
  id INT AUTO_INCREMENT PRIMARY KEY,
  review_id INT NOT NULL,
  section_id INT NOT NULL,
  name VARCHAR(255) NOT NULL,
  account VARCHAR(320) NULL,
  details VARCHAR(500) NULL,
  last_sign_in_at DATETIME NULL,
  remove_access TINYINT(1) NOT NULL DEFAULT 0,
  done_at DATETIME NULL,
  done_by INT NULL,
  CONSTRAINT fk_access_review_people_review FOREIGN KEY (review_id) REFERENCES access_reviews(id) ON DELETE CASCADE,
  CONSTRAINT fk_access_review_people_section FOREIGN KEY (section_id) REFERENCES access_review_sections(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS ix_access_review_people_section ON access_review_people (section_id);
CREATE INDEX IF NOT EXISTS ix_access_review_people_review ON access_review_people (review_id, remove_access);
CREATE INDEX IF NOT EXISTS ix_access_review_people_account ON access_review_people (account);
