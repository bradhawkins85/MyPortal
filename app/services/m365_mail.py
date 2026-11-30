from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from importlib import import_module
from typing import Any, Mapping
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

import httpx

from app.services.monitored_http import monitored_client

from app.core.config import get_settings
from app.core.logging import log_error, log_info
from app.repositories import m365_mail_accounts as mail_repo
from app.repositories import scheduled_tasks as scheduled_tasks_repo
from app.repositories import tickets as tickets_repo
from app.security.encryption import decrypt_secret, encrypt_secret
from app.services import m365 as m365_service
from app.services import modules as modules_service
from app.services import ticket_attachments as ticket_attachments_service
from app.services import tickets as tickets_service
from app.services import dmarc as dmarc_service
from app.services.m365 import M365Error

# Reuse filter helpers from the IMAP module so we share the same filter DSL.
from app.services.imap import (
    _build_attachment_only_reply_body,
    _add_email_cc_watchers,
    _inbound_mailbox_addresses,
    _evaluate_filter,
    _extract_domains,
    _extract_email_addresses,
    _extract_message_ids,
    _extract_ticket_number_from_subject,
    _find_existing_ticket_for_reply,
    _resolve_existing_reply_author_id,
    _int_or_none,
    _is_any_email_address_known,
    _link_marketing_campaign_reply,
    _match_marketing_campaign_reply,
    _normalise_bool,
    _normalise_filter,
    _normalise_ticket_external_reference,
    _normalise_priority,
    _normalise_string,
    _sanitize_inbound_reply_body,
    _resolve_ticket_entities,
    _save_email_attachment,
    _CID_REFERENCE_PATTERN,
)

_MODULE_SLUG = "m365-mail"

_403_ERROR_MESSAGE = (
    "Mail sync failed (403 Forbidden). Access to the mailbox was denied. "
    "This may be because mailbox access is restricted by an Exchange Online "
    "policy, the mailbox does not exist, or the enterprise app has not been "
    "granted access. Verify that the enterprise app has Mail.ReadWrite "
    "application permission and that no Exchange Online access policies "
    "are blocking access. A Global Administrator may need to grant admin "
    "consent or update Exchange application access policies, then retry the sync."
)

# Delegated OAuth scopes for the per-account sign-in flow. Mail.ReadWrite
# covers the signed-in user's mailbox; Mail.ReadWrite.Shared covers shared or
# delegated mailboxes that user can access. offline_access provides the refresh
# token we store for background syncs.
DELEGATED_MAIL_SCOPE = (
    "https://graph.microsoft.com/Mail.ReadWrite "
    "https://graph.microsoft.com/Mail.ReadWrite.Shared "
    "https://graph.microsoft.com/User.Read "
    "offline_access openid profile"
)


# ---------------------------------------------------------------------------
# Per-account delegated token helpers
# ---------------------------------------------------------------------------


def _account_has_delegated_tokens(account: Mapping[str, Any]) -> bool:
    """Return True when an account stores its own refresh token."""
    return bool(account.get("refresh_token"))


def account_auth_status(account: Mapping[str, Any]) -> str:
    """Return a human-readable auth status string for the account."""
    if _account_has_delegated_tokens(account):
        return "signed_in"
    if account.get("auth_binding_status") == "repair_required":
        return "repair_required"
    if account.get("auth_connection_id") or (
        "auth_connection_id" not in account and account.get("company_id")
    ):
        return "company_credentials"
    return "not_configured"


def _parse_graph_datetime(value: Any) -> datetime | None:
    """Return a timezone-aware UTC datetime for database or Graph values."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _message_changed_since(
    message: Mapping[str, Any], last_synced_at: datetime | None
) -> bool:
    """Whether Graph reports that a message changed after the prior sync cursor."""
    if last_synced_at is None:
        return False
    modified_at = _parse_graph_datetime(message.get("lastModifiedDateTime"))
    return modified_at is not None and modified_at >= last_synced_at


def _message_marker_matches_uid(
    message: Mapping[str, Any] | None, message_uid: str
) -> bool:
    """Return whether an import marker has the exact case-sensitive Graph id."""
    if not message:
        return False
    stored_uid = message.get("message_uid")
    # Repository rows always include message_uid.  Retain compatibility with
    # partial mappings supplied by integrations and older tests.
    return stored_uid is None or stored_uid == message_uid


def enrich_account_response(account: dict[str, Any]) -> dict[str, Any]:
    """Add computed fields before returning an account to the API/template."""
    account = dict(account)
    account["auth_status"] = account_auth_status(account)
    # Never leak tokens to the frontend
    account.pop("refresh_token", None)
    account.pop("access_token", None)
    return account


async def store_delegated_tokens(
    account_id: int,
    *,
    tenant_id: str,
    refresh_token: str,
    access_token: str,
    expires_at: datetime | None,
    client_id: str,
    authority: str,
    account_id_claim: str | None,
    scopes: str,
    connection_version: int | None,
) -> dict[str, Any] | None:
    """Store encrypted delegated OAuth tokens on a mail account."""
    return await mail_repo.update_account_tokens(
        account_id,
        tenant_id=tenant_id,
        refresh_token=encrypt_secret(refresh_token),
        access_token=encrypt_secret(access_token),
        token_expires_at=expires_at,
        oauth_client_id=client_id, oauth_authority=authority,
        oauth_account_id=account_id_claim, oauth_scopes=scopes,
        oauth_connection_version=connection_version,
    )


async def clear_delegated_tokens(account_id: int) -> dict[str, Any] | None:
    """Remove per-account delegated tokens (disconnect)."""
    return await mail_repo.clear_account_tokens(account_id)


async def validate_mailbox_access(
    access_token: str,
    mailbox: str,
    *,
    signed_in_address: str | None = None,
) -> None:
    """Verify that the delegated identity can access the configured mailbox."""
    normalized = _normalise_string(mailbox)
    if not normalized:
        raise ValueError("Mailbox address is required")
    signed_in = _normalise_string(signed_in_address).casefold()
    mailbox_path = (
        "me"
        if signed_in and signed_in == normalized.casefold()
        else f"users/{quote(normalized, safe='')}"
    )
    await _graph_get(
        access_token,
        f"{_GRAPH_BASE}/{mailbox_path}/mailFolders/inbox?$select=id",
    )


async def _acquire_delegated_access_token(
    account: Mapping[str, Any], *, force_refresh: bool = False
) -> str:
    """Acquire a Graph API access token using the account's own delegated tokens.

    If the cached access token is still valid it is returned immediately.
    Otherwise the stored refresh token is exchanged for a new access token at
    the Microsoft token endpoint.  The new tokens are persisted (encrypted)
    back to the database.

    Raises ``M365Error`` when the refresh token exchange fails.
    """
    account_id = int(account["id"])

    # Try the cached access token (5-minute safety margin)
    cached_token = account.get("access_token")
    expires_at = account.get("token_expires_at")
    if not force_refresh and cached_token and expires_at:
        margin = datetime.now(timezone.utc) + timedelta(minutes=5)
        if expires_at > margin:
            return decrypt_secret(cached_token)

    refresh_token = account.get("refresh_token")
    if not refresh_token:
        raise M365Error("No delegated refresh token stored for this mail account")

    tenant_id = _normalise_string(account.get("tenant_id"))
    if not tenant_id:
        raise M365Error("No tenant ID stored for this mail account")

    decrypted_refresh = decrypt_secret(refresh_token)

    # Use the PKCE public client to exchange the refresh token — no
    # client_secret required (public client flow).
    token_endpoint = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    originating_client = _normalise_string(account.get("oauth_client_id"))
    # Legacy rows deliberately keep their existing working behaviour until an
    # administrator reconnects; newly authorised rows never consult globals.
    client_id = originating_client or await m365_service.get_effective_pkce_client_id()
    data = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": decrypted_refresh,
        "scope": _normalise_string(account.get("oauth_scopes")) or DELEGATED_MAIL_SCOPE,
    }
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.post(token_endpoint, data=data)

    if response.status_code != 200:
        log_error(
            "Failed to refresh delegated token for M365 mail account",
            account_id=account_id,
            status=response.status_code,
            body=response.text[:500] if response.text else "",
        )
        raise M365Error(
            "Unable to refresh delegated access token. "
            "The user may need to sign in again.",
            http_status=response.status_code,
        )

    payload = response.json()
    new_access = str(payload.get("access_token", ""))
    if not new_access:
        raise M365Error("Microsoft did not return a delegated access token")
    new_refresh = payload.get("refresh_token")
    expires_in = payload.get("expires_in")
    new_expires: datetime | None = None
    if isinstance(expires_in, (int, float)):
        new_expires = datetime.now(timezone.utc) + timedelta(seconds=float(expires_in))

    # Persist the refreshed tokens.  When the token endpoint returns a new
    # refresh_token, encrypt and store it.  Otherwise keep the original.
    stored_refresh = encrypt_secret(str(new_refresh)) if new_refresh else refresh_token
    await mail_repo.update_account_tokens(
        account_id,
        tenant_id=tenant_id,
        refresh_token=stored_refresh,
        access_token=encrypt_secret(new_access),
        token_expires_at=new_expires,
        expected_revision=int(account.get("token_revision") or 0),
    )

    return new_access


# ---------------------------------------------------------------------------
# Account management
# ---------------------------------------------------------------------------


async def list_accounts() -> list[dict[str, Any]]:
    accounts = await mail_repo.list_accounts()
    return [enrich_account_response(a) for a in accounts]


async def get_account(account_id: int) -> dict[str, Any] | None:
    account = await mail_repo.get_account(account_id)
    return enrich_account_response(account) if account else None


async def _ensure_scheduled_task(account: Mapping[str, Any]) -> Mapping[str, Any]:
    scheduler_service = import_module("app.services.scheduler").scheduler_service

    account_id = account.get("id")
    if account_id is None:
        return account
    account_name = _normalise_string(
        account.get("name"), default=f"Mailbox {account_id}"
    )
    company_id = account.get("company_id")
    active = bool(account.get("active", True))
    cron = _normalise_string(account.get("schedule_cron"), default="*/15 * * * *")
    upn = _normalise_string(account.get("user_principal_name"))
    description = (
        f"Synchronise O365 mailbox {upn}" if upn else "Synchronise O365 mailbox"
    )
    command = f"m365_mail_sync:{account_id}"
    scheduled_task_id = account.get("scheduled_task_id")
    task = None
    if scheduled_task_id:
        task = await scheduled_tasks_repo.get_task(int(scheduled_task_id))
    if not task:
        task = await scheduled_tasks_repo.create_task(
            name=f"O365 mail sync · {account_name}",
            command=command,
            cron=cron,
            company_id=int(company_id) if isinstance(company_id, int) else None,
            description=description,
            active=active,
            exclude_from_calendar=True,
        )
    else:
        task = await scheduled_tasks_repo.update_task(
            int(task["id"]),
            name=f"O365 mail sync · {account_name}",
            command=command,
            cron=cron,
            company_id=int(company_id) if isinstance(company_id, int) else None,
            description=description,
            active=active,
            max_retries=int(task.get("max_retries") or 12),
            retry_backoff_seconds=int(task.get("retry_backoff_seconds") or 300),
            exclude_from_calendar=bool(task.get("exclude_from_calendar", True)),
        )
    if task:
        refreshed = await mail_repo.update_account(
            int(account_id),
            scheduled_task_id=(
                int(task.get("id")) if task.get("id") is not None else None
            ),
        )
        await scheduler_service.refresh()
        return refreshed or account
    await scheduler_service.refresh()
    return account


async def create_account(payload: Mapping[str, Any]) -> dict[str, Any]:
    name = _normalise_string(payload.get("name"), default="Mailbox")
    company_id = payload.get("company_id")
    if company_id is not None:
        try:
            company_id = int(company_id)
        except (TypeError, ValueError):
            raise ValueError("Company must be numeric")
    user_principal_name = _normalise_string(payload.get("user_principal_name"))
    if not user_principal_name:
        raise ValueError("User principal name (email) is required")
    mailbox_type = _normalise_string(payload.get("mailbox_type"), default="user")
    if mailbox_type not in ("user", "shared"):
        mailbox_type = "user"
    folder = _normalise_string(payload.get("folder"), default="Inbox")
    schedule_cron = _normalise_string(
        payload.get("schedule_cron"), default="*/15 * * * *"
    )
    process_unread_only = _normalise_bool(
        payload.get("process_unread_only"), default=True
    )
    mark_as_read = _normalise_bool(payload.get("mark_as_read"), default=True)
    delete_after_import = _normalise_bool(
        payload.get("delete_after_import"), default=False
    )
    if mark_as_read and delete_after_import:
        raise ValueError("Choose either marking messages as read or deleting them")
    sync_known_only = _normalise_bool(payload.get("sync_known_only"), default=False)
    active = _normalise_bool(payload.get("active"), default=True)
    priority = _normalise_priority(payload.get("priority"), default=100)
    filter_canonical, _ = _normalise_filter(payload.get("filter_query"))
    import_purpose = _normalise_string(
        payload.get("import_purpose"), default="support_ticket"
    )
    if import_purpose not in {"support_ticket", "dmarc"}:
        raise ValueError("Mailbox import purpose is invalid")
    if import_purpose == "dmarc":
        company_id = None

    account = await mail_repo.create_account(
        name=name,
        company_id=company_id,
        user_principal_name=user_principal_name,
        mailbox_type=mailbox_type,
        folder=folder or "Inbox",
        schedule_cron=schedule_cron,
        filter_query=filter_canonical,
        process_unread_only=process_unread_only,
        mark_as_read=mark_as_read,
        delete_after_import=delete_after_import,
        sync_known_only=sync_known_only,
        active=active,
        priority=priority,
        import_purpose=import_purpose,
    )
    if not account:
        raise RuntimeError("Failed to create Office 365 mail account")
    account = await _ensure_scheduled_task(account)
    try:
        await modules_service.update_module(_MODULE_SLUG, enabled=True)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to enable M365 mail module after account creation", error=str(exc)
        )
    return enrich_account_response(account)


async def update_account(account_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
    existing = await mail_repo.get_account(account_id)
    if not existing:
        raise ValueError("Account not found")
    updates: dict[str, Any] = {}
    if "name" in payload:
        updates["name"] = _normalise_string(
            payload.get("name"), default=existing.get("name") or "Mailbox"
        )
    if "company_id" in payload:
        company_value = payload.get("company_id")
        if company_value in ("", None):
            updates["company_id"] = None
        else:
            try:
                updates["company_id"] = int(company_value)
            except (TypeError, ValueError):
                raise ValueError("Company must be numeric")
    if "user_principal_name" in payload:
        updates["user_principal_name"] = _normalise_string(
            payload.get("user_principal_name"),
            default=existing.get("user_principal_name") or "",
        )
    if "mailbox_type" in payload:
        mt = _normalise_string(payload.get("mailbox_type"), default="user")
        updates["mailbox_type"] = mt if mt in ("user", "shared") else "user"
    if "folder" in payload:
        updates["folder"] = _normalise_string(payload.get("folder"), default="Inbox")
    if "schedule_cron" in payload:
        updates["schedule_cron"] = _normalise_string(
            payload.get("schedule_cron"),
            default=existing.get("schedule_cron") or "*/15 * * * *",
        )
    if "filter_query" in payload:
        filter_canonical, _ = _normalise_filter(payload.get("filter_query"))
        updates["filter_query"] = filter_canonical
    if "process_unread_only" in payload:
        updates["process_unread_only"] = _normalise_bool(
            payload.get("process_unread_only"),
            default=existing.get("process_unread_only", True),
        )
    if "mark_as_read" in payload:
        updates["mark_as_read"] = _normalise_bool(
            payload.get("mark_as_read"), default=existing.get("mark_as_read", True)
        )
    if "delete_after_import" in payload:
        updates["delete_after_import"] = _normalise_bool(
            payload.get("delete_after_import"),
            default=existing.get("delete_after_import", False),
        )
    resulting_mark_as_read = updates.get(
        "mark_as_read", existing.get("mark_as_read", True)
    )
    resulting_delete = updates.get(
        "delete_after_import", existing.get("delete_after_import", False)
    )
    if resulting_mark_as_read and resulting_delete:
        raise ValueError("Choose either marking messages as read or deleting them")
    if "sync_known_only" in payload:
        updates["sync_known_only"] = _normalise_bool(
            payload.get("sync_known_only"),
            default=existing.get("sync_known_only", False),
        )
    if "active" in payload:
        updates["active"] = _normalise_bool(
            payload.get("active"), default=existing.get("active", True)
        )
    if "priority" in payload:
        updates["priority"] = _normalise_priority(
            payload.get("priority"), default=existing.get("priority") or 100
        )
    if "import_purpose" in payload:
        purpose = _normalise_string(
            payload.get("import_purpose"), default="support_ticket"
        )
        if purpose not in {"support_ticket", "dmarc"}:
            raise ValueError("Mailbox import purpose is invalid")
        updates["import_purpose"] = purpose
    resulting_purpose = updates.get(
        "import_purpose", existing.get("import_purpose", "support_ticket")
    )
    if resulting_purpose == "dmarc":
        updates["company_id"] = None
    updated = await mail_repo.update_account(account_id, **updates)
    if not updated:
        raise RuntimeError("Unable to update Office 365 mail account")
    updated = await _ensure_scheduled_task(updated)
    return enrich_account_response(updated)


async def clone_account(account_id: int) -> dict[str, Any]:
    original = await mail_repo.get_account(account_id)
    if not original:
        raise LookupError("Account not found")

    base_name = _normalise_string(original.get("name"), default=f"Mailbox {account_id}")
    existing_accounts = await mail_repo.list_accounts()
    existing_names = {acc.get("name") for acc in existing_accounts if acc.get("name")}

    clone_name = f"{base_name} (copy)"
    suffix = 2
    while clone_name in existing_names:
        clone_name = f"{base_name} (copy {suffix})"
        suffix += 1

    priority_value = _normalise_priority(original.get("priority"), default=100)
    original_filter = original.get("filter_query")
    filter_canonical: str | None = None
    if isinstance(original_filter, Mapping):
        filter_canonical = json.dumps(
            dict(original_filter), separators=(",", ":"), sort_keys=True
        )
    elif isinstance(original_filter, str):
        filter_canonical = original_filter.strip() or None

    account = await mail_repo.create_account(
        name=clone_name,
        company_id=_int_or_none(original.get("company_id")),
        user_principal_name=_normalise_string(original.get("user_principal_name")),
        mailbox_type=_normalise_string(original.get("mailbox_type"), default="user"),
        folder=_normalise_string(original.get("folder"), default="Inbox") or "Inbox",
        schedule_cron=_normalise_string(
            original.get("schedule_cron"), default="*/15 * * * *"
        ),
        filter_query=filter_canonical,
        process_unread_only=bool(original.get("process_unread_only", True)),
        mark_as_read=bool(original.get("mark_as_read", True)),
        delete_after_import=bool(original.get("delete_after_import", False)),
        sync_known_only=bool(original.get("sync_known_only", False)),
        active=bool(original.get("active", True)),
        scheduled_task_id=None,
        priority=priority_value,
        import_purpose="support_ticket",
    )
    if not account:
        raise RuntimeError("Failed to clone Office 365 mail account")
    account = await _ensure_scheduled_task(account)
    return enrich_account_response(account)


async def _acquire_access_token_for_mail_account(account: Mapping[str, Any]) -> str:
    if _account_has_delegated_tokens(account):
        return await _acquire_delegated_access_token(account)
    auth_company_id = await _verified_app_company_id(account)
    if auth_company_id is None:
        raise ValueError(
            "This mailbox is not linked to a company and has no mailbox-specific "
            "Microsoft 365 sign-in."
        )
    return await m365_service.acquire_access_token(
        int(auth_company_id), force_client_credentials=True
    )


async def _verified_app_company_id(account: Mapping[str, Any]) -> int | None:
    """Resolve an app identity solely from the mailbox's explicit binding."""
    # During an expand-first rolling deployment, old application instances may
    # briefly read rows before migration 400 has added/populated these keys.
    if "auth_connection_id" not in account:
        return _int_or_none(account.get("company_id"))
    if account.get("auth_binding_status") != "verified":
        return None
    connection = await mail_repo.get_verified_auth_connection(dict(account))
    if not connection:
        return None
    expected_company_id = _int_or_none(account.get("auth_company_id"))
    connection_company_id = _int_or_none(connection.get("company_id"))
    if expected_company_id is None or expected_company_id != connection_company_id:
        return None
    return expected_company_id


async def _delegated_app_fallback_company_id(
    account: Mapping[str, Any],
) -> int | None:
    """Authorize delegated-to-app escalation only when explicitly configured."""
    if not (
        account.get("app_fallback_enabled")
        and account.get("mailbox_app_authorized")
    ):
        return None
    return await _verified_app_company_id(account)


async def force_reimport_message(account_id: int, message_uid: str) -> dict[str, Any]:
    """Forget a previously imported Graph message so a future sync can import it again."""
    normalized_uid = (message_uid or "").strip()
    if not normalized_uid:
        raise ValueError("Message id is required.")

    account = await mail_repo.get_account(account_id)
    if not account:
        raise LookupError("Mailbox account not found.")

    existing = await mail_repo.get_message(account_id, normalized_uid)
    if not existing:
        raise LookupError("Imported message record not found.")

    marked_unread = False
    mark_unread_error: str | None = None

    if bool(account.get("process_unread_only")):
        try:
            access_token = await _acquire_access_token_for_mail_account(account)
            upn = str(account.get("user_principal_name") or "")
            patch_url = (
                f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/"
                f"{quote(normalized_uid, safe='')}"
            )
            await _graph_patch(access_token, patch_url, {"isRead": False})
            marked_unread = True
        except Exception as exc:  # pragma: no cover - depends on live Graph access
            mark_unread_error = str(exc)
            log_error(
                "Unable to mark force-reimported M365 message as unread",
                account_id=account_id,
                message_id=normalized_uid,
                error=mark_unread_error,
            )

    # In unread-only mode, removing the durable marker before Graph confirms
    # the message is visible would make a failed reimport unreachable. Keep the
    # original marker (and its ticket/history relationship) until that point.
    deleted = not bool(account.get("process_unread_only")) or marked_unread
    if deleted:
        await mail_repo.delete_message(account_id, normalized_uid)

    return {
        "account": enrich_account_response(account),
        "message_uid": normalized_uid,
        "deleted": deleted,
        "marked_unread": marked_unread,
        "mark_unread_error": mark_unread_error,
    }


async def delete_account(account_id: int) -> None:
    scheduler_service = import_module("app.services.scheduler").scheduler_service

    existing = await mail_repo.get_account(account_id)
    if not existing:
        return
    scheduled_task_id = existing.get("scheduled_task_id")
    await mail_repo.delete_account(account_id)
    if scheduled_task_id:
        await scheduled_tasks_repo.delete_task(int(scheduled_task_id))
    await scheduler_service.refresh()


# ---------------------------------------------------------------------------
# Record message helper
# ---------------------------------------------------------------------------


async def _record_message(
    *,
    account_id: int,
    uid: str,
    status: str,
    ticket_id: int | None,
    error: str | None,
) -> bool:
    try:
        await mail_repo.upsert_message(
            account_id=account_id,
            message_uid=uid,
            status=status,
            ticket_id=ticket_id,
            error=error,
            processed_at=datetime.now(timezone.utc),
        )
        return True
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to record M365 mail message status",
            account_id=account_id,
            message_uid=uid,
            error=str(exc),
        )
        return False


# ---------------------------------------------------------------------------
# Graph API helpers for mailbox email access
# ---------------------------------------------------------------------------

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_GRAPH_BASE_PARTS = urlsplit(_GRAPH_BASE)
_GRAPH_BASE_PATH = _GRAPH_BASE_PARTS.path.rstrip("/")
_GRAPH_ALLOWED_ROOTS = {"users", "me"}
_GRAPH_ALLOWED_RESOURCE_SEGMENTS = {"mailFolders", "messages"}
_GRAPH_ALLOWED_LEAF_SEGMENTS = {"childFolders", "attachments", "$value"}
_INVALID_PERCENT_ENCODING_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
# Characters RFC 3986 allows in a URL path and query once percent-encoded.
_SAFE_GRAPH_RELATIVE_URL_RE = re.compile(r"[A-Za-z0-9\-._~%!$&'()*+,;=:@/?]+")
_MIN_FOLDER_ID_LENGTH = 20
_WELL_KNOWN_MAIL_FOLDERS = {
    "archive",
    "clutter",
    "conflicts",
    "conversationhistory",
    "deleteditems",
    "drafts",
    "inbox",
    "junkemail",
    "localfailures",
    "outbox",
    "recoverableitemsdeletions",
    "recoverableitemsversions",
    "scheduled",
    "searchfolders",
    "sentitems",
    "serverfailures",
    "syncissues",
}


def _validate_graph_request_url(url: str, *, method: str) -> str:
    """Validate a Graph API URL before issuing an outbound HTTP request."""
    candidate = (url or "").strip()
    if not candidate:
        raise ValueError(f"Rejected Microsoft Graph {method} URL: URL is empty")

    parsed_url = urlsplit(candidate)
    if (
        parsed_url.scheme != _GRAPH_BASE_PARTS.scheme
        or parsed_url.hostname != _GRAPH_BASE_PARTS.hostname
        or parsed_url.port is not None
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.fragment
    ):
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")

    path = parsed_url.path
    if (
        not path
        or path == "/"
        or _INVALID_PERCENT_ENCODING_RE.search(path)
        or _INVALID_PERCENT_ENCODING_RE.search(parsed_url.query)
    ):
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")
    if not (path == _GRAPH_BASE_PATH or path.startswith(f"{_GRAPH_BASE_PATH}/")):
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")
    if ";" in parsed_url.query:
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")

    normalized_path = path.rstrip("/")
    relative_path = normalized_path[len(_GRAPH_BASE_PATH):]
    path_segments = [segment for segment in relative_path.split("/") if segment]
    decoded_segments: list[str] = []
    for segment in path_segments:
        decoded = unquote(segment)
        if (
            not decoded
            or decoded in {".", ".."}
            or "\\" in decoded
            or any(ord(ch) < 32 for ch in decoded)
        ):
            raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")
        decoded_segments.append(decoded)

    if not decoded_segments or decoded_segments[0] not in _GRAPH_ALLOWED_ROOTS:
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")
    if decoded_segments[0] == "users" and len(decoded_segments) < 2:
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")

    base_offset = 2 if decoded_segments[0] == "users" else 1
    resource_segments = decoded_segments[base_offset:]
    if (
        not resource_segments
        or resource_segments[0] not in _GRAPH_ALLOWED_RESOURCE_SEGMENTS
    ):
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")
    for index, segment in enumerate(resource_segments):
        if (
            segment in _GRAPH_ALLOWED_LEAF_SEGMENTS
            and index != len(resource_segments) - 1
        ):
            raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")

    if parsed_url.query:
        try:
            query_items = parse_qsl(
                parsed_url.query,
                keep_blank_values=True,
                strict_parsing=True,
            )
        except ValueError as exc:
            raise ValueError(
                f"Rejected Microsoft Graph {method} URL: malformed query"
            ) from exc
        if any(not key.startswith("$") for key, _ in query_items):
            raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")

    # Rebuild the outbound URL from the fixed Microsoft Graph base URL and the
    # individually validated path/query. The scheme and host are taken only from
    # the constant base, so the request can never be redirected to a different
    # origin even if a crafted value slips through the checks above.
    query = f"?{parsed_url.query}" if parsed_url.query else ""
    relative_url = relative_path + query
    if not re.fullmatch(_SAFE_GRAPH_RELATIVE_URL_RE, relative_url):
        raise ValueError(f"Rejected Microsoft Graph {method} URL: {candidate}")
    return _GRAPH_BASE + relative_url


async def _graph_get(access_token: str, url: str) -> dict[str, Any]:
    """Perform a GET request to Microsoft Graph."""
    safe_url = _validate_graph_request_url(url, method="GET")
    headers = {"Authorization": f"Bearer {access_token}"}
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.get(safe_url, headers=headers)
    if response.status_code != 200:
        log_error(
            "Microsoft Graph mail request failed",
            url=url,
            status=response.status_code,
            body=response.text[:500] if response.text else "",
        )
        raise M365Error(
            f"Microsoft Graph request failed ({response.status_code})",
            http_status=response.status_code,
        )
    return response.json()


async def _graph_get_bytes(access_token: str, url: str) -> bytes:
    """Perform a GET request to Microsoft Graph and return raw bytes."""
    safe_url = _validate_graph_request_url(url, method="GET")
    headers = {"Authorization": f"Bearer {access_token}"}
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.get(safe_url, headers=headers)
    if response.status_code != 200:
        log_error(
            "Microsoft Graph mail binary request failed",
            url=url,
            status=response.status_code,
            body=response.text[:500] if response.text else "",
        )
        raise M365Error(
            f"Microsoft Graph binary request failed ({response.status_code})",
            http_status=response.status_code,
        )
    return response.content


async def _graph_patch(access_token: str, url: str, payload: dict[str, Any]) -> None:
    """Perform a PATCH request to Microsoft Graph."""
    safe_url = _validate_graph_request_url(url, method="PATCH")
    headers = {"Authorization": f"Bearer {access_token}"}
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.patch(safe_url, headers=headers, json=payload)
    if response.status_code not in (200, 204):
        log_error(
            "Microsoft Graph PATCH failed",
            url=url,
            status=response.status_code,
        )


async def _graph_delete(access_token: str, url: str) -> None:
    """Delete a message through Microsoft Graph (moves it to Deleted Items)."""
    safe_url = _validate_graph_request_url(url, method="DELETE")
    headers = {"Authorization": f"Bearer {access_token}"}
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.delete(safe_url, headers=headers)
    if response.status_code != 204:
        raise M365Error(
            f"Microsoft Graph delete failed ({response.status_code})",
            http_status=response.status_code,
        )


async def _apply_post_import_action(
    *,
    access_token: str,
    upn: str,
    message_id: str,
    mark_as_read: bool,
    delete_after_import: bool,
    is_unread: bool,
) -> str | None:
    """Apply the configured action only after an import has succeeded."""
    message_url = (
        f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/"
        f"{quote(message_id, safe='')}"
    )
    try:
        if delete_after_import:
            await _graph_delete(access_token, message_url)
            return "deleted"
        if mark_as_read and is_unread:
            await _graph_patch(access_token, message_url, {"isRead": True})
            return "marked_read"
    except Exception:
        log_error(
            "Unable to apply M365 post-import message action",
            message_id=message_id,
            action="delete" if delete_after_import else "mark_read",
        )
    return None


def _looks_like_graph_folder_id(folder: str) -> bool:
    """Heuristic check for Graph folder IDs.

    Graph uses opaque, base64-like IDs (often starting with AAMk/AQMk). Treat
    any long, space-free token as an ID to avoid unnecessary display-name
    lookups and to keep working if Microsoft introduces new prefixes.
    """
    normalized = (folder or "").strip()
    if not normalized:
        return False  # Whitespace-only input is not a valid folder ID
    # Spaces imply user-facing names (not opaque IDs).
    if " " in normalized:
        return False
    if normalized.startswith(("AAMk", "AQMk")):
        return True  # Current Graph folder ID prefixes
    return len(normalized) >= _MIN_FOLDER_ID_LENGTH  # Fallback for future prefixes


def _escape_odata_string(value: str) -> str:
    """Escape a string literal for use in an OData filter expression.

    Currently handles the required single-quote doubling for string literals.
    Extend this if additional OData escaping is needed in the future.
    """
    return value.replace("'", "''")


async def _resolve_mail_folder_identifier(
    *,
    access_token: str,
    upn: str,
    folder: str,
) -> str:
    """Resolve a mailbox folder display name to a Graph folder ID when needed."""
    folder_path = (folder or "").strip()

    async def _resolve_top_level(
        folder_name: str, *, prefer_display_name_lookup: bool = False
    ) -> str:
        if _looks_like_graph_folder_id(folder_name):
            return folder_name
        if (
            folder_name.lower() in _WELL_KNOWN_MAIL_FOLDERS
            and not prefer_display_name_lookup
        ):
            return folder_name

        # OData string literal escaping (single-quote doubling); urlencode then handles
        # URL encoding of the full filter expression.
        filter_value = _escape_odata_string(folder_name)
        params = {
            "$filter": f"displayName eq '{filter_value}'",
            "$select": "id,displayName",
            "$top": "1",
        }
        url = f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/mailFolders?" + urlencode(
            params,
            quote_via=quote,  # Match path encoding (spaces as %20) for consistent OData queries
            safe="$,",  # Keep $ for OData operators and commas for $select field lists; encode all other characters
        )
        data = await _graph_get(access_token, url)
        folders = data.get("value") or []
        if folders:
            folder_id = folders[0].get("id")
            if folder_id:
                return folder_id

        if folder_name.lower() in _WELL_KNOWN_MAIL_FOLDERS:
            return folder_name

        raise M365Error(
            f"Mail folder '{folder_name}' not found or inaccessible", http_status=404
        )

    async def _resolve_child_folder(parent_identifier: str, child_name: str) -> str:
        if _looks_like_graph_folder_id(child_name):
            return child_name

        filter_value = _escape_odata_string(child_name)
        params = {
            "$filter": f"displayName eq '{filter_value}'",
            "$select": "id,displayName",
            "$top": "1",
        }
        url = (
            f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/mailFolders/{quote(parent_identifier, safe='')}/childFolders?"
            + urlencode(
                params,
                quote_via=quote,
                safe="$,",
            )
        )
        data = await _graph_get(access_token, url)
        child_folders = data.get("value") or []
        if not child_folders:
            raise M365Error(
                f"Mail folder '{folder_path}' not found or inaccessible",
                http_status=404,
            )
        folder_id = child_folders[0].get("id")
        if not folder_id:
            raise M365Error(
                f"Mail folder '{folder_path}' found but missing folder ID",
                http_status=404,
            )
        return folder_id

    if folder_path.startswith("/") or folder_path.endswith("/"):
        raise M365Error(
            f"Mail folder path '{folder_path}' cannot start or end with '/'",
            http_status=400,
        )

    segments = folder_path.split("/")
    if any(not seg for seg in segments):
        raise M365Error(
            f"Mail folder path '{folder_path}' contains empty segments; use 'Parent/Subfolder' format",
            http_status=400,
        )
    if len(segments) > 1:
        # Resolve the first segment against the root, then walk child folders for the rest.
        # Prefer a concrete folder ID for nested paths (including well-known parents
        # like Inbox) because some tenants reject child-folder queries that use a
        # well-known folder name as the parent path segment.
        parent_identifier = await _resolve_top_level(
            segments[0],
            prefer_display_name_lookup=True,
        )
        for child_name in segments[1:]:
            parent_identifier = await _resolve_child_folder(
                parent_identifier, child_name
            )

        return parent_identifier

    return await _resolve_top_level(folder_path)


def _extract_graph_recipient_addresses(recipients: list[dict[str, Any]]) -> list[str]:
    """Return normalized email addresses from Graph recipient objects."""

    addresses: list[str] = []
    for recipient in recipients:
        email_addr = (
            recipient.get("emailAddress", {}) if isinstance(recipient, Mapping) else {}
        )
        addr = _normalise_string(
            email_addr.get("address") if isinstance(email_addr, Mapping) else None
        )
        if addr:
            addresses.append(addr.lower())
    return addresses


def _build_filter_context(
    *,
    account: Mapping[str, Any],
    graph_message: Mapping[str, Any],
    subject: str,
    body: str,
    from_address: str,
    folder: str,
    is_unread: bool,
    message_id: str,
) -> dict[str, Any]:
    """Build a filter evaluation context from a Graph API message object.

    Mirrors the fields available in the IMAP filter context so that the same
    filter DSL works for both IMAP and Office 365 mailboxes.
    """
    from_addresses = _extract_email_addresses(from_address)
    from_domains = _extract_domains(from_addresses)

    to_recipients = graph_message.get("toRecipients") or []
    cc_recipients = graph_message.get("ccRecipients") or []
    bcc_recipients = graph_message.get("bccRecipients") or []
    reply_to_list = graph_message.get("replyTo") or []

    to_addresses = _extract_graph_recipient_addresses(to_recipients)
    cc_addresses = _extract_graph_recipient_addresses(cc_recipients)
    bcc_addresses = _extract_graph_recipient_addresses(bcc_recipients)
    reply_to_addresses = _extract_graph_recipient_addresses(reply_to_list)

    # Build headers dict from internetMessageHeaders if available
    headers: dict[str, str] = {}
    for header in graph_message.get("internetMessageHeaders") or []:
        hdr_name = (header.get("name") or "").lower()
        if hdr_name:
            headers[hdr_name] = header.get("value") or ""

    context: dict[str, Any] = {
        "account": {
            "id": account.get("id"),
            "name": _normalise_string(account.get("name")),
            "company_id": account.get("company_id"),
        },
        "mailbox": {
            "folder": folder,
            "name": _normalise_string(account.get("name")),
        },
        "subject": subject or "",
        "body": body or "",
        "message_id": message_id or "",
        "from": {
            "raw": from_address or "",
            "addresses": from_addresses,
            "domains": from_domains,
        },
        "reply_to": {
            "addresses": reply_to_addresses,
        },
        "sender": {
            "addresses": from_addresses,
        },
        "to": to_addresses,
        "cc": cc_addresses,
        "bcc": bcc_addresses,
        "flags": [],
        "is_unread": bool(is_unread),
        "is_read": not is_unread,
        "headers": headers,
    }
    if from_addresses:
        context["from"]["address"] = from_addresses[0]
    if from_domains:
        context["from"]["domain"] = from_domains[0]
    if to_addresses:
        context["to_domains"] = _extract_domains(to_addresses)
    if cc_addresses:
        context["cc_domains"] = _extract_domains(cc_addresses)
    return context


# ---------------------------------------------------------------------------
# Sync logic
# ---------------------------------------------------------------------------


async def _record_sync_history_safe(
    *,
    account_id: int,
    started_at: datetime,
    result: Mapping[str, Any],
) -> None:
    message_actions = list(result.get("message_actions") or [])
    errors = list(result.get("errors") or [])
    processed = int(result.get("processed") or 0)
    created_count = sum(
        1 for action in message_actions if action.get("outcome") == "created_new_ticket"
    )
    attached_count = sum(
        1
        for action in message_actions
        if action.get("outcome") == "attached_to_existing_ticket"
    )
    ignored_count = sum(
        1 for action in message_actions if action.get("outcome") == "ignored"
    )
    error_count = len(errors)
    if not any((processed, created_count, attached_count, ignored_count, error_count)):
        log_info(
            "Skipping empty M365 mail sync history record",
            account_id=account_id,
            status=_normalise_string(result.get("status"), default="unknown"),
        )
        return
    try:
        await mail_repo.record_sync_history(
            account_id=int(account_id),
            status=_normalise_string(result.get("status"), default="unknown"),
            processed=processed,
            created_count=created_count,
            attached_count=attached_count,
            ignored_count=ignored_count,
            error_count=error_count,
            errors=errors,
            message_actions=message_actions,
            started_at=started_at,
            completed_at=datetime.now(timezone.utc),
        )
    except Exception as exc:  # pragma: no cover - history must not break syncs
        log_error(
            "Failed to record M365 mail sync history",
            account_id=account_id,
            error=str(exc),
        )


SYNC_HISTORY_DEFAULT_DAYS = 30
SYNC_HISTORY_MAX_DAYS = 90
SYNC_HISTORY_PAGE_SIZE = 100


async def list_sync_history(
    account_id: int, *, limit: int = 50
) -> list[dict[str, Any]]:
    account = await mail_repo.get_account(account_id)
    if not account:
        raise LookupError("Mailbox account not found")
    return await mail_repo.list_sync_history(account_id, limit=limit)


async def get_sync_history_page(
    account_id: int,
    *,
    days: int = SYNC_HISTORY_DEFAULT_DAYS,
    page: int = 1,
    per_page: int = SYNC_HISTORY_PAGE_SIZE,
) -> dict[str, Any]:
    """Return one page of sync runs completed within the last ``days`` days."""

    account = await mail_repo.get_account(account_id)
    if not account:
        raise LookupError("Mailbox account not found")
    days = max(1, min(int(days or SYNC_HISTORY_DEFAULT_DAYS), SYNC_HISTORY_MAX_DAYS))
    per_page = max(1, min(int(per_page or SYNC_HISTORY_PAGE_SIZE), 500))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    total = await mail_repo.count_sync_history(account_id, since=since)
    total_pages = max(1, -(-total // per_page))
    page = max(1, min(int(page or 1), total_pages))
    runs = await mail_repo.list_sync_history(
        account_id,
        limit=per_page,
        offset=(page - 1) * per_page,
        since=since,
    )
    return {
        "runs": runs,
        "days": days,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
    }


async def sync_account(
    account_id: int,
    *,
    recovery: bool = False,
    folder_override: str | None = None,
) -> dict[str, Any]:
    """Synchronise a mailbox, optionally as a notification-free recovery import.

    The environment-configured audit mailbox is never processed by routine syncs.
    A super administrator must explicitly use recovery mode, which may also select
    a folder without changing the persistent connector configuration.
    """

    started_at = datetime.now(timezone.utc)

    account = await mail_repo.get_account(account_id)
    audit_mailbox = str(get_settings().outbound_audit_bcc or "").strip().casefold()
    account_mailbox = _normalise_string(
        (account or {}).get("user_principal_name")
    ).casefold()
    if audit_mailbox and account_mailbox == audit_mailbox and not recovery:
        result = {
            "status": "skipped",
            "reason": "Audit mailbox requires manual recovery import",
        }
        await _record_sync_history_safe(
            account_id=account_id, started_at=started_at, result=result
        )
        return result

    module = await modules_service.get_module(_MODULE_SLUG, redact=False)
    if not module or not module.get("enabled"):
        result = {"status": "skipped", "reason": "Module disabled"}
        await _record_sync_history_safe(
            account_id=account_id, started_at=started_at, result=result
        )
        return result
    if not account or (not account.get("active", True) and not recovery):
        log_info(
            "Skipping M365 mail sync because account is inactive", account_id=account_id
        )
        result = {"status": "skipped", "reason": "Account inactive"}
        if account:
            await _record_sync_history_safe(
                account_id=account_id, started_at=started_at, result=result
            )
        return result

    company_id = account.get("company_id")
    auth_company_id = await _verified_app_company_id(account)

    upn = _normalise_string(account.get("user_principal_name"))
    if not upn:
        result = {
            "status": "error",
            "error": "User principal name not configured",
            "errors": [{"error": "User principal name not configured"}],
        }
        await _record_sync_history_safe(
            account_id=account_id, started_at=started_at, result=result
        )
        return result

    folder = (
        _normalise_string(folder_override, default="")
        if recovery and folder_override is not None
        else _normalise_string(account.get("folder"), default="Inbox")
    ) or "Inbox"
    process_unread_only = (
        False if recovery else bool(account.get("process_unread_only", True))
    )
    mark_as_read = bool(account.get("mark_as_read", True))
    delete_after_import = bool(account.get("delete_after_import", False))
    last_synced_at = _parse_graph_datetime(account.get("last_synced_at"))

    # Per-account delegated tokens take priority over company credentials.
    # When the admin has signed in directly for this mailbox, the account
    # stores its own refresh_token and we use that instead.
    using_delegated = _account_has_delegated_tokens(account)

    if using_delegated:
        try:
            access_token = await _acquire_delegated_access_token(account)
        except Exception as exc:
            log_error(
                "Unable to acquire delegated access token for mail sync",
                account_id=account_id,
                error=str(exc),
            )
            result = {
                "status": "error",
                "error": (
                    "Unable to authenticate with the signed-in user credentials. "
                    "The user may need to sign in again."
                ),
                "errors": [{"error": str(exc)}],
            }
            await _record_sync_history_safe(
                account_id=account_id, started_at=started_at, result=result
            )
            return result
    else:
        # Fall back to company credentials (per-tenant enterprise app)
        if auth_company_id is None:
            result = {
                "status": "error",
                "error": (
                    "This mailbox is not linked to a company. Link it to the correct "
                    "company or sign in specifically for this mailbox."
                ),
                "errors": [
                    {
                        "error": (
                            "No mailbox-specific Microsoft 365 credentials configured."
                        )
                    }
                ],
            }
            await _record_sync_history_safe(
                account_id=account_id, started_at=started_at, result=result
            )
            return result

        try:
            access_token = await m365_service.acquire_access_token(
                int(auth_company_id), force_client_credentials=True
            )
        except Exception as exc:
            log_error(
                "Unable to acquire M365 access token for mail sync",
                account_id=account_id,
                company_id=auth_company_id,
                error=str(exc),
            )
            result = {
                "status": "error",
                "error": f"Unable to authenticate with Microsoft 365: {exc}",
                "errors": [{"error": str(exc)}],
            }
            await _record_sync_history_safe(
                account_id=account_id, started_at=started_at, result=result
            )
            return result

    processed = 0
    errors: list[dict[str, Any]] = []
    message_actions: list[dict[str, Any]] = []

    def _remember_message_action(action: dict[str, Any]) -> None:
        """Capture and emit a detailed per-message import decision."""
        action = {key: value for key, value in action.items() if value is not None}
        message_actions.append(action)
        log_info("M365 mailbox import message decision", **action)

    try:
        # Build the messages URL
        # For both user and shared mailboxes the Graph API uses /users/{upn}/...
        folder_identifier = await _resolve_mail_folder_identifier(
            access_token=access_token,
            upn=upn,
            folder=folder,
        )
        messages_url = f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/mailFolders/{quote(folder_identifier, safe='')}/messages"
        query_params = {
            "$top": "50",
            "$select": (
                "id,subject,body,bodyPreview,from,toRecipients,ccRecipients,bccRecipients,"
                "replyTo,internetMessageHeaders,internetMessageId,isRead,receivedDateTime,"
                "lastModifiedDateTime,hasAttachments,conversationId"
            ),
        }
        using_unread_filter = process_unread_only
        if using_unread_filter:
            # Ask Graph for unread messages directly.  Scanning a whole mailbox and
            # filtering client-side can miss unread mail in large folders when the
            # sync job exits, times out, or is interrupted before it has walked every
            # page of already-read messages.  Do not combine this with $orderby:
            # some Exchange Online/shared-mailbox configurations reject that shape.
            query_params["$filter"] = "isRead eq false"
            if last_synced_at is not None:
                # Outlook commonly marks a message as read while a technician is
                # moving it into a monitored folder or shared mailbox. Include
                # messages changed since the previous run so those newly-arrived
                # read messages are not invisible to an unread-only sync. The
                # local import record still provides idempotency.
                changed_since = last_synced_at.isoformat().replace("+00:00", "Z")
                query_params[
                    "$filter"
                ] += f" or lastModifiedDateTime ge {changed_since}"
        else:
            query_params["$orderby"] = "receivedDateTime asc"
        full_url = (
            messages_url + "?" + urlencode(query_params, quote_via=quote, safe="$,")
        )

        # Paginate through all messages
        delegated_fallback_attempted = False
        unauthorized_retry_attempted = False
        unread_filter_fallback_attempted = False
        while full_url:
            try:
                data = await _graph_get(access_token, full_url)
            except M365Error as exc:
                if exc.http_status == 401 and not unauthorized_retry_attempted:
                    # A token can be revoked by Microsoft before its advertised
                    # expiry (password/session changes are common examples). Do
                    # not keep returning the cached token: refresh it once and
                    # retry the exact page that failed.
                    unauthorized_retry_attempted = True
                    try:
                        if using_delegated:
                            access_token = await _acquire_delegated_access_token(
                                account, force_refresh=True
                            )
                        elif auth_company_id is not None:
                            access_token = await m365_service.acquire_access_token(
                                int(auth_company_id),
                                force_client_credentials=True,
                                force_refresh=True,
                            )
                        else:
                            raise M365Error(
                                "No Microsoft 365 credentials are available to refresh"
                            )
                        log_info(
                            "Refreshed M365 access token after Graph returned 401",
                            account_id=account_id,
                            upn=upn,
                        )
                        continue
                    except Exception as refresh_exc:
                        log_error(
                            "Failed to refresh M365 access token after Graph returned 401",
                            account_id=account_id,
                            upn=upn,
                            error=str(refresh_exc),
                        )
                        errors.append(
                            {
                                "error": (
                                    "Microsoft 365 authentication expired and could not "
                                    "be refreshed. Please sign in again."
                                )
                            }
                        )
                        break
                if (
                    exc.http_status == 403
                    and using_delegated
                    and not delegated_fallback_attempted
                ):
                    delegated_fallback_attempted = True
                    fallback_company_id = await _delegated_app_fallback_company_id(
                        account
                    )
                    if fallback_company_id is not None:
                        try:
                            access_token = await m365_service.acquire_access_token(
                                fallback_company_id, force_client_credentials=True
                            )
                            using_delegated = False
                            # Retry the exact failed query with app-only permissions.
                            # A delegated 403 usually means the signed-in user cannot
                            # access the target/shared mailbox; it does not prove that
                            # the unread OData filter is unsupported.  Keeping the
                            # unread-filter URL avoids falling back to an expensive
                            # full-folder scan that can miss new unread messages in
                            # large mailboxes or time out under scheduler pressure.
                            continue
                        except Exception as fb_exc:
                            log_error(
                                "Failed to acquire client_credentials token for delegated fallback",
                                account_id=account_id,
                                error=str(fb_exc),
                            )
                    errors.append(
                        {
                            "error": (
                                "Mail sync failed (403 Forbidden). The signed-in user "
                                "does not have access to this mailbox. Application "
                                "fallback is not explicitly enabled and authorized for "
                                "this mailbox on its verified tenant connection. Sign in "
                                "again with a user that has mailbox access, or have an "
                                "administrator authorize the exact fallback binding."
                            )
                        }
                    )
                    break
                if (
                    exc.http_status == 403
                    and using_unread_filter
                    and not unread_filter_fallback_attempted
                    and not delegated_fallback_attempted
                ):
                    # Older tenants or restricted shared-mailbox policies may reject
                    # filtered message queries.  Only use this fallback after any
                    # delegated-token fallback has been exhausted, otherwise an
                    # auth failure from the signed-in user can force app-only syncs
                    # into slow full-folder scans.
                    unread_filter_fallback_attempted = True
                    using_unread_filter = False
                    fallback_params = dict(query_params)
                    fallback_params.pop("$filter", None)
                    fallback_params["$orderby"] = "receivedDateTime asc"
                    full_url = (
                        messages_url
                        + "?"
                        + urlencode(
                            fallback_params,
                            quote_via=quote,
                            safe="$,",
                        )
                    )
                    log_info(
                        "M365 unread filter was denied; falling back to full mailbox scan",
                        account_id=account_id,
                        upn=upn,
                    )
                    continue
                if exc.http_status == 403 and not using_delegated:
                    log_error(
                        "Failed to fetch messages from M365 mailbox",
                        account_id=account_id,
                        upn=upn,
                        error=str(exc),
                    )
                    errors.append({"error": _403_ERROR_MESSAGE})
                    break
                if exc.http_status == 403:
                    errors.append({"error": _403_ERROR_MESSAGE})
                    break
                log_error(
                    "Failed to fetch messages from M365 mailbox",
                    account_id=account_id,
                    upn=upn,
                    error=str(exc),
                )
                errors.append({"error": f"Failed to fetch messages: {exc}"})
                break
            except Exception as exc:
                log_error(
                    "Failed to fetch messages from M365 mailbox",
                    account_id=account_id,
                    upn=upn,
                    error=str(exc),
                )
                errors.append({"error": f"Failed to fetch messages: {exc}"})
                break

            messages = data.get("value") or []
            full_url = data.get("@odata.nextLink")

            for msg in messages:
                msg_id = msg.get("id") or ""
                internet_msg_id = msg.get("internetMessageId") or msg_id

                if not msg_id:
                    _remember_message_action(
                        {
                            "account_id": account_id,
                            "mailbox": upn,
                            "folder": folder,
                            "outcome": "ignored",
                            "reason": "missing_graph_message_id",
                        }
                    )
                    continue

                message_log_base = {
                    "account_id": account_id,
                    "mailbox": upn,
                    "folder": folder,
                    "message_id": msg_id,
                    "internet_message_id": internet_msg_id,
                    "conversation_id": msg.get("conversationId"),
                    "subject": msg.get("subject") or f"Email from {upn}",
                    "is_read": bool(msg.get("isRead", False)),
                    "received_at": msg.get("receivedDateTime"),
                }

                # Read messages are normally excluded in unread-only mode. A read
                # message modified since the previous run may have just been moved
                # into this monitored folder, however, so it must be imported once.
                recently_changed = _message_changed_since(msg, last_synced_at)
                if (
                    process_unread_only
                    and msg.get("isRead", False)
                    and not recently_changed
                ):
                    _remember_message_action(
                        {
                            **message_log_base,
                            "outcome": "ignored",
                            "reason": "already_read",
                        }
                    )
                    continue

                # Check if already processed
                existing_message = await mail_repo.get_message(int(account_id), msg_id)
                if existing_message and not _message_marker_matches_uid(
                    existing_message, msg_id
                ):
                    # Graph message ids are case-sensitive.  Databases created
                    # with a case-insensitive default collation could return the
                    # marker for a different id that varies only by case, which
                    # can point at an unrelated company's ticket.  Never accept
                    # such a row as an idempotency match.  Migration 346 makes
                    # the database key case-sensitive for subsequent writes.
                    existing_message = None
                stale_import_ticket: Mapping[str, Any] | None = None
                stale_import_marker = False
                if existing_message and existing_message.get("status") == "imported":
                    existing_ticket_id = existing_message.get("ticket_id")
                    existing_ticket = None
                    if isinstance(existing_ticket_id, int):
                        existing_ticket = await tickets_repo.get_ticket(
                            existing_ticket_id
                        )

                    # An imported marker is only authoritative while its ticket
                    # still exists.  Older failed imports could persist an
                    # ``imported`` row without a ticket id (and deleting a ticket
                    # sets the foreign key to NULL).  Treat either case as an
                    # orphaned marker so redirected messages are not suppressed
                    # forever by a record that cannot identify an import.
                    if not isinstance(existing_ticket, Mapping):
                        stale_import_marker = True

                    subject_ticket_number = _extract_ticket_number_from_subject(
                        message_log_base["subject"]
                    )
                    recorded_ticket_number = (
                        str(existing_ticket.get("ticket_number") or existing_ticket_id)
                        if isinstance(existing_ticket, Mapping)
                        else str(existing_ticket_id or "")
                    )
                    import_marker_conflicts = bool(
                        subject_ticket_number
                        and recorded_ticket_number
                        and subject_ticket_number != recorded_ticket_number
                    )
                    if import_marker_conflicts:
                        # Graph message IDs are used as the import idempotency key.
                        # If that marker points at a different explicit ticket than
                        # the current subject, it is unsafe to suppress the email.
                        # Process it normally and replace the stale marker below.
                        stale_import_ticket = existing_ticket
                        stale_import_marker = True
                    elif not stale_import_marker:
                        # A previous run may have successfully imported the message
                        # but failed while marking it read. Avoid duplicate ticket
                        # activity, but still repair the read state on later syncs.
                        post_import_action = await _apply_post_import_action(
                            access_token=access_token,
                            upn=upn,
                            message_id=msg_id,
                            mark_as_read=mark_as_read,
                            delete_after_import=delete_after_import,
                            is_unread=not msg.get("isRead", False),
                        )
                        _remember_message_action(
                            {
                                **message_log_base,
                                "outcome": "ignored",
                                "reason": "already_imported",
                                "ticket_id": existing_ticket_id,
                                "ticket_number": (
                                    existing_ticket.get("ticket_number")
                                    if isinstance(existing_ticket, Mapping)
                                    else None
                                ),
                                "ticket_subject": (
                                    existing_ticket.get("subject")
                                    if isinstance(existing_ticket, Mapping)
                                    else None
                                ),
                                "reason_detail": (
                                    "This exact Microsoft Graph message ID was already "
                                    "recorded as imported, so no duplicate reply was added."
                                ),
                                "read_state_repaired": post_import_action
                                == "marked_read",
                                "message_deleted": post_import_action == "deleted",
                            }
                        )
                        continue

                # Extract message details
                subject = msg.get("subject") or f"Email from {upn}"
                body_content = msg.get("body", {})
                body = body_content.get("content") or ""
                if not body:
                    body = msg.get("bodyPreview") or ""
                # Graph deliberately excludes inline-only attachments from
                # ``hasAttachments``.  Key this off the body instead so a
                # message whose only attachment is a pasted screenshot still
                # has its CID URL resolved before sanitisation.
                if body and "cid:" in body.lower():
                    body = await _embed_graph_inline_images(
                        access_token=access_token,
                        upn=upn,
                        message_id=msg_id,
                        html_body=body,
                    )

                from_data = msg.get("from", {})
                from_email_data = from_data.get("emailAddress", {})
                from_address = from_email_data.get("address") or ""
                from_name = from_email_data.get("name") or ""
                from_header = (
                    f"{from_name} <{from_address}>"
                    if from_name and from_address
                    else from_address
                )

                is_unread = not msg.get("isRead", False)

                # Parse received date
                received_at: datetime | None = None
                raw_received = msg.get("receivedDateTime")
                if raw_received:
                    try:
                        parsed_date = datetime.fromisoformat(
                            raw_received.replace("Z", "+00:00")
                        )
                        received_at = parsed_date.astimezone(timezone.utc)
                    except (TypeError, ValueError):
                        received_at = None

                # Extract In-Reply-To and References from internet message headers
                in_reply_to_ids: list[str] = []
                reference_ids: list[str] = []
                for header in msg.get("internetMessageHeaders") or []:
                    hdr_name = (header.get("name") or "").lower()
                    hdr_value = header.get("value") or ""
                    if hdr_name == "in-reply-to":
                        in_reply_to_ids.extend(_extract_message_ids(hdr_value))
                    elif hdr_name == "references":
                        reference_ids.extend(_extract_message_ids(hdr_value))
                related_message_ids = in_reply_to_ids + reference_ids

                # A mailbox explicitly tagged for DMARC is a separate ingestion
                # mode. Persist every attachment and its stable Graph message ID
                # before marking the delivery read; never enter ticket matching.
                if account.get("import_purpose") == "dmarc":
                    try:
                        attachment_count = await _import_graph_dmarc_message(
                            access_token=access_token,
                            upn=upn,
                            graph_message=msg,
                            message_id=msg_id,
                            internet_message_id=internet_msg_id,
                            received_at=received_at or datetime.now(timezone.utc),
                            company_id=_int_or_none(account.get("company_id")),
                        )
                        import_recorded = await _record_message(
                            account_id=int(account_id),
                            uid=msg_id,
                            status="imported",
                            ticket_id=None,
                            error=None,
                        )
                        if not import_recorded:
                            raise RuntimeError("DMARC import completion could not be recorded")
                        processed += 1
                        _remember_message_action(
                            {
                                **message_log_base,
                                "outcome": "imported_dmarc_report",
                                "attachment_count": attachment_count,
                            }
                        )
                        await _apply_post_import_action(
                            access_token=access_token,
                            upn=upn,
                            message_id=msg_id,
                            mark_as_read=mark_as_read,
                            delete_after_import=delete_after_import,
                            is_unread=is_unread,
                        )
                    except Exception as exc:
                        # Keep unread and record a retryable marker. Logs contain
                        # identifiers/status only, never recipients or contents.
                        await _record_message(
                            account_id=int(account_id),
                            uid=msg_id,
                            status="error",
                            ticket_id=None,
                            error="DMARC attachment persistence failed",
                        )
                        errors.append(
                            {
                                "message_id": msg_id,
                                "error": "DMARC attachment persistence failed",
                            }
                        )
                        log_error(
                            "M365 DMARC import failed",
                            account_id=account_id,
                            message_id=msg_id,
                            error=type(exc).__name__,
                        )
                    continue

                # Apply filter rules
                filter_rule = account.get("filter_query")
                if isinstance(filter_rule, Mapping) and filter_rule:
                    context = _build_filter_context(
                        account=account,
                        graph_message=msg,
                        subject=subject,
                        body=body,
                        from_address=from_header,
                        folder=folder,
                        is_unread=is_unread,
                        message_id=internet_msg_id,
                    )
                    if not _evaluate_filter(filter_rule, context):
                        _remember_message_action(
                            {
                                **message_log_base,
                                "from_address": from_address,
                                "outcome": "ignored",
                                "reason": "filter_not_matched",
                            }
                        )
                        continue

                # Check sync_known_only
                sync_known_only = bool(account.get("sync_known_only", False))
                if sync_known_only:
                    from_email_addresses = _extract_email_addresses(from_header)
                    if not from_email_addresses:
                        _remember_message_action(
                            {
                                **message_log_base,
                                "from_address": from_address,
                                "outcome": "ignored",
                                "reason": "no_valid_sender_email",
                            }
                        )
                        continue
                    if not await _is_any_email_address_known(from_email_addresses):
                        _remember_message_action(
                            {
                                **message_log_base,
                                "from_address": from_address,
                                "outcome": "ignored",
                                "reason": "unknown_sender",
                            }
                        )
                        continue

                # Resolve ticket entities
                description_lines = []
                if from_header:
                    description_lines.append(f"From: {from_header}")
                if body:
                    description_lines.append("\n" + body)
                description = "\n\n".join(description_lines).strip()
                default_company_id = _int_or_none(account.get("company_id"))
                resolved_entities = await _resolve_ticket_entities(
                    from_header,
                    default_company_id=default_company_id,
                )
                ticket_company_id, requester_id = resolved_entities[:2]
                requester_staff_id = (
                    resolved_entities[2] if len(resolved_entities) > 2 else None
                )

                # Find existing ticket for reply. The shared matcher allows
                # deterministic ticket-number/header references to attach to
                # resolved tickets, matching IMAP behaviour.
                from_email_addr = from_address if from_address else None
                existing_ticket = await _find_existing_ticket_for_reply(
                    subject=subject,
                    from_email=from_email_addr or "",
                    requester_id=requester_id,
                    related_message_ids=related_message_ids,
                    message_body=body,
                )
                campaign_reply: dict[str, Any] | None = None
                if not existing_ticket:
                    existing_ticket, campaign_reply = await _match_marketing_campaign_reply(
                        subject=subject,
                        from_email=from_email_addr,
                        related_message_ids=related_message_ids,
                    )

                ticket: Mapping[str, Any] | None = None
                is_new_ticket = False

                create_initial_reply_after_inline_persist = (
                    "data:image/" in description.lower() if description else False
                )

                try:
                    if existing_ticket:
                        ticket = existing_ticket
                        ticket_id = ticket.get("id")
                        log_info(
                            "M365 email matched to existing ticket",
                            account_id=account_id,
                            message_id=msg_id,
                            ticket_id=ticket_id,
                            subject=subject,
                        )
                    else:
                        ticket = await tickets_service.create_ticket(
                            subject=subject,
                            description=description or "Email body unavailable.",
                            requester_id=requester_id,
                            requester_staff_id=requester_staff_id,
                            company_id=ticket_company_id,
                            assigned_user_id=None,
                            priority="normal",
                            status=None,
                            category="marketing" if campaign_reply else "email",
                            module_slug=_MODULE_SLUG,
                            external_reference=_normalise_ticket_external_reference(
                                internet_msg_id
                            ),
                            initial_reply_author_id=requester_id,
                            requester_email=(
                                from_email_addr if requester_id is None else None
                            ),
                            initial_reply_author_email=(
                                from_email_addr if requester_id is None else None
                            ),
                            initial_reply_author_display_name=(
                                (from_header or from_address)
                                if requester_id is None
                                else None
                            ),
                            record_initial_reply=not create_initial_reply_after_inline_persist,
                            trigger_automations=False,
                            send_creation_notification=not recovery,
                        )
                        is_new_ticket = True
                        ticket_id = (
                            ticket.get("id") if isinstance(ticket, Mapping) else None
                        )
                        if not isinstance(ticket_id, int):
                            raise RuntimeError(
                                "Ticket creation did not return a valid ticket id."
                            )
                        if ticket_id is not None:
                            if create_initial_reply_after_inline_persist:
                                description = (
                                    await _persist_m365_inline_images_for_ticket(
                                        int(ticket_id),
                                        description,
                                    )
                                )
                                await tickets_service.update_ticket_description(
                                    int(ticket_id),
                                    description or None,
                                )
                                if description:
                                    await tickets_repo.create_reply(
                                        ticket_id=int(ticket_id),
                                        author_id=requester_id,
                                        body=description,
                                        is_internal=False,
                                        external_reference=(
                                            _normalise_ticket_external_reference(
                                                internet_msg_id
                                            )
                                        ),
                                        created_at=received_at
                                        or datetime.now(timezone.utc),
                                        author_email=(
                                            from_email_addr
                                            if requester_id is None
                                            else None
                                        ),
                                        author_display_name=(
                                            (from_header or from_address)
                                            if requester_id is None
                                            else None
                                        ),
                                    )
                            recipient_addresses = _extract_graph_recipient_addresses(
                                (msg.get("toRecipients") or [])
                                + (msg.get("ccRecipients") or [])
                            )
                            mailbox_addresses = await _inbound_mailbox_addresses(
                                [upn] if upn else None
                            )
                            await _add_email_cc_watchers(
                                int(ticket_id),
                                recipient_addresses,
                                exclude_addresses=(
                                    [from_email_addr] if from_email_addr else []
                                )
                                + mailbox_addresses,
                            )
                            tickets_service.schedule_ticket_ai_refresh(int(ticket_id))
                except Exception as exc:  # pragma: no cover - defensive logging
                    error_text = str(exc)
                    errors.append({"message_id": msg_id, "error": error_text})
                    _remember_message_action(
                        {
                            **message_log_base,
                            "from_address": (
                                from_address if "from_address" in locals() else None
                            ),
                            "outcome": "error",
                            "reason": "ticket_create_or_match_failed",
                            "error": error_text,
                        }
                    )
                    await _record_message(
                        account_id=int(account_id),
                        uid=msg_id,
                        status="error",
                        ticket_id=None,
                        error=error_text,
                    )
                    log_error(
                        "Failed to create ticket from M365 message",
                        account_id=account_id,
                        message_id=msg_id,
                        error=error_text,
                    )
                    continue

                await _link_marketing_campaign_reply(
                    campaign_reply, ticket, is_new_ticket=is_new_ticket
                )
                ticket_id = ticket.get("id") if isinstance(ticket, Mapping) else None
                reply_added = False
                reply_outcome: str | None = None
                reply_actor: dict[str, Any] | None = None
                if isinstance(ticket_id, int):
                    # Add reply to existing ticket
                    if not is_new_ticket:
                        conversation_source = body or ""
                        sanitized = _sanitize_inbound_reply_body(conversation_source)
                        has_attachment_reply = bool(msg.get("hasAttachments"))
                        reply_body = sanitized.html
                        if not sanitized.has_rich_content and has_attachment_reply:
                            reply_body = _build_attachment_only_reply_body(
                                from_address=from_header or from_address,
                                subject=subject,
                            )
                        if sanitized.has_rich_content or has_attachment_reply:
                            reply_body = await _persist_m365_inline_images_for_ticket(
                                int(ticket_id),
                                reply_body,
                            )
                            reply_created_at = received_at or datetime.now(timezone.utc)
                            reply_author_id = await _resolve_existing_reply_author_id(
                                ticket,
                                from_email_addr,
                                requester_id,
                            )
                            try:
                                await tickets_repo.create_reply(
                                    ticket_id=int(ticket_id),
                                    author_id=reply_author_id,
                                    body=reply_body,
                                    is_internal=False,
                                    external_reference=(
                                        _normalise_ticket_external_reference(
                                            internet_msg_id
                                        )
                                    ),
                                    created_at=reply_created_at,
                                    author_email=(
                                        from_email_addr
                                        if reply_author_id is None
                                        else None
                                    ),
                                    author_display_name=(
                                        (from_header or from_address)
                                        if reply_author_id is None
                                        else None
                                    ),
                                )
                                reply_added = True
                                log_info(
                                    "Added M365 email reply to existing ticket",
                                    account_id=account_id,
                                    message_id=msg_id,
                                    ticket_id=ticket_id,
                                )
                            except (
                                Exception
                            ) as exc:  # pragma: no cover - defensive logging
                                reply_outcome = "failed_to_add_reply"
                                log_error(
                                    "Failed to add M365 email reply to ticket",
                                    account_id=account_id,
                                    message_id=msg_id,
                                    ticket_id=ticket_id,
                                    error=str(exc),
                                )

                            if reply_added and not recovery:
                                reply_outcome = "reply_added"
                                reply_actor = {}
                                if reply_author_id is not None:
                                    reply_actor["id"] = reply_author_id
                                if from_email_addr:
                                    reply_actor["email"] = from_email_addr
                                    reply_actor["display_name"] = from_email_addr
                        else:
                            reply_outcome = "ignored_empty_reply_body"

                    # Fetch and save attachments if any
                    if msg.get("hasAttachments"):
                        try:
                            await _save_graph_attachments(
                                access_token=access_token,
                                upn=upn,
                                message_id=msg_id,
                                ticket_id=int(ticket_id),
                            )
                        except Exception as exc:  # pragma: no cover - defensive logging
                            log_error(
                                "Failed to save M365 email attachments",
                                account_id=account_id,
                                message_id=msg_id,
                                ticket_id=ticket_id,
                                error=str(exc),
                            )

                    # Automations run once the attachments are saved so their
                    # filters (e.g. ticket.attachment_extensions) can see them.
                    try:
                        if is_new_ticket and not recovery:
                            await tickets_service.emit_ticket_created_event(
                                int(ticket_id)
                            )
                        elif reply_actor is not None:
                            await tickets_service.emit_ticket_updated_event(
                                ticket_id,
                                actor=reply_actor or None,
                            )
                    except Exception as exc:  # pragma: no cover - defensive logging
                        log_error(
                            "Failed to trigger automation for M365 email",
                            account_id=account_id,
                            message_id=msg_id,
                            ticket_id=ticket_id,
                            error=str(exc),
                        )

                _remember_message_action(
                    {
                        **message_log_base,
                        "from_address": from_address,
                        "requester_id": requester_id,
                        "company_id": ticket_company_id,
                        "outcome": (
                            "created_new_ticket"
                            if is_new_ticket
                            else "attached_to_existing_ticket"
                        ),
                        "ticket_id": (
                            int(ticket_id) if isinstance(ticket_id, int) else None
                        ),
                        "ticket_number": (
                            ticket.get("ticket_number")
                            if isinstance(ticket, Mapping)
                            else None
                        ),
                        "ticket_subject": (
                            ticket.get("subject")
                            if isinstance(ticket, Mapping)
                            else None
                        ),
                        "reply_added": reply_added,
                        "reply_outcome": reply_outcome,
                        "has_attachments": bool(msg.get("hasAttachments")),
                        "matched_by_related_message_ids": bool(related_message_ids),
                        "related_message_ids": (
                            related_message_ids[:10] if related_message_ids else None
                        ),
                        "corrected_stale_import_marker": stale_import_marker,
                        "previous_ticket_number": (
                            stale_import_ticket.get("ticket_number")
                            if isinstance(stale_import_ticket, Mapping)
                            else None
                        ),
                    }
                )

                import_recorded = await _record_message(
                    account_id=int(account_id),
                    uid=msg_id,
                    status="imported",
                    ticket_id=int(ticket_id) if isinstance(ticket_id, int) else None,
                    error=None,
                )
                if not import_recorded:
                    errors.append(
                        {
                            "message_id": msg_id,
                            "error": "Import completion could not be recorded",
                        }
                    )
                    # The durable marker is the commit point. Keep the Graph
                    # message recoverable when it could not be persisted.
                    continue
                processed += 1

                await _apply_post_import_action(
                    access_token=access_token,
                    upn=upn,
                    message_id=msg_id,
                    mark_as_read=mark_as_read,
                    delete_after_import=delete_after_import,
                    is_unread=is_unread,
                )

    except Exception as exc:  # pragma: no cover - network interaction
        log_error(
            "M365 mail synchronisation failed", account_id=account_id, error=str(exc)
        )
        errors.append({"error": str(exc)})

    await mail_repo.update_account(
        int(account_id),
        # Use the start of the run as the next cursor. Changes made while this run
        # was in progress will therefore remain eligible on the next run.
        last_synced_at=started_at,
    )
    created_count = sum(
        1 for action in message_actions if action.get("outcome") == "created_new_ticket"
    )
    attached_count = sum(
        1
        for action in message_actions
        if action.get("outcome") == "attached_to_existing_ticket"
    )
    ignored_count = sum(
        1 for action in message_actions if action.get("outcome") == "ignored"
    )
    log_info(
        "M365 mail synchronisation completed",
        account_id=account_id,
        processed=processed,
        errors=len(errors),
        created=created_count,
        attached=attached_count,
        ignored=ignored_count,
    )
    status_value = "succeeded" if not errors else "completed_with_errors"
    result = {
        "status": status_value,
        "processed": processed,
        "errors": errors,
        "message_actions": message_actions,
        "recovery": recovery,
        "folder": folder,
    }
    await _record_sync_history_safe(
        account_id=account_id, started_at=started_at, result=result
    )
    return result


async def _persist_m365_inline_images_for_ticket(ticket_id: int, body: str) -> str:
    """Persist Graph inline image data URIs as ticket attachments.

    Graph inline CID images are first converted to data URIs so they survive
    sanitisation. Persisting those data URIs to normal ticket attachments keeps
    the rendered ticket body small and avoids browser/client policies that do
    not display large inline data URLs reliably.
    """
    if not body or "data:image/" not in body.lower():
        return body
    try:
        rewritten_body, _attachments = (
            await ticket_attachments_service.persist_inline_images_for_ticket_body(
                ticket_id,
                body,
                access_level="closed",
                uploaded_by_user_id=None,
            )
        )
        return rewritten_body
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to persist M365 inline email images",
            ticket_id=ticket_id,
            error=str(exc),
        )
        return body


async def _embed_graph_inline_images(
    *,
    access_token: str,
    upn: str,
    message_id: str,
    html_body: str,
) -> str:
    """Replace Graph ``cid:`` image references with safe data URIs.

    Microsoft Graph returns inline email images as file attachments with
    ``isInline`` and ``contentId`` metadata.  The ticket body otherwise keeps
    ``cid:...`` references that browsers render as broken placeholders, so fetch
    the matching inline images and embed them directly in the imported HTML.
    """
    if not html_body or "cid:" not in html_body.lower():
        return html_body

    message_id_encoded = quote(message_id, safe="")
    url = f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/{message_id_encoded}/attachments"
    try:
        data = await _graph_get(access_token, url)
    except Exception as exc:
        log_error(
            "Failed to fetch Microsoft Graph inline attachments; keeping original HTML body",
            upn=upn,
            message_id=message_id,
            error=str(exc),
        )
        return html_body

    inline_images: dict[str, tuple[str, bytes]] = {}
    for attachment in data.get("value") or []:
        if attachment.get("@odata.type") != "#microsoft.graph.fileAttachment":
            continue
        if not attachment.get("isInline"):
            continue

        content_type = str(attachment.get("contentType") or "").lower()
        if not content_type.startswith("image/"):
            continue

        content_id = str(attachment.get("contentId") or "").strip().strip("<>")
        if not content_id:
            continue

        payload: bytes | None = None
        content_bytes_b64 = attachment.get("contentBytes") or ""
        if content_bytes_b64:
            try:
                payload = base64.b64decode(content_bytes_b64)
            except Exception:
                payload = None

        attachment_id = str(attachment.get("id") or "").strip()
        if payload is None and attachment_id:
            value_url = (
                f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/{message_id_encoded}"
                f"/attachments/{quote(attachment_id, safe='')}/$value"
            )
            try:
                payload = await _graph_get_bytes(access_token, value_url)
            except Exception:
                payload = None

        if payload:
            inline_images[content_id.lower()] = (content_type, payload)

    if not inline_images:
        return html_body

    def _replace_cid(match):
        cid_value = unquote((match.group(1) or "").strip().strip("<>"))
        resource = inline_images.get(cid_value.lower())
        if not resource:
            return match.group(0)
        content_type, payload = resource
        encoded = base64.b64encode(payload).decode("ascii")
        return f"data:{content_type};base64,{encoded}"

    return _CID_REFERENCE_PATTERN.sub(_replace_cid, html_body)


async def _graph_file_attachments(
    *, access_token: str, upn: str, message_id: str
) -> list[tuple[str, bytes]]:
    """Fetch Graph file attachments without exposing their contents to logs."""
    encoded_message_id = quote(message_id, safe="")
    url = f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/{encoded_message_id}/attachments"
    data = await _graph_get(access_token, url)
    files: list[tuple[str, bytes]] = []
    for attachment in data.get("value") or []:
        if attachment.get("@odata.type") != "#microsoft.graph.fileAttachment":
            continue
        payload: bytes | None = None
        encoded = attachment.get("contentBytes") or ""
        if encoded:
            try:
                payload = base64.b64decode(encoded, validate=True)
            except (TypeError, ValueError):
                payload = None
        attachment_id = str(attachment.get("id") or "").strip()
        if payload is None and attachment_id:
            value_url = (
                f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/{encoded_message_id}"
                f"/attachments/{quote(attachment_id, safe='')}/$value"
            )
            payload = await _graph_get_bytes(access_token, value_url)
        if payload is not None:
            files.append((str(attachment.get("name") or "attachment")[:255], payload))
    return files


def _graph_dmarc_recipient(graph_message: Mapping[str, Any]) -> str:
    """Return a tagged envelope/display recipient, or an empty routing hint."""
    for field in ("toRecipients", "ccRecipients", "bccRecipients"):
        for recipient in graph_message.get(field) or []:
            address = str(
                (recipient.get("emailAddress") or {}).get("address") or ""
            ).strip()
            if dmarc_service.routing_code(address):
                return address
    return ""


async def _import_graph_dmarc_message(
    *,
    access_token: str,
    upn: str,
    graph_message: Mapping[str, Any],
    message_id: str,
    internet_message_id: str,
    received_at: datetime,
    company_id: int | None,
) -> int:
    """Persist all report attachments from a dedicated M365 mailbox."""
    settings = get_settings()
    limits = dmarc_service.IngestionLimits(
        compressed_bytes=settings.dmarc_max_compressed_bytes,
        expanded_bytes=settings.dmarc_max_expanded_bytes,
        attachments=settings.dmarc_max_attachments,
        xml_depth=settings.dmarc_max_xml_depth,
        records=settings.dmarc_max_records,
    )
    files = await _graph_file_attachments(
        access_token=access_token, upn=upn, message_id=message_id
    )
    if len(files) > limits.attachments:
        raise dmarc_service.DmarcInputError("Attachment count exceeds limit")
    metadata = json.dumps({"source": "m365_graph", "graph_message_id": message_id})
    if not files:
        # Preserve an admin-visible import for a delivery with no report file.
        files = [("missing-attachment.xml", b"")]
    for filename, payload in files:
        await dmarc_service.ingest_attachment(
            recipient=_graph_dmarc_recipient(graph_message),
            company_id=company_id,
            message_id=internet_message_id or message_id,
            filename=filename,
            payload=payload,
            received_at=received_at,
            metadata=metadata,
            limits=limits,
        )
    return len(files)


async def _save_graph_attachments(
    *,
    access_token: str,
    upn: str,
    message_id: str,
    ticket_id: int,
) -> None:
    """Fetch and save message attachments via the Graph API."""
    message_id_encoded = quote(message_id, safe="")
    url = f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/{message_id_encoded}/attachments"
    try:
        data = await _graph_get(access_token, url)
    except Exception as exc:
        log_error(
            "Failed to fetch Microsoft Graph attachments for ticket import",
            upn=upn,
            message_id=message_id,
            ticket_id=ticket_id,
            error=str(exc),
        )
        return

    for attachment in data.get("value") or []:
        odata_type = attachment.get("@odata.type") or ""
        if odata_type != "#microsoft.graph.fileAttachment":
            continue

        attachment_id = str(attachment.get("id") or "").strip()
        filename = attachment.get("name") or "attachment"
        content_type = attachment.get("contentType") or "application/octet-stream"
        content_bytes_b64 = attachment.get("contentBytes") or ""
        payload: bytes | None = None

        if content_bytes_b64:
            try:
                payload = base64.b64decode(content_bytes_b64)
            except Exception:
                payload = None

        if payload is None and attachment_id:
            # Graph list-attachments responses may omit contentBytes depending on
            # tenant settings, API behavior, or attachment size. Fetch the raw
            # attachment stream to ensure file attachments are persisted.
            value_url = (
                f"{_GRAPH_BASE}/users/{quote(upn, safe='')}/messages/{message_id_encoded}"
                f"/attachments/{quote(attachment_id, safe='')}/$value"
            )
            try:
                payload = await _graph_get_bytes(access_token, value_url)
            except Exception:
                payload = None

        if not payload:
            continue

        # Skip inline images (same as IMAP)
        is_inline = attachment.get("isInline", False)
        main_type = content_type.split("/")[0].lower() if "/" in content_type else ""
        if is_inline and main_type == "image":
            continue

        # Reuse the shared attachment saver from the IMAP module
        try:
            await _save_email_attachment(
                ticket_id=ticket_id,
                filename=filename,
                content_type=content_type,
                payload=payload,
            )
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error(
                "Failed to save M365 email attachment",
                ticket_id=ticket_id,
                filename=filename,
                error=str(exc),
            )


async def sync_all_active() -> None:
    """Synchronise all active Office 365 mail accounts in priority order."""
    accounts = await mail_repo.list_accounts()
    sorted_accounts = sorted(
        accounts,
        key=lambda account: (
            int(account.get("priority") or 0),
            int(account.get("id") or 0),
        ),
    )
    for account in sorted_accounts:
        if not account.get("active", True):
            continue
        try:
            await sync_account(int(account["id"]))
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error(
                "Failed to synchronise M365 mail account during bulk run",
                account_id=account.get("id"),
                error=str(exc),
            )
