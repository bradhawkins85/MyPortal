-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 603: AI triage suggestions for new tickets.
--
-- When a ticket arrives, one AI call suggests its category, priority, a likely
-- duplicate and questions for missing details; MyPortal adds a suggested
-- assignee from who resolved similar tickets. Nothing changes on the ticket
-- until a technician applies the suggestions (status applied) or dismisses
-- them (status dismissed). One row per ticket.

CREATE TABLE IF NOT EXISTS ticket_triage_suggestions (
    ticket_id INT NOT NULL PRIMARY KEY,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    category VARCHAR(255) NULL,
    priority VARCHAR(32) NULL,
    duplicate_of INT NULL,
    assignee_user_id INT NULL,
    assignee_reason VARCHAR(255) NULL,
    missing_info_json TEXT NULL,
    model VARCHAR(191) NULL,
    error VARCHAR(255) NULL,
    created_at DATETIME NOT NULL,
    decided_at DATETIME NULL,
    decided_by INT NULL
);
