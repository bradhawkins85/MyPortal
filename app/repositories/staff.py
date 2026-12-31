from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any, Iterable, List

from app.core.database import db
from app.repositories.email_match import email_match
from app.repositories import companies as companies_repo
from app.repositories import staff_custom_fields as staff_custom_fields_repo
from app.services.company_domains import is_outside_email_domains


def _staff_contact_changed() -> None:
    """Let the Unifi Talk contact sync pick up a staff change (no-op when it is off)."""
    from app.services import unifi_talk_contact_sync

    unifi_talk_contact_sync.request_sync()


def _dedupe_by_normalized_email(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return rows with duplicate non-empty emails removed, preserving order."""
    unique_rows: list[dict[str, Any]] = []
    seen_emails: set[str] = set()
    for row in rows:
        email = str(row.get("email") or "").strip().lower()
        if email and email in seen_emails:
            continue
        if email:
            seen_emails.add(email)
        unique_rows.append(row)
    return unique_rows


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _coerce_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value).replace(tzinfo=None)
    if isinstance(value, date):
        dt = datetime.combine(value, time.min, tzinfo=timezone.utc)
        return dt.replace(tzinfo=None)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return _ensure_utc(parsed).replace(tzinfo=None)


def _serialize_datetime(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = _ensure_utc(value)
    else:
        dt = _coerce_datetime(value)
        if dt is None:
            return None
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _decode_staff_cursor(cursor: str | None) -> tuple[datetime, int] | None:
    if not cursor:
        return None
    raw_cursor = str(cursor).strip()
    if not raw_cursor:
        return None
    updated_part, separator, id_part = raw_cursor.rpartition("|")
    if separator != "|" or not updated_part:
        return None
    updated_at = _coerce_datetime(updated_part)
    if updated_at is None:
        return None
    try:
        staff_id = int(id_part)
    except (TypeError, ValueError):
        return None
    return (updated_at, staff_id)


def _map_staff_row(row: dict[str, Any]) -> dict[str, Any]:
    mapped = dict(row)
    mapped["enabled"] = bool(int(mapped.get("enabled", 0)))
    mapped["is_ex_staff"] = bool(int(mapped.get("is_ex_staff", 0)))
    mapped["offboarding_action_immediately"] = bool(
        int(mapped.get("offboarding_action_immediately") or 0)
    )
    if "company_id" in mapped and mapped["company_id"] is not None:
        mapped["company_id"] = int(mapped["company_id"])
    if "verification_code" in mapped and mapped["verification_code"] is None:
        mapped["verification_code"] = None
    mapped["date_onboarded"] = _serialize_datetime(mapped.get("date_onboarded"))
    mapped["date_offboarded"] = _serialize_datetime(mapped.get("date_offboarded"))
    mapped["onboarding_completed_at"] = _serialize_datetime(
        mapped.get("onboarding_completed_at")
    )
    mapped["requested_at"] = _serialize_datetime(mapped.get("requested_at"))
    mapped["approved_at"] = _serialize_datetime(mapped.get("approved_at"))
    mapped["m365_last_sign_in"] = _serialize_datetime(mapped.get("m365_last_sign_in"))
    if "portal_last_login_at" in mapped:
        mapped["portal_last_login_at"] = _serialize_datetime(
            mapped.get("portal_last_login_at")
        )
    mapped["created_at"] = _serialize_datetime(mapped.get("created_at"))
    mapped["updated_at"] = _serialize_datetime(mapped.get("updated_at"))
    mapped["onboarding_complete"] = bool(int(mapped.get("onboarding_complete", 0)))
    mapped["approval_status"] = str(mapped.get("approval_status") or "pending")
    return mapped


async def count_staff(
    company_id: int,
    *,
    enabled: bool | None = None,
    exclude_package_staff: bool = False,
) -> int:
    conditions = ["company_id = %s"]
    params: list[Any] = [company_id]
    if enabled is not None:
        conditions.append("enabled = %s")
        params.append(1 if enabled else 0)
    if exclude_package_staff:
        conditions.append("NOT (LOWER(SUBSTR(email, 1, 8)) = 'package_')")
    where_clause = " AND ".join(conditions)
    row = await db.fetch_one(
        f"SELECT COUNT(*) AS count FROM staff WHERE {where_clause}",  # nosec B608
        tuple(params),
    )
    return int(row["count"]) if row else 0


async def list_staff_labels_by_ids(staff_ids: Iterable[int]) -> list[dict[str, Any]]:
    """Fetch requester display fields without per-staff custom-field queries."""
    identifiers = sorted(set(staff_ids))
    if not identifiers:
        return []
    placeholders = ", ".join(["%s"] * len(identifiers))
    return list(await db.fetch_all(
        "SELECT id, first_name, last_name, email FROM staff WHERE id IN (" + placeholders + ")",  # nosec B608
        tuple(identifiers),
    ))


async def list_company_job_titles(company_id: int) -> list[str]:
    """Return every distinct non-empty job title held by the company's staff."""
    rows = await db.fetch_all(
        "SELECT DISTINCT job_title FROM staff "
        "WHERE company_id = %s AND job_title IS NOT NULL AND TRIM(job_title) <> ''",
        (company_id,),
    )
    titles: dict[str, str] = {}
    for row in rows:
        title = str(row.get("job_title") or "").strip()
        if title:
            titles.setdefault(title.lower(), title)
    return sorted(titles.values(), key=str.lower)


async def list_staff(
    company_id: int,
    *,
    enabled: bool | None = None,
    exclude_ex_staff: bool = False,
    exclude_package_staff: bool = False,
    onboarding_complete: bool | None = None,
    onboarding_status: str | None = None,
    offboarding_complete: bool | None = None,
    offboarding_status: str | None = None,
    created_after: datetime | None = None,
    updated_after: datetime | None = None,
    offboarding_requested_after: datetime | None = None,
    offboarding_updated_after: datetime | None = None,
    scheduled_from: datetime | None = None,
    scheduled_to: datetime | None = None,
    due_only: bool = False,
    include_portal_last_login: bool = False,
    cursor: str | None = None,
    page_size: int | None = None,
) -> list[dict[str, Any]]:
    """Return the company's staff, least recently changed first.

    Everyone is returned unless ``page_size`` asks for a single page.
    """
    conditions = ["s.company_id = %s"]
    params: list[Any] = [company_id]
    if enabled is not None:
        conditions.append("s.enabled = %s")
        params.append(1 if enabled else 0)
    if exclude_ex_staff:
        conditions.append("s.is_ex_staff = 0")
    if exclude_package_staff:
        conditions.append("NOT (LOWER(SUBSTR(s.email, 1, 8)) = 'package_')")
    if onboarding_complete is not None:
        conditions.append("s.onboarding_complete = %s")
        params.append(1 if onboarding_complete else 0)
    if onboarding_status:
        conditions.append("LOWER(s.onboarding_status) = LOWER(%s)")
        params.append(str(onboarding_status).strip())
    if offboarding_complete is not None:
        if offboarding_complete:
            conditions.append("LOWER(s.onboarding_status) = 'offboarding_completed'")
        else:
            conditions.append("LOWER(s.onboarding_status) LIKE 'offboarding_%'")
            conditions.append("LOWER(s.onboarding_status) <> 'offboarding_completed'")
    if offboarding_status:
        clean_offboarding_status = str(offboarding_status).strip().lower()
        if clean_offboarding_status.startswith("offboarding_"):
            conditions.append("LOWER(s.onboarding_status) = %s")
            params.append(clean_offboarding_status)
        else:
            conditions.append("LOWER(s.onboarding_status) = %s")
            params.append(f"offboarding_{clean_offboarding_status}")
    if created_after is not None:
        conditions.append("s.created_at > %s")
        params.append(_coerce_datetime(created_after))
    if updated_after is not None:
        conditions.append("s.updated_at > %s")
        params.append(_coerce_datetime(updated_after))
    if offboarding_requested_after is not None:
        conditions.append("s.date_offboarded > %s")
        params.append(_coerce_datetime(offboarding_requested_after))
    if offboarding_updated_after is not None:
        conditions.append("s.updated_at > %s")
        params.append(_coerce_datetime(offboarding_updated_after))
        conditions.append("LOWER(s.onboarding_status) LIKE 'offboarding_%'")
    if scheduled_from is not None:
        conditions.append("e.scheduled_for_utc >= %s")
        params.append(_coerce_datetime(scheduled_from))
    if scheduled_to is not None:
        conditions.append("e.scheduled_for_utc <= %s")
        params.append(_coerce_datetime(scheduled_to))
    if due_only:
        conditions.append("e.scheduled_for_utc IS NOT NULL")
        conditions.append("e.scheduled_for_utc <= %s")
        conditions.append(
            "LOWER(COALESCE(e.state, '')) IN ('approved', 'offboarding_approved')"
        )
        params.append(datetime.now(timezone.utc).replace(tzinfo=None))
    decoded_cursor = _decode_staff_cursor(cursor)
    if decoded_cursor is not None:
        cursor_updated_at, cursor_staff_id = decoded_cursor
        conditions.append("(s.updated_at > %s OR (s.updated_at = %s AND s.id > %s))")
        params.extend([cursor_updated_at, cursor_updated_at, cursor_staff_id])
    where_clause = " AND ".join(conditions)
    portal_last_login_select = (
        ", u.last_login_at AS portal_last_login_at" if include_portal_last_login else ""
    )
    portal_last_login_join = (
        """
        LEFT JOIN users AS u
            ON LOWER(u.email) = LOWER(s.email)
           AND (u.company_id = s.company_id OR COALESCE(u.is_super_admin, 0) = 1)
        """
        if include_portal_last_login
        else ""
    )
    limit_clause = ""
    if page_size is not None:
        limit_clause = "LIMIT %s"
        params.append(max(1, int(page_size)))
    rows = await db.fetch_all(
        """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name{portal_last_login_select}
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        {portal_last_login_join}
        LEFT JOIN (
            SELECT e1.* FROM staff_onboarding_workflow_executions AS e1
            INNER JOIN (
                SELECT staff_id, MAX(id) AS max_id
                FROM staff_onboarding_workflow_executions
                GROUP BY staff_id
            ) AS latest ON e1.id = latest.max_id
        ) AS e ON e.staff_id = s.id
        WHERE {where}
        ORDER BY s.updated_at ASC, s.id ASC
        {limit}
        """.format(  # nosec B608
            limit=limit_clause,
            where=where_clause,
            portal_last_login_select=portal_last_login_select,
            portal_last_login_join=portal_last_login_join,
        ),
        tuple(params),
    )
    mapped_rows = [_map_staff_row(row) for row in rows]
    if not mapped_rows:
        return mapped_rows
    values_by_staff = await staff_custom_fields_repo.get_all_staff_field_values(
        company_id,
        [int(row["id"]) for row in mapped_rows if row.get("id") is not None],
    )
    for row in mapped_rows:
        row["custom_fields"] = values_by_staff.get(int(row["id"]), {})
    return mapped_rows


async def list_enabled_staff_users(company_id: int) -> List[dict[str, Any]]:
    """Return enabled staff requester options for a company.

    The ticket requester selector is staff-driven, not portal-user-driven.
    Registered MyPortal users are still linked when their email matches the
    staff record so existing requester permissions and notifications continue
    to work, while unregistered staff can be selected by their staff ID.
    """
    rows = await db.fetch_all(
        """
        SELECT
            s.id AS staff_id,
            u.id AS user_id,
            COALESCE(NULLIF(u.email, ''), s.email) AS email,
            COALESCE(NULLIF(u.first_name, ''), s.first_name) AS first_name,
            COALESCE(NULLIF(u.last_name, ''), s.last_name) AS last_name,
            s.mobile_phone AS mobile_phone,
            s.landline_phone AS landline_phone,
            s.company_id AS company_id,
            s.created_at AS created_at,
            s.updated_at AS updated_at,
            COALESCE(u.is_super_admin, 0) AS is_super_admin
        FROM staff AS s
        LEFT JOIN users AS u
            ON LOWER(u.email) = LOWER(s.email)
           AND u.company_id = s.company_id
        WHERE s.company_id = %s
          AND s.enabled = 1
        ORDER BY LOWER(COALESCE(NULLIF(u.email, ''), s.email)), s.id
        """,
        (company_id,),
    )
    results: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        staff_id = record.get("staff_id")
        user_id = record.get("user_id")
        try:
            staff_id_int = int(staff_id) if staff_id is not None else None
        except (TypeError, ValueError):
            staff_id_int = None
        try:
            user_id_int = int(user_id) if user_id is not None else None
        except (TypeError, ValueError):
            user_id_int = None
        record["staff_id"] = staff_id_int
        record["user_id"] = user_id_int
        record["id"] = user_id_int if user_id_int is not None else staff_id_int
        record["requester_value"] = (
            f"user:{user_id_int}"
            if user_id_int is not None
            else f"staff:{staff_id_int}"
        )
        record["is_registered_user"] = user_id_int is not None
        results.append(record)
    return _dedupe_by_normalized_email(results)


async def list_ticket_requester_options(
    company_id: int,
    *,
    current_staff_id: int | None = None,
    current_user_id: int | None = None,
) -> list[dict[str, Any]]:
    """Return the enabled staff who can be chosen as a ticket's requester.

    People outside the company's email domains cannot be chosen. A ticket's
    current requester stays, so saving other changes never clears them.
    """
    email_domains = set(await companies_repo.get_email_domains_for_company(company_id))
    return [
        option
        for option in await list_enabled_staff_users(company_id)
        if not is_outside_email_domains(option.get("email"), email_domains)
        or (current_staff_id is not None and option.get("staff_id") == current_staff_id)
        or (current_user_id is not None and option.get("user_id") == current_user_id)
    ]


async def get_enabled_staff_requester(
    company_id: int, staff_id: int
) -> dict[str, Any] | None:
    options = await list_ticket_requester_options(company_id)
    for option in options:
        if option.get("staff_id") == staff_id:
            return option
    return None


async def list_staff_with_users(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            s.id AS staff_id,
            s.first_name,
            s.last_name,
            s.email,
            s.enabled,
            u.id AS user_id
        FROM staff AS s
        LEFT JOIN users AS u
            ON u.company_id = s.company_id
           AND LOWER(u.email) = LOWER(s.email)
        WHERE s.company_id = %s
        ORDER BY s.last_name, s.first_name, s.email
        """,
        (company_id,),
    )
    return _staff_user_options(rows)


async def list_staff_with_users_by_company(
    company_ids: Iterable[int],
) -> dict[int, list[dict[str, Any]]]:
    """:func:`list_staff_with_users` for many companies in one query."""
    identifiers = sorted({int(company_id) for company_id in company_ids})
    if not identifiers:
        return {}
    rows = await db.fetch_all(
        "SELECT s.company_id, s.id AS staff_id, s.first_name, s.last_name, s.email, "  # nosec B608
        "s.enabled, u.id AS user_id "
        "FROM staff AS s "
        "LEFT JOIN users AS u ON u.company_id = s.company_id AND LOWER(u.email) = LOWER(s.email) "
        "WHERE s.company_id IN ("
        + ", ".join(["%s"] * len(identifiers))
        + ") ORDER BY s.last_name, s.first_name, s.email",
        tuple(identifiers),
    )
    by_company: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        by_company.setdefault(int(row["company_id"]), []).append(row)
    return {company_id: _staff_user_options(group) for company_id, group in by_company.items()}


def _staff_user_options(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for row in rows:
        staff_id = row.get("staff_id")
        email = (row.get("email") or "").strip()
        if staff_id is None or not email:
            continue
        entry: dict[str, Any] = {
            "staff_id": int(staff_id),
            "first_name": (row.get("first_name") or "").strip(),
            "last_name": (row.get("last_name") or "").strip(),
            "email": email,
            "enabled": bool(row.get("enabled")),
        }
        user_id = row.get("user_id")
        if user_id is not None:
            try:
                entry["user_id"] = int(user_id)
            except (TypeError, ValueError):
                entry["user_id"] = None
        else:
            entry["user_id"] = None
        results.append(entry)
    return results


async def link_portal_user(staff_id: int, company_id: int, user_id: int) -> bool:
    """Create the explicit staff identity link after an approved access assignment."""
    changed = await db.execute_rowcount(
        "UPDATE staff SET portal_user_id = %s WHERE id = %s AND company_id = %s "
        "AND enabled = 1 AND (portal_user_id IS NULL OR portal_user_id = %s) "
        "AND NOT EXISTS (SELECT 1 FROM staff duplicate WHERE duplicate.company_id = %s "
        "AND duplicate.portal_user_id = %s AND duplicate.enabled = 1 AND duplicate.id <> %s)",
        (user_id, staff_id, company_id, user_id, company_id, user_id, staff_id),
    )
    return changed == 1


async def list_all_staff(
    *,
    account_action: str | None = None,
    email: str | None = None,
    scheduled_from: datetime | None = None,
    scheduled_to: datetime | None = None,
    due_only: bool = False,
) -> list[dict[str, Any]]:
    conditions: list[str] = []
    params: list[Any] = []
    if account_action:
        conditions.append("s.account_action = %s")
        params.append(account_action)
    if email:
        conditions.append("LOWER(s.email) LIKE %s")
        params.append(f"%{email.lower()}%")
    if scheduled_from is not None:
        conditions.append("e.scheduled_for_utc >= %s")
        params.append(_coerce_datetime(scheduled_from))
    if scheduled_to is not None:
        conditions.append("e.scheduled_for_utc <= %s")
        params.append(_coerce_datetime(scheduled_to))
    if due_only:
        conditions.append("e.scheduled_for_utc IS NOT NULL")
        conditions.append("e.scheduled_for_utc <= %s")
        conditions.append(
            "LOWER(COALESCE(e.state, '')) IN ('approved', 'offboarding_approved')"
        )
        params.append(datetime.now(timezone.utc).replace(tzinfo=None))
    where_clause = " AND ".join(conditions)
    sql = """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        LEFT JOIN (
            SELECT e1.* FROM staff_onboarding_workflow_executions AS e1
            INNER JOIN (
                SELECT staff_id, MAX(id) AS max_id
                FROM staff_onboarding_workflow_executions
                GROUP BY staff_id
            ) AS latest ON e1.id = latest.max_id
        ) AS e ON e.staff_id = s.id
    """
    if where_clause:
        sql += f" WHERE {where_clause}"
    sql += " ORDER BY s.company_id, s.last_name, s.first_name"
    rows = await db.fetch_all(sql, tuple(params))
    mapped_rows = [_map_staff_row(row) for row in rows]
    if not mapped_rows:
        return mapped_rows
    grouped_by_company: dict[int, list[int]] = {}
    for row in mapped_rows:
        company_id = row.get("company_id")
        staff_id = row.get("id")
        if company_id is None or staff_id is None:
            continue
        grouped_by_company.setdefault(int(company_id), []).append(int(staff_id))
    values_by_staff = await staff_custom_fields_repo.get_staff_field_values_by_company(
        grouped_by_company
    )
    for row in mapped_rows:
        row["custom_fields"] = values_by_staff.get(int(row["id"]), {})
    return mapped_rows


async def list_all_staff_for_import(company_id: int) -> list[dict[str, Any]]:
    """Return all staff rows for a company without pagination.

    Intended only for internal import/sync operations where every existing
    record must be considered to avoid creating duplicates.
    """
    rows = await db.fetch_all(
        """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        WHERE s.company_id = %s
        ORDER BY s.id ASC
        """,
        (company_id,),
    )
    return [_map_staff_row(row) for row in rows]


async def list_staff_by_email(email: str) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        WHERE """  # nosec B608
        + email_match("s.email"),
        (email,),
    )
    return [_map_staff_row(row) for row in rows]


async def list_departments(company_id: int) -> list[str]:
    rows = await db.fetch_all(
        """
        SELECT DISTINCT department FROM staff
        WHERE company_id = %s AND department IS NOT NULL AND department <> ''
        ORDER BY department
        """,
        (company_id,),
    )
    departments = [row["department"] for row in rows if row.get("department")]
    return [str(dept) for dept in departments]


async def get_staff_by_id(staff_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        WHERE s.id = %s
        """,
        (staff_id,),
    )
    if not row:
        return None
    mapped = _map_staff_row(row)
    company_id = mapped.get("company_id")
    if company_id is not None:
        values_by_staff = await staff_custom_fields_repo.get_all_staff_field_values(
            int(company_id), [staff_id]
        )
        mapped["custom_fields"] = values_by_staff.get(staff_id, {})
    else:
        mapped["custom_fields"] = {}
    return mapped


async def update_mobile_phone(staff_id: int, mobile_phone: str) -> None:
    """Update only the mobile number on an existing staff record."""
    await db.execute(
        "UPDATE staff SET mobile_phone = %s WHERE id = %s",
        (mobile_phone, staff_id),
    )
    _staff_contact_changed()


async def set_offboarding_ticket(staff_id: int, ticket_id: int | None) -> None:
    """Link (or unlink, with ``None``) the ticket an offboarding request reports to."""
    await db.execute(
        "UPDATE staff SET offboarding_ticket_id = %s WHERE id = %s",
        (ticket_id, staff_id),
    )


async def set_offboarding_action_immediately(staff_id: int, enabled: bool) -> None:
    """Record whether an offboarding request runs its workflow once approved.

    The configured ``date_offboarded`` is kept either way; it is only the
    workflow's start time that this changes.
    """
    await db.execute(
        "UPDATE staff SET offboarding_action_immediately = %s WHERE id = %s",
        (1 if enabled else 0, staff_id),
    )


async def update_landline_phone(staff_id: int, landline_phone: str) -> None:
    """Update only the landline / direct-line number on an existing staff record."""
    await db.execute(
        "UPDATE staff SET landline_phone = %s WHERE id = %s",
        (landline_phone, staff_id),
    )
    _staff_contact_changed()


async def get_staff_by_company_and_email(
    company_id: int, email: str
) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        WHERE s.company_id = %s AND """  # nosec B608
        + email_match("s.email"),
        (company_id, email),
    )
    return _map_staff_row(row) if row else None


async def get_pending_staff_request_by_name(
    company_id: int, first_name: str, last_name: str
) -> dict[str, Any] | None:
    """Return the single staff record with no email matching the given name.

    New staff requests have no email until their directory account exists.
    Returns ``None`` when there is no match or the match is ambiguous.
    """
    rows = await db.fetch_all(
        """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        WHERE s.company_id = %s
          AND (s.email IS NULL OR TRIM(s.email) = '')
          AND LOWER(TRIM(s.first_name)) = LOWER(%s)
          AND LOWER(TRIM(s.last_name)) = LOWER(%s)
        ORDER BY s.id ASC
        LIMIT 2
        """,
        (company_id, first_name.strip(), last_name.strip()),
    )
    if len(rows) != 1:
        return None
    return _map_staff_row(rows[0])


async def set_staff_email(staff_id: int, email: str) -> None:
    """Set only the email address on a staff record."""
    await db.execute(
        "UPDATE staff SET email = %s WHERE id = %s",
        (email, staff_id),
    )
    _staff_contact_changed()


async def get_staff_by_email(email: str) -> dict[str, Any] | None:
    """Return the first staff record matching ``email`` across companies."""

    row = await db.fetch_one(
        """
        SELECT s.*, svc.code AS verification_code, svc.admin_name AS verification_admin_name
        FROM staff AS s
        LEFT JOIN staff_verification_codes AS svc ON svc.staff_id = s.id
        WHERE """  # nosec B608
        + email_match("s.email")
        + """
        ORDER BY s.enabled DESC, s.id ASC
        LIMIT 1
        """,
        (email,),
    )
    return _map_staff_row(row) if row else None


async def create_staff(
    *,
    company_id: int,
    first_name: str,
    last_name: str,
    email: str,
    mobile_phone: str | None = None,
    date_onboarded: datetime | None = None,
    date_offboarded: datetime | None = None,
    enabled: bool = True,
    is_ex_staff: bool = False,
    street: str | None = None,
    city: str | None = None,
    state: str | None = None,
    postcode: str | None = None,
    country: str | None = None,
    department: str | None = None,
    job_title: str | None = None,
    org_company: str | None = None,
    manager_name: str | None = None,
    account_action: str | None = None,
    syncro_contact_id: str | None = None,
    source: str = "manual",
    m365_last_sign_in: datetime | None = None,
    onboarding_status: str = "requested",
    onboarding_complete: bool = False,
    onboarding_completed_at: datetime | None = None,
    approval_status: str = "pending",
    requested_by_user_id: int | None = None,
    requested_by_name: str | None = None,
    requested_by_email: str | None = None,
    requested_at: datetime | None = None,
    approved_by_user_id: int | None = None,
    approved_at: datetime | None = None,
    request_notes: str | None = None,
    approval_notes: str | None = None,
) -> dict[str, Any]:
    # Requester snapshot columns are only written when supplied so staff can
    # still be created by imports/syncs that never set them.
    requested_by = {
        column: value
        for column, value in (
            ("requested_by_name", requested_by_name),
            ("requested_by_email", requested_by_email),
        )
        if value is not None
    }
    requested_by_columns = "".join(f",\n            {column}" for column in requested_by)
    requested_by_placeholders = ", %s" * len(requested_by)
    requested_by_values = list(requested_by.values())
    staff_id = await db.execute_returning_lastrowid(
        f"""
        INSERT INTO staff (
            company_id,
            first_name,
            last_name,
            email,
            mobile_phone,
            date_onboarded,
            date_offboarded,
            enabled,
            is_ex_staff,
            street,
            city,
            state,
            postcode,
            country,
            department,
            job_title,
            org_company,
            manager_name,
            account_action,
            syncro_contact_id,
            source,
            m365_last_sign_in,
            onboarding_status,
            onboarding_complete,
            onboarding_completed_at,
            approval_status,
            requested_by_user_id,
            requested_at,
            approved_by_user_id,
            approved_at,
            request_notes,
            approval_notes{requested_by_columns}
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s{requested_by_placeholders})
        """,  # nosec B608 - columns are fixed names
        (
            company_id,
            first_name,
            last_name,
            email,
            mobile_phone,
            _coerce_datetime(date_onboarded),
            _coerce_datetime(date_offboarded),
            1 if enabled else 0,
            1 if is_ex_staff else 0,
            street,
            city,
            state,
            postcode,
            country,
            department,
            job_title,
            org_company,
            manager_name,
            account_action,
            syncro_contact_id,
            source,
            _coerce_datetime(m365_last_sign_in),
            onboarding_status,
            1 if onboarding_complete else 0,
            _coerce_datetime(onboarding_completed_at),
            approval_status,
            requested_by_user_id,
            _coerce_datetime(requested_at),
            approved_by_user_id,
            _coerce_datetime(approved_at),
            request_notes,
            approval_notes,
            *requested_by_values,
        ),
    )
    if not staff_id:
        raise RuntimeError("Failed to create staff record")
    created = await db.fetch_one("SELECT * FROM staff WHERE id = %s", (staff_id,))
    if not created:
        raise RuntimeError("Failed to retrieve created staff record")
    _staff_contact_changed()
    return _map_staff_row(created)


async def update_staff(
    staff_id: int,
    *,
    company_id: int,
    first_name: str,
    last_name: str,
    email: str | None,
    mobile_phone: str | None,
    date_onboarded: datetime | None,
    date_offboarded: datetime | None,
    enabled: bool,
    is_ex_staff: bool = False,
    street: str | None,
    city: str | None,
    state: str | None,
    postcode: str | None,
    country: str | None,
    department: str | None,
    job_title: str | None,
    org_company: str | None,
    manager_name: str | None,
    account_action: str | None,
    syncro_contact_id: str | None,
    onboarding_status: str | None = None,
    onboarding_complete: bool | None = None,
    onboarding_completed_at: datetime | None = None,
    approval_status: str | None = None,
    requested_by_user_id: int | None = None,
    requested_by_name: str | None = None,
    requested_by_email: str | None = None,
    requested_at: datetime | None = None,
    approved_by_user_id: int | None = None,
    approved_at: datetime | None = None,
    request_notes: str | None = None,
    approval_notes: str | None = None,
    m365_last_sign_in: datetime | None = None,
    offboarding_out_of_office: str | None = None,
    offboarding_email_forward_to: str | None = None,
    offboarding_mailbox_grant_emails: str | None = None,
) -> dict[str, Any]:
    # Only reference the requester snapshot columns when a value is supplied so
    # routine updates (e.g. workflow status changes) never depend on them.
    requested_by_clause = ""
    requested_by_params: list[Any] = []
    if requested_by_name is not None:
        requested_by_clause += "            requested_by_name = %s,\n"
        requested_by_params.append(requested_by_name)
    if requested_by_email is not None:
        requested_by_clause += "            requested_by_email = %s,\n"
        requested_by_params.append(requested_by_email)
    await db.execute(
        f"""
        UPDATE staff
        SET
            company_id = %s,
            first_name = %s,
            last_name = %s,
            email = %s,
            mobile_phone = %s,
            date_onboarded = %s,
            date_offboarded = %s,
            enabled = %s,
            is_ex_staff = %s,
            street = %s,
            city = %s,
            state = %s,
            postcode = %s,
            country = %s,
            department = %s,
            job_title = %s,
            org_company = %s,
            manager_name = %s,
            account_action = %s,
            syncro_contact_id = %s,
            onboarding_status = COALESCE(%s, onboarding_status),
            onboarding_complete = COALESCE(%s, onboarding_complete),
            onboarding_completed_at = COALESCE(%s, onboarding_completed_at),
            approval_status = COALESCE(%s, approval_status),
            requested_by_user_id = COALESCE(%s, requested_by_user_id),
{requested_by_clause}            requested_at = COALESCE(%s, requested_at),
            approved_by_user_id = COALESCE(%s, approved_by_user_id),
            approved_at = COALESCE(%s, approved_at),
            request_notes = COALESCE(%s, request_notes),
            approval_notes = COALESCE(%s, approval_notes),
            m365_last_sign_in = COALESCE(%s, m365_last_sign_in),
            offboarding_out_of_office = COALESCE(%s, offboarding_out_of_office),
            offboarding_email_forward_to = COALESCE(%s, offboarding_email_forward_to),
            offboarding_mailbox_grant_emails = COALESCE(%s, offboarding_mailbox_grant_emails)
        WHERE id = %s
        """,  # nosec B608 - clause is built from fixed column names
        (
            company_id,
            first_name,
            last_name,
            email,
            mobile_phone,
            _coerce_datetime(date_onboarded),
            _coerce_datetime(date_offboarded),
            1 if enabled else 0,
            1 if is_ex_staff else 0,
            street,
            city,
            state,
            postcode,
            country,
            department,
            job_title,
            org_company,
            manager_name,
            account_action,
            syncro_contact_id,
            onboarding_status,
            (
                (1 if onboarding_complete else 0)
                if onboarding_complete is not None
                else None
            ),
            _coerce_datetime(onboarding_completed_at),
            approval_status,
            requested_by_user_id,
            *requested_by_params,
            _coerce_datetime(requested_at),
            approved_by_user_id,
            _coerce_datetime(approved_at),
            request_notes,
            approval_notes,
            _coerce_datetime(m365_last_sign_in),
            offboarding_out_of_office,
            offboarding_email_forward_to,
            offboarding_mailbox_grant_emails,
            staff_id,
        ),
    )
    updated = await get_staff_by_id(staff_id)
    if not updated:
        raise ValueError("Staff record not found after update")
    _staff_contact_changed()
    return updated


async def reset_staff_onboarding_status(
    staff_id: int, *, onboarding_status: str
) -> None:
    """Reset onboarding-related fields for a staff record."""
    await db.execute(
        """
        UPDATE staff
        SET onboarding_status = %s,
            onboarding_complete = 0,
            onboarding_completed_at = NULL
        WHERE id = %s
        """,
        (onboarding_status, staff_id),
    )


async def set_workflow_status(
    staff_id: int,
    *,
    onboarding_status: str,
    onboarding_complete: bool = False,
    onboarding_completed_at: datetime | None = None,
) -> None:
    """Record a workflow's progress without touching the rest of the record.

    Someone may edit the staff member, or a workflow step may delete them,
    while a workflow runs, so only the status columns are written."""
    await db.execute(
        """
        UPDATE staff
        SET onboarding_status = %s,
            onboarding_complete = %s,
            onboarding_completed_at = %s
        WHERE id = %s
        """,
        (
            onboarding_status,
            1 if onboarding_complete else 0,
            _coerce_datetime(onboarding_completed_at),
            staff_id,
        ),
    )


async def mark_offboarding_completed(
    staff_id: int, *, onboarding_status: str, date_offboarded: datetime | None
) -> None:
    """Record a finished offboarding; ``None`` keeps the stored offboard date."""
    await db.execute(
        """
        UPDATE staff
        SET onboarding_status = %s,
            onboarding_complete = 0,
            enabled = 0,
            is_ex_staff = 1,
            account_action = 'Offboard Completed',
            date_offboarded = COALESCE(%s, date_offboarded)
        WHERE id = %s
        """,
        (onboarding_status, _coerce_datetime(date_offboarded), staff_id),
    )
    _staff_contact_changed()


async def set_email_if_blank(staff_id: int, email: str) -> None:
    """Store the address a workflow created for someone who had none."""
    await db.execute(
        "UPDATE staff SET email = %s WHERE id = %s AND (email IS NULL OR email = '')",
        (email, staff_id),
    )
    _staff_contact_changed()


async def set_offboarding_extras(
    staff_id: int,
    *,
    out_of_office: str | None,
    email_forward_to: str | None,
    mailbox_grant_emails: str | None,
) -> None:
    """Replace the mailbox choices of an offboarding request.

    ``update_staff`` keeps the stored value when given ``None``, so choices
    from an earlier denied or cancelled request would carry over."""
    await db.execute(
        """
        UPDATE staff
        SET offboarding_out_of_office = %s,
            offboarding_email_forward_to = %s,
            offboarding_mailbox_grant_emails = %s
        WHERE id = %s
        """,
        (out_of_office, email_forward_to, mailbox_grant_emails, staff_id),
    )


async def list_overdue_approvals(
    *, requested_before: datetime, requested_after: datetime, limit: int = 50
) -> list[dict[str, Any]]:
    """Staff awaiting on/offboarding approval that nobody was alerted about."""
    rows = await db.fetch_all(
        """
        SELECT *
        FROM staff
        WHERE onboarding_status IN ('awaiting_approval', 'offboarding_awaiting_approval')
          AND requested_at IS NOT NULL
          AND requested_at < %s
          AND requested_at > %s
          AND (approval_escalated_at IS NULL OR approval_escalated_at < requested_at)
        ORDER BY requested_at ASC, id ASC
        LIMIT %s
        """,
        (_coerce_datetime(requested_before), _coerce_datetime(requested_after), int(limit)),
    )
    return [_map_staff_row(row) for row in rows]


async def mark_approval_escalated(staff_id: int, *, escalated_at: datetime) -> None:
    await db.execute(
        "UPDATE staff SET approval_escalated_at = %s WHERE id = %s",
        (_coerce_datetime(escalated_at), staff_id),
    )


async def mark_scheduled_workflow_cancelled(
    staff_id: int, *, onboarding_status: str, clear_offboarding: bool
) -> None:
    """Record that a scheduled on/offboarding was cancelled before it ran."""
    if clear_offboarding:
        await db.execute(
            """
            UPDATE staff
            SET onboarding_status = %s,
                account_action = NULL,
                date_offboarded = NULL,
                offboarding_out_of_office = NULL,
                offboarding_email_forward_to = NULL,
                offboarding_mailbox_grant_emails = NULL
            WHERE id = %s
            """,
            (onboarding_status, staff_id),
        )
    else:
        await db.execute(
            "UPDATE staff SET onboarding_status = %s WHERE id = %s",
            (onboarding_status, staff_id),
        )


async def delete_staff(staff_id: int) -> None:
    await db.execute("DELETE FROM staff_licenses WHERE staff_id = %s", (staff_id,))
    await db.execute("DELETE FROM staff WHERE id = %s", (staff_id,))
    _staff_contact_changed()


async def update_m365_last_sign_in(
    staff_id: int, last_sign_in: datetime | None
) -> None:
    """Update only the m365_last_sign_in field for a staff record."""
    await db.execute(
        "UPDATE staff SET m365_last_sign_in = %s WHERE id = %s",
        (_coerce_datetime(last_sign_in), staff_id),
    )


async def update_m365_on_premises_sid(staff_id: int, sid: str | None) -> None:
    """Store the M365 on-premises security identifier for a staff record.

    A blank value clears it: the account is cloud-only or no longer synced
    from Active Directory."""
    value = str(sid or "").strip() or None
    await db.execute(
        "UPDATE staff SET m365_on_premises_sid = %s WHERE id = %s",
        (value, staff_id),
    )


async def delete_m365_staff_not_in(company_id: int, keep_emails: set[str]) -> int:
    """Delete M365-sourced staff for the company whose emails are not in *keep_emails*.

    Returns the number of records deleted.
    """
    rows = await db.fetch_all(
        "SELECT id, email FROM staff WHERE company_id = %s AND source = 'm365'",
        (company_id,),
    )
    to_delete = [
        int(row["id"])
        for row in rows
        if (row.get("email") or "").lower() not in keep_emails
    ]
    for staff_id in to_delete:
        await db.execute("DELETE FROM staff_licenses WHERE staff_id = %s", (staff_id,))
        await db.execute("DELETE FROM staff WHERE id = %s", (staff_id,))
    if to_delete:
        _staff_contact_changed()
    return len(to_delete)


async def list_active_staff_for_offboarding(
    company_id: int, *, exclude_staff_id: int | None = None
) -> list[dict[str, Any]]:
    """Return enabled, non-ex-staff members for the given company.

    Used to populate email-forwarding and mailbox-access dropdowns on the
    offboarding request form. Optionally excludes the staff member being
    offboarded.
    """
    conditions = ["s.company_id = %s", "s.enabled = 1", "s.is_ex_staff = 0"]
    params: list[Any] = [company_id]
    if exclude_staff_id is not None:
        conditions.append("s.id != %s")
        params.append(exclude_staff_id)
    where = " AND ".join(conditions)
    rows = await db.fetch_all(
        f"""
        SELECT s.id, s.first_name, s.last_name, s.email
        FROM staff AS s
        WHERE {where}
        ORDER BY s.last_name, s.first_name, s.email
        """,  # nosec B608
        tuple(params),
    )
    return _dedupe_by_normalized_email([dict(row) for row in rows])


async def set_enabled(staff_id: int, enabled: bool) -> None:
    await db.execute(
        "UPDATE staff SET enabled = %s WHERE id = %s",
        (1 if enabled else 0, staff_id),
    )
    _staff_contact_changed()


async def upsert_verification_code(
    staff_id: int, *, code: str, admin_name: str | None
) -> None:
    await db.execute(
        """
        INSERT INTO staff_verification_codes (staff_id, code, admin_name, created_at)
        VALUES (%s, %s, %s, UTC_TIMESTAMP())
        ON DUPLICATE KEY UPDATE
            code = VALUES(code),
            admin_name = VALUES(admin_name),
            created_at = VALUES(created_at)
        """,
        (staff_id, code, admin_name),
    )


async def purge_expired_verification_codes(ttl_minutes: int = 5) -> None:
    await db.execute(
        "DELETE FROM staff_verification_codes WHERE created_at < (UTC_TIMESTAMP() - INTERVAL %s MINUTE)",
        (ttl_minutes,),
    )


async def get_verification_by_code(code: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM staff_verification_codes WHERE code = %s",
        (code,),
    )
    return dict(row) if row else None


async def list_staff_email_statuses(company_id: int) -> list[dict[str, Any]]:
    """Return every staff email for a company with its enabled/ex-staff flags."""
    rows = await db.fetch_all(
        """
        SELECT s.email, s.enabled, s.is_ex_staff
        FROM staff AS s
        WHERE s.company_id = %s AND s.email IS NOT NULL AND s.email != ''
        """,
        (company_id,),
    )
    return [dict(row) for row in rows]


_FILL_BLANK_SQL = {
    "mobile_phone": "UPDATE staff SET mobile_phone = %s WHERE id = %s AND (mobile_phone IS NULL OR mobile_phone = '')",
    "landline_phone": "UPDATE staff SET landline_phone = %s WHERE id = %s AND (landline_phone IS NULL OR landline_phone = '')",
    "email": "UPDATE staff SET email = %s WHERE id = %s AND (email IS NULL OR email = '')",
    "job_title": "UPDATE staff SET job_title = %s WHERE id = %s AND (job_title IS NULL OR job_title = '')",
}


async def fill_blank_contact_fields(staff_id: int, values: dict[str, str | None]) -> list[str]:
    """Copy ``values`` into the staff member's empty contact fields only.

    Fields that already hold something are left alone. Returns the names of
    the fields that were filled.
    """
    current = await get_staff_by_id(staff_id)
    if not current:
        return []
    filled: list[str] = []
    for field, sql in _FILL_BLANK_SQL.items():
        value = str(values.get(field) or "").strip()
        if value and not str(current.get(field) or "").strip():
            await db.execute(sql, (value, staff_id))
            filled.append(field)
    if filled:
        _staff_contact_changed()
    return filled
