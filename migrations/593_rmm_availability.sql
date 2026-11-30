-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 593: RMM device availability for uptime reports.
--
-- Every five minutes the RMM automation tick adds the slot to each active
-- agent's day: observed_minutes always, online_minutes when the agent checked
-- in within the last five minutes. The single rmm_availability_sampler row
-- records the last slot sampled, so a slot is counted once even when several
-- instances run the tick. Days are UTC.

CREATE TABLE IF NOT EXISTS rmm_agent_availability (
    agent_id INT NOT NULL,
    day DATE NOT NULL,
    company_id INT NOT NULL,
    asset_id INT NULL,
    observed_minutes INT NOT NULL DEFAULT 0,
    online_minutes INT NOT NULL DEFAULT 0,
    PRIMARY KEY (agent_id, day),
    CONSTRAINT fk_rmm_agent_availability_agent FOREIGN KEY (agent_id) REFERENCES rmm_agents(id) ON DELETE CASCADE,
    CONSTRAINT fk_rmm_agent_availability_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_rmm_agent_availability_company_day ON rmm_agent_availability (company_id, day);

CREATE TABLE IF NOT EXISTS rmm_availability_sampler (
    id INT NOT NULL PRIMARY KEY,
    last_sampled_at DATETIME NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
