-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- What the AI may do by itself, chosen by a super admin, and how sure the AI
-- was about a ticket's triage with the suggestions MyPortal applied itself.
CREATE TABLE IF NOT EXISTS ai_options (
    option_key VARCHAR(64) NOT NULL PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_by INT NULL,
    updated_at DATETIME NOT NULL
);

ALTER TABLE ticket_triage_suggestions ADD COLUMN IF NOT EXISTS confidence VARCHAR(8) NULL;
ALTER TABLE ticket_triage_suggestions ADD COLUMN IF NOT EXISTS auto_applied VARCHAR(64) NULL;
