-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 601: record why each event-based automation did or did not run
-- for an event (queued, conditions not met with the failing condition,
-- duplicate skipped, held for business hours), so admins can see why a ticket
-- automation did not fire. Rows are pruned after 30 days.

CREATE TABLE IF NOT EXISTS automation_event_checks (
    id INT AUTO_INCREMENT PRIMARY KEY,
    checked_at DATETIME(6) NOT NULL,
    event_name VARCHAR(128) NOT NULL,
    ticket_id INT NULL,
    automation_id INT NULL,
    automation_name VARCHAR(255) NULL,
    outcome VARCHAR(32) NOT NULL,
    reason TEXT NULL,
    actor_type VARCHAR(32) NULL
);

CREATE INDEX IF NOT EXISTS idx_automation_event_checks_ticket ON automation_event_checks (ticket_id, checked_at);
CREATE INDEX IF NOT EXISTS idx_automation_event_checks_automation ON automation_event_checks (automation_id, checked_at);
CREATE INDEX IF NOT EXISTS idx_automation_event_checks_checked_at ON automation_event_checks (checked_at);
