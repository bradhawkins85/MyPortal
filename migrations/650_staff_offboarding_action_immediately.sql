-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 650: an offboarding request can ask for its workflow to run as soon
-- as it is approved while keeping the configured offboarding date and time, so
-- external scripts can process the offboarding at that date themselves.

ALTER TABLE staff
    ADD COLUMN IF NOT EXISTS offboarding_action_immediately TINYINT(1) NOT NULL DEFAULT 0;
