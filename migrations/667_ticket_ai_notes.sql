-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Short AI notes about the older part of a long ticket, so its summary keeps
-- what happened early on, and what the AI read in the files attached to it.
CREATE TABLE IF NOT EXISTS ticket_history_notes (
    ticket_id INT NOT NULL PRIMARY KEY,
    notes TEXT NOT NULL,
    up_to_reply_id INT NOT NULL,
    covers_hash VARCHAR(64) NOT NULL,
    updated_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_attachment_notes (
    attachment_id INT NOT NULL PRIMARY KEY,
    ticket_id INT NOT NULL,
    notes TEXT NULL,
    created_at DATETIME NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ticket_attachment_notes_ticket ON ticket_attachment_notes (ticket_id);
