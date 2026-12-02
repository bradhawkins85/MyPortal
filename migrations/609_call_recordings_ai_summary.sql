-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 609: store an AI summary of each transcribed call recording.
--
-- The summary (an overview plus what each party agreed to do) is shown above
-- the transcription. It is kept as JSON with its own status so existing
-- transcribed calls can be summarised gradually by the transcription job.

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_summary TEXT NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_summary_status VARCHAR(20) NULL;

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS ai_summary_updated_at DATETIME NULL;

CREATE INDEX IF NOT EXISTS idx_call_recordings_ai_summary_status
    ON call_recordings (ai_summary_status);
