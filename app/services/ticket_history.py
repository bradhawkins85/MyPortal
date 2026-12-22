"""Keep what happened early on in a long ticket.

An AI prompt holds only a ticket's latest replies. For longer tickets the older
ones are turned into short running notes, extended as the ticket grows, and
given to the model beside the latest replies. The notes include internal notes,
so they go only into text for technicians, never into a reply to the customer.
They are written afresh when a reply they cover is edited, deleted or belongs
to someone who has since opted out of AI.
"""

from __future__ import annotations

import hashlib
from importlib import import_module
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from app.core.logging import log_warning
from app.repositories import ticket_ai_notes as repo
from app.services import ai_json
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object

FEATURE = "ticket_history_notes"
RECENT = 12
UPDATE_AFTER = 6
_PART_CHARS = 9000
_MAX_PARTS = 6
_REPLY_CHARS = 1500


@dataclass(frozen=True)
class History:
    notes: str
    recent: list[Mapping[str, Any]]

    def record(self) -> UntrustedRecord | None:
        if not self.notes:
            return None
        return UntrustedRecord(
            "ticket-history", "notes about the older part of this ticket's conversation", {"notes": self.notes},
            "Use as background from before the replies below; the replies are newer",
        )


def _fingerprint(replies: Sequence[Mapping[str, Any]]) -> str:
    digest = hashlib.sha256()
    for reply in replies:
        digest.update(f"{reply.get('id')}:{reply.get('body')}\0".encode())
    return digest.hexdigest()


def _line(reply: Mapping[str, Any]) -> str:
    modules_service = import_module("app.services.modules")

    created = reply.get("created_at")
    when = created.strftime("%Y-%m-%d") if hasattr(created, "strftime") else str(created or "")[:10]
    body = modules_service._ai_prompt_ticket_text(reply.get("body"), limit=_REPLY_CHARS)
    return f"[{when}{', internal note' if reply.get('is_internal') else ''}] {body}"


def _parts(replies: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    parts: list[list[Mapping[str, Any]]] = [[]]
    size = 0
    for reply in replies:
        length = len(_line(reply))
        if parts[-1] and size + length > _PART_CHARS:
            parts.append([])
            size = 0
        parts[-1].append(reply)
        size += length
    return [part for part in parts if part]


def build_notes_prompt(notes: str, replies: Sequence[Mapping[str, Any]]) -> str:
    records = [UntrustedRecord("notes", "notes so far", {"notes": notes}, "Keep what still matters")] if notes else []
    records.append(UntrustedRecord(
        "replies", "the next replies on the ticket, oldest first", {"text": "\n\n".join(_line(reply) for reply in replies)}, "Add what matters to the notes",
    ))
    return build_prompt(
        "Keep running notes about a long helpdesk ticket for a technician who has not read it. Rewrite the notes so they also "
        "cover the next replies: what is wrong, what was tried and the result, decisions, promises and dates, open questions. "
        "Under 250 words, plain text, facts only. Leave out greetings, signatures, passwords and codes.",
        records,
        task='Return only a JSON object: {"notes": string}.',
    )


def _parse(response: Any) -> str:
    modules_service = import_module("app.services.modules")

    parsed = validate_object(
        modules_service._ai_response_object(response, {"notes"}), {"notes": lambda value: isinstance(value, str) and bool(value.strip())}
    )
    return parsed["notes"].strip()[:3000]


async def for_ticket(ticket_id: int, replies: Sequence[Mapping[str, Any]]) -> History:
    """Notes on the older ``replies`` and those that must be given in full.

    ``replies`` are oldest first and already without people who opted out of AI.
    """

    replies = list(replies)
    older = replies[:-RECENT]
    if len(older) < UPDATE_AFTER:
        return History("", replies)
    notes, covered = "", 0
    try:
        stored = await repo.get_history(ticket_id)
        if stored:
            ids = [reply.get("id") for reply in older]
            position = ids.index(stored["up_to_reply_id"]) + 1 if stored["up_to_reply_id"] in ids else 0
            if position and _fingerprint(older[:position]) == stored["covers_hash"]:
                notes, covered = stored["notes"], position
        if len(older) - covered >= UPDATE_AFTER:
            for part in _parts(older[covered:])[:_MAX_PARTS]:
                _, updated = await ai_json.ask(
                    {"prompt": build_notes_prompt(notes, part), "temperature": 0.1, "max_tokens": 700, "usage_feature": FEATURE},
                    _parse, schema=ai_json.shape(notes=ai_json.STRING),
                )
                if updated is None:
                    break
                notes, covered = updated, covered + len(part)
                await repo.save_history(
                    ticket_id, notes=notes, up_to_reply_id=int(part[-1]["id"]), covers_hash=_fingerprint(older[:covered]),
                )
    except Exception as exc:  # the summary is still written from the latest replies
        log_warning("Notes on a long ticket could not be updated", ticket_id=ticket_id, error=str(exc))
    return History(notes, replies[covered:])
