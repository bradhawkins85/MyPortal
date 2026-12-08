-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Encrypted two-way SMS message log. Phone numbers, contact names, message
-- text and errors are stored only as ciphertext; phone_fingerprint is a keyed
-- hash of the number's digits used for matching and threading.
CREATE TABLE IF NOT EXISTS sms_messages (
  id INT AUTO_INCREMENT PRIMARY KEY,
  public_id CHAR(32) NOT NULL,
  direction VARCHAR(10) NOT NULL,
  phone_fingerprint CHAR(64) NOT NULL,
  phone_number_enc TEXT NOT NULL,
  contact_name_enc TEXT NULL,
  body_enc MEDIUMTEXT NOT NULL,
  media_count INT NOT NULL DEFAULT 0,
  status VARCHAR(16) NOT NULL,
  error_enc TEXT NULL,
  source VARCHAR(20) NOT NULL,
  gateway_message_id VARCHAR(128) NULL,
  ticket_id INT NULL,
  ticket_reply_id INT NULL,
  sent_by_user_id INT NULL,
  occurred_at DATETIME(6) NOT NULL,
  status_at DATETIME(6) NULL,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_sms_messages_public_id
  ON sms_messages (public_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_sms_messages_gateway
  ON sms_messages (direction, gateway_message_id, phone_fingerprint);

CREATE INDEX IF NOT EXISTS idx_sms_messages_phone_time
  ON sms_messages (phone_fingerprint, occurred_at);

CREATE INDEX IF NOT EXISTS idx_sms_messages_ticket
  ON sms_messages (ticket_id);

CREATE INDEX IF NOT EXISTS idx_sms_messages_occurred
  ON sms_messages (occurred_at);
