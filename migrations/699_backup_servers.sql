-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 699: backups held by a Proxmox Backup Server. Both the server and a virtual machine's own host name the
-- snapshot a backup made, which shows that they mean the same backup. Keys are SHA-256. Times are UTC.
ALTER TABLE backup_job_sources
  ADD COLUMN IF NOT EXISTS stored_on VARCHAR(255) NULL DEFAULT NULL;

-- Snapshots that a virtual machine's host reported lately.
CREATE TABLE IF NOT EXISTS backup_job_snapshots (
  backup_job_id INT NOT NULL,
  snapshot_key CHAR(64) NOT NULL,
  reported_at DATETIME NOT NULL,
  PRIMARY KEY (backup_job_id, snapshot_key),
  CONSTRAINT fk_backup_job_snapshots_job FOREIGN KEY (backup_job_id) REFERENCES backup_jobs(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- The backups on a server (agent_id) that already have a job, so they aren't added again. external_key is the
-- datastore, namespace and backup group. place is what the job's company is told.
CREATE TABLE IF NOT EXISTS backup_server_links (
  agent_id INT NOT NULL,
  external_key CHAR(64) NOT NULL,
  backup_job_id INT NOT NULL,
  place VARCHAR(255) NOT NULL,
  matched_at DATETIME NOT NULL,
  PRIMARY KEY (agent_id, external_key),
  CONSTRAINT fk_backup_server_links_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE CASCADE,
  CONSTRAINT fk_backup_server_links_job FOREIGN KEY (backup_job_id) REFERENCES backup_jobs(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
