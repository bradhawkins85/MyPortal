-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 596: top-ups for prepaid block agreements.
--
-- Buying more hours for a prepaid block adds a top-up instead of a new
-- agreement: its hours join the block's allowance and its fee joins the
-- block's fee, so the balance, drawdown and alerts carry on as one block.

CREATE TABLE IF NOT EXISTS service_agreement_topups (
    id INT AUTO_INCREMENT PRIMARY KEY,
    agreement_id INT NOT NULL,
    hours DECIMAL(10,2) NOT NULL,
    fee_amount DECIMAL(12,2) NULL,
    note VARCHAR(255) NULL,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_service_agreement_topups_agreement FOREIGN KEY (agreement_id) REFERENCES service_agreements(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_service_agreement_topups_agreement ON service_agreement_topups (agreement_id);
