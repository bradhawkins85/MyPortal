-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- The scripts a patch policy runs on each device before and after patching.
-- NULL for policies that only patch.
ALTER TABLE rmm_patch_policies ADD COLUMN IF NOT EXISTS scripts_json LONGTEXT NULL;
