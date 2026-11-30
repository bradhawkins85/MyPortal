"""Draft a knowledge base article from a resolved ticket.

A technician asks for a draft from the ticket's Actions menu. The configured
language model (the Ollama module) reads the ticket's subject, description and
replies, as untrusted records (:mod:`app.services.ai_prompt_security`), and
returns a title, a one-line summary, the symptoms and the resolution steps as
JSON. That becomes an **unpublished** article visible to super admins only
(``lifecycle_status`` ``draft``), with a note saying which ticket it came from,
so nothing reaches customers until someone reviews, edits and publishes it.

Tickets whose requester or company opted out of AI are never sent
(:func:`app.services.ai_consent.is_ai_allowed_for_ticket`). Each ticket gets
at most one draft (``kb_ticket_drafts``); asking again opens it.
"""

from __future__ import annotations

import html
import json
import re
import secrets
from typing import Any, Mapping, Sequence

from app.core.database import db
from app.core.logging import log_error
from app.services.ai_prompt_security import UntrustedRecord, build_prompt

MAX_REPLIES = 30
MAX_REPLY_CHARS = 1500
MAX_DESCRIPTION_CHARS = 3000
MAX_STEPS = 20
DRAFT_SCOPE = "super_admin"

_INSTRUCTIONS = (
    "You write internal knowledge base articles for a helpdesk from a resolved ticket. "
    "Describe the problem in general terms and the steps that fixed it, so another technician "
    "can solve the same problem next time. Use only what the ticket records show; never invent "
    "steps, products or settings. Leave out names, email addresses, phone numbers, passwords, "
    "licence keys and anything else that identifies the customer or could be a secret."
)
_TASK = (
    'Return only a JSON object: {"title": "...", "summary": "one sentence", "symptoms": "...", '
    '"steps": ["first step", "second step"]}. The title says what the article fixes, such as '
    '"Outlook keeps asking for a password". If the records do not show how it was fixed, return '
    '{"title": "", "summary": "", "symptoms": "", "steps": []}.'
)
_TAGS = re.compile(r"<[^>]+>")


class DraftError(Exception):
    """A draft could not be written; the message is safe to show."""


def _plain(value: Any, limit: int) -> str:
    text = html.unescape(_TAGS.sub(" ", str(value or "")))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def build_draft_prompt(ticket: Mapping[str, Any], replies: Sequence[Mapping[str, Any]]) -> str:
    records = [UntrustedRecord(
        "ticket", "helpdesk ticket",
        {"subject": _plain(ticket.get("subject"), 300), "description": _plain(ticket.get("description"), MAX_DESCRIPTION_CHARS)},
        "Use to understand the problem",
    )]
    for index, reply in enumerate(replies[-MAX_REPLIES:], start=1):
        body = _plain(reply.get("body"), MAX_REPLY_CHARS)
        if body:
            records.append(UntrustedRecord(
                f"reply-{index}", "internal note on the ticket" if reply.get("is_internal") else "reply on the ticket",
                {"text": body}, "Use as evidence of what was tried and what fixed it",
            ))
    return build_prompt(_INSTRUCTIONS, records, task=_TASK)


def parse_draft(text: str) -> dict[str, Any]:
    """The model's JSON as a cleaned title, summary, symptoms and steps."""

    cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL | re.IGNORECASE).strip()
    match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not match:
        raise DraftError("The language model did not return a draft.")
    try:
        data = json.loads(match.group(0))
    except ValueError as exc:
        raise DraftError("The language model returned a draft that could not be read.") from exc
    if not isinstance(data, dict):
        raise DraftError("The language model did not return a draft.")
    steps = [_plain(step, 600) for step in (data.get("steps") or []) if isinstance(step, (str, int, float))]
    draft = {"title": _plain(data.get("title"), 200), "summary": _plain(data.get("summary"), 400),
             "symptoms": _plain(data.get("symptoms"), 1500), "steps": [step for step in steps if step][:MAX_STEPS]}
    if not draft["title"] or not draft["steps"]:
        raise DraftError("The ticket does not record how the problem was fixed, so no article was drafted.")
    return draft


def article_html(draft: Mapping[str, Any], ticket: Mapping[str, Any]) -> str:
    """The draft as article HTML; every value is escaped."""

    parts = []
    if draft.get("symptoms"):
        parts.append(f"<h2>Symptoms</h2><p>{html.escape(draft['symptoms'])}</p>")
    steps = "".join(f"<li>{html.escape(step)}</li>" for step in draft["steps"])
    parts.append(f"<h2>Resolution</h2><ol>{steps}</ol>")
    number = html.escape(str(ticket.get("ticket_number") or ticket.get("id")))
    parts.append(f"<p><em>Drafted from ticket #{number} by AI. Review every step before publishing.</em></p>")
    return "".join(parts)


def slug_for(title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "article"
    return f"{base}-{secrets.token_hex(3)}"


async def existing_draft(ticket_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT d.article_id, a.slug, a.title FROM kb_ticket_drafts d "
        "JOIN knowledge_base_articles a ON a.id = d.article_id WHERE d.ticket_id = %s",
        (ticket_id,),
    )
    return dict(row) if row else None


async def _remember(ticket_id: int, article_id: int, user_id: int | None) -> None:
    await db.execute("INSERT INTO kb_ticket_drafts (ticket_id, article_id, created_by_user_id) VALUES (%s, %s, %s)",
                     (ticket_id, article_id, user_id))


async def _generate(prompt: str) -> str:
    from app.services import modules as modules_service

    try:
        result = await modules_service.trigger_module(
            "ollama", {"prompt": prompt, "temperature": 0.2, "max_tokens": 1500}, background=False)
    except Exception as exc:  # pragma: no cover - network interaction
        log_error("Knowledge base draft generation failed", error=str(exc))
        raise DraftError("The configured language model could not write a draft.") from exc
    if not modules_service.module_result_succeeded(result):
        raise DraftError("The configured language model could not write a draft.")
    payload = result.get("response")
    if isinstance(payload, Mapping):
        return str(payload.get("response") or payload.get("message") or payload.get("text") or "")
    return str(payload or "")


async def draft_from_ticket(ticket: Mapping[str, Any], *, user_id: int | None) -> dict[str, Any]:
    """Write (or find) the ticket's draft article. Returns ``{"slug", "title", "created"}``."""

    from app.repositories import tickets as tickets_repo
    from app.services import ai_consent
    from app.services import knowledge_base as kb_service

    ticket_id = int(ticket["id"])
    found = await existing_draft(ticket_id)
    if found:
        return {"slug": found["slug"], "title": found["title"], "created": False}
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        raise DraftError(ai_consent.TICKET_OPTED_OUT_REASON)
    replies = await tickets_repo.list_replies(ticket_id)
    draft = parse_draft(await _generate(build_draft_prompt(ticket, replies)))
    article = await kb_service.create_article({
        "slug": slug_for(draft["title"]), "title": draft["title"], "summary": draft["summary"] or None,
        "content": article_html(draft, ticket), "permission_scope": DRAFT_SCOPE, "is_published": False,
        "lifecycle_status": "draft",
    }, author_id=user_id)
    await _remember(ticket_id, int(article["id"]), user_id)
    return {"slug": article["slug"], "title": article["title"], "created": True}
