-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 647: "Run Script" steps for staff onboarding/offboarding workflows.
--
-- A Run Script step queues an RMM script on one device and pauses the
-- workflow until the run finishes with a success exit code. Each step's wait
-- is tracked here (one row per execution and step): the current RMM run, the
-- attempt count, when to run the script again for an unexpected exit code,
-- and when to give up. status is 'waiting', 'succeeded', 'failed' or
-- 'cancelled'.
--
-- step_name on external checkpoints names the Pause For Webhook step a
-- checkpoint belongs to. Checkpoints for webhook steps that follow a Run
-- Script step are created while the script runs, so a webhook the script
-- calls itself is recorded and held until the script has finished.

CREATE TABLE IF NOT EXISTS staff_workflow_script_runs (
  id INT AUTO_INCREMENT PRIMARY KEY,
  execution_id INT NOT NULL,
  company_id INT NOT NULL,
  staff_id INT NOT NULL,
  step_name VARCHAR(255) NOT NULL,
  script_id INT NULL,
  asset_id INT NULL,
  run_id INT NULL,
  attempts INT NOT NULL DEFAULT 0,
  status VARCHAR(32) NOT NULL DEFAULT 'waiting',
  exit_code INT NULL,
  error_message TEXT NULL,
  next_attempt_at DATETIME NULL,
  deadline_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  completed_at DATETIME NULL,
  CONSTRAINT fk_staff_workflow_script_runs_execution
    FOREIGN KEY (execution_id) REFERENCES staff_onboarding_workflow_executions(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_staff_workflow_script_runs_step
  ON staff_workflow_script_runs (execution_id, step_name);
CREATE INDEX IF NOT EXISTS idx_staff_workflow_script_runs_status
  ON staff_workflow_script_runs (status);
CREATE INDEX IF NOT EXISTS idx_staff_workflow_script_runs_run
  ON staff_workflow_script_runs (run_id);

ALTER TABLE staff_onboarding_external_checkpoints
  ADD COLUMN IF NOT EXISTS step_name VARCHAR(255) NULL;
