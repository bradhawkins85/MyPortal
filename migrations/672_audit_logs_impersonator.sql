-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Name the administrator behind actions taken while impersonating someone.
-- user_id stays the impersonated user; NULL means nobody was impersonating.
ALTER TABLE audit_logs
  ADD COLUMN IF NOT EXISTS impersonator_user_id INT NULL AFTER user_id;

CREATE INDEX IF NOT EXISTS idx_audit_logs_impersonator_created_at
  ON audit_logs(impersonator_user_id, created_at);
