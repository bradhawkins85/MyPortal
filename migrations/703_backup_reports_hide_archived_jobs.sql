-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 703: leave archived backup jobs out of the built-in reports that don't already leave out jobs that are
-- turned off. Each update changes only the filter, and only once, so it is safe to run again.

UPDATE reporting_queries
SET sql_query = REPLACE(sql_query, 'WHERE bje.event_date >=', 'WHERE bj.archived_at IS NULL AND bje.event_date >=')
WHERE slug = 'backup-jobs-health-last-30-days' AND is_system = 1 AND sql_query NOT LIKE '%archived_at%';

UPDATE reporting_queries
SET sql_query = REPLACE(sql_query, 'WHERE bj.company_id =', 'WHERE bj.archived_at IS NULL AND bj.company_id =')
WHERE slug IN ('backup-jobs-health-last-30-days-company-scoped', 'report-backup-history')
  AND is_system = 1 AND sql_query NOT LIKE '%archived_at%';

UPDATE reporting_queries
SET sql_query = REPLACE(sql_query, 'FROM backup_jobs WHERE company_id =', 'FROM backup_jobs WHERE archived_at IS NULL AND company_id =')
WHERE slug = 'dashboard-backup-jobs' AND is_system = 1 AND sql_query NOT LIKE '%archived_at%';

UPDATE reporting_queries
SET sql_query = REPLACE(sql_query, 'WHERE j.company_id =', 'WHERE j.archived_at IS NULL AND j.company_id =')
WHERE slug = 'stat-strip-report-backups' AND is_system = 1 AND sql_query NOT LIKE '%archived_at%';

UPDATE reporting_queries
SET sql_query = REPLACE(sql_query, 'ON bj.id = br.backup_job_id ORDER BY', 'ON bj.id = br.backup_job_id WHERE bj.archived_at IS NULL ORDER BY')
WHERE slug = 'backup-register' AND is_system = 1 AND sql_query NOT LIKE '%archived_at%';

UPDATE reporting_queries
SET sql_query = REPLACE(sql_query, 'WHERE br.company_id =', 'WHERE bj.archived_at IS NULL AND br.company_id =')
WHERE slug = 'backup-register-company-scoped' AND is_system = 1 AND sql_query NOT LIKE '%archived_at%';
