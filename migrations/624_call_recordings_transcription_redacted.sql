-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 624: flag call recordings whose transcription had sensitive
-- details (card, passport, licence numbers and the like) redacted, so staff
-- can see which transcripts were changed. 1 means at least one redaction
-- marker is in the stored transcription. Existing rows are set by the
-- transcript redaction backfill that runs at startup.

ALTER TABLE call_recordings
    ADD COLUMN IF NOT EXISTS transcription_redacted TINYINT(1) NOT NULL DEFAULT 0;
