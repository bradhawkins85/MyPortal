-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 707: the apps in each Microsoft 365 tenant, the list of apps to
-- raise a ticket about wherever they are found, and reports to find apps by
-- name or ID. Times are UTC.

-- A company without a row opens a ticket for each new app.
CREATE TABLE IF NOT EXISTS m365_app_settings (
  company_id INT NOT NULL PRIMARY KEY,
  new_apps VARCHAR(16) NOT NULL DEFAULT 'ticket',
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_m365_app_settings_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- read_at is empty until the tenant's apps have been read once.
CREATE TABLE IF NOT EXISTS m365_app_checks (
  company_id INT NOT NULL PRIMARY KEY,
  tenant_id VARCHAR(255) NULL,
  state VARCHAR(16) NOT NULL,
  checked_at DATETIME NOT NULL,
  read_at DATETIME NULL,
  CONSTRAINT fk_m365_app_checks_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- One row per enterprise application. app_id is the same in every tenant, and
-- object_id is the app's own ID in this one. reported_at is empty until a new
-- app has been reported. already_there marks what the first check found.
CREATE TABLE IF NOT EXISTS m365_apps (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  object_id VARCHAR(64) NOT NULL,
  app_id VARCHAR(64) NOT NULL,
  name VARCHAR(255) NOT NULL,
  publisher VARCHAR(255) NULL,
  origin VARCHAR(24) NOT NULL,
  enabled TINYINT(1) NOT NULL DEFAULT 1,
  microsoft_disabled TINYINT(1) NOT NULL DEFAULT 0,
  already_there TINYINT(1) NOT NULL DEFAULT 0,
  first_seen_at DATETIME NOT NULL,
  removed_at DATETIME NULL,
  reported_at DATETIME NULL,
  ticket_id INT NULL,
  CONSTRAINT fk_m365_apps_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_apps_object ON m365_apps (company_id, object_id);
CREATE INDEX IF NOT EXISTS ix_m365_apps_app_id ON m365_apps (app_id);
CREATE INDEX IF NOT EXISTS ix_m365_apps_name ON m365_apps (name);

-- Applies to every company. match_type is app_id, name or contains.
CREATE TABLE IF NOT EXISTS m365_app_alert_list (
  id INT AUTO_INCREMENT PRIMARY KEY,
  match_type VARCHAR(16) NOT NULL,
  match_value VARCHAR(255) NOT NULL,
  reason VARCHAR(500) NULL,
  created_by INT NULL,
  created_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_app_alert_list_match ON m365_app_alert_list (match_type, match_value);

-- Which active apps have been reported for which alert list entry. A row goes
-- when the app does, so an app that comes back is reported again. ticket_id is
-- empty while a ticket still has to be opened.
CREATE TABLE IF NOT EXISTS m365_app_alerts (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  entry_id INT NOT NULL,
  app_row_id INT NOT NULL,
  ticket_id INT NULL,
  alerted_at DATETIME NOT NULL,
  CONSTRAINT fk_m365_app_alerts_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_m365_app_alerts_entry FOREIGN KEY (entry_id) REFERENCES m365_app_alert_list(id) ON DELETE CASCADE,
  CONSTRAINT fk_m365_app_alerts_app FOREIGN KEY (app_row_id) REFERENCES m365_apps(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_app_alerts_app ON m365_app_alerts (entry_id, app_row_id);

INSERT IGNORE INTO reporting_queries (slug, name, description, category, sql_query, is_system)
VALUES
('m365-apps-all', 'Microsoft 365 Apps: All Apps', 'Every app in the Microsoft 365 tenant of every company, with its app ID, publisher, status and when MyPortal first saw it. Apps made by Microsoft come last.', 'Microsoft 365',
'SELECT c.name AS company, a.name AS app, a.app_id, a.object_id, a.publisher, CASE a.origin WHEN ''microsoft'' THEN ''Microsoft'' WHEN ''own'' THEN ''This company'' WHEN ''managed_identity'' THEN ''Azure resource'' WHEN ''external'' THEN ''Another organisation'' ELSE ''Unknown'' END AS added_from, CASE WHEN a.microsoft_disabled = 1 THEN ''Disabled by Microsoft'' WHEN a.enabled = 0 THEN ''Sign-in off'' ELSE ''Active'' END AS app_status, a.first_seen_at, CASE WHEN a.already_there = 1 THEN ''Yes'' ELSE ''No'' END AS there_at_first_check FROM m365_apps a INNER JOIN companies c ON c.id = a.company_id WHERE (c.archived = 0 OR c.archived IS NULL) AND a.removed_at IS NULL ORDER BY CASE WHEN a.origin = ''microsoft'' THEN 1 ELSE 0 END, c.name, a.name, a.id', 1),
('m365-apps-all-company-scoped', 'Microsoft 365 Apps: All Apps (Company Scoped)', 'Every app in the Microsoft 365 tenant of the company the report is run for, with its app ID, publisher, status and when MyPortal first saw it. Apps made by Microsoft come last.', 'Microsoft 365',
'SELECT c.name AS company, a.name AS app, a.app_id, a.object_id, a.publisher, CASE a.origin WHEN ''microsoft'' THEN ''Microsoft'' WHEN ''own'' THEN ''This company'' WHEN ''managed_identity'' THEN ''Azure resource'' WHEN ''external'' THEN ''Another organisation'' ELSE ''Unknown'' END AS added_from, CASE WHEN a.microsoft_disabled = 1 THEN ''Disabled by Microsoft'' WHEN a.enabled = 0 THEN ''Sign-in off'' ELSE ''Active'' END AS app_status, a.first_seen_at, CASE WHEN a.already_there = 1 THEN ''Yes'' ELSE ''No'' END AS there_at_first_check FROM m365_apps a INNER JOIN companies c ON c.id = a.company_id WHERE a.company_id = {{current.company}} AND a.removed_at IS NULL ORDER BY CASE WHEN a.origin = ''microsoft'' THEN 1 ELSE 0 END, c.name, a.name, a.id', 1),
('m365-apps-by-name', 'Microsoft 365 Apps: Find by Name', 'Apps with a matching name in the Microsoft 365 tenant of every company. Clone and replace "app name" in the filter with the name, or part of it.', 'Microsoft 365',
'SELECT c.name AS company, a.name AS app, a.app_id, a.object_id, a.publisher, CASE a.origin WHEN ''microsoft'' THEN ''Microsoft'' WHEN ''own'' THEN ''This company'' WHEN ''managed_identity'' THEN ''Azure resource'' WHEN ''external'' THEN ''Another organisation'' ELSE ''Unknown'' END AS added_from, CASE WHEN a.microsoft_disabled = 1 THEN ''Disabled by Microsoft'' WHEN a.enabled = 0 THEN ''Sign-in off'' ELSE ''Active'' END AS app_status, a.first_seen_at, CASE WHEN a.already_there = 1 THEN ''Yes'' ELSE ''No'' END AS there_at_first_check FROM m365_apps a INNER JOIN companies c ON c.id = a.company_id WHERE (c.archived = 0 OR c.archived IS NULL) AND a.removed_at IS NULL AND LOWER(a.name) LIKE LOWER(''%app name%'') ORDER BY CASE WHEN a.origin = ''microsoft'' THEN 1 ELSE 0 END, c.name, a.name, a.id', 1),
('m365-apps-by-name-company-scoped', 'Microsoft 365 Apps: Find by Name (Company Scoped)', 'Apps with a matching name in the Microsoft 365 tenant of the company the report is run for. Clone and replace "app name" in the filter with the name, or part of it.', 'Microsoft 365',
'SELECT c.name AS company, a.name AS app, a.app_id, a.object_id, a.publisher, CASE a.origin WHEN ''microsoft'' THEN ''Microsoft'' WHEN ''own'' THEN ''This company'' WHEN ''managed_identity'' THEN ''Azure resource'' WHEN ''external'' THEN ''Another organisation'' ELSE ''Unknown'' END AS added_from, CASE WHEN a.microsoft_disabled = 1 THEN ''Disabled by Microsoft'' WHEN a.enabled = 0 THEN ''Sign-in off'' ELSE ''Active'' END AS app_status, a.first_seen_at, CASE WHEN a.already_there = 1 THEN ''Yes'' ELSE ''No'' END AS there_at_first_check FROM m365_apps a INNER JOIN companies c ON c.id = a.company_id WHERE a.company_id = {{current.company}} AND a.removed_at IS NULL AND LOWER(a.name) LIKE LOWER(''%app name%'') ORDER BY CASE WHEN a.origin = ''microsoft'' THEN 1 ELSE 0 END, c.name, a.name, a.id', 1),
('m365-apps-by-id', 'Microsoft 365 Apps: Find by App ID', 'Apps with a matching app ID or object ID in the Microsoft 365 tenant of every company. Clone and replace the zeros in the filter with the ID. An app ID, also called a client ID, is the same in every tenant.', 'Microsoft 365',
'SELECT c.name AS company, a.name AS app, a.app_id, a.object_id, a.publisher, CASE a.origin WHEN ''microsoft'' THEN ''Microsoft'' WHEN ''own'' THEN ''This company'' WHEN ''managed_identity'' THEN ''Azure resource'' WHEN ''external'' THEN ''Another organisation'' ELSE ''Unknown'' END AS added_from, CASE WHEN a.microsoft_disabled = 1 THEN ''Disabled by Microsoft'' WHEN a.enabled = 0 THEN ''Sign-in off'' ELSE ''Active'' END AS app_status, a.first_seen_at, CASE WHEN a.already_there = 1 THEN ''Yes'' ELSE ''No'' END AS there_at_first_check FROM m365_apps a INNER JOIN companies c ON c.id = a.company_id WHERE (c.archived = 0 OR c.archived IS NULL) AND a.removed_at IS NULL AND ''00000000-0000-0000-0000-000000000000'' IN (a.app_id, a.object_id) ORDER BY CASE WHEN a.origin = ''microsoft'' THEN 1 ELSE 0 END, c.name, a.name, a.id', 1),
('m365-apps-by-id-company-scoped', 'Microsoft 365 Apps: Find by App ID (Company Scoped)', 'Apps with a matching app ID or object ID in the Microsoft 365 tenant of the company the report is run for. Clone and replace the zeros in the filter with the ID. An app ID, also called a client ID, is the same in every tenant.', 'Microsoft 365',
'SELECT c.name AS company, a.name AS app, a.app_id, a.object_id, a.publisher, CASE a.origin WHEN ''microsoft'' THEN ''Microsoft'' WHEN ''own'' THEN ''This company'' WHEN ''managed_identity'' THEN ''Azure resource'' WHEN ''external'' THEN ''Another organisation'' ELSE ''Unknown'' END AS added_from, CASE WHEN a.microsoft_disabled = 1 THEN ''Disabled by Microsoft'' WHEN a.enabled = 0 THEN ''Sign-in off'' ELSE ''Active'' END AS app_status, a.first_seen_at, CASE WHEN a.already_there = 1 THEN ''Yes'' ELSE ''No'' END AS there_at_first_check FROM m365_apps a INNER JOIN companies c ON c.id = a.company_id WHERE a.company_id = {{current.company}} AND a.removed_at IS NULL AND ''00000000-0000-0000-0000-000000000000'' IN (a.app_id, a.object_id) ORDER BY CASE WHEN a.origin = ''microsoft'' THEN 1 ELSE 0 END, c.name, a.name, a.id', 1);
