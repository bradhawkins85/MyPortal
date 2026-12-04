-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 614: which booking system customers use, and its limits.
--
-- booking_mode 'external' keeps each technician's Booking link (cal.com,
-- Calendly, Microsoft Bookings); 'native' uses MyPortal's own booking page.
-- Only one is active. Minimum notice and how far ahead customers may book
-- bound the times offered, and booking_emails controls customer emails.

ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS booking_mode VARCHAR(16) NOT NULL DEFAULT 'external';
ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS booking_min_notice_minutes INT NOT NULL DEFAULT 120;
ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS booking_horizon_days INT NOT NULL DEFAULT 30;
ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS booking_emails TINYINT(1) NOT NULL DEFAULT 1;
