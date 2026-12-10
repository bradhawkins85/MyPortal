-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 638: satisfaction survey rule sets own the send percentage and the
-- wait before sending; a resolved ticket is surveyed only when a rule set
-- matches it.
--
-- csat_rule_sets.delay_minutes is the wait after resolution for tickets the
-- rule set picks. Existing rule sets take the old global wait and share. Where
-- surveys were on with no rule sets (which surveyed every ticket), an "All
-- resolved tickets" rule set keeps that behaviour. A picked ticket's survey
-- row is 'scheduled' until send_after; resolved_at records the resolution it
-- was scheduled for, so a reopened ticket is decided again.

ALTER TABLE csat_rule_sets ADD COLUMN IF NOT EXISTS delay_minutes INT NULL;

UPDATE csat_rule_sets
SET delay_minutes = COALESCE((SELECT delay_minutes FROM csat_settings WHERE id = 1), 60)
WHERE delay_minutes IS NULL;

UPDATE csat_rule_sets
SET send_percentage = COALESCE((SELECT send_percentage FROM csat_settings WHERE id = 1), 100)
WHERE send_percentage IS NULL;

INSERT INTO csat_rule_sets (name, description, enabled, position, conditions, send_percentage, delay_minutes)
SELECT 'All resolved tickets', 'Added when survey rules took over the global share and wait settings.', 1, 1, '{}',
       COALESCE(s.send_percentage, 100), COALESCE(s.delay_minutes, 60)
FROM csat_settings s
WHERE s.id = 1 AND s.enabled = 1
  AND NOT EXISTS (SELECT 1 FROM csat_rule_sets);

ALTER TABLE ticket_csat_surveys ADD COLUMN IF NOT EXISTS send_after DATETIME NULL;
ALTER TABLE ticket_csat_surveys ADD COLUMN IF NOT EXISTS resolved_at DATETIME NULL;

CREATE INDEX IF NOT EXISTS idx_ticket_csat_surveys_send_after ON ticket_csat_surveys (status, send_after);
