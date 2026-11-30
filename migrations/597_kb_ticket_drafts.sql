-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 597: knowledge base drafts written from resolved tickets.
--
-- A technician can have the configured language model draft an unpublished
-- knowledge base article from a ticket's description and replies. This keeps
-- which ticket each draft came from, so the ticket links to it and a second
-- request opens the existing draft instead of writing another.

CREATE TABLE IF NOT EXISTS kb_ticket_drafts (
    id INT AUTO_INCREMENT PRIMARY KEY,
    ticket_id INT NOT NULL,
    article_id INT NOT NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_kb_ticket_drafts_ticket UNIQUE (ticket_id),
    CONSTRAINT fk_kb_ticket_drafts_ticket FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE,
    CONSTRAINT fk_kb_ticket_drafts_article FOREIGN KEY (article_id) REFERENCES knowledge_base_articles(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
