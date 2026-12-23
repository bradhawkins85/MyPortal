"""Find anything: quick results from across the portal for one search box.

Tickets are matched by their words and number. Everything else, and tickets
that say the same thing in other words, comes from the AI search index, which
checks each record against the person's access. No language model writes
anything here, so results are quick and free. People who opted out of AI, and
portals with AI off, still get the word matches.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Mapping, Sequence
from typing import Any

from app.core.logging import log_warning
from app.repositories import tickets as tickets_repo
from app.services import ai_consent, rag_retrieval
from app.services import modules as modules_service
from app.services.agent_sources import SOURCE_REGISTRY
from app.services.rag_urls import canonical_source_url

MIN_QUERY = 2
MAX_QUERY = 200
_PER_GROUP = 5
_TICKETS = 5
_TIMEOUT_SECONDS = 4.0
_DETAIL_CHARS = 140
# Records whose pages customers and technicians can open. Super admins search everything.
_CUSTOMER_SOURCES = ("tickets", "knowledge_base", "assets")
_TECHNICIAN_SOURCES = (*_CUSTOMER_SOURCES, "ticket_comments", "chats")
_TAG = re.compile(r"<[^<>]{0,500}>")


def _plain(value: Any) -> str:
    text = " ".join(html.unescape(_TAG.sub(" ", str(value or "")[:2000])).split())
    return text if len(text) <= _DETAIL_CHARS else text[:_DETAIL_CHARS].rsplit(" ", 1)[0] + "…"


async def _numbered_ticket(query: str, user: Mapping[str, Any], staff: bool) -> Mapping[str, Any] | None:
    """The ticket with exactly this number, when the person may open it."""

    if not re.fullmatch(r"#?[A-Za-z]{0,6}-?\d{1,12}", query):
        return None
    ticket = await tickets_repo.get_ticket_by_number_or_id(query)
    if not ticket or staff or ticket.get("requester_id") == int(user["id"]):
        return ticket
    return ticket if await tickets_repo.is_ticket_watcher(int(ticket["id"]), int(user["id"])) else None


async def _tickets(query: str, user: Mapping[str, Any], staff: bool) -> list[dict[str, Any]]:
    if staff:
        rows = await tickets_repo.list_tickets(search=query, limit=_TICKETS)
    else:
        rows = await tickets_repo.list_tickets_for_user(int(user["id"]), search=query, limit=_TICKETS)
    numbered = await _numbered_ticket(query, user, staff)
    if numbered:
        rows = [numbered, *(row for row in rows if row["id"] != numbered["id"])]
    prefix = "/admin/tickets" if staff else "/tickets"
    return [
        {
            "kind": "tickets", "url": f"{prefix}/{int(row['id'])}",
            "title": f"#{row.get('ticket_number') or row['id']} {row.get('subject') or ''}".strip(),
            "detail": " · ".join(str(part) for part in (row.get("company_name"), str(row.get("status") or "").replace("_", " ")) if part),
        }
        for row in rows
    ]


async def _indexed(
    query: str, user: Mapping[str, Any], staff: bool, *, memberships: Sequence[Mapping[str, Any]], active_company_id: int | None
) -> list[dict[str, Any]]:
    if not await modules_service.llm_available() or not await ai_consent.is_ai_allowed_for_user(user.get("id")):
        return []
    sources = list(SOURCE_REGISTRY) if user.get("is_super_admin") else list(_TECHNICIAN_SOURCES if staff else _CUSTOMER_SOURCES)
    try:
        candidates = await asyncio.wait_for(
            rag_retrieval.retrieve_candidates(
                query, user, active_company_id=active_company_id, memberships=memberships, source_filters=sources, rerank=False,
            ),
            timeout=_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # the word matches are still worth showing
        log_warning("Portal search could not use the search index", error=type(exc).__name__)
        return []
    found = []
    for candidate in candidates:
        kind = str(candidate.get("source_type") or "")
        url = canonical_source_url(kind, candidate.get("source_id"), metadata=candidate.get("metadata"), supplied_url=candidate.get("url"))
        if not url:
            continue
        if not staff:
            url = url.replace("/admin/tickets/", "/tickets/", 1)
        found.append({
            "kind": "tickets" if kind == "ticket_comments" else kind, "url": url,
            "title": _plain(candidate.get("title")) or "Untitled", "detail": _plain(candidate.get("excerpt")),
        })
    return found


async def find(
    query: str, user: Mapping[str, Any], *, memberships: Sequence[Mapping[str, Any]], active_company_id: int | None
) -> list[dict[str, Any]]:
    """``{label, items: [{title, detail, url}]}`` per kind of record, best first."""

    query = " ".join(str(query or "").split())[:MAX_QUERY]
    if len(query) < MIN_QUERY:
        return []
    staff = await rag_retrieval.is_staff(user)
    by_words, by_meaning = await asyncio.gather(
        _tickets(query, user, staff),
        _indexed(query, user, staff, memberships=memberships, active_company_id=active_company_id),
    )
    groups: dict[str, list[dict[str, Any]]] = {}
    seen: set[str] = set()
    for item in [*by_words, *by_meaning]:
        kind = item.pop("kind")
        items = groups.setdefault(kind, [])
        limit = _PER_GROUP + (_TICKETS if kind == "tickets" else 0)
        if item["url"] in seen or len(items) >= limit:
            continue
        seen.add(item["url"])
        items.append(item)
    return [
        {"label": SOURCE_REGISTRY[kind].label if kind in SOURCE_REGISTRY else kind.replace("_", " ").capitalize(), "items": items}
        for kind, items in groups.items() if items
    ]
