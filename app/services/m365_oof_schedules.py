"""Out-of-office replies MyPortal keeps and sends to Microsoft 365 as each one starts.

A mailbox holds one automatic reply, so saving the next one early would stop the
one that is running. Later replies wait here instead.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import groupby
from typing import Any

from fastapi import Request

from app.core.logging import log_error, log_warning
from app.repositories import companies as companies_repo
from app.repositories import m365_oof_schedules as schedules_repo
from app.schemas.m365_out_of_office import OutOfOfficeCreate
from app.services import audit as audit_service
from app.services import m365_out_of_office as oof_service
from app.services import notifications as notifications_service

FAILURE_EVENT = "m365.out_of_office_failed"
# How long to wait after each failed attempt; the attempt after the last wait is final.
RETRY_DELAYS = tuple(timedelta(minutes=minutes) for minutes in (1, 5, 15, 30, 60))
_ENTITY = "m365_out_of_office_schedule"


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _audit_view(schedule: dict[str, Any]) -> dict[str, Any]:
    """Describe a scheduled reply for the audit log, leaving the messages out."""
    return {
        "mailboxes": [person["mailbox"] for person in schedule["mailboxes"]],
        "start_time": schedule["start_time"].isoformat(),
        "end_time": schedule["end_time"].isoformat(),
        "external_audience": schedule["external_audience"],
    }


async def _record(action: str, schedule: dict[str, Any], user_id: int | None, request: Request | None, **views: Any) -> None:
    await audit_service.record(
        action=f"m365.out_of_office.{action}", request=request, user_id=user_id,
        entity_type=_ENTITY, entity_id=schedule["id"], **views,
    )


async def _checked(
    company_id: int, user_id: int, payload: OutOfOfficeCreate, now: datetime
) -> tuple[dict[str, Any], list[str]]:
    if payload.start_time <= now:
        raise ValueError("The start time must be in the future. Use “Set now” for a reply that starts straight away.")
    mailboxes = await oof_service.resolve_mailboxes(company_id, [str(mailbox) for mailbox in payload.mailboxes])
    return {**payload.model_dump(exclude={"mailboxes"}), "scheduled_by": user_id}, mailboxes


async def list_schedules(company_id: int) -> list[dict[str, Any]]:
    """Return replies still to be sent, or with people who need attention."""
    return await schedules_repo.list_open(company_id)


async def get_schedule(company_id: int, schedule_id: int) -> dict[str, Any]:
    schedule = await schedules_repo.get(company_id, schedule_id)
    if schedule is None:
        raise LookupError("Scheduled reply not found")
    return schedule


async def create_schedule(
    company_id: int, user_id: int, payload: OutOfOfficeCreate,
    *, request: Request | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    reply, mailboxes = await _checked(company_id, user_id, payload, _now(now))
    schedule = await get_schedule(company_id, await schedules_repo.create(company_id, reply, mailboxes))
    await _record("schedule_create", schedule, user_id, request, after=_audit_view(schedule))
    return schedule


async def update_schedule(
    company_id: int, user_id: int, schedule_id: int, payload: OutOfOfficeCreate,
    *, request: Request | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    moment = _now(now)
    before = await get_schedule(company_id, schedule_id)
    if before["start_time"] <= moment:
        raise ValueError("This reply has already started, so it can no longer be edited.")
    if not any(person["status"] == "pending" for person in before["mailboxes"]):
        raise ValueError("This reply has been cancelled, so it can no longer be edited.")
    reply, mailboxes = await _checked(company_id, user_id, payload, moment)
    await schedules_repo.update(company_id, schedule_id, reply, mailboxes)
    schedule = await get_schedule(company_id, schedule_id)
    await _record("schedule_update", schedule, user_id, request, before=_audit_view(before), after=_audit_view(schedule))
    return schedule


async def cancel_schedule(
    company_id: int, user_id: int, schedule_id: int, *, request: Request | None = None
) -> None:
    schedule = await get_schedule(company_id, schedule_id)
    await schedules_repo.cancel(schedule_id)
    await _record("schedule_cancel", schedule, user_id, request, before=_audit_view(schedule))


async def retry_schedule(
    company_id: int, user_id: int, schedule_id: int,
    *, request: Request | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """Ask for the people who could not be updated to be tried again on the next run."""
    schedule = await get_schedule(company_id, schedule_id)
    if schedule["end_time"] <= _now(now):
        raise ValueError("This reply has already ended, so there is nothing left to set.")
    if not await schedules_repo.retry(schedule_id):
        raise ValueError("No one in this reply needs another try.")
    await _record("schedule_retry", schedule, user_id, request, after=_audit_view(schedule))
    return await get_schedule(company_id, schedule_id)


async def cancel_for_mailboxes(company_id: int, mailboxes: list[Any]) -> int:
    """Take someone who is leaving out of every reply that has not been sent."""
    names = sorted({str(mailbox).strip().lower() for mailbox in mailboxes if str(mailbox or "").strip()})
    cancelled = await schedules_repo.cancel_for_mailboxes(company_id, names)
    if cancelled:
        await audit_service.record(
            action="m365.out_of_office.schedule_cancel", entity_type=_ENTITY, source="background",
            before={"mailboxes": names}, metadata={"reason": "offboarding", "replies": cancelled},
        )
    return cancelled


async def _notify(schedule: dict[str, Any], problems: dict[str, str]) -> None:
    company = await companies_repo.get_company_by_id(schedule["company_id"]) or {}
    company_name = str(company.get("name") or "A company")
    names = list(problems)
    people = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    reasons = "; ".join(dict.fromkeys(problems.values()))
    await notifications_service.emit_notification(
        event_type=FAILURE_EVENT,
        user_id=schedule["scheduled_by"],
        message=(
            f"{company_name}: a scheduled out-of-office reply could not be set for {people}. "
            f"{reasons} Open Office 365 → Out of Office to retry or change it."
        ),
        metadata={
            "company_id": schedule["company_id"], "company_name": company_name,
            "schedule_id": schedule["id"], "mailboxes": names,
        },
    )


async def _process_schedule(rows: list[dict[str, Any]], now: datetime, totals: dict[str, int]) -> None:
    schedule = rows[0]
    schedule_id = schedule["id"]
    problems: dict[str, str] = {}
    sending: dict[str, int] = {}
    for row in rows:
        if row["replaced"]:
            await schedules_repo.mark(schedule_id, row["mailbox"], "superseded", attempts=row["attempts"])
        elif schedule["end_time"] <= now:
            problems[row["mailbox"]] = "The reply had already ended before it could be set."
            await schedules_repo.mark(
                schedule_id, row["mailbox"], "missed", attempts=row["attempts"], error=problems[row["mailbox"]]
            )
            totals["missed"] += 1
        else:
            sending[row["mailbox"]] = row["attempts"] + 1

    applied: list[str] = []
    if sending:
        try:
            outcome = await oof_service.send_scheduled_reply(schedule["company_id"], list(sending), schedule)
        except Exception as exc:  # noqa: BLE001 - one company must never stop the others
            log_warning("Scheduled out-of-office reply failed", schedule_id=schedule_id, error=str(exc))
            outcome = {mailbox: str(exc) or type(exc).__name__ for mailbox in sending}
        for mailbox, attempts in sending.items():
            error = outcome[mailbox]
            if error is None:
                await schedules_repo.mark(schedule_id, mailbox, "applied", attempts=attempts, applied_at=now)
                applied.append(mailbox)
            elif attempts <= len(RETRY_DELAYS):
                await schedules_repo.mark(
                    schedule_id, mailbox, "pending", attempts=attempts, error=error,
                    next_attempt_at=now + RETRY_DELAYS[attempts - 1],
                )
                totals["retrying"] += 1
            else:
                await schedules_repo.mark(schedule_id, mailbox, "failed", attempts=attempts, error=error)
                problems[mailbox] = error.rstrip(".") + "."
                totals["failed"] += 1
    totals["applied"] += len(applied)
    if applied or problems:
        await audit_service.record(
            action="m365.out_of_office.schedule_apply", entity_type=_ENTITY, entity_id=schedule_id,
            source="scheduled", after={"mailboxes": applied, "not_set": sorted(problems)},
            metadata={"company_id": schedule["company_id"]},
        )
    if problems:
        await _notify(schedule, problems)


async def process_due(now: datetime | None = None) -> dict[str, int]:
    """Send every reply that has started and return how many people each outcome covers."""
    moment = _now(now)
    totals = {"applied": 0, "retrying": 0, "failed": 0, "missed": 0}
    due = await schedules_repo.list_due(moment)
    for schedule_id, rows in groupby(due, key=lambda row: row["id"]):
        try:
            await _process_schedule(list(rows), moment, totals)
        except Exception as exc:  # noqa: BLE001 - one reply must never stop the others
            log_error("Scheduled out-of-office reply could not be processed", schedule_id=schedule_id, error=str(exc))
    return totals
