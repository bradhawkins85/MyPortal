"""Count whether AI suggestions are used, changed or ignored.

Only the feature and the outcome are stored: no ticket text, names or ids. The
counts appear under *Results* on the AI Quality page.
"""

from __future__ import annotations

import asyncio
import html
import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any

from app.core.logging import log_warning
from app.repositories import ai_quality as quality_repo

USED = "used"
EDITED = "edited"
NOT_USED = "not_used"

_REPLY_FEATURE = "ticket_reply_suggestions"
_DRAFT_AGE = timedelta(hours=24)
_MAX_WORDS = 600
_SENT_AS_WRITTEN = 0.9
_MOSTLY_REWRITTEN = 0.3
_TAG_RE = re.compile(r"<[^<>]*>")
_CITATION_RE = re.compile(r"\[[^\[\]\n]{1,200}\]")
_WORD_RE = re.compile(r"\w+")

# What the page lists: feature, item within it, and a plain description.
MEASURES: tuple[tuple[str, str, str], ...] = (
    ("ticket_triage", "category", "Suggested ticket categories applied"),
    ("ticket_triage", "priority", "Suggested ticket priorities applied"),
    ("ticket_triage", "assignee", "Suggested technicians assigned"),
    (_REPLY_FEATURE, "", "Suggested replies sent"),
    ("ticket_deflection", "", "Answers that solved the problem before a ticket was raised"),
)


async def record(feature: str, outcome: str, *, item: str = "", output_id: int | None = None) -> None:
    """Count one outcome. Failing to count never affects the caller."""

    try:
        await quality_repo.record_outcome(feature, item, outcome, output_id=output_id)
    except Exception as exc:
        log_warning("Could not count an AI outcome", feature=feature, error=str(exc))


def _words(text: str) -> list[str]:
    plain = html.unescape(_TAG_RE.sub(" ", _CITATION_RE.sub(" ", text)))
    return _WORD_RE.findall(plain.casefold())[:_MAX_WORDS]


def compare_draft(draft: str, sent: str) -> str:
    """Say how much of ``draft`` reached the customer; added text is fine."""

    draft_words, sent_words = _words(draft), _words(sent)
    if not draft_words:
        return NOT_USED
    matcher = SequenceMatcher(None, draft_words, sent_words, autojunk=False)
    # Runs of one or two common words match by chance.
    kept = sum(block.size for block in matcher.get_matching_blocks() if block.size >= 3)
    share = kept / len(draft_words)
    if share >= _SENT_AS_WRITTEN:
        return USED
    return EDITED if share >= _MOSTLY_REWRITTEN else NOT_USED


async def record_reply(ticket_id: int, *, user_id: int | None, body: str) -> None:
    """Compare a reply with the draft this person last asked the AI for."""

    if user_id is None:
        return
    try:
        draft = await quality_repo.latest_uncounted_output(
            _REPLY_FEATURE, "ticket", ticket_id, user_id=user_id, since=datetime.now(timezone.utc) - _DRAFT_AGE
        )
        if not draft or not draft.get("output_text"):
            return
        outcome = await asyncio.to_thread(compare_draft, str(draft["output_text"]), body)
    except Exception as exc:
        log_warning("Could not compare a reply with its AI draft", ticket_id=ticket_id, error=str(exc))
        return
    await record(_REPLY_FEATURE, outcome, output_id=int(draft["id"]))


async def summary(*, days: int = 30) -> list[dict[str, Any]]:
    """Totals for each measure, including those with nothing counted yet."""

    counts = await quality_repo.outcome_counts(since=datetime.now(timezone.utc) - timedelta(days=days))
    rows = []
    for feature, item, label in MEASURES:
        found = counts.get((feature, item), {})
        used, edited, not_used = (int(found.get(key, 0)) for key in (USED, EDITED, NOT_USED))
        total = used + edited + not_used
        rows.append({
            "key": f"{feature}:{item}",
            "label": label,
            "used": used,
            "edited": edited if feature == _REPLY_FEATURE else None,
            "not_used": not_used,
            "total": total,
            "used_pct": round(100 * (used + edited) / total) if total else None,
        })
    return rows
