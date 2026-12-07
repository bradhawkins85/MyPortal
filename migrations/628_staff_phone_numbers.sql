-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Labelled staff phone numbers (desk, direct line, home) kept alongside the
-- staff member's single mobile number in staff.mobile_phone.
CREATE TABLE IF NOT EXISTS staff_phone_numbers (
  id INT AUTO_INCREMENT PRIMARY KEY,
  staff_id INT NOT NULL,
  label VARCHAR(100) NOT NULL,
  phone VARCHAR(50) NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  CONSTRAINT fk_staff_phone_numbers_staff FOREIGN KEY (staff_id) REFERENCES staff(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
