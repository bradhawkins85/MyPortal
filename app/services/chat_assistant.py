"""Talk to a customer in chat until they are helped or a ticket is logged.

When a super admin switches it on (AI Insights, *What the AI does by itself*),
a customer who writes in the portal chat, Matrix or the tray chat gets a reply
straight away. The reply uses only knowledge base articles that customer may
open; otherwise it asks for the details a technician needs and then logs the
ticket. It goes quiet as soon as a technician writes or a ticket is linked.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from html import escape
from typing import Any, Mapping, Sequence

from app.core.config import get_settings
from app.core.logging import log_error
from app.repositories import chat as chat_repo
from app.repositories import knowledge_base as kb_repo
from app.services import ai_consent, ai_json, ai_options, chat_ticket_sync, rag_retrieval, ticket_deflection
from app.services import matrix_ai_waiting_assistant as waiting
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object
from app.services.knowledge_base_conditionals import shared_content

FEATURE = "chat_assistant"
OPTION = "chat_assistant"
# People often send a thought over several messages; wait for the last one.
DEBOUNCE_SECONDS = 6
# After this many messages from the assistant a ticket is logged regardless.
MAX_REPLIES = 5
_NEXT = ("continue", "ticket", "solved")
_LINK = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9]{3,}")


async def is_on() -> bool:
    return bool(await ai_options.get(OPTION))


async def _may_reply(room: Mapping[str, Any] | None, sent_at: datetime | None) -> bool:
    if not room or room.get("status") != "open" or room.get("linked_ticket_id"):
        return False
    if int(room.get("ai_bot_response_count") or 0) >= MAX_REPLIES:
        return False
    written = waiting._as_datetime(room.get("ai_last_user_message_at"))
    answered = waiting._as_datetime(room.get("ai_last_bot_response_at"))
    asked = waiting._as_datetime(sent_at)
    if written and asked and written > asked:
        return False  # a newer message has its own reply on the way
    if written and answered and answered >= written:
        return False
    return not await chat_repo.has_technician_message(int(room["id"]))


async def _articles(room: Mapping[str, Any], question: str) -> list[dict[str, Any]]:
    """Up to four articles this customer may open that are about the question."""

    visible = {
        int(article["id"]): article
        for article in await kb_repo.list_articles(include_unpublished=False)
        if waiting._article_visible_to_room(article, room)
    }
    company_id = room.get("company_id")
    chosen: list[int] = []
    try:
        candidates = await rag_retrieval.retrieve_candidates(
            question[-1500:],
            {"id": room.get("created_by_user_id") or 0, "company_id": company_id, "is_super_admin": False},
            active_company_id=company_id,
            memberships=[{"company_id": company_id}] if company_id else [],
            source_filters=("knowledge_base",), limit=8, rerank=False,
        )
        chosen = [int(item["source_id"]) for item in candidates if str(item.get("source_id")).isdigit()]
    except Exception as exc:  # word matching below still works
        log_error("Chat assistant article search failed", room_id=room.get("id"), error=str(exc))
    if not any(number in visible for number in chosen):
        words = set(_WORD.findall(question.casefold()))
        scores = {
            number: len(words & set(_WORD.findall(
                f"{article.get('title')} {article.get('summary') or ''} {' '.join(map(str, article.get('ai_tags') or []))}".casefold()
            )))
            for number, article in visible.items()
        }
        chosen = [number for number in sorted(scores, key=lambda number: -scores[number]) if scores[number]]
    found = []
    for number in dict.fromkeys(chosen):
        article = visible.get(number)
        text = ticket_deflection.plain_text(shared_content(article), 3000) if article else ""
        if text:
            found.append({**article, "text": text})
    return found[:4]


def build_reply_prompt(transcript: str, articles: Sequence[Mapping[str, Any]], *, last_reply: bool) -> str:
    records = [UntrustedRecord("chat", "chat with the customer so far", {"text": transcript}, "Use to understand what the customer needs")]
    records += [
        UntrustedRecord(f"A{number}", "knowledge base article", {"title": article.get("title"), "text": article["text"]}, "Use as the only source for instructions")
        for number, article in enumerate(articles, start=1)
    ]
    return build_prompt(
        "You are the assistant that answers first in an IT support chat. Write the next message to the customer: friendly, plain "
        "English, under 90 words, one question at a time. If an article solves the problem, give its steps and list the article's "
        "id in articles. Use only the articles for instructions; never invent steps, prices, times or promises, and never ask for a "
        "password or code. If no article helps, ask for the most useful missing detail: what happens, the exact message, which "
        "computer or program, who is affected, since when. next: 'ticket' when you know enough for a technician to start, the "
        "steps did not work, it is urgent, or the customer asks for a person; 'solved' only when the customer says it is fixed; "
        "otherwise 'continue'. With 'ticket', also write subject (under 12 words) and summary (what is known, for a technician; "
        "only facts from the chat), and do not ask another question."
        + (" This is your last message, so next must be 'ticket' unless it is solved." if last_reply else ""),
        records,
        task='Return only a JSON object: {"reply": string, "articles": ["A1", ...], "next": "continue"|"ticket"|"solved", "subject": string, "summary": string}.',
    )


def _parse(response: Any) -> dict[str, Any]:
    from app.services import modules as modules_service

    def text(value: Any) -> bool:
        return isinstance(value, str)

    parsed = validate_object(
        modules_service._ai_response_object(response, {"reply", "articles", "next", "subject", "summary"}),
        {"reply": lambda value: text(value) and bool(value.strip()), "next": lambda value: value in _NEXT, "subject": text, "summary": text,
         "articles": lambda value: isinstance(value, list) and all(text(item) for item in value)},
    )
    return parsed


def _link(article: Mapping[str, Any]) -> str:
    settings = get_settings()
    base = str(settings.public_base_url or settings.portal_url or "").rstrip("/")
    return f"{base}/knowledge-base/articles/{article['slug']}"


async def reply_to(room_id: int, sent_at: datetime | None) -> str:
    """Answer the customer's latest message: ``replied``, ``ticket``, ``skipped`` or ``failed``."""

    if not await is_on():
        return "skipped"
    if DEBOUNCE_SECONDS:
        await asyncio.sleep(DEBOUNCE_SECONDS)
    room = await chat_repo.get_room(room_id)
    if not await _may_reply(room, sent_at) or not await ai_consent.is_ai_allowed_for_chat(room):
        return "skipped"
    count = int(room.get("ai_bot_response_count") or 0)
    last_reply = count + 1 >= MAX_REPLIES
    try:
        transcript = await waiting._chat_transcript(room_id)
        articles = await _articles(room, transcript)
        _, answer = await ai_json.ask(
            {"prompt": build_reply_prompt(transcript, articles, last_reply=last_reply), "temperature": 0.3, "max_tokens": 700, "usage_feature": FEATURE},
            _parse,
            schema=ai_json.shape(reply=ai_json.STRING, articles=ai_json.STRINGS, next=ai_json.one_of(_NEXT), subject=ai_json.STRING, summary=ai_json.STRING),
        )
    except Exception as exc:
        log_error("Chat assistant could not answer", room_id=room_id, error=str(exc))
        return "failed"
    if answer is None:
        return "failed"
    # A technician may have answered, or the customer written more, meanwhile.
    room = await chat_repo.get_room(room_id)
    if not await _may_reply(room, sent_at) or not await chat_repo.reserve_ai_bot_response(room_id, expected_count=count):
        return "skipped"

    body = _LINK.sub("", answer["reply"]).strip()[:1500]
    formatted = f"<p>{escape(body)}</p>".replace("\n", "<br>")
    by_id = {f"A{number}": article for number, article in enumerate(articles, start=1)}
    for name in dict.fromkeys(answer["articles"]):
        if name in by_id:
            title, link = str(by_id[name].get("title") or "Article"), _link(by_id[name])
            body += f"\n{title}: {link}"
            formatted += f'<p><a href="{escape(link, quote=True)}">{escape(title)}</a></p>'
    make_ticket = answer["next"] == "ticket" or (last_reply and answer["next"] != "solved")
    if make_ticket:
        try:
            ticket = await chat_ticket_sync.create_ticket_from_chat(
                room_id, actor=None, subject=answer["subject"].strip() or None, summary=answer["summary"].strip() or None,
            )
        except Exception as exc:
            log_error("Chat assistant could not log a ticket", room_id=room_id, error=str(exc))
            await chat_repo.release_ai_bot_response_reservation(room_id, reserved_count=count + 1)
            return "failed"
        note = f"I've logged this as ticket #{ticket.get('ticket_number') or ticket['id']}. A technician will take it from here, and you can keep writing in this chat."
        body, formatted = f"{body}\n{note}", f"{formatted}<p>{escape(note)}</p>"
        await waiting._audit("chat_assistant.ticket_created", room_id, {"ticket_id": ticket["id"]})
    if not await waiting._send_bot_message(room, body, formatted_body=formatted, response_count=count + 1):
        if not make_ticket:
            await chat_repo.release_ai_bot_response_reservation(room_id, reserved_count=count + 1)
            return "failed"
    return "ticket" if make_ticket else "replied"
