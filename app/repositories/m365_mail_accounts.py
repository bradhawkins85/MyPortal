from __future__ import annotations
import json

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


def _make_aware(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


def _normalise_account(row: dict[str, Any]) -> dict[str, Any]:
    account = dict(row)
    for key in (
        "id", "company_id", "auth_company_id", "auth_connection_id",
        "scheduled_task_id", "priority",
    ):
        if key in account and account[key] is not None:
            account[key] = int(account[key])
    for key in (
        "process_unread_only",
        "mark_as_read",
        "delete_after_import",
        "sync_known_only",
        "active",
        "app_fallback_enabled",
        "mailbox_app_authorized",
    ):
        if key in account:
            account[key] = bool(int(account[key]))
    for key in ("last_synced_at", "token_expires_at", "created_at", "updated_at"):
        if key in account:
            account[key] = _make_aware(account.get(key))
    raw_filter = account.get("filter_query")
    if isinstance(raw_filter, (bytes, bytearray)):
        raw_filter = raw_filter.decode("utf-8", errors="ignore")
    if isinstance(raw_filter, str):
        trimmed = raw_filter.strip()
        if not trimmed:
            account["filter_query"] = None
        else:
            try:
                account["filter_query"] = json.loads(trimmed)
            except json.JSONDecodeError:
                account["filter_query"] = None
    elif raw_filter is None:
        account["filter_query"] = None
    return account


async def list_accounts() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT * FROM m365_mail_accounts ORDER BY priority ASC, name ASC, id ASC"
    )
    return [_normalise_account(row) for row in rows]


async def get_account(account_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM m365_mail_accounts WHERE id = %s",
        (account_id,),
    )
    return _normalise_account(row) if row else None


async def get_dmarc_account(
    *, company_id: int | None = None, exclude_account_id: int | None = None
) -> dict[str, Any] | None:
    sql = "SELECT * FROM m365_mail_accounts WHERE import_purpose = 'dmarc'"
    params: list[Any] = []
    if company_id is not None:
        sql += " AND company_id = %s"
        params.append(company_id)
    if exclude_account_id is not None:
        sql += " AND id <> %s"
        params.append(exclude_account_id)
    sql += " ORDER BY active DESC, id ASC LIMIT 1"
    row = await db.fetch_one(sql, tuple(params))
    return _normalise_account(row) if row else None


async def list_dmarc_accounts(*, company_id: int | None = None) -> list[dict[str, Any]]:
    """Return DMARC mailboxes, including global accounts when company scoped."""
    sql = """
        SELECT * FROM m365_mail_accounts
        WHERE import_purpose = 'dmarc'
    """
    params: tuple[Any, ...]
    if company_id is None:
        params = ()
    else:
        sql += " AND (company_id = %s OR company_id IS NULL)"
        params = (company_id,)
    sql += " ORDER BY active DESC, priority ASC, name ASC, id ASC"
    rows = await db.fetch_all(sql, params)
    return [_normalise_account(row) for row in rows]


async def create_account(
    *,
    name: str,
    company_id: int | None,
    user_principal_name: str,
    mailbox_type: str,
    folder: str,
    schedule_cron: str,
    filter_query: str | None,
    process_unread_only: bool,
    mark_as_read: bool,
    delete_after_import: bool,
    sync_known_only: bool,
    active: bool,
    scheduled_task_id: int | None = None,
    priority: int = 100,
    import_purpose: str = "support_ticket",
) -> dict[str, Any]:
    account_id = await db.execute_returning_lastrowid(
        """
        INSERT INTO m365_mail_accounts (
            company_id,
            name,
            user_principal_name,
            mailbox_type,
            folder,
            process_unread_only,
            mark_as_read,
            delete_after_import,
            sync_known_only,
            schedule_cron,
            filter_query,
            active,
            scheduled_task_id,
            priority,
            import_purpose
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            company_id,
            name,
            user_principal_name,
            mailbox_type,
            folder,
            1 if process_unread_only else 0,
            1 if mark_as_read else 0,
            1 if delete_after_import else 0,
            1 if sync_known_only else 0,
            schedule_cron,
            filter_query,
            1 if active else 0,
            scheduled_task_id,
            priority,
            import_purpose,
        ),
    )
    created = await get_account(int(account_id)) if account_id else None
    return created or {}


async def update_account(account_id: int, **fields: Any) -> dict[str, Any] | None:
    if not fields:
        return await get_account(account_id)
    assignments: list[str] = []
    params: list[Any] = []
    allowed = {
        "name",
        "company_id",
        "tenant_id",
        "auth_company_id",
        "auth_connection_id",
        "auth_tenant_id",
        "auth_binding_status",
        "app_fallback_enabled",
        "mailbox_app_authorized",
        "user_principal_name",
        "mailbox_type",
        "folder",
        "schedule_cron",
        "filter_query",
        "process_unread_only",
        "mark_as_read",
        "delete_after_import",
        "sync_known_only",
        "active",
        "scheduled_task_id",
        "last_synced_at",
        "priority",
        "import_purpose",
        "refresh_token",
        "access_token",
        "token_expires_at",
        "oauth_client_id", "oauth_authority", "oauth_account_id", "oauth_scopes",
        "oauth_connection_version",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(
            f"Unsupported Microsoft 365 mail account fields: {', '.join(sorted(unknown))}"
        )
    for key, value in fields.items():
        if key in {
            "process_unread_only",
            "mark_as_read",
            "delete_after_import",
            "sync_known_only",
            "active",
            "app_fallback_enabled",
            "mailbox_app_authorized",
        }:
            assignments.append(f"{key} = %s")
            params.append(1 if value else 0)
        elif key in ("last_synced_at", "token_expires_at"):
            assignments.append(f"{key} = %s")
            if isinstance(value, datetime):
                params.append(value.replace(tzinfo=None))
            else:
                params.append(value)
        elif key == "priority":
            assignments.append("priority = %s")
            params.append(int(value))
        else:
            assignments.append(f"{key} = %s")
            params.append(value)
    if not assignments:
        return await get_account(account_id)
    assignments.append("updated_at = UTC_TIMESTAMP(6)")
    params.append(account_id)
    await db.execute(  # nosec B608
        f"UPDATE m365_mail_accounts SET {', '.join(assignments)} WHERE id = %s",  # nosec B608
        tuple(params),
    )
    return await get_account(account_id)


async def get_verified_auth_connection(account: dict[str, Any]) -> dict[str, Any] | None:
    """Return only the explicitly bound, active and tenant-verified connection.

    This deliberately performs no discovery by mailbox name or tenant probing.
    """
    connection_id = account.get("auth_connection_id")
    tenant_id = str(account.get("auth_tenant_id") or account.get("tenant_id") or "").strip()
    if not connection_id or not tenant_id:
        return None
    row = await db.fetch_one(
        """SELECT id, company_id, tenant_id, version, state
           FROM m365_connections
           WHERE id = %s AND state = 'active' AND verification_tenant = 1
             AND verified_at IS NOT NULL AND tenant_id = %s""",
        (int(connection_id), tenant_id),
    )
    return dict(row) if row else None


async def update_account_tokens(
    account_id: int,
    *,
    tenant_id: str | None,
    refresh_token: str | None,
    access_token: str | None,
    token_expires_at: datetime | None,
    oauth_client_id: str | None = None,
    oauth_authority: str | None = None,
    oauth_account_id: str | None = None,
    oauth_scopes: str | None = None,
    oauth_connection_version: int | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any] | None:
    """Update only the OAuth token columns for a mail account."""
    expires_value = None
    if isinstance(token_expires_at, datetime):
        expires_value = token_expires_at.replace(tzinfo=None)
    revision_clause = "" if expected_revision is None else " AND token_revision = %s"
    params: list[Any] = [tenant_id, tenant_id, refresh_token, access_token, expires_value,
                         oauth_client_id, oauth_authority, oauth_account_id,
                         oauth_scopes, oauth_connection_version, account_id]
    if expected_revision is not None:
        params.append(expected_revision)
    await db.execute(
        """
        UPDATE m365_mail_accounts
        SET tenant_id = %s,
            auth_tenant_id = %s,
            auth_binding_status = 'verified',
            refresh_token = %s,
            access_token = %s,
            token_expires_at = %s,
            oauth_client_id = COALESCE(%s, oauth_client_id),
            oauth_authority = COALESCE(%s, oauth_authority),
            oauth_account_id = COALESCE(%s, oauth_account_id),
            oauth_scopes = COALESCE(%s, oauth_scopes),
            oauth_connection_version = COALESCE(%s, oauth_connection_version),
            token_revision = token_revision + 1,
            updated_at = UTC_TIMESTAMP(6)
        WHERE id = %s
        """ + revision_clause,  # nosec B608
        tuple(params),
    )
    return await get_account(account_id)


async def clear_account_tokens(account_id: int) -> dict[str, Any] | None:
    """Remove the per-account OAuth tokens (disconnect)."""
    await db.execute(
        """
        UPDATE m365_mail_accounts
        SET tenant_id = NULL,
            refresh_token = NULL,
            access_token = NULL,
            token_expires_at = NULL,
            updated_at = UTC_TIMESTAMP(6)
        WHERE id = %s
        """,
        (account_id,),
    )
    return await get_account(account_id)


async def delete_account(account_id: int) -> None:
    await db.execute("DELETE FROM m365_mail_accounts WHERE id = %s", (account_id,))


def _json_dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, default=str, separators=(",", ":"))


def _json_loads(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="ignore")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return None


def _normalise_sync_history(row: dict[str, Any]) -> dict[str, Any]:
    history = dict(row)
    for key in (
        "id",
        "account_id",
        "processed",
        "created_count",
        "attached_count",
        "ignored_count",
        "error_count",
    ):
        if key in history and history[key] is not None:
            history[key] = int(history[key])
    for key in ("started_at", "completed_at", "created_at"):
        if key in history:
            history[key] = _make_aware(history.get(key))
    history["errors"] = _json_loads(history.get("errors")) or []
    history["message_actions"] = _json_loads(history.get("message_actions")) or []
    return history


async def record_sync_history(
    *,
    account_id: int,
    status: str,
    processed: int,
    created_count: int,
    attached_count: int,
    ignored_count: int,
    error_count: int,
    errors: list[dict[str, Any]],
    message_actions: list[dict[str, Any]],
    started_at: datetime,
    completed_at: datetime,
) -> dict[str, Any] | None:
    history_id = await db.execute_returning_lastrowid(
        """
        INSERT INTO m365_mail_sync_history (
            account_id, status, processed, created_count, attached_count,
            ignored_count, error_count, errors, message_actions, started_at, completed_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            account_id,
            status,
            int(processed or 0),
            int(created_count or 0),
            int(attached_count or 0),
            int(ignored_count or 0),
            int(error_count or 0),
            _json_dumps(errors or []),
            _json_dumps(message_actions or []),
            (
                started_at.replace(tzinfo=None)
                if isinstance(started_at, datetime)
                else started_at
            ),
            (
                completed_at.replace(tzinfo=None)
                if isinstance(completed_at, datetime)
                else completed_at
            ),
        ),
    )
    if not history_id:
        return None
    return await get_sync_history(int(history_id))


async def get_sync_history(history_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM m365_mail_sync_history WHERE id = %s",
        (history_id,),
    )
    return _normalise_sync_history(row) if row else None


async def list_sync_history(
    account_id: int,
    *,
    limit: int = 50,
    offset: int = 0,
    since: datetime | None = None,
) -> list[dict[str, Any]]:
    bounded_limit = max(1, min(int(limit or 50), 500))
    bounded_offset = max(0, int(offset or 0))
    if since is None:
        rows = await db.fetch_all(
            """
            SELECT *
            FROM m365_mail_sync_history
            WHERE account_id = %s
            ORDER BY completed_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            (account_id, bounded_limit, bounded_offset),
        )
    else:
        rows = await db.fetch_all(
            """
            SELECT *
            FROM m365_mail_sync_history
            WHERE account_id = %s AND completed_at >= %s
            ORDER BY completed_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            (account_id, _to_naive_utc(since), bounded_limit, bounded_offset),
        )
    return [_normalise_sync_history(row) for row in rows]


async def count_sync_history(
    account_id: int, *, since: datetime | None = None
) -> int:
    if since is None:
        row = await db.fetch_one(
            "SELECT COUNT(*) AS total FROM m365_mail_sync_history WHERE account_id = %s",
            (account_id,),
        )
    else:
        row = await db.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM m365_mail_sync_history
            WHERE account_id = %s AND completed_at >= %s
            """,
            (account_id, _to_naive_utc(since)),
        )
    return int((row or {}).get("total") or 0)


def _to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.replace(tzinfo=None)


def _normalise_message(row: dict[str, Any]) -> dict[str, Any]:
    message = dict(row)
    for key in ("id", "account_id", "ticket_id"):
        if key in message and message[key] is not None:
            message[key] = int(message[key])
    for key in ("processed_at", "created_at"):
        if key in message:
            message[key] = _make_aware(message.get(key))
    return message


async def get_message(account_id: int, message_uid: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT *
        FROM m365_mail_account_messages
        WHERE account_id = %s AND message_uid = %s
        """,
        (account_id, message_uid),
    )
    return _normalise_message(row) if row else None


async def delete_message(account_id: int, message_uid: str) -> None:
    await db.execute(
        """
        DELETE FROM m365_mail_account_messages
        WHERE account_id = %s AND message_uid = %s
        """,
        (account_id, message_uid),
    )


async def upsert_message(
    *,
    account_id: int,
    message_uid: str,
    status: str,
    ticket_id: int | None,
    error: str | None,
    processed_at: datetime | None,
) -> None:
    await db.execute(
        """
        INSERT INTO m365_mail_account_messages (
            account_id,
            message_uid,
            status,
            ticket_id,
            error,
            processed_at
        ) VALUES (%s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            status = VALUES(status),
            ticket_id = VALUES(ticket_id),
            error = VALUES(error),
            processed_at = VALUES(processed_at)
        """,
        (
            account_id,
            message_uid,
            status,
            ticket_id,
            error,
            (
                processed_at.replace(tzinfo=None)
                if isinstance(processed_at, datetime)
                else processed_at
            ),
        ),
    )
