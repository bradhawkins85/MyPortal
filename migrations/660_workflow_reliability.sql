-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 660: reliable staff workflows and event automations.
--
-- * run_token names the worker running an execution, so two workers can never
--   run the same one, and heartbeat_at is refreshed while it does, so a run cut
--   off by a restart can be told apart from one still in progress and picked up.
--   Both stay empty on runs from before this migration: those are never resumed
--   automatically.
-- * request_batch groups the workflows queued by one on/offboarding request, so
--   the staff member is only marked finished once all of them have finished.
-- * staff_workflow_secret_values keeps passwords made by a step, encrypted,
--   while a workflow waits, so later steps can still use them.
-- * approval_escalated_at records that an unanswered approval raised a ticket.

ALTER TABLE staff_onboarding_workflow_executions ADD COLUMN IF NOT EXISTS heartbeat_at DATETIME NULL;
ALTER TABLE staff_onboarding_workflow_executions ADD COLUMN IF NOT EXISTS run_token VARCHAR(36) NULL;
ALTER TABLE staff_onboarding_workflow_executions ADD COLUMN IF NOT EXISTS request_batch VARCHAR(36) NULL;
CREATE INDEX IF NOT EXISTS idx_staff_workflow_executions_heartbeat
  ON staff_onboarding_workflow_executions (state, heartbeat_at);
CREATE INDEX IF NOT EXISTS idx_staff_workflow_executions_batch
  ON staff_onboarding_workflow_executions (staff_id, request_batch);

CREATE TABLE IF NOT EXISTS staff_workflow_secret_values (
  id INT AUTO_INCREMENT PRIMARY KEY,
  execution_id INT NOT NULL,
  name VARCHAR(255) NOT NULL,
  value_encrypted MEDIUMTEXT NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT fk_staff_workflow_secret_values_execution
    FOREIGN KEY (execution_id) REFERENCES staff_onboarding_workflow_executions(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE UNIQUE INDEX IF NOT EXISTS uq_staff_workflow_secret_values_name
  ON staff_workflow_secret_values (execution_id, name);

ALTER TABLE staff ADD COLUMN IF NOT EXISTS approval_escalated_at DATETIME NULL;
ALTER TABLE staff_requests ADD COLUMN IF NOT EXISTS approval_escalated_at DATETIME NULL;

ALTER TABLE automation_deferred_runs ADD COLUMN IF NOT EXISTS heartbeat_at DATETIME NULL;
