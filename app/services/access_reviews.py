"""Access reviews: a customer regularly confirms who should keep their access.

A review takes a snapshot of who has access (:mod:`app.services.access_review_sources`),
emails a link to the reviewer the company chose, and turns the answers into one
ticket. Nothing is removed automatically.

The lists name everyone at the company, so the link alone shows nothing: opening
it takes a 6-digit code emailed to the reviewer, and the reviewer must still work
there. Each step that leaves the portal (reading lists, emails, the ticket) is
claimed first and retried by the background job until it has worked.
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import hmac
import secrets
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.core.config import get_settings
from app.core.logging import log_error, log_info, log_warning
from app.repositories import access_reviews as repo
from app.repositories import companies as company_repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as users_repo
from app.services import access_review_sources as sources
from app.services import business_hours, notifications
from app.services import email as email_service
from app.services.background import queue_background_task
from app.services.component_availability import get_component_availability

PAGE_PATH = "/access-reviews"
LINK_PATH = "/access-reviews/link"
NOTIFICATION_EVENT = "access_review.update"
MODULE_SLUG = "access_reviews"

ANSWER_WITHIN = timedelta(days=14)
REMIND_AFTER = timedelta(days=7)
CODE_MINUTES = 15
MAX_CODE_ATTEMPTS = 5
MAX_CODES_PER_HOUR = 5
SESSION_HOURS = 8

PREPARE_ATTEMPTS = 3
STEP_LEASE = timedelta(minutes=30)
RETRY_AFTER = timedelta(minutes=15)
JOB_INTERVAL = timedelta(minutes=10)
JOB_STARTUP_DELAY_SECONDS = 90

NO_REVIEWER = "Choose a current staff member with an email address to do the review."


class ReviewError(ValueError):
    """Why something can't be done, in words for the person doing it."""


class NoReviewer(ReviewError):
    """The company has nobody to ask."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def when(value: Any) -> datetime | None:
    """A stored UTC time, whichever database it came from."""
    if isinstance(value, str) and value:
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=None) if isinstance(value, datetime) else None


def local_day(value: Any) -> str:
    """A stored time as a date for emails, public pages and PDFs, in the portal's time zone."""
    moment = when(value)
    if moment is None:
        return ""
    local = moment.replace(tzinfo=timezone.utc).astimezone(business_hours.resolve_zone(None))
    return f"{local.day} {local:%B %Y}"


def local_today() -> date:
    return datetime.now(business_hours.resolve_zone(None)).date()


def add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def next_date(current: date, months: int, today: date) -> date:
    """The first date after today that keeps the schedule."""
    steps = 1
    while add_months(current, months * steps) <= today:
        steps += 1
    return add_months(current, months * steps)


async def company_name(company_id: int) -> str:
    company = await company_repo.get_company_by_id(company_id) or {}
    return str(company.get("name") or f"Company {company_id}")


async def find_reviewer(company_id: int, staff_id: int | None) -> dict[str, Any] | None:
    if staff_id is None:
        return None
    return next((person for person in await repo.list_reviewers(company_id) if person["id"] == int(staff_id)), None)


# --------------------------------------------------------------------------- #
# Starting a review
# --------------------------------------------------------------------------- #


async def start(company_id: int, *, user_id: int | None = None) -> int:
    """Start a review now. Its lists are read, and the reviewer emailed, in the background."""
    settings = await repo.get_settings(company_id)
    reviewer = await find_reviewer(company_id, settings["reviewer_staff_id"])
    if reviewer is None:
        raise NoReviewer(NO_REVIEWER)
    review_id = await repo.create_review({
        "company_id": company_id, "token": secrets.token_urlsafe(32), "reviewer_staff_id": reviewer["id"],
        "reviewer_name": reviewer["name"], "reviewer_email": reviewer["email"],
        "include_groups": settings["include_groups"], "include_mailboxes": settings["include_mailboxes"],
        "created_at": utcnow(), "created_by": user_id,
    })
    if review_id is None:
        raise ReviewError("This company already has a review under way.")
    queue_background_task(lambda: work_on(review_id), description="access-review-start")
    return review_id


async def _start_scheduled(company_id: int, due_on: date, months: int) -> None:
    today = local_today()
    if not await repo.move_next_date(company_id, due_on, next_date(due_on, months, today)):
        return
    active = await repo.get_active(company_id)
    if active:
        await repo.close_review(int(active["id"]), repo.NOT_FINISHED)
    try:
        await start(company_id)
    except NoReviewer:
        await repo.add_failed_review(
            company_id, secrets.token_urlsafe(32),
            "Nobody was asked: the reviewer has left or has no email address. Choose someone else in Settings.", utcnow(),
        )
        await _notify(company_id, (
            f"The access review for {await company_name(company_id)} didn't start, because its reviewer has left or has "
            "no email address. Choose someone else."
        ))


# --------------------------------------------------------------------------- #
# The steps after that, each safe to repeat
# --------------------------------------------------------------------------- #


async def work_on(review_id: int) -> None:
    """Do whatever a review is waiting for."""
    if not await repo.claim(review_id, utcnow(), utcnow() + STEP_LEASE):
        return
    retry_at: datetime | None = utcnow() + RETRY_AFTER
    try:
        review = await repo.get_by_id(review_id)
        if review and review["status"] == repo.PREPARING:
            if not await _prepare(review):
                return
            review = await repo.get_by_id(review_id)
        if review and review["status"] == repo.OPEN:
            retry_at = None if await _send_what_is_due(review) else retry_at
        elif review and review["status"] == repo.COMPLETED and review["reported_at"] is None:
            retry_at = None if await _report(review) else retry_at
        else:
            retry_at = None
    except Exception as exc:  # noqa: BLE001 - tried again by the background job
        log_error("Access review step failed", review_id=review_id, error=str(exc))
    await repo.release(review_id, retry_at)


async def _prepare(review: Mapping[str, Any]) -> bool:
    review_id, company_id = int(review["id"]), int(review["company_id"])
    try:
        found = await sources.snapshot(
            company_id, include_groups=bool(review["include_groups"]),
            include_mailboxes=bool(review["include_mailboxes"]),
            use_m365=get_component_availability().feature_pack_available("office365"),
        )
        await repo.replace_sections(review_id, found.sections)
    except Exception as exc:  # noqa: BLE001 - counted, then tried again
        known = isinstance(exc, sources.SourceError)
        if not known:
            log_error("Access review lists could not be read", review_id=review_id, error=str(exc))
        problem = str(exc) if known else "The lists couldn't be read. Try again later."
        if await repo.prepare_failed(
            review_id, problem[:500], give_up_after=PREPARE_ATTEMPTS, retry_at=utcnow() + RETRY_AFTER
        ):
            await _notify(company_id, f"The access review for {await company_name(company_id)} couldn't start. {problem}")
        return False
    now = utcnow()
    return await repo.open_review(
        review_id, source=found.source, note="\n".join(found.notes) or None, now=now, due_at=now + ANSWER_WITHIN
    )


async def _send_what_is_due(review: Mapping[str, Any]) -> bool:
    """The first email, the reminder after a week, and the last one on the due date."""
    review_id, now = int(review["id"]), utcnow()
    if not await _still_the_reviewer(review):
        return await _reviewer_has_left(review)
    if review["emailed_at"] is None:
        if not await _email_link(review):
            return False
        await repo.mark_emailed(review_id, now)
        return True
    overdue = now >= (when(review["due_at"]) or now)
    wanted = 2 if overdue else 1 if now >= (when(review["opened_at"]) or now) + REMIND_AFTER else 0
    if wanted <= int(review["reminders_sent"]):
        return True
    if not await _email_link(review, reminder=True):
        return False
    await repo.set_reminders_sent(review_id, wanted)
    if overdue:
        await _notify(int(review["company_id"]), (
            f"{review['reviewer_name']} hasn't finished the access review for "
            f"{await company_name(int(review['company_id']))}, which was due on {local_day(review['due_at'])}."
        ), review_id)
    return True


async def _reviewer_has_left(review: Mapping[str, Any]) -> bool:
    """Tell super admins once, instead of emailing someone who no longer works there."""
    await repo.mark_emailed(int(review["id"]), when(review["emailed_at"]) or utcnow())
    if int(review["reminders_sent"]) < 2:
        await repo.set_reminders_sent(int(review["id"]), 2)
        name = await company_name(int(review["company_id"]))
        await _notify(int(review["company_id"]), (
            f"The person doing the access review for {name} has left. Choose someone else in Settings, then use Email "
            "the link again."
        ), int(review["id"]))
    return True


def _link(review: Mapping[str, Any]) -> str | None:
    settings = get_settings()
    base = str(settings.public_base_url or settings.portal_url or "").strip().rstrip("/")
    return f"{base if '://' in base else 'https://' + base}{LINK_PATH}/{review['token']}" if base else None


async def _email_link(review: Mapping[str, Any], *, reminder: bool = False) -> bool:
    link = _link(review)
    if link is None:
        log_error("Access review not emailed: PUBLIC_BASE_URL isn't set", review_id=review["id"])
        return False
    name = await company_name(int(review["company_id"]))
    subject = f"Who should still have access at {name}?"
    return await _email(
        str(review["reviewer_email"]), f"Reminder: {subject}" if reminder else subject, "review.html",
        {"name": review["reviewer_name"], "company_name": name, "link": link, "reminder": reminder,
         "due_on": local_day(review["due_at"]), "overdue": utcnow() >= (when(review["due_at"]) or utcnow())},
    )


async def _email(recipient: str, subject: str, template: str, context: dict[str, Any]) -> bool:
    from app import main

    try:
        sent, _ = await email_service.send_email(
            subject=subject, recipients=[recipient],
            html_body=main.templates.env.get_template(f"access_reviews/emails/{template}").render(**context),
        )
    except Exception as exc:  # noqa: BLE001 - the caller decides whether to try again
        log_error("Could not send an access review email", error=str(exc))
        return False
    if not sent:
        log_error("An access review email was not sent")
    return bool(sent)


async def send_again(company_id: int, review_id: int) -> str:
    """Email the link again, to whoever is the company's reviewer now. Returns their name."""
    review = await repo.get_review(company_id, review_id)
    if not review or review["status"] != repo.OPEN:
        raise ReviewError("This review isn't open.")
    reviewer = await find_reviewer(company_id, (await repo.get_settings(company_id))["reviewer_staff_id"])
    if reviewer is None:
        raise NoReviewer(NO_REVIEWER)
    if (reviewer["id"], reviewer["email"]) != (review["reviewer_staff_id"], review["reviewer_email"]):
        await repo.change_reviewer(
            review_id, staff_id=reviewer["id"], name=reviewer["name"], email=reviewer["email"],
            token=secrets.token_urlsafe(32), now=utcnow(), due_at=utcnow() + ANSWER_WITHIN,
        )
        review = await repo.get_review(company_id, review_id) or review
    if not await _email_link(review, reminder=review["emailed_at"] is not None):
        raise ReviewError("The email couldn't be sent. Check the email settings and try again.")
    await repo.mark_emailed(review_id, utcnow())
    return str(reviewer["name"])


async def _notify(company_id: int, message: str, review_id: int | None = None) -> None:
    for admin_id in await users_repo.list_active_super_admin_ids():
        try:
            await notifications.emit_notification(
                event_type=NOTIFICATION_EVENT, message=message, user_id=admin_id,
                metadata={"company_id": company_id, "url": f"{PAGE_PATH}/{review_id}" if review_id else PAGE_PATH},
            )
        except Exception as exc:  # noqa: BLE001 - the others are still told
            log_warning("Could not send an access review notification", user_id=admin_id, error=str(exc))


# --------------------------------------------------------------------------- #
# The reviewer
# --------------------------------------------------------------------------- #


def _sign(*parts: str) -> str:
    key = str(get_settings().secret_key).encode("utf-8")
    return hmac.new(key, ":".join(("access-review", *parts)).encode("utf-8"), hashlib.sha256).hexdigest()


async def load(token: str) -> dict[str, Any] | None:
    """The review behind a link, once it has been sent."""
    review = await repo.get_by_token(token) if token else None
    return review if review and review["status"] in {repo.OPEN, repo.COMPLETED} else None


async def _still_the_reviewer(review: Mapping[str, Any]) -> bool:
    reviewer = await find_reviewer(int(review["company_id"]), review["reviewer_staff_id"])
    return reviewer is not None and reviewer["email"] == review["reviewer_email"]


async def request_code(review: Mapping[str, Any]) -> None:
    """Email the reviewer a code. Says nothing when they no longer work there."""
    now = utcnow()
    if review["status"] != repo.OPEN:
        raise ReviewError("This review is closed.")
    if not await repo.take_code_allowance(
        int(review["id"]), limit=MAX_CODES_PER_HOUR, now=now, window_start=now - timedelta(hours=1)
    ):
        raise ReviewError("Too many codes were requested. Try again in an hour.")
    if not await _still_the_reviewer(review):
        log_info("Access review code not sent: the reviewer has left", review_id=review["id"])
        return
    code = f"{secrets.randbelow(1_000_000):06d}"
    await repo.set_code(int(review["id"]), _sign("code", str(review["token"]), code), now + timedelta(minutes=CODE_MINUTES))
    context = {"name": review["reviewer_name"], "code": code, "minutes": CODE_MINUTES,
               "company_name": await company_name(int(review["company_id"]))}
    # In the background, so the reply takes as long whether or not an email is sent.
    queue_background_task(
        lambda: _email(str(review["reviewer_email"]), "Your access review code", "code.html", context),
        description="access-review-code",
    )


async def confirm_code(review: Mapping[str, Any], code: str) -> str:
    """Check the emailed code. Returns the value for the reviewer's cookie."""
    review_id = int(review["id"])
    if not await repo.take_code_attempt(review_id, limit=MAX_CODE_ATTEMPTS, now=utcnow()):
        raise ReviewError("That code has expired or was tried too often. Ask for a new one.")
    typed = _sign("code", str(review["token"]), "".join(str(code or "").split()))
    # Only the right code changes a row, so a wrong or already used one fails here.
    if not await repo.use_code(review_id, typed):
        raise ReviewError("That code isn't right. Check the latest email and try again.")
    expires = str(int((datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)).timestamp()))
    return f"{expires}.{_sign('session', str(review['token']), str(review['reviewer_email']), expires)}"


async def is_signed_in(review: Mapping[str, Any], cookie: str | None) -> bool:
    expires, _, signature = str(cookie or "").partition(".")
    expected = _sign("session", str(review["token"]), str(review["reviewer_email"]), expires)
    if not hmac.compare_digest(expected.encode(), signature.encode()) or not expires.isdecimal():
        return False
    return int(expires) > datetime.now(timezone.utc).timestamp() and await _still_the_reviewer(review)


async def finish(review: Mapping[str, Any], *, comment: str, ip: str | None) -> bool:
    """Record the reviewer's answers as final, then tell the service desk."""
    review_id = int(review["id"])
    text = str(comment or "").replace("\r\n", "\n").strip()[:4000] or None
    if not await repo.complete(review_id, comment=text, ip=ip, now=utcnow()):
        return False
    queue_background_task(lambda: work_on(review_id), description="access-review-report")
    return True


# --------------------------------------------------------------------------- #
# After the review
# --------------------------------------------------------------------------- #


async def lists_with_people(review_id: int) -> list[dict[str, Any]]:
    """Every list of a review with its people."""
    people: dict[int, list[dict[str, Any]]] = {}
    for person in await repo.list_people(review_id):
        people.setdefault(int(person["section_id"]), []).append(person)
    return [{**section, "people": people.get(int(section["id"]), [])} for section in await repo.list_sections(review_id)]


def what_to_do(section: Mapping[str, Any]) -> str:
    """What removing someone means for this list."""
    if section["kind"] == repo.ACCOUNTS:
        return "Turn off these accounts"
    kind = "shared mailbox" if section["kind"] == repo.MAILBOX else str(section["detail"] or "group")
    return f"Remove from {section['name']} ({kind})"


async def _report(review: Mapping[str, Any]) -> bool:
    review_id, company_id = int(review["id"]), int(review["company_id"])
    name = await company_name(company_id)
    removals = [
        (section, [person for person in section["people"] if person["remove_access"]])
        for section in await lists_with_people(review_id) if section["removal_count"]
    ]
    count = sum(len(people) for _, people in removals)
    ticket_id = None
    if count or review["reviewer_comment"]:
        ticket_id = await _ticket(review, name, removals, count)
        if ticket_id is None:
            return False
    else:
        await _notify(company_id, f"{review['reviewer_name']} finished the access review for {name}. "
                                  "Everyone keeps their access.", review_id)
    await repo.mark_reported(review_id, utcnow(), ticket_id)
    return True


async def _ticket(
    review: Mapping[str, Any], name: str, removals: list[tuple[dict[str, Any], list[dict[str, Any]]]], count: int,
) -> int | None:
    from app.services import tickets as tickets_service
    from app.services.sanitization import sanitize_rich_text
    from app.services.shop_orders import as_text

    reference = f"access-review:{review['id']}"
    existing = await tickets_repo.find_open_ticket_by_external_reference(reference)
    if existing:
        return int(existing["id"])
    lines = [f"<p>{as_text(review['reviewer_name'])} finished the access review for {as_text(name)}.</p>"]
    for section, people in removals:
        lines.append(f"<h3>{as_text(what_to_do(section))}</h3><ul>")
        for person in people:
            account = f" ({as_text(person['account'])})" if person["account"] and person["account"] != person["name"] else ""
            lines.append(f"<li>{as_text(person['name'])}{account}</li>")
        lines.append("</ul>")
    if review["reviewer_comment"]:
        comment = as_text(review["reviewer_comment"]).replace("\n", "<br>")
        lines.append(f"<h3>Comment from the reviewer</h3><p>{comment}</p>")
    if count:
        page = f"{PAGE_PATH}/{int(review['id'])}"
        lines.append(f'<p>Nothing has been removed yet. Technicians: mark each one as done on <a href="{page}">the review</a>.</p>')
    subject = (
        f"Access review: remove access for {count} {'entry' if count == 1 else 'entries'}" if count
        else "Access review: comment from the reviewer"
    )
    ticket = await tickets_service.create_ticket(
        subject=subject, description=sanitize_rich_text("".join(lines)).html, requester_id=None,
        requester_staff_id=review["reviewer_staff_id"], company_id=int(review["company_id"]), assigned_user_id=None,
        priority="normal", status=await tickets_service.resolve_status_or_default(None), category="access-review",
        module_slug=MODULE_SLUG, external_reference=reference, trigger_automations=True,
    )
    return int(ticket["id"])


# --------------------------------------------------------------------------- #
# Background job
# --------------------------------------------------------------------------- #


async def tick() -> None:
    for company in await repo.list_due_companies(local_today()):
        try:
            await _start_scheduled(int(company["company_id"]), company["next_on"], int(company["months"]))
        except Exception as exc:  # noqa: BLE001 - the other companies still get theirs
            log_error("Scheduled access review did not start", company_id=company["company_id"], error=str(exc))
    for review_id in await repo.list_needing_work(utcnow(), utcnow() - REMIND_AFTER):
        await work_on(review_id)


async def schedule_job() -> None:
    from app.services.singleton_jobs import singleton_run

    seconds = int(JOB_INTERVAL.total_seconds())

    @singleton_run("access_reviews", ttl_seconds=seconds)
    async def _run_once() -> None:
        await tick()

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Access review schedule failed", error=str(exc))
        await asyncio.sleep(seconds)
