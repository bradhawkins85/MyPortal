-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 617: calendar entry revision for booking emails.
--
-- Booking emails attach a calendar entry with a stable UID per appointment.
-- ics_sequence counts its revisions so calendar apps apply a moved time or a
-- cancellation to the entry they already hold.

ALTER TABLE appointments ADD COLUMN IF NOT EXISTS ics_sequence INT NOT NULL DEFAULT 0;
