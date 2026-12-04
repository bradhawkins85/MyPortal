-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 619: the Google Calendar OAuth client now comes from .env
-- (GOOGLE_CALENDAR_CLIENT_ID / GOOGLE_CALENDAR_CLIENT_SECRET), not the schedule
-- page. Clear the copies stored in scheduling_settings so no client secret is
-- left in the database. Idempotent: rerunning updates nothing.
UPDATE scheduling_settings SET google_client_id = NULL, google_client_secret = NULL
WHERE google_client_id IS NOT NULL OR google_client_secret IS NOT NULL;
