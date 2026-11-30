-- phase: backfill
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- An asset's last_sync is the most recent time any source heard from it:
-- Tactical RMM, Syncro, the tray agent or the MyPortal RMM agent. Agent
-- check-ins now write it; move it up to the latest check-in already recorded
-- so reports match the Assets table. Never moves last_sync backwards; safe to re-run.
UPDATE assets
SET last_sync = (
    SELECT MAX(td.last_seen_utc) FROM tray_devices td
    WHERE td.asset_id = assets.id AND td.status = 'active'
)
WHERE EXISTS (
    SELECT 1 FROM tray_devices td
    WHERE td.asset_id = assets.id AND td.status = 'active'
      AND td.last_seen_utc IS NOT NULL
      AND (assets.last_sync IS NULL OR td.last_seen_utc > assets.last_sync)
);

UPDATE assets
SET last_sync = (
    SELECT MAX(td.ws_last_seen_utc) FROM tray_devices td
    WHERE td.asset_id = assets.id AND td.status = 'active'
)
WHERE EXISTS (
    SELECT 1 FROM tray_devices td
    WHERE td.asset_id = assets.id AND td.status = 'active'
      AND td.ws_last_seen_utc IS NOT NULL
      AND (assets.last_sync IS NULL OR td.ws_last_seen_utc > assets.last_sync)
);

UPDATE assets
SET last_sync = (
    SELECT MAX(ra.last_seen_utc) FROM rmm_agents ra
    WHERE ra.asset_id = assets.id AND ra.status = 'active'
)
WHERE EXISTS (
    SELECT 1 FROM rmm_agents ra
    WHERE ra.asset_id = assets.id AND ra.status = 'active'
      AND ra.last_seen_utc IS NOT NULL
      AND (assets.last_sync IS NULL OR ra.last_seen_utc > assets.last_sync)
);
