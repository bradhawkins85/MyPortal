-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 595: on-call rotas and escalation policies for tickets.
--
-- A rota hands over between its members in order every shift_days days at
-- handover_time (local, in timezone), starting on starts_on; an override puts
-- someone else on call between two UTC times. An escalation policy chooses
-- tickets (company, priorities, optionally only those raised outside business
-- hours) and pages people in steps (steps_json) until a technician replies,
-- the ticket closes or someone acknowledges the page. on_call_pages tracks
-- each ticket's escalation so it is paged once per policy.

CREATE TABLE IF NOT EXISTS on_call_rotas (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    timezone VARCHAR(64) NOT NULL DEFAULT 'UTC',
    handover_time CHAR(5) NOT NULL DEFAULT '09:00',
    shift_days INT NOT NULL DEFAULT 7,
    starts_on DATE NOT NULL,
    member_ids_json TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS on_call_overrides (
    id INT AUTO_INCREMENT PRIMARY KEY,
    rota_id INT NOT NULL,
    user_id INT NOT NULL,
    starts_at DATETIME NOT NULL,
    ends_at DATETIME NOT NULL,
    reason VARCHAR(255) NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_on_call_overrides_rota FOREIGN KEY (rota_id) REFERENCES on_call_rotas(id) ON DELETE CASCADE,
    CONSTRAINT fk_on_call_overrides_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_on_call_overrides_rota ON on_call_overrides (rota_id, ends_at);

CREATE TABLE IF NOT EXISTS on_call_policies (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    rota_id INT NULL,
    company_id INT NULL,
    priorities VARCHAR(64) NULL,
    outside_hours_only TINYINT(1) NOT NULL DEFAULT 1,
    steps_json TEXT NOT NULL,
    is_enabled TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_on_call_policies_rota FOREIGN KEY (rota_id) REFERENCES on_call_rotas(id) ON DELETE SET NULL,
    CONSTRAINT fk_on_call_policies_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS on_call_pages (
    id INT AUTO_INCREMENT PRIMARY KEY,
    policy_id INT NOT NULL,
    ticket_id INT NOT NULL,
    step_index INT NOT NULL DEFAULT 0,
    started_at DATETIME NOT NULL,
    last_paged_at DATETIME NOT NULL,
    paged_user_ids TEXT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'open',
    acknowledged_at DATETIME NULL,
    acknowledged_by_user_id INT NULL,
    CONSTRAINT uq_on_call_pages_policy_ticket UNIQUE (policy_id, ticket_id),
    CONSTRAINT fk_on_call_pages_policy FOREIGN KEY (policy_id) REFERENCES on_call_policies(id) ON DELETE CASCADE,
    CONSTRAINT fk_on_call_pages_ticket FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_on_call_pages_status ON on_call_pages (status, last_paged_at);
