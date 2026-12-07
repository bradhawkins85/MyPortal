-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 625: call transcription redaction rules.
--
-- Rules are taught by a technician redacting part of a transcript, or added by
-- an admin on the Call Recordings page: the exact phrase anywhere (kept only
-- as a keyed SHA-256 fingerprint, never the value itself), text of the same
-- shape after a keyword such as "customer number", or anything of a
-- distinctive shape. Shapes use A for a letter and 9 for a digit, so no value
-- is stored. Admins can turn rules off, and apply them to past transcripts;
-- transcript_redaction_runs records each of those background passes.

CREATE TABLE IF NOT EXISTS transcript_redaction_rules (
    id INT AUTO_INCREMENT PRIMARY KEY,
    kind VARCHAR(16) NOT NULL,
    category VARCHAR(32) NOT NULL,
    label VARCHAR(60) NOT NULL,
    marker VARCHAR(80) NOT NULL,
    phrase_hash CHAR(64) NULL,
    phrase_tokens INT NULL,
    keyword VARCHAR(120) NULL,
    shape VARCHAR(64) NULL,
    source_recording_id INT NULL,
    created_by_user_id INT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS transcript_redaction_runs (
    id INT AUTO_INCREMENT PRIMARY KEY,
    status VARCHAR(16) NOT NULL,
    requested_by_user_id INT NULL,
    started_at DATETIME NOT NULL,
    finished_at DATETIME NULL,
    rows_changed INT NULL,
    error VARCHAR(255) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
