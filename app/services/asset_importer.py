from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.core.logging import log_error, log_info
from app.repositories import asset_custom_fields as acf_repo
from app.repositories import assets as assets_repo
from app.repositories import companies as company_repo
from app.repositories import tray as tray_repo
from app.services import company_id_lookup, syncro, tacticalrmm


TRMM_TRAY_AGENT_ID_FIELD = "TrayAgentID"
TRMM_ARCHIVE_ASSET_FIELD = "Archive Asset"


def _clean_string(value: Any, *, max_length: int | None = None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if isinstance(max_length, int) and max_length > 0 and len(text) > max_length:
        text = text[:max_length]
    return text


async def import_assets_for_company(
    company_id: int,
    *,
    syncro_company_id: str | None = None,
) -> int:
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise ValueError(f"Company {company_id} not found")
    syncro_id = syncro_company_id or company.get("syncro_company_id")
    if not syncro_id:
        raise syncro.SyncroConfigurationError("Company is missing a Syncro mapping")

    log_info("Starting Syncro asset import", company_id=company_id, syncro_id=syncro_id)
    assets = await syncro.get_assets(syncro_id)
    processed = 0

    for asset in assets:
        if not isinstance(asset, dict):
            continue
        details = syncro.extract_asset_details(asset)
        name = _clean_string(details.get("name") or asset.get("name")) or "Asset"
        type_value = _clean_string(details.get("type"))
        serial = _clean_string(details.get("serial_number"))
        status = _clean_string(details.get("status"))
        os_name = _clean_string(details.get("os_name"))
        cpu_name = _clean_string(details.get("cpu_name"))
        hdd_size = _clean_string(details.get("hdd_size"), max_length=255)
        last_user = _clean_string(details.get("last_user"))
        motherboard = _clean_string(details.get("motherboard_manufacturer"))
        form_factor = _clean_string(details.get("form_factor"))
        warranty_status = _clean_string(details.get("warranty_status"))
        warranty_end = details.get("warranty_end_date")
        last_sync = details.get("last_sync")
        ram_value = details.get("ram_gb")
        approx_age = details.get("cpu_age")
        performance_score = details.get("performance_score")

        syncro_asset_id = asset.get("id") or details.get("id")
        syncro_asset_id = str(syncro_asset_id) if syncro_asset_id is not None else None

        await assets_repo.upsert_asset(
            company_id=company_id,
            name=name,
            type=type_value,
            machine_type=None,
            serial_number=serial,
            status=status,
            os_name=os_name,
            cpu_name=cpu_name,
            ram_gb=ram_value,
            hdd_size=hdd_size,
            last_sync=last_sync,
            motherboard_manufacturer=motherboard,
            form_factor=form_factor,
            last_user=last_user,
            approx_age=approx_age,
            performance_score=performance_score,
            warranty_status=warranty_status,
            warranty_end_date=warranty_end,
            syncro_asset_id=syncro_asset_id,
            first_seen_at=asset.get("created_at"),
            source="syncro",
            source_external_id=syncro_asset_id,
            source_fields=list(details.keys()),
        )
        processed += 1

    log_info(
        "Completed Syncro asset import",
        company_id=company_id,
        syncro_id=syncro_id,
        processed=processed,
        total=len(assets),
    )
    return processed


async def _sync_tactical_asset_custom_fields(
    asset_id: int,
    trmm_agent_id: str,
    agent: Mapping[str, Any],
) -> None:
    """Sync TRMM custom field values into MyPortal asset custom fields.

    Logic:
    - Non-checkbox fields: import the TRMM custom field value directly.
    - Checkbox fields:
        - If a matching TRMM custom field (by name) has type "checkbox" ->
          copy the boolean value.
        - If a matching TRMM custom field has text type -> check the box when
          the text value matches the field name exactly.
        - If no matching TRMM custom field is found -> check installed
          software; the box is checked when the field name matches an
          installed software name (case-insensitive), and unchecked otherwise.
    """
    field_defs = await acf_repo.list_field_definitions()
    if not field_defs:
        return

    trmm_fields = tacticalrmm.extract_trmm_custom_fields(agent)

    # Build a case-insensitive lookup for TRMM custom fields.
    trmm_fields_lower: dict[str, dict[str, Any]] = {
        k.lower(): v for k, v in trmm_fields.items()
    }

    # Lazy-load installed software only when needed.
    installed_software_lower: set[str] | None = None

    for field_def in field_defs:
        field_name: str = field_def["name"]
        field_type: str = field_def["field_type"]
        field_def_id: int = field_def["id"]

        # This field reflects whether the agent exists in the complete TRMM
        # response and is reconciled only after every agent has been imported.
        if field_name.strip().casefold() == TRMM_ARCHIVE_ASSET_FIELD.casefold():
            continue

        trmm_field = trmm_fields.get(field_name) or trmm_fields_lower.get(
            field_name.lower()
        )

        if field_type != "checkbox":
            # Non-checkbox: import value directly from matching TRMM field.
            if trmm_field is None:
                continue
            trmm_value = trmm_field.get("value")
            if field_type == "date":
                await acf_repo.set_asset_field_value(
                    asset_id=asset_id,
                    field_definition_id=field_def_id,
                    value_date=_clean_string(trmm_value),
                )
            else:
                await acf_repo.set_asset_field_value(
                    asset_id=asset_id,
                    field_definition_id=field_def_id,
                    value_text=_clean_string(trmm_value),
                )
        else:
            # Checkbox field: resolve to a boolean.
            if trmm_field is not None:
                trmm_type = trmm_field.get("type", "text")
                trmm_value = trmm_field.get("value")
                if trmm_type == "checkbox":
                    bool_val = bool(trmm_value)
                else:
                    # Text field: check when the value matches the field name
                    # exactly (the typical "software name" pattern).
                    bool_val = (
                        str(trmm_value).strip() == field_name
                        if trmm_value is not None
                        else False
                    )
            else:
                # No matching TRMM custom field -> check installed software.
                if installed_software_lower is None:
                    sw_names = await tacticalrmm.fetch_agent_installed_software(
                        trmm_agent_id
                    )
                    installed_software_lower = {s.lower() for s in sw_names}
                bool_val = field_name.lower() in installed_software_lower

            await acf_repo.set_asset_field_value(
                asset_id=asset_id,
                field_definition_id=field_def_id,
                value_boolean=bool_val,
            )


async def _sync_tactical_tray_device_link(
    *,
    company_id: int,
    asset_id: int,
    agent: Mapping[str, Any],
) -> None:
    """Link a MyPortal tray device to an imported TRMM asset.

    The tray installer can write its MyPortal ``device_uid`` into the Tactical
    RMM agent custom field named ``TrayAgentID``.  When Tactical assets are
    imported, use that value to attach the already-enrolled tray device to the
    matching MyPortal asset so ticket detail chat buttons can resolve the tray
    device directly.
    """

    trmm_fields = tacticalrmm.extract_trmm_custom_fields(agent)
    trmm_fields_lower = {name.lower(): field for name, field in trmm_fields.items()}
    tray_field = trmm_fields.get(TRMM_TRAY_AGENT_ID_FIELD) or trmm_fields_lower.get(
        TRMM_TRAY_AGENT_ID_FIELD.lower()
    )
    if not tray_field:
        return

    tray_device_uid = _clean_string(tray_field.get("value"))
    if not tray_device_uid:
        return

    device = await tray_repo.get_device_by_uid(tray_device_uid)
    if not device:
        log_info(
            "Tactical RMM TrayAgentID did not match an enrolled tray device",
            company_id=company_id,
            asset_id=asset_id,
            tray_device_uid=tray_device_uid,
        )
        return

    device_company_id = device.get("company_id")
    if device_company_id not in (None, "", company_id):
        try:
            if int(device_company_id) != int(company_id):
                log_error(
                    "Tactical RMM TrayAgentID matched a tray device from another company",
                    company_id=company_id,
                    device_company_id=device_company_id,
                    asset_id=asset_id,
                    tray_device_uid=tray_device_uid,
                )
                return
        except (TypeError, ValueError):
            return

    device_id = device.get("id")
    try:
        device_id_int = int(device_id)
    except (TypeError, ValueError):
        return
    await tray_repo.link_device_to_asset(device_id_int, asset_id)


async def sync_tactical_agent(
    company_id: int,
    *,
    agent_id: str,
    tray_device_uid: str,
    create_asset_if_missing: bool = True,
) -> int:
    """Import and link one TRMM agent immediately after tray installation."""

    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise ValueError(f"Company {company_id} not found")
    device = await tray_repo.get_device_by_uid(tray_device_uid)
    if not device or int(device.get("company_id") or 0) != int(company_id):
        raise ValueError("Tray device does not belong to the expected company")

    # In the common case the scheduled TRMM import has already created the
    # asset and only the TrayAgentID custom-field round trip is outstanding.
    # Link that existing asset directly, avoiding a second TRMM API request and
    # making this endpoint useful even while TRMM's detail API is unavailable.
    existing_asset = await assets_repo.get_asset_by_tactical_id(company_id, agent_id)
    if existing_asset:
        existing_asset_id = int(existing_asset["id"])
        await tray_repo.link_device_to_asset(int(device["id"]), existing_asset_id)
        return existing_asset_id

    if not create_asset_if_missing:
        raise ValueError("Tactical RMM asset has not been imported into MyPortal")

    if not _clean_string(company.get("tacticalrmm_client_id")):
        raise tacticalrmm.TacticalRMMConfigurationError(
            "Company is missing a Tactical RMM mapping"
        )

    agent = await tacticalrmm.fetch_agent(agent_id)
    details = tacticalrmm.extract_agent_details(agent)
    expected_client_id = _clean_string(company.get("tacticalrmm_client_id"))
    actual_client_id = _clean_string(details.get("client_id"))
    if actual_client_id and actual_client_id != expected_client_id:
        raise tacticalrmm.TacticalRMMAPIError(
            "Tactical RMM agent does not belong to the tray device company"
        )
    asset_id = await assets_repo.upsert_asset(
        company_id=company_id,
        name=_clean_string(details.get("name")) or "Asset",
        type=_clean_string(details.get("type")),
        machine_type=_clean_string(details.get("machine_type")),
        serial_number=_clean_string(details.get("serial_number")),
        status=_clean_string(details.get("status")),
        os_name=_clean_string(details.get("os_name")),
        cpu_name=_clean_string(details.get("cpu_name")),
        ram_gb=details.get("ram_gb"),
        hdd_size=_clean_string(details.get("hdd_size"), max_length=255),
        last_sync=details.get("last_sync"),
        boot_time=details.get("boot_time"),
        motherboard_manufacturer=_clean_string(details.get("motherboard_manufacturer")),
        form_factor=_clean_string(details.get("form_factor")),
        last_user=_clean_string(details.get("last_user")),
        approx_age=details.get("approx_age"),
        performance_score=details.get("performance_score"),
        warranty_status=_clean_string(details.get("warranty_status")),
        warranty_end_date=details.get("warranty_end_date"),
        mac_address=_clean_string(details.get("mac_address")),
        tactical_asset_id=agent_id,
        match_name=True,
        source="tacticalrmm",
        source_external_id=agent_id,
        source_fields=list(details.keys()),
    )
    if not asset_id:
        raise tacticalrmm.TacticalRMMAPIError("Unable to create the MyPortal asset")

    await tray_repo.link_device_to_asset(int(device["id"]), asset_id)
    try:
        await _sync_tactical_asset_custom_fields(asset_id, agent_id, agent)
    except Exception as exc:  # noqa: BLE001 - optional fields must not delay linking
        log_error(
            "Failed to sync custom fields during immediate Tactical RMM tray link",
            asset_id=asset_id,
            tactical_asset_id=agent_id,
            error=str(exc),
        )
    return asset_id


async def import_tactical_assets_for_company(
    company_id: int,
    *,
    tactical_client_id: str | None = None,
) -> int:
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise ValueError(f"Company {company_id} not found")
    client_identifier = tactical_client_id or company.get("tacticalrmm_client_id")
    if not client_identifier:
        raise tacticalrmm.TacticalRMMConfigurationError(
            "Company is missing a Tactical RMM mapping"
        )

    client_id = str(client_identifier).strip()
    log_info(
        "Starting Tactical RMM asset import",
        company_id=company_id,
        tactical_client_id=client_id,
    )
    agents = await tacticalrmm.fetch_agents(client_id)
    processed = 0
    skipped = 0
    seen: set[tuple[str | None, str | None, str]] = set()
    active_tactical_ids: set[str] = set()

    for agent in agents:
        if not isinstance(agent, Mapping):
            continue
        details = tacticalrmm.extract_agent_details(agent)
        name = _clean_string(details.get("name")) or "Asset"
        serial = _clean_string(details.get("serial_number"))
        tactical_id = _clean_string(details.get("tactical_asset_id"))
        if tactical_id:
            active_tactical_ids.add(tactical_id)
        dedupe_key = (tactical_id, serial, name.lower())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        asset_id = await assets_repo.upsert_asset(
            company_id=company_id,
            name=name,
            type=_clean_string(details.get("type")),
            machine_type=_clean_string(details.get("machine_type")),
            serial_number=serial,
            status=_clean_string(details.get("status")),
            os_name=_clean_string(details.get("os_name")),
            cpu_name=_clean_string(details.get("cpu_name")),
            ram_gb=details.get("ram_gb"),
            hdd_size=_clean_string(details.get("hdd_size"), max_length=255),
            last_sync=details.get("last_sync"),
            boot_time=details.get("boot_time"),
            motherboard_manufacturer=_clean_string(
                details.get("motherboard_manufacturer")
            ),
            form_factor=_clean_string(details.get("form_factor")),
            last_user=_clean_string(details.get("last_user")),
            approx_age=details.get("approx_age"),
            performance_score=details.get("performance_score"),
            warranty_status=_clean_string(details.get("warranty_status")),
            warranty_end_date=details.get("warranty_end_date"),
            mac_address=_clean_string(details.get("mac_address")),
            tactical_asset_id=tactical_id,
            match_name=True,
            source="tacticalrmm",
            source_external_id=tactical_id,
            source_fields=list(details.keys()),
        )
        if not asset_id:
            skipped += 1
            log_info(
                "Tactical RMM asset held for reconciliation review",
                company_id=company_id,
                tactical_asset_id=tactical_id,
                name=name,
            )
            continue
        if tactical_id:
            try:
                await _sync_tactical_asset_custom_fields(asset_id, tactical_id, agent)
            except (
                tacticalrmm.TacticalRMMAPIError,
                tacticalrmm.TacticalRMMConfigurationError,
                OSError,
            ) as exc:
                log_error(
                    "Failed to sync custom fields for Tactical RMM asset",
                    asset_id=asset_id,
                    tactical_asset_id=tactical_id,
                    error=str(exc),
                )
            except Exception as exc:  # noqa: BLE001 – database/unexpected errors must not abort import
                log_error(
                    "Unexpected error syncing custom fields for Tactical RMM asset",
                    asset_id=asset_id,
                    tactical_asset_id=tactical_id,
                    error=str(exc),
                )
        try:
            await _sync_tactical_tray_device_link(
                company_id=company_id,
                asset_id=asset_id,
                agent=agent,
            )
        except Exception as exc:  # noqa: BLE001 – tray linking must not abort import
            log_error(
                "Failed to sync Tactical RMM tray device link",
                asset_id=asset_id,
                tactical_asset_id=tactical_id,
                error=str(exc),
            )
        processed += 1

    try:
        await _sync_tactical_archive_asset_fields(company_id, active_tactical_ids)
    except Exception as exc:  # noqa: BLE001 - reconciliation must not discard imported assets
        log_error(
            "Failed to reconcile removed Tactical RMM assets",
            company_id=company_id,
            error=str(exc),
        )

    log_info(
        "Completed Tactical RMM asset import",
        company_id=company_id,
        tactical_client_id=client_id,
        processed=processed,
        skipped=skipped,
        total=len(agents),
    )
    return processed


async def _sync_tactical_archive_asset_fields(
    company_id: int, active_tactical_ids: set[str]
) -> None:
    """Flag imported assets that are no longer returned by Tactical RMM."""

    field_defs = await acf_repo.list_field_definitions()
    archive_field = next(
        (
            field
            for field in field_defs
            if str(field.get("name") or "").strip().casefold()
            == TRMM_ARCHIVE_ASSET_FIELD.casefold()
            and field.get("field_type") == "checkbox"
        ),
        None,
    )
    if not archive_field:
        log_error(
            "Unable to reconcile removed Tactical RMM assets: Archive Asset field is missing",
            company_id=company_id,
        )
        return

    for asset in await assets_repo.list_company_assets(company_id):
        tactical_id = _clean_string(asset.get("tactical_asset_id"))
        if not tactical_id:
            continue
        await acf_repo.set_asset_field_value(
            asset_id=int(asset["id"]),
            field_definition_id=int(archive_field["id"]),
            value_boolean=tactical_id not in active_tactical_ids,
        )


async def import_all_tactical_assets() -> dict[str, Any]:
    companies = await company_repo.list_companies()
    summary: dict[str, Any] = {
        "processed": 0,
        "companies": {},
        "skipped": [],
    }

    for company in companies:
        raw_company_id = company.get("id")
        try:
            company_id = int(raw_company_id)
        except (TypeError, ValueError):
            continue
        client_identifier = _clean_string(company.get("tacticalrmm_client_id"))
        if not client_identifier:
            company_name = _clean_string(company.get("name"))
            if company_name:
                matched_client_id = await company_id_lookup._lookup_tactical_client_id(
                    company_name
                )
                if matched_client_id:
                    client_identifier = matched_client_id
                    await company_repo.update_company(
                        company_id,
                        tacticalrmm_client_id=client_identifier,
                    )
                    log_info(
                        "Auto-matched company to Tactical RMM client",
                        company_id=company_id,
                        company_name=company_name,
                        tactical_client_id=client_identifier,
                    )
        if not client_identifier:
            summary["skipped"].append(
                {"company_id": company_id, "reason": "missing_mapping"}
            )
            continue
        try:
            processed = await import_tactical_assets_for_company(
                company_id,
                tactical_client_id=client_identifier,
            )
        except tacticalrmm.TacticalRMMConfigurationError as exc:
            log_error(
                "Skipping Tactical RMM asset import",
                company_id=company_id,
                error=str(exc),
            )
            summary["skipped"].append({"company_id": company_id, "reason": str(exc)})
            continue
        except tacticalrmm.TacticalRMMAPIError as exc:
            log_error(
                "Tactical RMM asset import failed",
                company_id=company_id,
                error=str(exc),
            )
            summary["skipped"].append({"company_id": company_id, "reason": str(exc)})
            continue

        summary["companies"][company_id] = {"processed": processed}
        summary["processed"] += processed

    return summary
