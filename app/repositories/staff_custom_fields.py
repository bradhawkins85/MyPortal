from __future__ import annotations

from datetime import date
from typing import Any

from app.core.database import db

_STAFF_BATCH = 1000


def _split_visibility_list(value: Any) -> set[str]:
    items: set[str] = set()
    for part in str(value or "").replace(";", ",").split(","):
        item = part.strip().lower()
        if item:
            items.add(item)
    return items


def _definition_is_visible_to_requester(
    definition: dict[str, Any],
    *,
    requester_email: str | None = None,
    requester_job_title: str | None = None,
) -> bool:
    allowed_titles = _split_visibility_list(definition.get("visible_to_job_titles"))
    allowed_emails = _split_visibility_list(
        definition.get("visible_to_requester_emails")
    )
    if not allowed_titles and not allowed_emails:
        return True
    normalized_email = str(requester_email or "").strip().lower()
    normalized_title = str(requester_job_title or "").strip().lower()
    return bool(
        (normalized_email and normalized_email in allowed_emails)
        or (normalized_title and normalized_title in allowed_titles)
    )


async def list_field_definitions(
    company_id: int,
    *,
    requester_email: str | None = None,
    requester_job_title: str | None = None,
    include_restricted: bool = True,
) -> list[dict[str, Any]]:
    """List effective field definitions for a company (global with company overrides)."""
    rows = await db.fetch_all(
        """
        SELECT
            COALESCE(ovr.id, base.id) AS id,
            base.id AS base_definition_id,
            COALESCE(ovr.name, base.name) AS name,
            COALESCE(ovr.display_name, base.display_name) AS display_name,
            COALESCE(ovr.help_text, base.help_text) AS help_text,
            COALESCE(ovr.field_type, base.field_type) AS field_type,
            COALESCE(ovr.field_group, base.field_group) AS field_group,
            COALESCE(ovr.display_order, base.display_order) AS display_order,
            COALESCE(ovr.is_active, base.is_active) AS is_active,
            COALESCE(ovr.condition_parent_name, base.condition_parent_name) AS condition_parent_name,
            COALESCE(ovr.condition_operator, base.condition_operator) AS condition_operator,
            COALESCE(ovr.condition_value, base.condition_value) AS condition_value,
            COALESCE(ovr.visible_to_job_titles, base.visible_to_job_titles) AS visible_to_job_titles,
            COALESCE(ovr.visible_to_requester_emails, base.visible_to_requester_emails) AS visible_to_requester_emails,
            COALESCE(ovr.m365_upn, base.m365_upn) AS m365_upn,
            COALESCE(ovr.company_id, base.company_id) AS company_id
        FROM staff_custom_field_definitions AS base
        LEFT JOIN staff_custom_field_definitions AS ovr
          ON ovr.base_definition_id = base.id
         AND ovr.company_id = %s
        WHERE base.base_definition_id IS NULL
          AND (base.company_id IS NULL OR base.company_id = %s)
          AND COALESCE(ovr.is_active, base.is_active) = 1
        ORDER BY
            CASE WHEN COALESCE(ovr.field_group, base.field_group) IS NULL OR TRIM(COALESCE(ovr.field_group, base.field_group)) = '' THEN 0 ELSE 1 END,
            COALESCE(ovr.field_group, base.field_group),
            COALESCE(ovr.display_order, base.display_order),
            COALESCE(ovr.id, base.id)
        """,
        (company_id, company_id),
    )
    definitions = [dict(row) for row in (rows or [])]
    if not include_restricted:
        definitions = [
            definition
            for definition in definitions
            if _definition_is_visible_to_requester(
                definition,
                requester_email=requester_email,
                requester_job_title=requester_job_title,
            )
        ]
    if not definitions:
        return []

    ids = [int(item["id"]) for item in definitions]
    option_rows = await db.fetch_all(
        "SELECT field_definition_id, option_value, option_label, m365_upn, sort_order "  # nosec B608
        "FROM staff_custom_field_options WHERE field_definition_id IN ("
        + ", ".join(["%s"] * len(ids))
        + ") ORDER BY field_definition_id, sort_order, id",
        tuple(ids),
    )
    options_map: dict[int, list[dict[str, Any]]] = {}
    for row in option_rows or []:
        fid = int(row["field_definition_id"])
        options_map.setdefault(fid, []).append(
            {
                "value": str(row.get("option_value") or "").strip(),
                "label": str(
                    row.get("option_label") or row.get("option_value") or ""
                ).strip(),
                "m365_upn": str(row.get("m365_upn") or "").strip(),
            }
        )

    for definition in definitions:
        definition["options"] = options_map.get(int(definition["id"]), [])
    return definitions


async def list_company_owned_definitions(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            id,
            base_definition_id,
            company_id,
            name,
            display_name,
            help_text,
            field_type,
            field_group,
            display_order,
            is_active,
            condition_parent_name,
            condition_operator,
            condition_value,
            visible_to_job_titles,
            visible_to_requester_emails,
            m365_upn,
            created_at,
            updated_at
        FROM staff_custom_field_definitions
        WHERE company_id = %s
        ORDER BY
            CASE WHEN field_group IS NULL OR TRIM(field_group) = '' THEN 0 ELSE 1 END,
            field_group,
            display_order,
            id
        """,
        (company_id,),
    )
    definitions = [dict(row) for row in (rows or [])]
    if not definitions:
        return []
    ids = [int(item["id"]) for item in definitions]
    option_rows = await db.fetch_all(
        "SELECT field_definition_id, option_value, option_label, m365_upn, sort_order "  # nosec B608
        "FROM staff_custom_field_options WHERE field_definition_id IN ("
        + ", ".join(["%s"] * len(ids))
        + ") ORDER BY field_definition_id, sort_order, id",
        tuple(ids),
    )
    options_map: dict[int, list[dict[str, Any]]] = {}
    for row in option_rows or []:
        fid = int(row["field_definition_id"])
        options_map.setdefault(fid, []).append(
            {
                "value": str(row.get("option_value") or "").strip(),
                "label": str(
                    row.get("option_label") or row.get("option_value") or ""
                ).strip(),
                "m365_upn": str(row.get("m365_upn") or "").strip(),
            }
        )
    for definition in definitions:
        definition["options"] = options_map.get(int(definition["id"]), [])
    return definitions


async def create_company_definition(
    *,
    company_id: int,
    name: str,
    display_name: str | None,
    help_text: str | None,
    field_type: str,
    field_group: str | None = None,
    display_order: int = 0,
    condition_parent_name: str | None = None,
    condition_operator: str | None = None,
    condition_value: str | None = None,
    visible_to_job_titles: str | None = None,
    visible_to_requester_emails: str | None = None,
    m365_upn: str | None = None,
    options: list[dict[str, str]] | None = None,
) -> int:
    definition_id = await db.execute_returning_lastrowid(
        """
        INSERT INTO staff_custom_field_definitions (
            company_id,
            base_definition_id,
            name,
            display_name,
            help_text,
            field_type,
            field_group,
            display_order,
            is_active,
            condition_parent_name,
            condition_operator,
            condition_value,
            visible_to_job_titles,
            visible_to_requester_emails,
            m365_upn
        ) VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s)
        """,
        (
            company_id,
            name,
            display_name or None,
            help_text or None,
            field_type,
            field_group or None,
            display_order,
            condition_parent_name or None,
            condition_operator or None,
            condition_value or None,
            visible_to_job_titles or None,
            visible_to_requester_emails or None,
            m365_upn or None,
        ),
    )
    if not definition_id:
        raise RuntimeError("Failed to create staff custom field definition")
    await replace_field_options(int(definition_id), options or [])
    return int(definition_id)


async def update_company_definition(
    definition_id: int,
    *,
    company_id: int,
    display_name: str | None,
    help_text: str | None,
    field_type: str,
    field_group: str | None,
    display_order: int,
    is_active: bool,
    condition_parent_name: str | None,
    condition_operator: str | None,
    condition_value: str | None,
    visible_to_job_titles: str | None,
    visible_to_requester_emails: str | None,
    m365_upn: str | None,
    options: list[dict[str, str]] | None = None,
) -> None:
    await db.execute(
        """
        UPDATE staff_custom_field_definitions
        SET display_name = %s,
            help_text = %s,
            field_type = %s,
            field_group = %s,
            display_order = %s,
            is_active = %s,
            condition_parent_name = %s,
            condition_operator = %s,
            condition_value = %s,
            visible_to_job_titles = %s,
            visible_to_requester_emails = %s,
            m365_upn = %s
        WHERE id = %s AND company_id = %s
        """,
        (
            display_name or None,
            help_text or None,
            field_type,
            field_group or None,
            display_order,
            1 if is_active else 0,
            condition_parent_name or None,
            condition_operator or None,
            condition_value or None,
            visible_to_job_titles or None,
            visible_to_requester_emails or None,
            m365_upn or None,
            definition_id,
            company_id,
        ),
    )
    await replace_field_options(definition_id, options or [])


async def delete_company_definition(definition_id: int, company_id: int) -> None:
    await db.execute(
        "DELETE FROM staff_custom_field_definitions WHERE id = %s AND company_id = %s",
        (definition_id, company_id),
    )


async def replace_field_options(
    definition_id: int, options: list[dict[str, str]]
) -> None:
    await db.execute(
        "DELETE FROM staff_custom_field_options WHERE field_definition_id = %s",
        (definition_id,),
    )
    for idx, option in enumerate(options):
        value = str(option.get("value") or "").strip()
        label = str(option.get("label") or value).strip()
        if not value:
            continue
        await db.execute(
            """
            INSERT INTO staff_custom_field_options (
                field_definition_id, option_value, option_label, m365_upn, sort_order
            ) VALUES (%s, %s, %s, %s, %s)
            """,
            (
                definition_id,
                value,
                label,
                str(option.get("m365_upn") or "").strip() or None,
                idx,
            ),
        )


async def get_all_staff_field_values(
    company_id: int,
    staff_ids: list[int],
) -> dict[int, dict[str, Any]]:
    if not staff_ids:
        return {}
    definitions = await list_field_definitions(company_id)
    if not definitions:
        return {}

    rows = await _fetch_values(staff_ids)
    return _values_by_staff(rows, staff_ids, {int(item["id"]): item for item in definitions})


async def get_staff_field_values_by_company(
    staff_ids_by_company: dict[int, list[int]],
) -> dict[int, dict[str, Any]]:
    """:func:`get_all_staff_field_values` for staff in many companies at once."""
    staff_ids = [staff_id for ids in staff_ids_by_company.values() for staff_id in ids]
    if not staff_ids:
        return {}
    definitions = await db.fetch_all(
        """
        SELECT id, base_definition_id, company_id, name, field_type, is_active
        FROM staff_custom_field_definitions
        """
    )
    if not definitions:
        return {}
    rows_by_staff: dict[int, list[dict[str, Any]]] = {}
    for row in await _fetch_values(staff_ids):
        rows_by_staff.setdefault(int(row["staff_id"]), []).append(row)

    values: dict[int, dict[str, Any]] = {}
    for company_id, ids in staff_ids_by_company.items():
        effective = _effective_definitions(definitions, company_id)
        if effective:
            rows = [row for staff_id in ids for row in rows_by_staff.get(staff_id, [])]
            values.update(_values_by_staff(rows, ids, effective))
    return values


def _effective_definitions(
    definitions: list[dict[str, Any]], company_id: int
) -> dict[int, dict[str, Any]]:
    """Apply one company's overrides, by the rules in :func:`list_field_definitions`."""
    overrides: dict[int, list[dict[str, Any]]] = {}
    for item in definitions:
        if item["base_definition_id"] is not None and item["company_id"] == company_id:
            overrides.setdefault(int(item["base_definition_id"]), []).append(item)
    effective: dict[int, dict[str, Any]] = {}
    for base in definitions:
        if base["base_definition_id"] is not None or base["company_id"] not in (None, company_id):
            continue
        for override in overrides.get(int(base["id"])) or [{}]:
            merged = {
                key: override[key] if override.get(key) is not None else base[key]
                for key in ("id", "name", "field_type", "is_active")
            }
            if merged["is_active"]:
                effective[int(merged["id"])] = merged
    return effective


async def _fetch_values(staff_ids: list[int]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for start in range(0, len(staff_ids), _STAFF_BATCH):
        batch = [int(staff_id) for staff_id in staff_ids[start:start + _STAFF_BATCH]]
        rows.extend(
            await db.fetch_all(
                "SELECT staff_id, field_definition_id, value_text, value_date, value_boolean "  # nosec B608
                "FROM staff_custom_field_values WHERE staff_id IN ("
                + ", ".join(["%s"] * len(batch))
                + ")",
                tuple(batch),
            )
            or []
        )
    return rows


def _values_by_staff(
    rows: list[dict[str, Any]],
    staff_ids: list[int],
    definition_map: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    values: dict[int, dict[str, Any]] = {int(staff_id): {} for staff_id in staff_ids}
    for row in rows:
        sid = int(row["staff_id"])
        fid = int(row["field_definition_id"])
        definition = definition_map.get(fid)
        if not definition:
            continue
        key = str(definition.get("name") or "")
        if not key:
            continue
        field_type = str(definition.get("field_type") or "text")
        if field_type == "checkbox":
            value = bool(row.get("value_boolean"))
        elif field_type == "date":
            raw_date = row.get("value_date")
            if isinstance(raw_date, date):
                value = raw_date.isoformat()
            else:
                value = str(raw_date) if raw_date is not None else None
        else:
            value = row.get("value_text")
        values.setdefault(sid, {})[key] = value
    return values


async def set_staff_field_values_by_name(
    *,
    company_id: int,
    staff_id: int,
    values: dict[str, Any],
) -> None:
    definitions = await list_field_definitions(company_id)
    if not definitions:
        return
    definition_by_name = {
        str(item.get("name") or ""): item for item in definitions if item.get("name")
    }
    for name, raw_value in (values or {}).items():
        definition = definition_by_name.get(str(name))
        if not definition:
            continue
        field_type = str(definition.get("field_type") or "text")
        value_text: str | None = None
        value_date: str | None = None
        value_boolean: bool | None = None
        if raw_value in (None, ""):
            pass
        elif field_type == "checkbox":
            value_boolean = bool(raw_value)
        elif field_type == "date":
            value_date = str(raw_value)
        else:
            value_text = str(raw_value)

        fid = int(definition["id"])
        existing = await db.fetch_one(
            "SELECT id FROM staff_custom_field_values WHERE staff_id = %s AND field_definition_id = %s",
            (staff_id, fid),
        )
        if existing:
            await db.execute(
                """
                UPDATE staff_custom_field_values
                SET value_text = %s, value_date = %s, value_boolean = %s
                WHERE staff_id = %s AND field_definition_id = %s
                """,
                (value_text, value_date, value_boolean, staff_id, fid),
            )
        else:
            await db.execute(
                """
                INSERT INTO staff_custom_field_values (
                    staff_id, field_definition_id, value_text, value_date, value_boolean
                ) VALUES (%s, %s, %s, %s, %s)
                """,
                (staff_id, fid, value_text, value_date, value_boolean),
            )
