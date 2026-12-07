-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Labelled company phone numbers (sites, departments, after-hours lines) kept
-- alongside the company's single primary phone in companies.phone.
CREATE TABLE IF NOT EXISTS company_phone_numbers (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  label VARCHAR(100) NOT NULL,
  phone VARCHAR(50) NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  CONSTRAINT fk_company_phone_numbers_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
