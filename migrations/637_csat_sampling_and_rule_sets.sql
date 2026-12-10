-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 637: choose which resolved tickets get a satisfaction survey.
--
-- csat_settings.send_percentage surveys only that share of eligible tickets
-- (100 keeps the old behaviour of surveying every ticket). csat_rule_sets
-- narrows the eligible tickets: when any enabled rule set exists, a ticket is
-- surveyed only if it matches one of them. Each rule set holds its conditions
-- as a ticket automation filter (JSON) and may override the send percentage.
-- csat_rule_set_id records which rule set selected a surveyed ticket.

ALTER TABLE csat_settings ADD COLUMN IF NOT EXISTS send_percentage TINYINT NOT NULL DEFAULT 100;

CREATE TABLE IF NOT EXISTS csat_rule_sets (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    description VARCHAR(255) NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    position INT NOT NULL DEFAULT 0,
    conditions TEXT NOT NULL,
    send_percentage TINYINT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE ticket_csat_surveys ADD COLUMN IF NOT EXISTS csat_rule_set_id INT NULL;
