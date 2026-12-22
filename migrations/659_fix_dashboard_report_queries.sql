-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Twelve built-in dashboard reports queried tables or columns that do not
-- exist, so their tiles only ever showed a database error. Point them at the
-- real tables. Each update matches the original broken query, so it is safe to
-- run again and never overwrites a query an administrator has changed.

UPDATE reporting_queries
SET sql_query = 'SELECT COALESCE(e.status, ''unknown'') AS X, COUNT(*) AS Y FROM backup_jobs j LEFT JOIN backup_job_events e ON e.backup_job_id = j.id AND e.event_date = CURRENT_DATE WHERE j.company_id = {{current.company}} AND j.is_active = 1 GROUP BY COALESCE(e.status, ''unknown'') ORDER BY Y DESC'
WHERE slug = 'dashboard-backup-jobs-by-status' AND is_system = 1
  AND sql_query = 'SELECT status AS X, COUNT(*) AS Y FROM backup_jobs WHERE company_id = {{current.company}} GROUP BY status';

UPDATE reporting_queries
SET sql_query = 'SELECT cr.id, cr.call_date FROM call_recordings cr WHERE cr.call_date >= CURRENT_DATE - INTERVAL 30 DAY AND (EXISTS (SELECT 1 FROM staff s WHERE s.company_id = {{current.company}} AND (s.id = cr.caller_staff_id OR s.id = cr.callee_staff_id)) OR EXISTS (SELECT 1 FROM tickets t WHERE t.id = cr.linked_ticket_id AND t.company_id = {{current.company}})) ORDER BY cr.call_date DESC'
WHERE slug = 'dashboard-calls-30-days' AND is_system = 1
  AND sql_query = 'SELECT id, created_at FROM calls WHERE company_id = {{current.company}} AND created_at >= CURRENT_DATE - INTERVAL 30 DAY';

UPDATE reporting_queries
SET sql_query = 'SELECT DATE(cr.call_date) AS X, COUNT(*) AS Y FROM call_recordings cr WHERE cr.call_date >= CURRENT_DATE - INTERVAL 30 DAY AND (EXISTS (SELECT 1 FROM staff s WHERE s.company_id = {{current.company}} AND (s.id = cr.caller_staff_id OR s.id = cr.callee_staff_id)) OR EXISTS (SELECT 1 FROM tickets t WHERE t.id = cr.linked_ticket_id AND t.company_id = {{current.company}})) GROUP BY DATE(cr.call_date) ORDER BY X'
WHERE slug = 'dashboard-calls-by-day' AND is_system = 1
  AND sql_query = 'SELECT DATE(created_at) AS X, COUNT(*) AS Y FROM calls WHERE company_id = {{current.company}} AND created_at >= CURRENT_DATE - INTERVAL 30 DAY GROUP BY DATE(created_at) ORDER BY X';

UPDATE reporting_queries
SET sql_query = 'SELECT a.status AS X, COUNT(*) AS Y FROM company_compliance_check_assignments a WHERE a.company_id = {{current.company}} AND a.archived = 0 GROUP BY a.status ORDER BY Y DESC'
WHERE slug = 'dashboard-compliance-by-status' AND is_system = 1
  AND sql_query = 'SELECT status AS X, COUNT(*) AS Y FROM compliance_checks WHERE company_id = {{current.company}} GROUP BY status';

UPDATE reporting_queries
SET sql_query = 'SELECT a.id, cc.title FROM company_compliance_check_assignments a JOIN compliance_checks cc ON cc.id = a.check_id WHERE a.company_id = {{current.company}} AND a.archived = 0 ORDER BY cc.title'
WHERE slug = 'dashboard-compliance-checks' AND is_system = 1
  AND sql_query = 'SELECT id, name FROM compliance_checks WHERE company_id = {{current.company}}';

UPDATE reporting_queries
SET sql_query = 'SELECT f.id, f.name FROM custom_forms f WHERE f.active = 1 AND (NOT EXISTS (SELECT 1 FROM custom_form_access a WHERE a.form_id = f.id) OR EXISTS (SELECT 1 FROM custom_form_access a JOIN user_companies uc ON uc.user_id = a.user_id WHERE a.form_id = f.id AND uc.company_id = {{current.company}})) ORDER BY f.name'
WHERE slug = 'dashboard-forms' AND is_system = 1
  AND sql_query = 'SELECT id, name FROM forms WHERE company_id = {{current.company}} OR company_id IS NULL';

UPDATE reporting_queries
SET sql_query = 'SELECT i.id, i.name FROM issue_company_statuses ics JOIN issue_definitions i ON i.id = ics.issue_id WHERE ics.company_id = {{current.company}} ORDER BY i.name'
WHERE slug = 'dashboard-issues' AND is_system = 1
  AND sql_query = 'SELECT id, title FROM issues WHERE company_id = {{current.company}}';

UPDATE reporting_queries
SET sql_query = 'SELECT ics.status AS X, COUNT(*) AS Y FROM issue_company_statuses ics WHERE ics.company_id = {{current.company}} GROUP BY ics.status ORDER BY Y DESC'
WHERE slug = 'dashboard-issues-by-status' AND is_system = 1
  AND sql_query = 'SELECT status AS X, COUNT(*) AS Y FROM issues WHERE company_id = {{current.company}} GROUP BY status';

UPDATE reporting_queries
SET sql_query = 'SELECT k.id, k.title FROM knowledge_base_articles k WHERE k.is_published = 1 AND (k.permission_scope = ''anonymous'' OR (k.permission_scope = ''company'' AND (NOT EXISTS (SELECT 1 FROM knowledge_base_article_companies kc WHERE kc.article_id = k.id AND kc.require_admin = 0) OR EXISTS (SELECT 1 FROM knowledge_base_article_companies kc WHERE kc.article_id = k.id AND kc.require_admin = 0 AND kc.company_id = {{current.company}})))) ORDER BY k.title'
WHERE slug = 'dashboard-knowledge-articles' AND is_system = 1
  AND sql_query = 'SELECT id, title FROM knowledge_base_articles WHERE company_id = {{current.company}}';

UPDATE reporting_queries
SET sql_query = 'SELECT q.quote_number, MAX(q.name) AS name, MAX(q.status) AS status FROM shop_quotes q WHERE q.company_id = {{current.company}} GROUP BY q.quote_number ORDER BY q.quote_number DESC'
WHERE slug = 'dashboard-quotes' AND is_system = 1
  AND sql_query = 'SELECT id, status FROM quotes WHERE company_id = {{current.company}}';

UPDATE reporting_queries
SET sql_query = 'SELECT q.status AS X, COUNT(DISTINCT q.quote_number) AS Y FROM shop_quotes q WHERE q.company_id = {{current.company}} GROUP BY q.status ORDER BY Y DESC'
WHERE slug = 'dashboard-quotes-by-status' AND is_system = 1
  AND sql_query = 'SELECT status AS X, COUNT(*) AS Y FROM quotes WHERE company_id = {{current.company}} GROUP BY status';

UPDATE reporting_queries
SET sql_query = 'SELECT s.id, COALESCE(p.name, s.external_name) AS name FROM subscriptions s LEFT JOIN shop_products p ON p.id = s.product_id WHERE s.customer_id = {{current.company}} ORDER BY name'
WHERE slug = 'dashboard-subscriptions' AND is_system = 1
  AND sql_query = 'SELECT id, name FROM subscriptions WHERE company_id = {{current.company}}';
