-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 606: custom billing contact email addresses.
--
-- Billing contacts were limited to company staff. Customers often want
-- invoices and billing notices sent to an address that is not a staff member
-- (accounts@, an external bookkeeper), so each company can now also hold
-- free-form billing email addresses with an optional display name.

CREATE TABLE IF NOT EXISTS billing_contact_emails (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_id INT NOT NULL,
    email VARCHAR(255) NOT NULL,
    name VARCHAR(255) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_billing_contact_emails_company_email (company_id, email),
    CONSTRAINT fk_billing_contact_emails_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
