"""What the AI may do by itself, chosen by a super admin on AI Insights.

Everything here is off until someone turns it on: these options let the AI
change something, or read something, without a person asking each time.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Mapping

from app.core.logging import log_warning
from app.repositories import ai_options as repo


@dataclass(frozen=True)
class Option:
    key: str
    label: str
    help: str
    # Empty for a plain on/off switch; otherwise the parts that can be ticked.
    choices: tuple[tuple[str, str], ...] = ()

    @property
    def default(self) -> Any:
        return [] if self.choices else False

    def clean(self, value: Any) -> Any:
        if not self.choices:
            return value is True
        chosen = value if isinstance(value, (list, tuple, set)) else []
        return [key for key, _ in self.choices if key in chosen]


OPTIONS: tuple[Option, ...] = (
    Option(
        "triage_auto_apply",
        "Fill in new tickets from the AI's triage",
        "Category and priority are set only when the AI says it is sure and nobody has chosen a value. The "
        "technician is picked by MyPortal from who fixed similar tickets, who is available and how busy they are.",
        (("category", "Category"), ("priority", "Priority"), ("assignee", "Technician")),
    ),
    Option(
        "chat_assistant", "Answer customers in chat straight away",
        "In the portal, Matrix and tray chats the assistant answers from articles the customer may open, asks for missing details and "
        "logs a ticket when it can't help. It stops as soon as a technician writes. Needs the AI waiting assistant to be switched on.",
    ),
    Option(
        "read_attachments", "Read screenshots and documents on tickets",
        "Error messages in attached images, PDF, Word and text files are used for the ticket's summary and tags. Images need an AI model "
        "that can read images. Restricted files are never read.",
    ),
    Option(
        "customer_mood", "Notice when a customer sounds upset",
        "New customer replies are read every few minutes. The at-risk list and the ticket show the mood, and automations can start from it.",
    ),
    Option(
        "daily_reports", "Have these reports ready every morning",
        "Super admins are notified when one finds something of high importance.",
        (("handover", "Shift handover"), ("alert_groups", "What is going on with devices"), ("sla_risk", "Tickets likely to miss their target"),
         ("major_incidents", "Shared problems"), ("backup_failures", "Why backups are failing"), ("change_risk", "Risks in planned changes")),
    ),
    Option(
        "weekly_reports", "Have these reports ready every week",
        "Super admins are notified when one finds something of high importance.",
        (("patch_priority", "What to update first"), ("failure_prediction", "Computers likely to fail"), ("customer_health", "Customers who may be unhappy"),
         ("billing_gaps", "Time that may not be billed"), ("renewals", "Renewals, unused licences and old computers"),
         ("missing_articles", "Articles worth writing"), ("article_review", "Articles to check"), ("feedback_themes", "What customers say")),
    ),
)
_BY_KEY = {option.key: option for option in OPTIONS}
_CACHE_SECONDS = 60.0
_cache: tuple[float, dict[str, Any]] | None = None


def forget_cached() -> None:
    global _cache
    _cache = None


def _decoded(option: Option, stored: Mapping[str, str]) -> Any:
    try:
        return option.clean(json.loads(stored[option.key]))
    except (KeyError, ValueError):
        return option.default


async def values() -> dict[str, Any]:
    global _cache
    if _cache is not None and time.monotonic() - _cache[0] < _CACHE_SECONDS:
        return dict(_cache[1])
    try:
        stored = await repo.all_values()
    except Exception as exc:  # nothing is done automatically while the choice can't be read
        log_warning("AI options could not be read", error=str(exc))
        return {option.key: option.default for option in OPTIONS}
    found = {option.key: _decoded(option, stored) for option in OPTIONS}
    _cache = (time.monotonic(), found)
    return dict(found)


async def get(key: str) -> Any:
    return (await values())[key]


async def save(changes: Mapping[str, Any], *, user_id: int | None) -> dict[str, Any]:
    """Store the known options in ``changes`` and return all values."""

    for key, value in changes.items():
        option = _BY_KEY.get(key)
        if option:
            await repo.save(key, json.dumps(option.clean(value)), user_id=user_id)
    forget_cached()
    return await values()
