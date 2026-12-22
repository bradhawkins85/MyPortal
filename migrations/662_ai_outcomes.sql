-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- What happened to AI suggestions: used, changed or ignored. Holds no ticket
-- text and no names, so the AI Quality page can show whether AI helps.
CREATE TABLE IF NOT EXISTS ai_outcomes (
    id INT AUTO_INCREMENT PRIMARY KEY,
    feature VARCHAR(40) NOT NULL,
    item VARCHAR(40) NOT NULL DEFAULT '',
    outcome VARCHAR(20) NOT NULL,
    output_id INT NULL,
    created_at DATETIME NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_outcomes_created ON ai_outcomes (created_at, feature);
CREATE INDEX IF NOT EXISTS idx_ai_outcomes_output ON ai_outcomes (output_id);
