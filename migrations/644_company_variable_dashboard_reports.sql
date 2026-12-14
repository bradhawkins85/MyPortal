-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 644: sample reporting catalogue entries built on company custom
-- variables, for the dashboard's Status text tiles. A status tile turns a
-- report's first value (or whether it returns rows) into one label such as
-- "Subscribed" or "Not subscribed" with a green or red background.
-- Huntress counts as subscribed when HUNTRESS_SLUG holds any value, and
-- ThreatLocker when THREATLOCKER_ENABLED is true, 1, yes, on or enabled.
-- Company scoped entries use {{current.company}}; the others cover every
-- active company. Idempotent via INSERT IGNORE on the unique slug.
INSERT IGNORE INTO reporting_queries (slug, name, description, category, sql_query, is_system)
VALUES
('company-variable-huntress-subscribed', 'Company Variables: Huntress Subscribed (Company Scoped)', 'One row for the current company: subscribed is 1 when the HUNTRESS_SLUG company variable is set, otherwise 0. Use with a dashboard Status text tile set to "the first value is set" to show Subscribed or Not subscribed.', 'Company Variables',
'SELECT CASE WHEN TRIM(COALESCE(v.value, '''')) <> '''' THEN 1 ELSE 0 END AS subscribed, COALESCE(v.value, '''') AS huntress_slug FROM companies c LEFT JOIN company_variable_definitions d ON d.name = ''HUNTRESS_SLUG'' LEFT JOIN company_variable_values v ON v.variable_id = d.id AND v.company_id = c.id WHERE c.id = {{current.company}}', 1),
('company-variable-threatlocker-enabled', 'Company Variables: ThreatLocker Enabled (Company Scoped)', 'One row for the current company: enabled is 1 when the THREATLOCKER_ENABLED company variable is true, 1, yes, on or enabled, otherwise 0. Use with a dashboard Status text tile to show Active or Not subscribed.', 'Company Variables',
'SELECT CASE WHEN LOWER(TRIM(COALESCE(v.value, ''''))) IN (''true'', ''1'', ''yes'', ''on'', ''enabled'') THEN 1 ELSE 0 END AS enabled, COALESCE(v.value, '''') AS threatlocker_enabled FROM companies c LEFT JOIN company_variable_definitions d ON d.name = ''THREATLOCKER_ENABLED'' LEFT JOIN company_variable_values v ON v.variable_id = d.id AND v.company_id = c.id WHERE c.id = {{current.company}}', 1),
('company-variables-current-company', 'Company Variables: Values for This Company (Company Scoped)', 'Every company variable and its value for the current company. Variables with no value for the company show a blank value.', 'Company Variables',
'SELECT d.name AS variable, COALESCE(v.value, '''') AS value FROM company_variable_definitions d LEFT JOIN company_variable_values v ON v.variable_id = d.id AND v.company_id = {{current.company}} ORDER BY d.name', 1),
('company-variables-security-stack-by-company', 'Company Variables: Security Stack by Company', 'Each active company with whether Huntress (HUNTRESS_SLUG set) and ThreatLocker (THREATLOCKER_ENABLED true) are subscribed.', 'Company Variables',
'SELECT c.name AS company, CASE WHEN TRIM(COALESCE(hv.value, '''')) <> '''' THEN ''Subscribed'' ELSE ''Not subscribed'' END AS huntress, CASE WHEN LOWER(TRIM(COALESCE(tv.value, ''''))) IN (''true'', ''1'', ''yes'', ''on'', ''enabled'') THEN ''Subscribed'' ELSE ''Not subscribed'' END AS threatlocker FROM companies c LEFT JOIN company_variable_definitions hd ON hd.name = ''HUNTRESS_SLUG'' LEFT JOIN company_variable_values hv ON hv.variable_id = hd.id AND hv.company_id = c.id LEFT JOIN company_variable_definitions td ON td.name = ''THREATLOCKER_ENABLED'' LEFT JOIN company_variable_values tv ON tv.variable_id = td.id AND tv.company_id = c.id WHERE COALESCE(c.archived, 0) = 0 ORDER BY c.name', 1),
('company-variables-huntress-subscribed-companies', 'Company Variables: Companies Subscribed to Huntress', 'Active companies whose HUNTRESS_SLUG company variable is set. Use .count on a statistic tile for the number of subscribed companies.', 'Company Variables',
'SELECT c.id, c.name AS company, v.value AS huntress_slug FROM companies c INNER JOIN company_variable_definitions d ON d.name = ''HUNTRESS_SLUG'' INNER JOIN company_variable_values v ON v.variable_id = d.id AND v.company_id = c.id WHERE COALESCE(c.archived, 0) = 0 AND TRIM(v.value) <> '''' ORDER BY c.name', 1),
('company-variables-huntress-not-subscribed-companies', 'Company Variables: Companies Not Subscribed to Huntress', 'Active companies with no HUNTRESS_SLUG company variable value. Use with a Status text tile set to "the report returns any rows" to flag coverage gaps.', 'Company Variables',
'SELECT c.id, c.name AS company FROM companies c LEFT JOIN company_variable_definitions d ON d.name = ''HUNTRESS_SLUG'' LEFT JOIN company_variable_values v ON v.variable_id = d.id AND v.company_id = c.id WHERE COALESCE(c.archived, 0) = 0 AND TRIM(COALESCE(v.value, '''')) = '''' ORDER BY c.name', 1);
