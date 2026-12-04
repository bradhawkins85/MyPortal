-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 621: whether to email the ticket's assigned technician when a
-- customer books a new time through the ticket's MyPortal booking link.
-- Off by default, so nothing changes until an admin turns it on.

ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS booking_notify_technician TINYINT(1) NOT NULL DEFAULT 0;
