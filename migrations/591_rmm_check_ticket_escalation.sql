-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 591: when a failing RMM check raises its ticket. A "Create a ticket"
-- action can wait a number of minutes after the check starts failing, so the
-- actions before it (restarting a service, running a fix script) get a chance;
-- escalate_at holds when the ticket is due, and the ticket is never raised if
-- the check passes again first.

ALTER TABLE rmm_check_states ADD COLUMN IF NOT EXISTS escalate_at DATETIME NULL;
