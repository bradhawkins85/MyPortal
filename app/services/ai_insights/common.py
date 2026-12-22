"""Records shared by several reports."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from app.repositories import ai_insight_sources as records

from .core import Source, compact, day, text, without_opted_out


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def ago(**period: float) -> datetime:
    return now() - timedelta(**period)


def person(row: Mapping[str, Any]) -> str:
    return " ".join(
        str(row.get(key) or "").strip() for key in ("technician_first_name", "technician_last_name")
    ).strip()


def hours(minutes: Any) -> float:
    return round(float(minutes or 0) / 60, 1)


def as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def ticket(row: Mapping[str, Any], **more: Any) -> Source:
    number = row.get("ticket_number") or row["id"]
    return Source(
        f"ticket:{row['id']}", f"#{number} {text(row.get('subject'), 120)}", "helpdesk ticket",
        compact({
            "company": row.get("company_name"), "status": row.get("status"), "priority": row.get("priority"),
            "category": row.get("category"), "technician": person(row) or "nobody", "created": day(row.get("created_at")),
            "last_change": day(row.get("updated_at")), "closed": day(row.get("closed_at")),
            "text": text(row.get("ai_summary") or row.get("description"), 400), **more,
        }),
        f"/admin/tickets/{row['id']}", row.get("company_id"),
    )


async def tickets(rows: Iterable[Mapping[str, Any]], *, replies: bool = False, public_only: bool = False) -> list[Source]:
    """Tickets as sources, without those whose requester opted out of AI."""

    allowed = await without_opted_out(rows)
    newest = await records.last_replies([int(row["id"]) for row in allowed], public_only=public_only) if replies else {}
    made = []
    for row in allowed:
        reply = newest.get(int(row["id"]))
        more = {}
        if reply:
            from_customer = reply.get("author_id") is None or reply.get("author_id") == row.get("requester_id")
            more = {
                "last_reply": text(reply.get("body"), 350), "last_reply_at": day(reply.get("created_at")),
                "last_reply_from": "customer" if from_customer else "technician",
            }
        made.append(ticket(row, **more))
    return made


def merged(*groups: Sequence[Source]) -> list[Source]:
    """Sources from several lookups, each once."""

    kept: dict[str, Source] = {}
    for group in groups:
        for source in group:
            kept.setdefault(source.id, source)
    return list(kept.values())


async def conversation(ticket_id: int, *, include_internal: bool, limit: int = 40) -> list[Source]:
    """A ticket's own text as sources: the request first, then every reply."""

    from app.repositories import tickets as tickets_repo

    row = await tickets_repo.get_ticket(ticket_id)
    if not row:
        return []
    url = f"/admin/tickets/{ticket_id}"
    made = [Source(
        f"ticket:{ticket_id}", "The request", "helpdesk ticket",
        compact({
            "subject": row.get("subject"), "status": row.get("status"), "priority": row.get("priority"),
            "category": row.get("category"), "created": day(row.get("created_at")), "text": text(row.get("description"), 4000),
            "resolution_steps": text(row.get("resolution_steps"), 1500),
        }), url, row.get("company_id"),
    )]
    replies = await tickets_repo.list_replies(ticket_id, include_internal=include_internal)
    if include_internal:
        from app.services import ai_consent, ticket_files, ticket_history

        for item in await ticket_files.for_ticket(ticket_id):
            made.append(Source(item.record_id, f"File: {text(item.content.get('filename'), 80)}", item.provenance, item.content, url, row.get("company_id")))
        if len(replies) > limit:
            history = await ticket_history.for_ticket(ticket_id, await ai_consent.filter_replies_for_ai(replies))
            if history.notes:
                made.append(Source(
                    "ticket-history", "Earlier replies", "notes about the older part of this ticket", {"notes": history.notes}, url, row.get("company_id"),
                ))
    for number, reply in enumerate(replies[-limit:], start=1):
        internal = bool(reply.get("is_internal"))
        made.append(Source(
            f"reply:{reply['id']}", f"{'Internal note' if internal else 'Reply'} {number}",
            "internal technician note" if internal else "ticket reply",
            compact({
                "date": day(reply.get("created_at")), "minutes": reply.get("minutes_spent"),
                "from": "customer" if reply.get("author_id") in (None, row.get("requester_id")) else "technician",
                "text": text(reply.get("body"), 1500),
            }), url, row.get("company_id"),
        ))
    return made
