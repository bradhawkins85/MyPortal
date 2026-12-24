-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 683: out-of-office replies to send to Microsoft 365 later. A mailbox
-- holds only one automatic reply, so MyPortal keeps the later ones and sends
-- each at its start time. The outcome is kept per person. Times are UTC.

CREATE TABLE IF NOT EXISTS m365_oof_schedules (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  start_time DATETIME NOT NULL,
  end_time DATETIME NOT NULL,
  internal_message MEDIUMTEXT NOT NULL,
  external_message MEDIUMTEXT NOT NULL,
  same_message TINYINT(1) NOT NULL DEFAULT 1,
  external_audience VARCHAR(20) NOT NULL DEFAULT 'none',
  scheduled_by INT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_m365_oof_schedules_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_m365_oof_schedules_user FOREIGN KEY (scheduled_by) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS m365_oof_schedule_mailboxes (
  schedule_id INT NOT NULL,
  mailbox VARCHAR(320) NOT NULL,
  status VARCHAR(20) NOT NULL DEFAULT 'pending',
  attempts INT NOT NULL DEFAULT 0,
  next_attempt_at DATETIME NULL,
  applied_at DATETIME NULL,
  error VARCHAR(500) NULL,
  PRIMARY KEY (schedule_id, mailbox),
  CONSTRAINT fk_m365_oof_schedule_mailboxes_schedule FOREIGN KEY (schedule_id) REFERENCES m365_oof_schedules(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_m365_oof_schedules_company_start
  ON m365_oof_schedules (company_id, start_time);
CREATE INDEX IF NOT EXISTS idx_m365_oof_schedule_mailboxes_status
  ON m365_oof_schedule_mailboxes (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_m365_oof_schedule_mailboxes_mailbox
  ON m365_oof_schedule_mailboxes (mailbox);
