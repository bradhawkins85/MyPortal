-- phase: backfill
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Staff phone numbers are now one list with a primary number. Copy each staff
-- member's mobile number (staff.mobile_phone, which keeps mirroring the
-- primary number) into staff_phone_numbers as a "Mobile" entry, unless the
-- list already holds it. Safe to run again.
INSERT INTO staff_phone_numbers (staff_id, label, phone)
SELECT s.id, 'Mobile', SUBSTR(TRIM(s.mobile_phone), 1, 50)
FROM staff s
WHERE s.mobile_phone IS NOT NULL
  AND TRIM(s.mobile_phone) <> ''
  AND NOT EXISTS (
    SELECT 1 FROM staff_phone_numbers p
    WHERE p.staff_id = s.id
      AND REPLACE(REPLACE(REPLACE(REPLACE(p.phone, ' ', ''), '-', ''), '(', ''), ')', '')
        = REPLACE(REPLACE(REPLACE(REPLACE(TRIM(s.mobile_phone), ' ', ''), '-', ''), '(', ''), ')', '')
  );
