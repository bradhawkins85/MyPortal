-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 648: default offboarding script for "Uninstall agents".
--
-- A super admin can mark one script as the default offboarding script. The
-- Uninstall agents dialog preselects it (technicians can still change it).
-- There is at most one default among the Common scripts and one per
-- company's own scripts; a company's own default wins over the Common one.

ALTER TABLE rmm_scripts ADD COLUMN IF NOT EXISTS is_default_offboarding TINYINT(1) NOT NULL DEFAULT 0;
