-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Microsoft Store apps are identified by their package family name, which patch
-- policies need to update them. NULL for every other kind of software.
ALTER TABLE rmm_device_software ADD COLUMN IF NOT EXISTS package_family VARCHAR(128) NULL;
