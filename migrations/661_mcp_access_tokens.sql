-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Personal access tokens for the MCP servers. Each one acts as its owner, so an
-- assistant sees only what that person may see. Only a keyed hash is stored.
CREATE TABLE IF NOT EXISTS mcp_access_tokens (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    name VARCHAR(100) NOT NULL,
    token_hash CHAR(64) NOT NULL,
    token_hint VARCHAR(16) NOT NULL,
    can_write TINYINT(1) NOT NULL DEFAULT 0,
    expires_at DATETIME NOT NULL,
    last_used_at DATETIME NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT uq_mcp_access_tokens_hash UNIQUE (token_hash),
    CONSTRAINT fk_mcp_access_tokens_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
