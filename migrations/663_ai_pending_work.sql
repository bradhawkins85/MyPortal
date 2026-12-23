-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- AI work that is waiting to run, so a restart does not lose it.
CREATE TABLE IF NOT EXISTS ai_pending_work (
    id INT AUTO_INCREMENT PRIMARY KEY,
    kind VARCHAR(40) NOT NULL,
    ticket_id INT NOT NULL,
    due_at DATETIME NOT NULL,
    CONSTRAINT uq_ai_pending_work UNIQUE (kind, ticket_id)
);

CREATE INDEX IF NOT EXISTS idx_ai_pending_work_due ON ai_pending_work (due_at);
