-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- SMS contact numbers and an SMS on/off switch on each ticket, editable in
-- Ticket details and available to ticket automations. Inbound SMS from a
-- number with no MyPortal contact are threaded by these numbers. Tickets
-- already linked to an SMS sender are backfilled with that number.
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS sms_contact VARCHAR(255) NULL;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS sms_enabled TINYINT(1) NOT NULL DEFAULT 0;
UPDATE tickets
SET sms_enabled = 1,
    sms_contact = (
      SELECT l.from_number_normalized FROM sms_ticket_links l
      WHERE l.ticket_id = tickets.id
      ORDER BY l.id ASC LIMIT 1
    )
WHERE sms_contact IS NULL
  AND id IN (SELECT ticket_id FROM sms_ticket_links);
