-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Which knowledge base draft was written from which phone call, so a call is
-- drafted once.
CREATE TABLE IF NOT EXISTS kb_call_drafts (
    recording_id INT NOT NULL PRIMARY KEY,
    article_id INT NOT NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
