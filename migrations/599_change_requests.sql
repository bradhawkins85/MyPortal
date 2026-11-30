-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 599: change requests.
--
-- A change request plans work on a company's systems: type (standard,
-- normal, emergency), risk, the planned window (UTC), affected devices
-- (asset_ids_json), impact and rollback plan. Submitting it raises (or uses)
-- a ticket and assigns the company's change approval; the approvers' decisions
-- move it to approved or rejected. Once approved it can hold RMM alerts with
-- maintenance windows (maintenance_window_ids_json) for the affected devices.

CREATE TABLE IF NOT EXISTS change_requests (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_id INT NOT NULL,
    ticket_id INT NULL,
    title VARCHAR(255) NOT NULL,
    description TEXT NULL,
    change_type VARCHAR(16) NOT NULL DEFAULT 'normal',
    risk VARCHAR(16) NOT NULL DEFAULT 'medium',
    impact TEXT NULL,
    rollback_plan TEXT NULL,
    planned_start DATETIME NULL,
    planned_end DATETIME NULL,
    asset_ids_json TEXT NULL,
    hold_alerts TINYINT(1) NOT NULL DEFAULT 1,
    status VARCHAR(24) NOT NULL DEFAULT 'draft',
    maintenance_window_ids_json TEXT NULL,
    outcome TEXT NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    completed_at DATETIME NULL,
    CONSTRAINT fk_change_requests_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
    CONSTRAINT fk_change_requests_ticket FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_change_requests_status ON change_requests (status, planned_start);
CREATE INDEX IF NOT EXISTS idx_change_requests_company ON change_requests (company_id, planned_start);
