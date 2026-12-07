-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 623: remember which version of the sensitive-data redaction rules
-- has been applied to call transcriptions already stored (and copies of them in
-- tickets, AI summaries and webhook logs), so the startup backfill runs once per
-- rules version instead of on every start.

CREATE TABLE IF NOT EXISTS transcript_redaction_state (
    name VARCHAR(100) NOT NULL PRIMARY KEY,
    rules_version INT NOT NULL,
    completed_at DATETIME NOT NULL
);
