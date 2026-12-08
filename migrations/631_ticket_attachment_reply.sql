-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Link ticket attachments to the reply they arrived with (inbound MMS pictures and reply uploads).
ALTER TABLE ticket_attachments ADD COLUMN IF NOT EXISTS reply_id INT NULL;
CREATE INDEX IF NOT EXISTS idx_ticket_attachments_reply ON ticket_attachments (reply_id);
