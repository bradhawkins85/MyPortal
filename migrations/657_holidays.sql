-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 657: Holidays. Named periods (first and last closed day, inclusive)
-- when the provider is closed. Message templates can test them and they close
-- the global business-hours schedule for bookings.
CREATE TABLE IF NOT EXISTS holidays (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(150) NOT NULL,
    starts_on DATE NOT NULL,
    ends_on DATE NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_holidays_dates ON holidays (starts_on, ends_on);
