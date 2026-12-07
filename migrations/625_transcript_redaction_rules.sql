-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 625: redaction rules learned from technicians.
--
-- When a technician redacts part of a call transcription they can ask MyPortal
-- to redact similar text in future: the exact phrase anywhere (kept only as a
-- keyed SHA-256 fingerprint, never the value itself), text of the same shape
-- after a keyword such as "customer number", or anything of a distinctive
-- shape. Shapes use A for a letter and 9 for a digit, so no value is stored.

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
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
