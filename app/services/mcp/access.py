"""Who is calling an MCP server, and which tickets they may read or change.

A caller signs in with either the module's shared secret, which an admin
configures and which can read every ticket, or a personal token from the
caller's profile. A personal token acts as its owner under the portal's own
rules: technicians see all tickets, everyone else sees the tickets they
requested or watch, without internal notes.

Tickets and replies of people who opted out of AI are never sent to either.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from fastapi import status

from app.core.logging import log_warning
from app.repositories import mcp_tokens as tokens_repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as user_repo
from app.security.api_keys import hash_api_key
from app.services import ai_consent, ai_quality_access
from app.services import tickets as tickets_service
from app.services.sanitization import sanitize_rich_text

from ._common import constant_time_compare, hash_secret

TOKEN_PREFIX = "mpmcp_"
MAX_TOKENS = 10
MAX_DAYS = 365
_USED_INTERVAL = timedelta(minutes=5)


class Refused(Exception):
    """The caller may not do this; ``message`` is safe to show them."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True, slots=True)
class Principal:
    """The owner of a personal token."""

    user: Mapping[str, Any]
    technician: bool
    can_write: bool
    token_id: int

    @property
    def user_id(self) -> int:
        return int(self.user["id"])


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


async def issue(
    user_id: int, name: str, *, can_write: bool, days: int
) -> tuple[str, dict[str, Any]]:
    """Create a token and return its value, which is not stored, and its record."""

    label = " ".join(str(name or "").split())[:100]
    if not label:
        raise ValueError("Give the token a name so you can recognise it later.")
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"A token can last between 1 and {MAX_DAYS} days.")
    if len(await tokens_repo.list_for_user(user_id)) >= MAX_TOKENS:
        raise ValueError(f"You can have up to {MAX_TOKENS} tokens. Remove one you no longer use.")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = _now()
    record = {
        "user_id": user_id,
        "name": label,
        "token_hint": token[-4:],
        "can_write": can_write,
        "expires_at": now + timedelta(days=days),
        "created_at": now,
    }
    token_id = await tokens_repo.create_token(token_hash=hash_api_key(token), **record)
    return token, {"id": token_id, **record}


async def list_for_user(user_id: int) -> list[dict[str, Any]]:
    now = _now()
    return [
        {**row, "expired": (_naive_utc(row.get("expires_at")) or now) <= now}
        for row in await tokens_repo.list_for_user(user_id)
    ]


async def revoke(user_id: int, token_id: int) -> bool:
    return await tokens_repo.delete_token(user_id, token_id)


async def authenticate(token: str) -> Principal | None:
    record = await tokens_repo.get_by_hash(hash_api_key(token))
    if not record:
        return None
    now = _now()
    expires_at = _naive_utc(record.get("expires_at"))
    if expires_at is None or expires_at <= now:
        return None
    user = await user_repo.get_user_by_id(int(record["user_id"]))
    if not user or not user.get("is_active", 1) or ai_consent.is_opted_out_record(user):
        return None
    last_used = _naive_utc(record.get("last_used_at"))
    if last_used is None or now - last_used > _USED_INTERVAL:
        await tokens_repo.mark_used(int(record["id"]), now)
    return Principal(
        user, await ai_quality_access.is_technician(user), bool(record.get("can_write")), int(record["id"])
    )


async def sign_in(token: str, shared_secret_hash: str) -> Principal | None:
    """Return the token's owner, or ``None`` for the shared secret."""

    if token.startswith(TOKEN_PREFIX):
        principal = await authenticate(token)
        if principal is None:
            raise Refused(status.HTTP_401_UNAUTHORIZED, "Invalid or expired MCP token")
        return principal
    if not shared_secret_hash or not constant_time_compare(hash_secret(token), shared_secret_hash):
        raise Refused(status.HTTP_401_UNAUTHORIZED, "Invalid MCP token")
    return None


def require_write(principal: Principal | None) -> None:
    if principal and not principal.can_write:
        raise Refused(status.HTTP_403_FORBIDDEN, "This token is read-only")


def require_technician(principal: Principal | None) -> None:
    if principal and not principal.technician:
        raise Refused(status.HTTP_403_FORBIDDEN, "Technician access is required")


def require_super_admin(principal: Principal | None) -> None:
    if principal and not principal.user.get("is_super_admin"):
        raise Refused(status.HTTP_403_FORBIDDEN, "Only a super admin can read logs")


async def list_tickets(
    principal: Principal | None,
    *,
    status_filter: str | None,
    module_slug: str | None,
    company_id: int | None,
    assigned_user_id: int | None,
    search: str | None,
    limit: int,
) -> list[Mapping[str, Any]]:
    if principal is None or principal.technician:
        tickets = await tickets_repo.list_tickets(
            status=status_filter,
            module_slug=module_slug,
            company_id=company_id,
            assigned_user_id=assigned_user_id,
            search=search,
            limit=limit,
        )
    else:
        tickets = [
            ticket
            for ticket in await tickets_repo.list_tickets_for_user(
                principal.user_id,
                company_ids=[company_id] if company_id is not None else None,
                search=search,
                status=status_filter,
                limit=limit,
            )
            if (not module_slug or ticket.get("module_slug") == module_slug)
            and (assigned_user_id is None or ticket.get("assigned_user_id") == assigned_user_id)
        ]
    return [ticket for ticket in tickets if await ai_consent.is_ai_allowed_for_ticket(ticket)]


async def get_ticket(principal: Principal | None, ticket_id: int) -> Mapping[str, Any]:
    ticket = await tickets_repo.get_ticket(ticket_id)
    visible = bool(ticket) and (
        principal is None
        or principal.technician
        or ticket.get("requester_id") == principal.user_id
        or await tickets_repo.is_ticket_watcher(ticket_id, principal.user_id)
    )
    if not ticket or not visible:
        raise Refused(status.HTTP_404_NOT_FOUND, f"Ticket {ticket_id} not found")
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        log_warning("MCP request refused because of an AI opt-out", ticket_id=ticket_id)
        raise Refused(
            status.HTTP_403_FORBIDDEN,
            f"Ticket {ticket_id} is not available: its requester opted out of AI",
        )
    return ticket


async def list_replies(
    principal: Principal | None, ticket_id: int, *, include_internal: bool
) -> list[Mapping[str, Any]]:
    if principal and not principal.technician:
        include_internal = False
    return await ai_consent.filter_replies_for_ai(
        await tickets_repo.list_replies(ticket_id, include_internal=include_internal)
    )


async def create_reply(
    principal: Principal | None,
    ticket_id: int,
    *,
    author_id: int,
    body: str,
    is_internal: bool,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Add a reply under the same rules as the portal's reply form."""

    ticket = await get_ticket(principal, ticket_id)
    if principal:
        author_id = principal.user_id
        if not principal.technician:
            is_internal = False
            if ticket.get("requester_id") != principal.user_id:
                raise Refused(status.HTTP_403_FORBIDDEN, "Only the ticket's requester can reply")
    if ticket.get("xero_invoice_number"):
        raise Refused(status.HTTP_400_BAD_REQUEST, "Cannot reply to a billed ticket")
    assignment_error = tickets_service.reply_assignment_error(ticket, is_internal=is_internal)
    if principal and assignment_error:
        raise Refused(status.HTTP_400_BAD_REQUEST, assignment_error)
    clean = sanitize_rich_text(body)
    if not clean.has_rich_content:
        raise Refused(status.HTTP_400_BAD_REQUEST, "Reply body cannot be empty")
    reply = await tickets_repo.create_reply(
        ticket_id=ticket_id, author_id=author_id, body=clean.html, is_internal=is_internal
    )
    if principal is None:
        await tickets_service.emit_ticket_updated_event(
            ticket, actor_type="automation", actor={"id": author_id}
        )
        return ticket, reply
    actor_type = "technician" if principal.technician else "requester"
    tickets_service.schedule_ticket_ai_refresh(ticket_id)
    for emit in (
        tickets_service.emit_ticket_updated_event,
        tickets_service.emit_ticket_replied_event,
    ):
        await emit(ticket_id, actor_type=actor_type, actor=principal.user, reply=reply)
    await tickets_service.broadcast_ticket_event(action="reply", ticket_id=ticket_id)
    return ticket, reply


async def list_watchers(principal: Principal | None, ticket_id: int) -> list[Mapping[str, Any]]:
    if principal and not principal.technician:
        return []
    return await tickets_repo.list_watchers(ticket_id)
