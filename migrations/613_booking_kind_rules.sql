-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 613: rules customers book by, on each booking kind.
--
-- A kind can be offered on the customer booking page with a list of lengths
-- (minutes, JSON) and a default, a default labour type for billing, and
-- whether the customer must give a phone number or an address when we hold
-- none. Phone calls and onsite visits start out bookable.

ALTER TABLE booking_kinds ADD COLUMN IF NOT EXISTS customer_bookable TINYINT(1) NOT NULL DEFAULT 0;
ALTER TABLE booking_kinds ADD COLUMN IF NOT EXISTS duration_options VARCHAR(255) NULL;
ALTER TABLE booking_kinds ADD COLUMN IF NOT EXISTS default_duration_minutes INT NULL;
ALTER TABLE booking_kinds ADD COLUMN IF NOT EXISTS default_labour_type_id INT NULL;
ALTER TABLE booking_kinds ADD COLUMN IF NOT EXISTS requires_phone TINYINT(1) NOT NULL DEFAULT 0;
ALTER TABLE booking_kinds ADD COLUMN IF NOT EXISTS requires_address TINYINT(1) NOT NULL DEFAULT 0;

UPDATE booking_kinds SET customer_bookable = 1, duration_options = '[5, 15, 30, 60]', default_duration_minutes = 15, requires_phone = 1 WHERE kind_key = 'phone' AND duration_options IS NULL;
UPDATE booking_kinds SET customer_bookable = 1, duration_options = '[60, 120, 240, 480]', default_duration_minutes = 60, requires_address = 1 WHERE kind_key = 'onsite' AND duration_options IS NULL;
