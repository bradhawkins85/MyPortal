-- phase: backfill
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Replaces 641, which failed on MySQL/MariaDB because staff.mobile_phone and
-- staff_phone_numbers.phone have different collations. Copies each staff
-- member's mobile number into staff_phone_numbers as a "Mobile" entry unless
-- the list already holds it. The numbers are compared as HEX() of their
-- digits-and-symbols text, which has no column collation, so the comparison
-- works whatever collation each table has, and on SQLite. Safe to run again.
INSERT INTO staff_phone_numbers (staff_id, label, phone)
SELECT s.id, 'Mobile', SUBSTR(TRIM(s.mobile_phone), 1, 50)
FROM staff s
WHERE s.mobile_phone IS NOT NULL
  AND TRIM(s.mobile_phone) <> ''
  AND NOT EXISTS (
    SELECT 1 FROM staff_phone_numbers p
    WHERE p.staff_id = s.id
      AND HEX(REPLACE(REPLACE(REPLACE(REPLACE(p.phone, ' ', ''), '-', ''), '(', ''), ')', ''))
        = HEX(REPLACE(REPLACE(REPLACE(REPLACE(TRIM(s.mobile_phone), ' ', ''), '-', ''), '(', ''), ')', ''))
  );
