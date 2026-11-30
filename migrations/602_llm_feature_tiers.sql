-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 602: per-feature AI model tier overrides.
--
-- Each MyPortal AI function (llm_usage feature key) runs on the "fast",
-- "standard" or "reasoning" model tier. Built-in defaults live in code; a row
-- here records a super admin's choice from Administration > LLM Usage.

CREATE TABLE IF NOT EXISTS llm_feature_tiers (
    feature VARCHAR(191) NOT NULL PRIMARY KEY,
    tier VARCHAR(16) NOT NULL,
    updated_by INT NULL,
    updated_at DATETIME NOT NULL
);
