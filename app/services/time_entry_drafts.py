"""Draft a billable time entry from a technician's recent ticket activity.

The technician clicks *Draft time entry* in the reply form. MyPortal gathers
what they did on the ticket since their last logged time (their replies and
internal notes, and how long they had the ticket open), and the configured
language model (the shared AI module) writes an invoice-ready note, an estimate
of minutes and a labour type chosen only from the configured ones. The draft
fills the reply form as an internal note for the technician to check and
submit; nothing is saved automatically.

Ticket text is passed as untrusted records
(:mod:`app.services.ai_prompt_security`). Tickets whose requester opted out of
AI are never sent (:mod:`app.services.ai_consent`).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from app.repositories import labour_types as labour_types_repo
from app.repositories import ticket_clocks as clocks_repo
from app.repositories import tickets as tickets_repo
from app.services import ai_consent, ai_json
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object

FEATURE = "ticket_time_entry_drafts"
MAX_ACTIVITY = 12
MAX_NOTE_LENGTH = 600
MIN_MINUTES = 5
MAX_MINUTES = 480


MESSAGES = {
    "opted_out": "The requester asked not to have their requests processed by AI.",
    "no_activity": "You have no replies or notes on this ticket since your last time entry.",
    "model_failed": "The AI model could not draft a time entry.",
    "invalid_answer": "The AI model returned an invalid time entry.",
}
GENERIC_MESSAGE = "Could not draft a time entry for this ticket."


class DraftError(Exception):
    """No time entry could be drafted; ``code`` picks the message to show."""

    def __init__(self, code: str) -> None:
        super().__init__(MESSAGES.get(code, GENERIC_MESSAGE))
        self.code = code


def message_for(code: str) -> str:
    """The fixed message shown to the technician for an error code."""

    return MESSAGES.get(code, GENERIC_MESSAGE)


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def activity_since_last_entry(
    replies: Sequence[Mapping[str, Any]], user_id: int
) -> tuple[list[Mapping[str, Any]], datetime | None]:
    """The technician's replies after their last reply with logged minutes."""

    mine = [reply for reply in replies if reply.get("author_id") == user_id]
    cutoff: datetime | None = None
    for reply in mine:
        if (reply.get("minutes_spent") or 0) > 0:
            cutoff = _as_utc(reply.get("created_at")) or cutoff
    activity = [
        reply
        for reply in mine
        if not (reply.get("minutes_spent") or 0) > 0
        and (cutoff is None or (_as_utc(reply.get("created_at")) or cutoff) > cutoff)
    ]
    return activity[-MAX_ACTIVITY:], cutoff


def open_minutes(clocks: Sequence[Mapping[str, Any]], since: datetime | None) -> int:
    """Minutes the technician had the ticket page open after ``since``."""

    seconds = 0.0
    for clock in clocks:
        start = _as_utc(clock.get("started_at"))
        end = _as_utc(clock.get("ended_at")) or _as_utc(clock.get("last_seen_at"))
        if not start or not end or end <= start:
            continue
        if since and end <= since:
            continue
        if since and start < since:
            start = since
        seconds += (end - start).total_seconds()
    return int(seconds // 60)


def round_minutes(value: int) -> int:
    clamped = max(MIN_MINUTES, min(MAX_MINUTES, int(value)))
    return int(math.ceil(clamped / 5) * 5)


def build_draft_prompt(
    ticket_id: int,
    records: list[UntrustedRecord],
    *,
    labour_types: Sequence[str],
    minutes_open: int,
) -> str:
    import json

    return build_prompt(
        "Write a billable time entry for the technician's own work on helpdesk "
        f"ticket ticket:{ticket_id}, using the activity records. The note is "
        "shown on the customer's invoice: one or two plain-English sentences "
        "saying what was done, in the past tense, without names, email "
        "addresses, passwords or internal jargon. Estimate the minutes the "
        "work took. "
        + (
            f"The technician had the ticket open for about {minutes_open} minutes; "
            "treat that as an upper bound unless the records show offline work. "
            if minutes_open
            else ""
        )
        + "Choose labour_type only from the allowed labour types, or null.\n"
        f"Allowed labour types: {json.dumps(list(labour_types)) if labour_types else '[] (return null)'}",
        records,
        task=(
            'Return only a JSON object: {"note": string, "minutes": integer, '
            '"labour_type": string or null}.'
        ),
    )


def parse_draft(response: Any, labour_types: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    from app.services import modules as modules_service

    choices = {name.casefold(): name for name in labour_types}
    parsed = validate_object(
        modules_service._ai_response_object(response, {"note", "minutes", "labour_type"}),
        {
            "note": lambda value: isinstance(value, str) and 0 < len(value.strip()) <= MAX_NOTE_LENGTH * 2,
            "minutes": lambda value: isinstance(value, int) and not isinstance(value, bool) and value > 0,
            "labour_type": lambda value: modules_service._is_optional_choice(value, choices),
        },
    )
    labour_name = choices[parsed["labour_type"].strip().casefold()] if parsed["labour_type"] else None
    return {
        "note": parsed["note"].strip()[:MAX_NOTE_LENGTH],
        "minutes": round_minutes(parsed["minutes"]),
        "labour_type_id": labour_types[labour_name]["id"] if labour_name else None,
        "labour_type_name": labour_name,
    }


async def draft_time_entry(ticket: Mapping[str, Any], *, user: Mapping[str, Any]) -> dict[str, Any]:
    from app.services import modules as modules_service

    ticket_id = int(ticket["id"])
    user_id = int(user["id"])
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        raise DraftError("opted_out")
    replies = await tickets_repo.list_replies(ticket_id)
    activity, cutoff = activity_since_last_entry(replies, user_id)
    if not activity:
        raise DraftError("no_activity")
    minutes_open = open_minutes(await clocks_repo.list_user_clocks(ticket_id, user_id), cutoff)
    labour_rows = await labour_types_repo.list_labour_types()
    labour_types = {str(row["name"]): row for row in labour_rows if row.get("name") and row.get("id")}

    prepare = modules_service._ai_prompt_ticket_text
    records = [
        UntrustedRecord(
            f"ticket:{ticket_id}",
            "helpdesk ticket",
            {"subject": prepare(ticket.get("subject"), limit=255)},
            "Use only to understand what the work was about",
        )
    ]
    for index, reply in enumerate(activity, start=1):
        created = _as_utc(reply.get("created_at"))
        records.append(
            UntrustedRecord(
                f"activity:{index}",
                "technician internal note" if reply.get("is_internal") else "technician reply",
                {
                    "written_at": created.isoformat() if created else "",
                    "text": prepare(reply.get("body"), limit=1500),
                },
                "Use only to describe and time the technician's work",
            )
        )
    prompt = build_draft_prompt(
        ticket_id, records, labour_types=list(labour_types), minutes_open=minutes_open
    )
    try:
        result, draft = await ai_json.ask(
            {"prompt": prompt, "temperature": 0.2, "max_tokens": 400, "usage_feature": FEATURE},
            lambda response: parse_draft(response, labour_types),
            schema=ai_json.shape(
                note=ai_json.STRING,
                minutes=ai_json.INTEGER,
                labour_type=ai_json.one_of(labour_types, optional=True),
            ),
        )
    except ai_json.InvalidAnswer as exc:
        raise DraftError("invalid_answer") from exc
    if draft is None:
        raise DraftError("model_failed")
    if minutes_open and draft["minutes"] > round_minutes(minutes_open) * 2:
        draft["minutes"] = round_minutes(minutes_open)
    count = len(activity)
    draft["basis"] = (
        f"Based on your {count} update{'s' if count != 1 else ''} since "
        + ("your last time entry" if cutoff else "you started on this ticket")
        + (f" and about {minutes_open} minutes with the ticket open." if minutes_open else ".")
    )
    draft["model"] = result.get("model")
    return draft
