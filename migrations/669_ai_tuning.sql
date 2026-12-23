-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Every version of the extra instructions an administrator gave an AI
-- function, and trials that answer some real requests a second time with
-- another model or other instructions so the two answers can be compared.
CREATE TABLE IF NOT EXISTS ai_instruction_versions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    feature VARCHAR(64) NOT NULL,
    version INT NOT NULL,
    body TEXT NOT NULL,
    note VARCHAR(200) NULL,
    created_by INT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_ai_instruction_versions UNIQUE (feature, version)
);

CREATE TABLE IF NOT EXISTS ai_trials (
    id INT AUTO_INCREMENT PRIMARY KEY,
    feature VARCHAR(64) NOT NULL,
    use_fallback TINYINT(1) NOT NULL DEFAULT 0,
    model VARCHAR(160) NULL,
    instructions TEXT NULL,
    sample_percent INT NOT NULL,
    sample_limit INT NOT NULL,
    keep_requests TINYINT(1) NOT NULL DEFAULT 0,
    status VARCHAR(20) NOT NULL DEFAULT 'running',
    created_by INT NULL,
    created_at DATETIME NOT NULL,
    ended_at DATETIME NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_trials_status ON ai_trials (status);

CREATE TABLE IF NOT EXISTS ai_trial_samples (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trial_id INT NOT NULL,
    request_text MEDIUMTEXT NULL,
    current_model VARCHAR(160) NULL,
    current_text MEDIUMTEXT NULL,
    current_ms INT NULL,
    trial_model VARCHAR(160) NULL,
    trial_text MEDIUMTEXT NULL,
    trial_ms INT NULL,
    trial_ok TINYINT(1) NOT NULL DEFAULT 0,
    trial_first TINYINT(1) NOT NULL DEFAULT 0,
    verdict VARCHAR(10) NULL,
    reviewed_by INT NULL,
    created_at DATETIME NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_trial_samples_trial ON ai_trial_samples (trial_id, verdict);
