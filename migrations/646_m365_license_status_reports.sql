-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 646: sample reporting catalogue entries for the dashboard's Status
-- text tiles, built on the Microsoft 365 SKU part numbers synced into
-- licenses.platform. A SKU counts when the current company holds it with at
-- least one seat and it has no expiry date or has not yet expired.
-- One example checks a single SKU (SPB, Microsoft 365 Business Premium), one
-- accepts any of several SKUs (SPB or AAD_PREMIUM, Entra ID P1), and one lists
-- enabled staff with neither assigned so a tile can flag the gap. Copy a
-- report and change the part numbers in the IN (...) list to require others.
-- Idempotent via INSERT IGNORE on the unique slug.
INSERT IGNORE INTO reporting_queries (slug, name, description, category, sql_query, is_system)
VALUES
('m365-license-sku-spb-active', 'Microsoft 365 Licenses: Business Premium (SPB) Active (Company Scoped)', 'One row for the current company: active is 1 when the company holds the SPB (Microsoft 365 Business Premium) SKU with at least one unexpired seat, otherwise 0. Use with a dashboard Status text tile set to "the first value is set" to show Active or Not active, or swap the labels and colours to flag companies that have it.', 'Licenses and Subscriptions',
'SELECT CASE WHEN COALESCE(SUM(l.count), 0) > 0 THEN 1 ELSE 0 END AS active, COALESCE(SUM(l.count), 0) AS seats FROM companies c LEFT JOIN licenses l ON l.company_id = c.id AND UPPER(TRIM(l.platform)) IN (''SPB'') AND l.count > 0 AND (l.expiry_date IS NULL OR l.expiry_date >= CURRENT_DATE) WHERE c.id = {{current.company}} GROUP BY c.id', 1),
('m365-license-sku-spb-or-entra-p1-active', 'Microsoft 365 Licenses: Business Premium (SPB) or Entra ID P1 Active (Company Scoped)', 'One row for the current company: active is 1 when the company holds any of the SPB (Microsoft 365 Business Premium) or AAD_PREMIUM (Entra ID P1) SKUs with at least one unexpired seat, otherwise 0. matched_skus lists the SKUs found. Use with a dashboard Status text tile set to "the first value is set".', 'Licenses and Subscriptions',
'SELECT CASE WHEN COALESCE(SUM(l.count), 0) > 0 THEN 1 ELSE 0 END AS active, COALESCE(SUM(l.count), 0) AS seats, COALESCE(GROUP_CONCAT(DISTINCT UPPER(TRIM(l.platform))), '''') AS matched_skus FROM companies c LEFT JOIN licenses l ON l.company_id = c.id AND UPPER(TRIM(l.platform)) IN (''SPB'', ''AAD_PREMIUM'') AND l.count > 0 AND (l.expiry_date IS NULL OR l.expiry_date >= CURRENT_DATE) WHERE c.id = {{current.company}} GROUP BY c.id', 1),
('m365-license-staff-without-spb-or-entra-p1', 'Microsoft 365 Licenses: Staff Without Business Premium (SPB) or Entra ID P1 (Company Scoped)', 'Enabled staff at the current company who are not assigned an SPB (Microsoft 365 Business Premium) or AAD_PREMIUM (Entra ID P1) license, directly or through a licensed group. Use with a dashboard Status text tile set to "the report returns any rows" to flag unlicensed staff.', 'Licenses and Subscriptions',
'SELECT s.id, s.first_name, s.last_name, s.email FROM staff s WHERE s.company_id = {{current.company}} AND s.enabled = 1 AND LOWER(SUBSTR(s.email, 1, 8)) <> ''package_'' AND NOT EXISTS (SELECT 1 FROM licenses l WHERE l.company_id = s.company_id AND UPPER(TRIM(l.platform)) IN (''SPB'', ''AAD_PREMIUM'') AND (l.id IN (SELECT sl.license_id FROM staff_licenses sl WHERE sl.staff_id = s.id) OR l.id IN (SELECT gl.license_id FROM group_licenses gl INNER JOIN office_group_members ogm ON ogm.group_id = gl.group_id WHERE ogm.staff_id = s.id))) ORDER BY LOWER(s.last_name), LOWER(s.first_name), LOWER(s.email)', 1);
