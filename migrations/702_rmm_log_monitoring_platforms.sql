-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 702: log monitoring on Linux and macOS devices.
--
-- rmm_event_log_rules.platforms lists the systems a rule works on ('windows',
-- 'linux' and 'darwin', comma separated). Only Windows devices sent logs until
-- now, so the default makes every existing rule Windows only.
-- rmm_event_log_settings.extra_files is a JSON list of the extra log files a
-- company's or device's Linux and macOS devices send, as extra_logs is for
-- Windows event logs.

ALTER TABLE rmm_event_log_rules ADD COLUMN IF NOT EXISTS platforms VARCHAR(64) NOT NULL DEFAULT 'windows';
ALTER TABLE rmm_event_log_settings ADD COLUMN IF NOT EXISTS extra_files TEXT NULL;
