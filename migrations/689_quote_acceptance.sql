-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Quotes keep the price each line was quoted at, and record the customer's answer.
-- unit_price stays NULL for lines saved by the previous release during an upgrade;
-- those are locked at the shop price the first time the quote's link is opened.
ALTER TABLE shop_quotes
  ADD COLUMN IF NOT EXISTS unit_price DECIMAL(10,2) NULL DEFAULT NULL;

-- One answer per quote. A declined quote can still be accepted; an accepted one is final.
CREATE TABLE IF NOT EXISTS shop_quote_responses (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  quote_number VARCHAR(20) NOT NULL,
  response VARCHAR(16) NOT NULL,
  name VARCHAR(255) NULL,
  email VARCHAR(255) NULL,
  staff_id INT NULL,
  user_id INT NULL,
  po_number VARCHAR(100) NULL,
  reason TEXT NULL,
  total DECIMAL(12,2) NULL,
  ip_address VARCHAR(64) NULL,
  order_number VARCHAR(32) NULL,
  responded_at DATETIME NOT NULL,
  UNIQUE KEY uq_shop_quote_responses_quote (company_id, quote_number),
  CONSTRAINT fk_shop_quote_responses_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Emailed codes, with the details being confirmed. Only a keyed hash of the code is kept.
CREATE TABLE IF NOT EXISTS shop_quote_codes (
  id INT AUTO_INCREMENT PRIMARY KEY,
  reference VARCHAR(64) NOT NULL,
  company_id INT NOT NULL,
  quote_number VARCHAR(20) NOT NULL,
  code_hash CHAR(64) NOT NULL,
  eligible TINYINT(1) NOT NULL DEFAULT 0,
  name VARCHAR(255) NOT NULL,
  email VARCHAR(255) NOT NULL,
  staff_id INT NULL,
  user_id INT NULL,
  po_number VARCHAR(100) NULL,
  shipping_json TEXT NOT NULL,
  total DECIMAL(12,2) NOT NULL,
  attempts INT NOT NULL DEFAULT 0,
  created_at DATETIME NOT NULL,
  expires_at DATETIME NOT NULL,
  used_at DATETIME NULL,
  UNIQUE KEY uq_shop_quote_codes_reference (reference),
  KEY idx_shop_quote_codes_quote (company_id, quote_number, created_at),
  CONSTRAINT fk_shop_quote_codes_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
