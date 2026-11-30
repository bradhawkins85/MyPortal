-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 594: kiosk links for the RMM NOC wallboard.
--
-- A link opens the read-only wallboard on a screen without signing in. Only
-- the SHA-256 of its random token is stored; the token is shown once when the
-- link is made. company_id NULL shows every company. Revoked links stop
-- working straight away.

CREATE TABLE IF NOT EXISTS rmm_wallboard_links (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    company_id INT NULL,
    token_hash CHAR(64) NOT NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used_at DATETIME NULL,
    revoked_at DATETIME NULL,
    CONSTRAINT uq_rmm_wallboard_links_token UNIQUE (token_hash),
    CONSTRAINT fk_rmm_wallboard_links_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
