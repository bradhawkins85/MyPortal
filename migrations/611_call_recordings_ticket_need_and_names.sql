-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 611: help technicians find calls that were missed or are unknown.
--
-- ai_should_create_ticket: calls the AI could not file into an open ticket
-- are assessed to decide whether they raised a support request that should
-- have become a ticket. NULL means not assessed (or could not be); 1 means a
-- ticket should be created and 0 means none is needed.
--
-- ai_participant_names: the names people give in the first 30 seconds of a
-- call, kept as JSON, so calls from numbers that are not in the system can
-- still be recognised. Its status is "completed" or "skipped" (a party opted
-- out of AI processing); NULL means the call has not been read yet.

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_should_create_ticket TINYINT(1) NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_should_create_ticket_reason VARCHAR(500) NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_should_create_ticket_at DATETIME NULL;

CREATE INDEX IF NOT EXISTS idx_call_recordings_ai_should_create_ticket
    ON call_recordings (ai_should_create_ticket);

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_participant_names TEXT NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_participant_names_status VARCHAR(20) NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_participant_names_at DATETIME NULL;

CREATE INDEX IF NOT EXISTS idx_call_recordings_ai_participant_names_status
    ON call_recordings (ai_participant_names_status);
