-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 615: one booking link per ticket for MyPortal booking.
--
-- The link's random token is stored as a SHA-256 hash (looked up by hash, so
-- reading the table does not reveal working links) and encrypted, so the same
-- link can be put into every email about the ticket. Resetting the link
-- replaces both.

ALTER TABLE tickets ADD COLUMN IF NOT EXISTS booking_token_hash CHAR(64) NULL;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS booking_token_enc TEXT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_tickets_booking_token_hash ON tickets (booking_token_hash);
