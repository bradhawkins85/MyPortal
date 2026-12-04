"""One booking link per ticket for MyPortal booking.

The link is ``{portal}/public/book/{token}``: a random 256-bit token created
the first time the ticket needs one and reused in every email and on the
ticket page. It works while the ticket is open (closing stops it, reopening
restores it) and always books the ticket's current assigned technician, so
reassigning a ticket needs no new link. Staff can reset it, which retires the
old link.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Mapping
from time import monotonic
from typing import TYPE_CHECKING, Any

from loguru import logger

from app.repositories import booking_links as repo
from app.repositories import ticket_statuses as status_repo
from app.security.encryption import decrypt_secret, encrypt_secret

if TYPE_CHECKING:  # pragma: no cover - for type hints only
    from app.services.scheduling import Settings

PATH = "/public/book/"
CLOSED_SLUGS = frozenset({"resolved", "closed"})
_STATUS_CACHE_SECONDS = 60.0
_status_cache: dict[str, Any] = {"at": None, "closed": frozenset()}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clear_status_cache() -> None:
    _status_cache.update(at=None, closed=frozenset())


async def _closed_slugs() -> frozenset[str]:
    at = _status_cache["at"]
    if at is not None and monotonic() - at < _STATUS_CACHE_SECONDS:
        return _status_cache["closed"]
    closed = set(CLOSED_SLUGS)
    try:
        for definition in await status_repo.list_statuses():
            public = status_repo.slugify_status_label(str(definition.get("public_status") or ""))
            if public in CLOSED_SLUGS and definition.get("tech_status"):
                closed.add(str(definition["tech_status"]))
    except Exception as exc:  # noqa: BLE001 - the built-in closed statuses still apply
        logger.debug("Ticket statuses unavailable for booking links: {}", exc)
    _status_cache.update(at=monotonic(), closed=frozenset(closed))
    return _status_cache["closed"]


async def is_closed_status(status: str | None) -> bool:
    """Closed or resolved, including custom statuses customers see as Closed or Resolved."""

    return bool(status) and str(status) in await _closed_slugs()


def _url(portal_url: str, token: str) -> str:
    return portal_url.rstrip("/") + PATH + token


async def _store_new_token(ticket_id: int, *, replace: bool) -> None:
    token = secrets.token_urlsafe(32)
    if replace:
        await repo.set_token(ticket_id, _hash(token), encrypt_secret(token))
    else:
        await repo.set_token_if_missing(ticket_id, _hash(token), encrypt_secret(token))


async def link_for_ticket(ticket_id: int, *, portal_url: str) -> str:
    """The ticket's booking link, created on first use. The same URL on every call."""

    row = await repo.get_token_row(ticket_id) or {}
    if not row.get("booking_token_enc"):
        await _store_new_token(ticket_id, replace=False)
        row = await repo.get_token_row(ticket_id) or {}
    return _url(portal_url, decrypt_secret(str(row["booking_token_enc"]), allow_plaintext=False))


async def reset(ticket_id: int) -> None:
    """Replace the ticket's token; the old link stops working."""

    await _store_new_token(ticket_id, replace=True)


async def resolve(token: str) -> dict[str, Any] | None:
    """The open ticket a token belongs to, or ``None``."""

    token = str(token or "").strip()
    if not token or len(token) > 128:
        return None
    ticket = await repo.ticket_for_hash(_hash(token))
    if not ticket or await is_closed_status(ticket.get("status")):
        return None
    return ticket


async def booking_url_for_ticket(ticket: Mapping[str, Any], *, portal_url: str | None, settings: Settings,
                                 external_url: str | None = None) -> str | None:
    """Where the ticket's Book button and ``{{ticket.booking_url}}`` point.

    MyPortal booking: the ticket's link, when it has an assigned technician and
    is open. External booking: ``external_url`` (the technician's own link).
    """

    if not settings.native_booking:
        return external_url
    ticket_id = ticket.get("id")
    if not portal_url or not ticket_id or not ticket.get("assigned_user_id"):
        return None
    if await is_closed_status(ticket.get("status")):
        return None
    return await link_for_ticket(int(ticket_id), portal_url=str(portal_url))


def _portal_url() -> str | None:
    from app.core.config import get_settings

    value = get_settings().portal_url
    return str(value).rstrip("/") if value else None


async def page_booking_url(ticket: Mapping[str, Any], *, external_url: str | None) -> tuple[str | None, bool]:
    """The Book button's URL for a ticket page, and whether it is MyPortal booking.

    Falls back to the external link if the booking settings can't be read, so a
    database hiccup never hides the button that worked before.
    """

    from app.services import scheduling

    try:
        settings = await scheduling.load_settings()
        url = await booking_url_for_ticket(ticket, portal_url=_portal_url(), settings=settings,
                                           external_url=external_url)
    except Exception as exc:  # noqa: BLE001 - keep today's behaviour
        logger.warning("Could not work out the booking link for ticket {}: {}", ticket.get("id"), exc)
        return external_url, False
    return url, settings.native_booking


async def native_enabled() -> bool:
    from app.services import scheduling

    try:
        return (await scheduling.load_settings()).native_booking
    except Exception:  # noqa: BLE001 - treated as external booking
        return False
