-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 616: appointments customers book themselves.
--
-- booking_source tells a customer's own booking (made from the ticket's
-- booking link, which they can move or cancel there) from one staff made.
-- contact_phone holds the number to call for a phone appointment.

ALTER TABLE appointments ADD COLUMN IF NOT EXISTS booking_source VARCHAR(16) NOT NULL DEFAULT 'staff';
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS contact_phone VARCHAR(40) NULL;
