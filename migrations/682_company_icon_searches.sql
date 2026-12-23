-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 682: icons MyPortal finds on a company's own website. source_host is
-- the website a found icon came from (NULL for uploaded images). Each company's
-- last search is kept so sites are not asked again every night; removed stops
-- further searches once someone removes the company's icon.

ALTER TABLE company_logos
    ADD COLUMN IF NOT EXISTS source_host VARCHAR(255) NULL;

CREATE TABLE IF NOT EXISTS company_icon_searches (
  company_id INT NOT NULL PRIMARY KEY,
  domains_hash CHAR(64) NULL,
  searched_at DATETIME NULL,
  removed TINYINT(1) NOT NULL DEFAULT 0,
  CONSTRAINT fk_company_icon_searches_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
