-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- An onboarding step that installs one Chocolatey package can pin it to a
-- version, such as an older driver that still works with older servers.
-- Empty installs the newest stable version, as before.
ALTER TABLE rmm_onboarding_steps ADD COLUMN IF NOT EXISTS package_version VARCHAR(64) NULL;
