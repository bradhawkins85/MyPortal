-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 649: store each staff member's Microsoft 365 on-premises security
-- identifier (onPremisesSecurityIdentifier). Offboarding workflows hand it to
-- the external automation behind a Pause For Webhook step so the correct
-- Active Directory account is offboarded. NULL for cloud-only accounts.

ALTER TABLE staff
    ADD COLUMN IF NOT EXISTS m365_on_premises_sid VARCHAR(184) NULL;
