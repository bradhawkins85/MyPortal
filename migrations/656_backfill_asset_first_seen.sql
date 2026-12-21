-- phase: backfill
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Estimate first_seen_at for assets that existed before it was recorded: the
-- earliest date any other record mentions the asset. The asset existed by then,
-- but may be older, so these dates are marked estimated. Only ever moves an
-- estimated date earlier and never touches a recorded one; safe to re-run.

-- Tray agent enrolments
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM tray_devices src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM tray_devices src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- MyPortal RMM agents
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM rmm_agents src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM rmm_agents src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- RMM inventory reports
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM rmm_device_inventory src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM rmm_device_inventory src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- RMM agent installs
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM rmm_agent_install_attempts src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM rmm_agent_install_attempts src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Per-asset RMM checks
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM rmm_checks src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM rmm_checks src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Custom field values
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM asset_custom_field_values src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM asset_custom_field_values src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Tags
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM asset_tags src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM asset_tags src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Photos
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM asset_photos src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM asset_photos src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Crash dumps
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM asset_minidumps src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM asset_minidumps src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Relationships
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM asset_relationships src WHERE src.source_asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM asset_relationships src
    WHERE src.source_asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Linked tickets
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM ticket_assets src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM ticket_assets src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- Suggested ticket assets
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.created_at) FROM ticket_suggested_assets src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM ticket_suggested_assets src
    WHERE src.asset_id = assets.id
      AND src.created_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.created_at < assets.first_seen_at)
);

-- WAN address history
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.first_seen_at) FROM asset_wan_ip_history src WHERE src.asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM asset_wan_ip_history src
    WHERE src.asset_id = assets.id
      AND src.first_seen_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.first_seen_at < assets.first_seen_at)
);

-- Network scanner matches
UPDATE assets
SET first_seen_at = (
    SELECT MIN(src.first_seen_at) FROM network_devices src WHERE src.matched_asset_id = assets.id
),
    first_seen_estimated = 1
WHERE (assets.first_seen_at IS NULL OR assets.first_seen_estimated = 1)
  AND EXISTS (
    SELECT 1 FROM network_devices src
    WHERE src.matched_asset_id = assets.id
      AND src.first_seen_at IS NOT NULL
      AND (assets.first_seen_at IS NULL OR src.first_seen_at < assets.first_seen_at)
);
