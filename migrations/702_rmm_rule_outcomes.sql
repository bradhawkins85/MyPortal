-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 702: what each RMM rule last did, per company and device.
--
-- Event log rules, script result rules, checks and health check remediations
-- can apply to every company, but each kept one count and one summary on its
-- own row ("Raised ticket #12 for PC-01"), which every company then saw.
-- Pages for a company or device read this table instead. rule_kind is
-- 'event_log', 'script_result', 'check' or 'remediation'; agent_id 0 is the
-- company's own total and latest summary.

CREATE TABLE IF NOT EXISTS rmm_rule_outcomes (
  rule_kind VARCHAR(16) NOT NULL,
  company_id INT NOT NULL,
  agent_id INT NOT NULL DEFAULT 0,
  rule_id INT NOT NULL,
  match_count BIGINT NOT NULL DEFAULT 0,
  last_matched_at DATETIME NULL,
  summary VARCHAR(512) NULL,
  PRIMARY KEY (rule_kind, company_id, agent_id, rule_id),
  CONSTRAINT fk_rmm_rule_outcomes_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_rmm_rule_outcomes_rule ON rmm_rule_outcomes (rule_kind, rule_id);
