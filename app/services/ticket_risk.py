"""The at-risk tickets queue: open tickets most likely to breach SLA or upset
the customer, worst first.

Each open ticket gets a score from signals MyPortal already has:

* its SLA state (breached or at risk), from :mod:`app.services.slas`;
* customer replies waiting since the last technician reply, and how long the
  oldest has waited;
* how the customer sounds in their latest reply (calm, concerned, frustrated
  or angry), read by the configured language model (the shared AI module) and
  cached per reply so it is only re-checked when the customer writes again.

Sentiment is checked when a technician asks (*Check customer mood*) or, once a
super admin switches it on (AI Insights, *What the AI does by itself*), every
few minutes. Each run reads up to :data:`SENTIMENT_BATCH` tickets whose latest
public reply is from the customer, never for customers who opted out of AI. A
frustrated or angry reply found by itself starts the ``tickets.customer_upset``
automations.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from app.core.logging import log_error
from app.repositories import ticket_risk as risk_repo
from app.repositories import tickets as tickets_repo
from app.services import ai_consent, ai_json, ai_options
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object

FEATURE = "ticket_sentiment"
SENTIMENTS = ("calm", "concerned", "frustrated", "angry")
SENTIMENT_POINTS = {"calm": 0, "concerned": 10, "frustrated": 25, "angry": 40}
SLA_POINTS = {"breached": 50, "at_risk": 30}
WAITING_REPLY_POINTS = 10
MAX_WAITING_REPLY_POINTS = 30
LONG_WAIT_HOURS = 24
LONG_WAIT_POINTS = 15
SENTIMENT_BATCH = 15
MIN_SCORE = 10
AUTOMATIC_OPTION = "customer_mood"
UPSET = frozenset({"frustrated", "angry"})
# Replies the model gave no usable answer for; asking again would not help.
_unreadable: set[int] = set()


def _utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def is_customer_reply(reply: Mapping[str, Any], ticket: Mapping[str, Any]) -> bool:
    author = reply.get("author_id")
    return author is None or (ticket.get("requester_id") is not None and author == ticket.get("requester_id"))


def waiting_customer_replies(
    replies: Sequence[Mapping[str, Any]], ticket: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """Customer replies after the last technician reply (the first message counts)."""

    waiting: list[Mapping[str, Any]] = []
    for reply in replies:
        if is_customer_reply(reply, ticket):
            waiting.append(reply)
        else:
            waiting = []
    return waiting


def score_ticket(
    ticket: Mapping[str, Any],
    *,
    sla: Mapping[str, Any] | None,
    waiting: Sequence[Mapping[str, Any]],
    sentiment: str | None,
    now: datetime,
) -> tuple[int, list[str]]:
    """The risk score and the plain-English reasons behind it."""

    score = 0
    reasons: list[str] = []
    state = (sla or {}).get("state")
    if state in SLA_POINTS:
        score += SLA_POINTS[state]
        reasons.append("SLA breached" if state == "breached" else "SLA at risk")
    if waiting:
        count = len(waiting)
        score += min(MAX_WAITING_REPLY_POINTS, WAITING_REPLY_POINTS * count)
        reasons.append(f"{count} customer repl{'ies' if count != 1 else 'y'} waiting")
        oldest = _utc(waiting[0].get("created_at"))
        if oldest:
            hours = (now - oldest).total_seconds() / 3600
            if hours >= LONG_WAIT_HOURS:
                score += LONG_WAIT_POINTS
                days = int(hours // 24)
                reasons.append(f"Waiting {days} day{'s' if days != 1 else ''}")
    if sentiment in SENTIMENT_POINTS and SENTIMENT_POINTS[sentiment]:
        score += SENTIMENT_POINTS[sentiment]
        reasons.append(f"Customer sounds {sentiment}")
    return score, reasons


async def current_mood(ticket: Mapping[str, Any], replies: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """How the customer sounds in the reply they are still waiting on, when it has been read."""

    public = [reply for reply in replies if not reply.get("is_internal")]
    latest = max(public, key=lambda reply: int(reply.get("id") or 0), default=None)
    if latest is None or not is_customer_reply(latest, ticket):
        return None
    stored = (await risk_repo.list_sentiment([int(ticket["id"])])).get(int(ticket["id"]))
    if not stored or stored.get("reply_id") != latest.get("id"):
        return None
    return {"sentiment": stored["sentiment"], "reason": stored.get("reason")}


def _risk_level(score: int) -> str:
    if score >= 60:
        return "danger"
    if score >= 30:
        return "warning"
    return "info"


async def build_queue(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """Open tickets with a risk score of at least :data:`MIN_SCORE`, worst first."""

    from app.services import slas as sla_service

    now = now or datetime.now(timezone.utc)
    tickets = await risk_repo.list_open_tickets()
    if not tickets:
        return []
    ids = [int(ticket["id"]) for ticket in tickets]
    try:
        slas = await sla_service.statuses_for_tickets(ids)
    except Exception as exc:  # the queue still works without SLA data
        log_error("At-risk queue could not load SLA states", error=str(exc))
        slas = {}
    replies_by_ticket: dict[int, list[dict[str, Any]]] = {}
    for reply in await risk_repo.list_public_replies(ids):
        replies_by_ticket.setdefault(int(reply["ticket_id"]), []).append(reply)
    sentiment = await risk_repo.list_sentiment(ids)
    queue: list[dict[str, Any]] = []
    for ticket in tickets:
        ticket_id = int(ticket["id"])
        replies = replies_by_ticket.get(ticket_id, [])
        waiting = waiting_customer_replies(replies, ticket)
        latest = replies[-1] if replies else None
        stored = sentiment.get(ticket_id)
        current = (
            stored["sentiment"]
            if stored and latest and is_customer_reply(latest, ticket) and stored.get("reply_id") == latest.get("id")
            else None
        )
        score, reasons = score_ticket(ticket, sla=slas.get(ticket_id), waiting=waiting, sentiment=current, now=now)
        if score < MIN_SCORE:
            continue
        oldest = _utc(waiting[0].get("created_at")) if waiting else None
        queue.append({
            **ticket,
            "score": score,
            "level": _risk_level(score),
            "reasons": reasons,
            "sla": slas.get(ticket_id),
            "waiting_since": oldest.isoformat() if oldest else None,
            "sentiment": current,
            "sentiment_reason": stored.get("reason") if current and stored else None,
            "needs_sentiment": bool(waiting) and current is None,
        })
    queue.sort(key=lambda item: (-item["score"], item["waiting_since"] or "9999"))
    return queue


def build_sentiment_prompt(ticket_id: int, text: str) -> str:
    return build_prompt(
        "Read the customer's latest message on helpdesk ticket "
        f"ticket:{ticket_id} and say how they sound: calm, concerned, frustrated or "
        "angry. Give a short reason (under 120 characters) quoting nothing personal.",
        [UntrustedRecord(f"ticket:{ticket_id}", "customer message", {"text": text},
                         "Use only to judge the customer's mood")],
        task='Return only a JSON object: {"sentiment": "calm" | "concerned" | "frustrated" | "angry", "reason": string}.',
    )


def parse_sentiment(response: Any) -> tuple[str, str]:
    from app.services import modules as modules_service

    parsed = validate_object(
        modules_service._ai_response_object(response, {"sentiment", "reason"}),
        {
            "sentiment": lambda value: isinstance(value, str) and value.strip().casefold() in SENTIMENTS,
            "reason": lambda value: isinstance(value, str),
        },
    )
    return parsed["sentiment"].strip().casefold(), parsed["reason"].strip()[:255]


def forget_unreadable() -> None:
    _unreadable.clear()


async def check_automatically() -> int:
    """Read new customer replies when a super admin allows it; return how many."""

    if not await ai_options.get(AUTOMATIC_OPTION):
        return 0
    return await check_sentiment(await build_queue(), automatic=True)


async def check_sentiment(
    queue: Sequence[Mapping[str, Any]], *, limit: int = SENTIMENT_BATCH, automatic: bool = False
) -> int:
    """Read the latest customer reply of up to ``limit`` queued tickets."""

    from app.services import modules as modules_service
    from app.services import tickets as tickets_service

    checked = 0
    for item in queue:
        if checked >= limit:
            break
        if not item.get("needs_sentiment"):
            continue
        ticket_id = int(item["id"])
        ticket = await tickets_repo.get_ticket(ticket_id)
        if not ticket or not await ai_consent.is_ai_allowed_for_ticket(ticket):
            continue
        replies = await risk_repo.list_public_replies([ticket_id])
        if not replies or not is_customer_reply(replies[-1], ticket):
            continue
        latest = replies[-1]
        if automatic and int(latest["id"]) in _unreadable:
            continue
        text = modules_service._ai_prompt_ticket_text(latest.get("body"), limit=2000)
        if not text.strip():
            continue
        checked += 1
        try:
            _, mood = await ai_json.ask(
                {"prompt": build_sentiment_prompt(ticket_id, text), "temperature": 0.0, "max_tokens": 120,
                 "usage_feature": FEATURE},
                parse_sentiment,
                schema=ai_json.shape(sentiment=ai_json.one_of(SENTIMENTS), reason=ai_json.STRING),
            )
        except ai_json.InvalidAnswer:
            _unreadable.add(int(latest["id"]))
            continue
        if mood is None:
            continue
        sentiment, reason = mood
        await risk_repo.save_sentiment(ticket_id, int(latest["id"]), sentiment, reason or None)
        if automatic and sentiment in UPSET:
            try:
                await tickets_service.emit_customer_upset_event(ticket, mood={"sentiment": sentiment, "reason": reason})
            except Exception as exc:
                log_error("Automations for an upset customer failed", ticket_id=ticket_id, error=str(exc))
    return checked
