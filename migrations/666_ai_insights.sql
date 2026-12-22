-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Reports the AI wrote from MyPortal's records, with the records each finding
-- came from and the figures MyPortal worked out itself.
CREATE TABLE IF NOT EXISTS ai_insights (
    id INT AUTO_INCREMENT PRIMARY KEY,
    report_key VARCHAR(48) NOT NULL,
    subject_id INT NULL,
    company_id INT NULL,
    for_user_id INT NULL,
    title VARCHAR(255) NOT NULL,
    request_text TEXT NULL,
    status VARCHAR(12) NOT NULL,
    content_json LONGTEXT NULL,
    error VARCHAR(255) NULL,
    model VARCHAR(191) NULL,
    created_by INT NULL,
    created_at DATETIME NOT NULL,
    finished_at DATETIME NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_insights_report ON ai_insights (report_key, subject_id, created_at);
CREATE INDEX IF NOT EXISTS idx_ai_insights_created ON ai_insights (created_at);
