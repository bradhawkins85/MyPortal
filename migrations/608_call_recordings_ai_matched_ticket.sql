-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 608: remember which ticket the AI filed a call recording into.
--
-- The call recordings list showed the AI match from the recording's current
-- link, so once a link was cleared (unlinked, or the ticket deleted) the
-- ticket the call was filed into was lost. Store it separately and backfill
-- it from the AI call-notes reply, which is tagged
-- "call-recording:<recording id>" (the id starts at character 16), falling
-- back to the current link.

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_matched_ticket_id INT NULL;

CREATE INDEX IF NOT EXISTS idx_call_recordings_ai_matched_ticket
    ON call_recordings (ai_matched_ticket_id);

UPDATE call_recordings
SET ai_matched_ticket_id = COALESCE(
    (
        SELECT MAX(tr.ticket_id)
        FROM ticket_replies tr
        WHERE tr.external_reference LIKE 'call-recording:%'
          AND SUBSTR(tr.external_reference, 16) = call_recordings.id
    ),
    linked_ticket_id
)
WHERE ai_match_status = 'matched'
  AND ai_matched_ticket_id IS NULL;
