-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Pictures attached to SMS Gate messages. The file itself is stored encrypted
-- under private_uploads/sms/ (storage_name); the original file name is stored
-- only as ciphertext in filename_enc.
CREATE TABLE IF NOT EXISTS sms_message_attachments (
  id INT AUTO_INCREMENT PRIMARY KEY,
  public_id CHAR(32) NOT NULL,
  message_id INT NOT NULL,
  storage_name VARCHAR(80) NOT NULL,
  filename_enc TEXT NOT NULL,
  content_type VARCHAR(100) NOT NULL,
  size_bytes INT NOT NULL DEFAULT 0,
  created_at DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_sms_message_attachments_public_id
  ON sms_message_attachments (public_id);

CREATE INDEX IF NOT EXISTS idx_sms_message_attachments_message
  ON sms_message_attachments (message_id);
