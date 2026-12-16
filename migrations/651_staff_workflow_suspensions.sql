-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 651: "Suspend Until" steps for staff onboarding/offboarding workflows.
--
-- A Suspend Until step pauses the workflow until a set time: after a delay
-- (so cloud services can process earlier changes), at the staff member's
-- offboarding or start date and time, or at a specific date and time. The
-- scheduler resumes the workflow once resume_at has passed. One row per
-- execution and step; status is 'waiting', 'resumed' or 'cancelled'.

CREATE TABLE IF NOT EXISTS staff_workflow_suspensions (
  id INT AUTO_INCREMENT PRIMARY KEY,
  execution_id INT NOT NULL,
  company_id INT NOT NULL,
  staff_id INT NOT NULL,
  step_name VARCHAR(255) NOT NULL,
  resume_at DATETIME NOT NULL,
  status VARCHAR(32) NOT NULL DEFAULT 'waiting',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resumed_at DATETIME NULL,
  CONSTRAINT fk_staff_workflow_suspensions_execution
    FOREIGN KEY (execution_id) REFERENCES staff_onboarding_workflow_executions(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_staff_workflow_suspensions_step
  ON staff_workflow_suspensions (execution_id, step_name);
CREATE INDEX IF NOT EXISTS idx_staff_workflow_suspensions_due
  ON staff_workflow_suspensions (status, resume_at);
