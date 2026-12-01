-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 605: customer sentiment for the at-risk tickets queue.
--
-- The AI reads a ticket's latest customer reply and records how the customer
-- sounds (calm, concerned, frustrated or angry) with a short reason. reply_id
-- is the reply that was read, so the sentiment is only re-checked when the
-- customer writes again. One row per ticket.

CREATE TABLE IF NOT EXISTS ticket_sentiment (
    ticket_id INT NOT NULL PRIMARY KEY,
    reply_id INT NOT NULL,
    sentiment VARCHAR(16) NOT NULL,
    reason VARCHAR(255) NULL,
    created_at DATETIME NOT NULL
);
