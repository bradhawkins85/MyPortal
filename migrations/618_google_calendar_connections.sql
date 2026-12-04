-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 618: technicians connect Google calendars for free/busy.
--
-- scheduling_settings gains the Google OAuth client a super admin sets up
-- once (the secret is stored encrypted). technician_google_calendars holds
-- one Google connection per technician: the encrypted refresh token, the
-- calendars Google listed and which of them count as busy (JSON), and how
-- the last free/busy read went. Only free/busy is ever read: no event
-- titles, attendees or places.

ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS google_client_id VARCHAR(255) NULL;
ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS google_client_secret TEXT NULL;

CREATE TABLE IF NOT EXISTS technician_google_calendars (
    user_id INT NOT NULL PRIMARY KEY,
    google_email VARCHAR(255) NULL,
    refresh_token TEXT NOT NULL,
    selected_calendar_ids TEXT NULL,
    calendars TEXT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'connected',
    synced_at DATETIME NULL,
    sync_error VARCHAR(500) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_technician_google_calendars_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
