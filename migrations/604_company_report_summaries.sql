-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 604: AI executive summaries for the company overview report.
--
-- A report designer can ask the AI to write a plain-English summary, a few
-- highlights and recommendations from the company's current report. The latest
-- summary is shown above the report and in its PDF until it is rewritten or
-- removed. One row per company.

CREATE TABLE IF NOT EXISTS company_report_summaries (
    company_id INT NOT NULL PRIMARY KEY,
    summary TEXT NOT NULL,
    highlights_json TEXT NULL,
    recommendations_json TEXT NULL,
    model VARCHAR(191) NULL,
    created_by INT NULL,
    created_at DATETIME NOT NULL
);
