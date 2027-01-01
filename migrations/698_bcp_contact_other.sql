-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- The Contacts & Claims page lets people choose "Other" and lists those
-- contacts on their own, but the column refused to store it.

ALTER TABLE bcp_contact
    MODIFY kind ENUM('Internal', 'External', 'Other') NOT NULL DEFAULT 'Internal';
