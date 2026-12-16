-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 652: Remember which staff members are hidden from a company's
-- Office 365 org chart so the chart shows only the people who matter.
CREATE TABLE IF NOT EXISTS m365_org_chart_hidden_staff (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_id INT NOT NULL,
    staff_id INT NOT NULL,
    hidden_by INT NULL,
    hidden_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_m365_org_chart_hidden_staff UNIQUE (company_id, staff_id),
    FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE,
    FOREIGN KEY (staff_id) REFERENCES staff(id) ON DELETE CASCADE,
    FOREIGN KEY (hidden_by) REFERENCES users(id) ON DELETE SET NULL
);
