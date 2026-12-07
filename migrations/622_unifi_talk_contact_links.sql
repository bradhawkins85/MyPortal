-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 622: link each enabled staff member to the Unifi Talk contact
-- MyPortal created or matched for them. Talk updates contacts by numeric id and
-- deletes them by uuid, so both are kept. content_hash is a fingerprint of the
-- details last sent, so unchanged staff are skipped. Only contacts with a row
-- here are ever changed or deleted in Talk.

CREATE TABLE IF NOT EXISTS unifi_talk_contact_links (
    id INT AUTO_INCREMENT PRIMARY KEY,
    staff_id INT NOT NULL UNIQUE,
    talk_id INT NULL,
    talk_uuid VARCHAR(64) NOT NULL UNIQUE,
    content_hash CHAR(64) NULL,
    synced_at DATETIME NULL,
    last_error VARCHAR(500) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
