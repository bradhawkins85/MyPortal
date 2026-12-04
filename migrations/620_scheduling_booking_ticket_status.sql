-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 620: the ticket status to set when a customer books a time
-- through the ticket's MyPortal booking link ({{ticket.booking_url}}).
-- NULL leaves the ticket's status as it is.

ALTER TABLE scheduling_settings ADD COLUMN IF NOT EXISTS booking_ticket_status VARCHAR(64) NULL;
