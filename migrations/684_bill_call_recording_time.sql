-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 684: record call recording time as billed.
--
-- Billed time could only point at a ticket reply, so billable time on a call
-- recording was never invoiced. A billed entry can now point at a recording
-- instead. Deleting a recording keeps the entry, so billed totals stay right.

ALTER TABLE ticket_billed_time_entries
    MODIFY COLUMN reply_id INT NULL,
    ADD COLUMN IF NOT EXISTS call_recording_id INT NULL AFTER reply_id;

CREATE UNIQUE INDEX IF NOT EXISTS uq_billed_time_call_recording
    ON ticket_billed_time_entries (call_recording_id);

ALTER TABLE ticket_billed_time_entries
    ADD CONSTRAINT fk_billed_time_call_recording
    FOREIGN KEY IF NOT EXISTS (call_recording_id) REFERENCES call_recordings(id) ON DELETE SET NULL;
