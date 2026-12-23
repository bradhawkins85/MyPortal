-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 681: a banner and an icon image for each company. The files live in
-- private_uploads/company-logos; content_hash identifies the stored image.
-- avatar_hash and avatar_filename on the Unifi Talk contact links record the
-- company icon last sent to a contact and the name Talk gave it, so a picture
-- set by hand in Talk (another name) is never replaced.

CREATE TABLE IF NOT EXISTS company_logos (
  id INT AUTO_INCREMENT PRIMARY KEY,
  company_id INT NOT NULL,
  kind VARCHAR(10) NOT NULL,
  storage_name VARCHAR(100) NOT NULL,
  width INT NOT NULL,
  height INT NOT NULL,
  size_bytes INT NOT NULL,
  content_hash CHAR(64) NOT NULL,
  uploaded_by INT NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CONSTRAINT uq_company_logos_company_kind UNIQUE (company_id, kind),
  CONSTRAINT fk_company_logos_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE unifi_talk_contact_links
    ADD COLUMN IF NOT EXISTS avatar_hash CHAR(64) NULL;

ALTER TABLE unifi_talk_contact_links
    ADD COLUMN IF NOT EXISTS avatar_filename VARCHAR(255) NULL;
