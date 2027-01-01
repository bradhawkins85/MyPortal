-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 705: start rmm_rule_outcomes with what rules belonging to one
-- company have already recorded, and point the company scoped reports at it.
-- Rules for every company start empty: what their shared row holds cannot be
-- told apart by company.

INSERT INTO rmm_rule_outcomes (rule_kind, company_id, agent_id, rule_id, match_count, last_matched_at, summary)
SELECT 'event_log', r.company_id, 0, r.id, r.match_count, r.last_matched_at, r.last_run_summary
FROM rmm_event_log_rules r
WHERE r.company_id IS NOT NULL AND NOT EXISTS (
  SELECT 1 FROM rmm_rule_outcomes o
  WHERE o.rule_kind = 'event_log' AND o.company_id = r.company_id AND o.agent_id = 0 AND o.rule_id = r.id
);

INSERT INTO rmm_rule_outcomes (rule_kind, company_id, agent_id, rule_id, match_count, last_matched_at, summary)
SELECT 'script_result', r.company_id, 0, r.id, r.match_count, r.last_matched_at, r.last_run_summary
FROM rmm_script_result_rules r
WHERE r.company_id IS NOT NULL AND NOT EXISTS (
  SELECT 1 FROM rmm_rule_outcomes o
  WHERE o.rule_kind = 'script_result' AND o.company_id = r.company_id AND o.agent_id = 0 AND o.rule_id = r.id
);

INSERT INTO rmm_rule_outcomes (rule_kind, company_id, agent_id, rule_id, match_count, last_matched_at, summary)
SELECT 'check', r.company_id, 0, r.id, 0, r.last_failed_at, r.last_summary
FROM rmm_checks r
WHERE r.company_id IS NOT NULL AND NOT EXISTS (
  SELECT 1 FROM rmm_rule_outcomes o
  WHERE o.rule_kind = 'check' AND o.company_id = r.company_id AND o.agent_id = 0 AND o.rule_id = r.id
);

INSERT INTO rmm_rule_outcomes (rule_kind, company_id, agent_id, rule_id, match_count, last_matched_at, summary)
SELECT 'remediation', r.company_id, 0, r.id, r.run_count, r.last_run_at, r.last_summary
FROM ai_health_check_remediations r
WHERE r.company_id IS NOT NULL AND NOT EXISTS (
  SELECT 1 FROM rmm_rule_outcomes o
  WHERE o.rule_kind = 'remediation' AND o.company_id = r.company_id AND o.agent_id = 0 AND o.rule_id = r.id
);

UPDATE reporting_queries
SET sql_query = 'SELECT r.name, COALESCE(c.name, ''All companies'') AS company, r.action, CASE WHEN r.is_enabled = 1 THEN ''enabled'' ELSE ''disabled'' END AS state, COALESCE(ro.match_count, 0) AS match_count, ro.last_matched_at, r.cooldown_minutes, (SELECT COUNT(*) FROM rmm_event_log_rule_triggers tr JOIN rmm_agents ag ON ag.id = tr.agent_id WHERE tr.rule_id = r.id AND ag.company_id = {{current.company}}) AS devices_triggered, (SELECT COUNT(*) FROM rmm_event_log_rule_tickets rt JOIN tickets t ON t.id = rt.ticket_id WHERE rt.rule_id = r.id AND t.company_id = {{current.company}} AND t.status NOT IN (''resolved'', ''closed'')) AS open_tickets, ro.summary AS last_run_summary FROM rmm_event_log_rules r LEFT JOIN rmm_rule_outcomes ro ON ro.rule_kind = ''event_log'' AND ro.rule_id = r.id AND ro.agent_id = 0 AND ro.company_id = {{current.company}} LEFT JOIN companies c ON c.id = r.company_id WHERE COALESCE(r.company_id, {{current.company}}) = {{current.company}} ORDER BY match_count DESC, r.name'
WHERE slug = 'rmm-event-log-rules-activity-company-scoped';

UPDATE reporting_queries
SET sql_query = 'SELECT r.name, COALESCE(c.name, ''All companies'') AS company, COALESCE(s.name, ''Any script'') AS watched_script, r.action, ns.name AS next_script, CASE WHEN r.is_enabled = 1 THEN ''enabled'' ELSE ''disabled'' END AS state, COALESCE(ro.match_count, 0) AS match_count, ro.last_matched_at, (SELECT COUNT(*) FROM rmm_script_result_rule_tickets rt JOIN tickets t ON t.id = rt.ticket_id WHERE rt.rule_id = r.id AND t.company_id = {{current.company}} AND t.status NOT IN (''resolved'', ''closed'')) AS open_tickets, ro.summary AS last_run_summary FROM rmm_script_result_rules r LEFT JOIN rmm_rule_outcomes ro ON ro.rule_kind = ''script_result'' AND ro.rule_id = r.id AND ro.agent_id = 0 AND ro.company_id = {{current.company}} LEFT JOIN companies c ON c.id = r.company_id LEFT JOIN rmm_scripts s ON s.id = r.script_id LEFT JOIN rmm_scripts ns ON ns.id = r.next_script_id WHERE COALESCE(r.company_id, {{current.company}}) = {{current.company}} ORDER BY match_count DESC, r.name'
WHERE slug = 'rmm-script-result-rules-activity-company-scoped';

UPDATE reporting_queries
SET sql_query = 'SELECT r.detection_key, COALESCE(c.name, ''All companies'') AS company, s.name AS script, CASE WHEN r.is_enabled = 1 THEN ''enabled'' ELSE ''disabled'' END AS state, CASE WHEN r.create_ticket = 1 THEN ''yes'' ELSE ''no'' END AS creates_ticket, COALESCE(ro.match_count, 0) AS run_count, ro.last_matched_at AS last_run_at, ro.summary AS last_summary FROM ai_health_check_remediations r LEFT JOIN rmm_rule_outcomes ro ON ro.rule_kind = ''remediation'' AND ro.rule_id = r.id AND ro.agent_id = 0 AND ro.company_id = {{current.company}} LEFT JOIN companies c ON c.id = r.company_id LEFT JOIN rmm_scripts s ON s.id = r.script_id WHERE COALESCE(r.company_id, {{current.company}}) = {{current.company}} ORDER BY run_count DESC, r.detection_key'
WHERE slug = 'health-check-remediations-company-scoped';

UPDATE reporting_queries
SET sql_query = 'SELECT ch.name AS check_name, ch.check_type, ch.target, COALESCE(c.name, ''All companies'') AS company, ch.action, CASE WHEN ch.is_enabled = 1 THEN ''enabled'' ELSE ''disabled'' END AS state, COUNT(st.agent_id) AS devices, SUM(CASE WHEN st.status = ''passing'' THEN 1 ELSE 0 END) AS passing, SUM(CASE WHEN st.status = ''warning'' THEN 1 ELSE 0 END) AS warning, SUM(CASE WHEN st.status = ''failing'' THEN 1 ELSE 0 END) AS failing, SUM(CASE WHEN st.status = ''pending'' THEN 1 ELSE 0 END) AS pending, ro.last_matched_at AS last_failed_at FROM rmm_checks ch LEFT JOIN rmm_check_states st ON st.check_id = ch.id AND st.agent_id IN (SELECT ag.id FROM rmm_agents ag WHERE ag.company_id = {{current.company}}) LEFT JOIN rmm_rule_outcomes ro ON ro.rule_kind = ''check'' AND ro.rule_id = ch.id AND ro.agent_id = 0 AND ro.company_id = {{current.company}} LEFT JOIN companies c ON c.id = ch.company_id WHERE COALESCE(ch.company_id, {{current.company}}) = {{current.company}} GROUP BY ch.id, ch.name, ch.check_type, ch.target, c.name, ch.action, ch.is_enabled, ro.last_matched_at ORDER BY failing DESC, warning DESC, ch.name'
WHERE slug = 'rmm-check-health-by-check-company-scoped';
