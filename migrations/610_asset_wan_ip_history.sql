-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 610: keep every public (WAN) address a tray agent has reported for
-- an asset, with when it was first and last reported, so the Fail2ban page can
-- tell current, historical and unknown addresses apart. Seeded from the
-- addresses assets report today.

CREATE TABLE IF NOT EXISTS asset_wan_ip_history (
    id INT AUTO_INCREMENT PRIMARY KEY,
    asset_id INT NOT NULL,
    company_id INT NULL,
    ip_address VARCHAR(45) NOT NULL,
    first_seen_at DATETIME(6) NOT NULL,
    last_seen_at DATETIME(6) NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_wan_ip_history_asset_ip ON asset_wan_ip_history (asset_id, ip_address);
CREATE INDEX IF NOT EXISTS idx_asset_wan_ip_history_ip ON asset_wan_ip_history (ip_address);

INSERT INTO asset_wan_ip_history (asset_id, company_id, ip_address, first_seen_at, last_seen_at)
SELECT a.id, a.company_id, a.wan_ipv4,
       COALESCE(a.wan_ip_updated_at, CURRENT_TIMESTAMP), COALESCE(a.wan_ip_updated_at, CURRENT_TIMESTAMP)
FROM assets a
WHERE a.wan_ipv4 IS NOT NULL AND a.wan_ipv4 <> ''
  AND NOT EXISTS (
      SELECT 1 FROM asset_wan_ip_history h WHERE h.asset_id = a.id AND h.ip_address = a.wan_ipv4
  );

INSERT INTO asset_wan_ip_history (asset_id, company_id, ip_address, first_seen_at, last_seen_at)
SELECT a.id, a.company_id, a.wan_ipv6,
       COALESCE(a.wan_ip_updated_at, CURRENT_TIMESTAMP), COALESCE(a.wan_ip_updated_at, CURRENT_TIMESTAMP)
FROM assets a
WHERE a.wan_ipv6 IS NOT NULL AND a.wan_ipv6 <> ''
  AND NOT EXISTS (
      SELECT 1 FROM asset_wan_ip_history h WHERE h.asset_id = a.id AND h.ip_address = a.wan_ipv6
  );
