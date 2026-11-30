-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 598: service catalog request types (ticket templates).
--
-- A request type ("New starter", "New laptop") gives customers a structured
-- form (fields_json) instead of a blank ticket, and sets the new ticket's
-- category, priority and assignee, adds its checklist (tasks_json) and, when
-- requires_approval is on, assigns the company's change approval.

CREATE TABLE IF NOT EXISTS service_catalog_items (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    description TEXT NULL,
    category VARCHAR(100) NULL,
    priority VARCHAR(16) NOT NULL DEFAULT 'normal',
    assigned_user_id INT NULL,
    fields_json TEXT NULL,
    tasks_json TEXT NULL,
    requires_approval TINYINT(1) NOT NULL DEFAULT 0,
    is_enabled TINYINT(1) NOT NULL DEFAULT 1,
    sort_order INT NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_service_catalog_items_assigned FOREIGN KEY (assigned_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
