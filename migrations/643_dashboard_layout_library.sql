-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 643: Named dashboard layout library.
--
-- Admins and technicians build named dashboard layouts once, then assign them
-- to companies. A company's users see their assigned layout; companies with no
-- assignment see the layout flagged as the default. Assignments reference the
-- library layout, so editing a layout updates every company that uses it.

CREATE TABLE IF NOT EXISTS dashboard_layout_library (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(100) NOT NULL,
  description VARCHAR(255) NULL,
  layout_json JSON NOT NULL,
  is_default TINYINT(1) NOT NULL DEFAULT 0,
  created_by INT NULL,
  updated_by INT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS company_dashboard_assignments (
  company_id INT NOT NULL PRIMARY KEY,
  layout_id INT NOT NULL,
  assigned_by INT NULL,
  assigned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_dashboard_assignment_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
  CONSTRAINT fk_dashboard_assignment_layout FOREIGN KEY (layout_id) REFERENCES dashboard_layout_library(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

INSERT INTO dashboard_layout_library (name, description, layout_json, is_default)
SELECT 'Security posture',
       'Starter layout showing compliance and backup health with a quick way to raise a ticket.',
       '{"version":2,"title":"Security posture","panels":[{"id":"get-help","type":"link","title":"Need help?","label":"Create a ticket","url":"/tickets/new","x":0,"y":0,"w":4,"h":2},{"id":"compliance-checks","type":"stat","title":"Compliance checks","report":"dashboard-compliance-checks","detail_report":"","function":"count","compare_value":0,"less_colour":"#7c2d12","equal_colour":"#1e3a8a","greater_colour":"#14532d","x":4,"y":0,"w":4,"h":2},{"id":"backup-jobs","type":"stat","title":"Backup jobs","report":"dashboard-backup-jobs","detail_report":"","function":"count","compare_value":0,"less_colour":"#7c2d12","equal_colour":"#1e3a8a","greater_colour":"#14532d","x":8,"y":0,"w":4,"h":2},{"id":"compliance-by-status","type":"graph","title":"Compliance by status","report":"dashboard-compliance-by-status","chart":"doughnut","x":0,"y":2,"w":6,"h":4},{"id":"backups-by-status","type":"graph","title":"Backup jobs by status","report":"dashboard-backup-jobs-by-status","chart":"bar","x":6,"y":2,"w":6,"h":4}]}',
       0
WHERE NOT EXISTS (SELECT 1 FROM dashboard_layout_library WHERE name = 'Security posture');
