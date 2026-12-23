-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- What each AI model costs, and the monthly AI budget with its alerts.
CREATE TABLE IF NOT EXISTS llm_model_prices (
    id INT AUTO_INCREMENT PRIMARY KEY,
    model VARCHAR(255) NOT NULL,
    input_per_million DECIMAL(12,4) NOT NULL DEFAULT 0,
    output_per_million DECIMAL(12,4) NOT NULL DEFAULT 0,
    updated_by INT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_llm_model_prices_model UNIQUE (model)
);

CREATE TABLE IF NOT EXISTS llm_budget (
    id INT PRIMARY KEY,
    monthly_limit DECIMAL(12,2) NULL,
    currency VARCHAR(3) NOT NULL DEFAULT 'USD',
    alert_percent INT NOT NULL DEFAULT 80,
    pause_background TINYINT(1) NOT NULL DEFAULT 0,
    alerted_month VARCHAR(7) NULL,
    alerted_percent INT NOT NULL DEFAULT 0,
    updated_by INT NULL,
    updated_at DATETIME NOT NULL
);
