-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 640: a technician can link an unmatched Unifi Talk contact to an
-- ex-staff member (a disabled staff record). keep_as_ex_staff marks those links
-- so the contact sync keeps the contact in Talk, with "(Ex Staff)" after the
-- surname, instead of deleting it as it does when other staff are disabled.

ALTER TABLE unifi_talk_contact_links
    ADD COLUMN IF NOT EXISTS keep_as_ex_staff TINYINT(1) NOT NULL DEFAULT 0;
