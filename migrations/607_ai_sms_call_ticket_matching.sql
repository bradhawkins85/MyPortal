-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 607: AI ticket matching for inbound SMS and call recordings.
--
-- Inbound SMS can now be filed into whichever open ticket the AI judges
-- relevant, or into a new ticket when none is, so one sender may have
-- several linked tickets on the same day. The (sender, day) unique key is
-- replaced with a plain lookup index.
--
-- Call recordings record the outcome of the automatic "find a related open
-- ticket" step so it runs once per recording and admins can see why a call
-- was or was not filed.

DROP INDEX IF EXISTS uq_sms_ticket_links_sender_day ON sms_ticket_links;

CREATE INDEX IF NOT EXISTS idx_sms_ticket_links_sender_day
    ON sms_ticket_links (from_number_normalized, sms_date);

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_match_status VARCHAR(32) NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_match_reason VARCHAR(500) NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_matched_at DATETIME NULL;
