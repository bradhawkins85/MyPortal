-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 590: an offboarding request can name an existing helpdesk ticket.
-- The offboarding workflow posts its results to that ticket (so technicians can
-- advise the customer there) instead of opening a new one.

ALTER TABLE staff
    ADD COLUMN IF NOT EXISTS offboarding_ticket_id INT NULL;
