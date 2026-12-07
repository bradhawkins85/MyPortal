-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Ticket attachments a Custom LLM Prompt action has already sent to the AI, so
-- the action can be limited to files added since it last ran on the ticket.
CREATE TABLE IF NOT EXISTS ai_prompt_processed_attachments (
  id INT AUTO_INCREMENT PRIMARY KEY,
  prompt_key CHAR(64) NOT NULL,
  ticket_id INT NOT NULL,
  attachment_id INT NOT NULL,
  processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_ai_prompt_processed_attachments_attachment FOREIGN KEY (attachment_id) REFERENCES ticket_attachments(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_prompt_processed_attachments
  ON ai_prompt_processed_attachments (prompt_key, attachment_id);

CREATE INDEX IF NOT EXISTS idx_ai_prompt_processed_attachments_ticket
  ON ai_prompt_processed_attachments (ticket_id);
