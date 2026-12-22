-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Staff are matched to senders, sign-ins and mailboxes by email address, which
-- read the whole table.
CREATE INDEX IF NOT EXISTS idx_staff_email ON staff (email);
