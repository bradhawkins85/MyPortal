"""Customers booking time with their ticket's technician (MyPortal booking).

The ticket's booking link (:mod:`app.services.booking_links`) leads to a page
where the customer picks a booking kind, a length and a start time with the
ticket's current assigned technician. A confirmed booking is an ordinary
appointment (:func:`app.services.scheduling.save`), so the dispatch board,
Microsoft 365 calendar write, ticket note and ``appointments.scheduled``
automation event work as for staff bookings.

Privacy: the page is reachable by anyone holding the link, so nothing built
here for it carries the requester's or company's phone number, email or
address. Contact details are asked for only when we hold none, and never
shown back.
"""

from __future__ import annotations

import asyncio
import calendar
import time
import hashlib
import weakref
import hmac
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from loguru import logger

from app.core.database import db
from app.repositories import appointments as repo
from app.repositories import companies as company_repo
from app.repositories import staff as staff_repo
from app.repositories import users as user_repo
from app.services import booking_emails, booking_links, booking_slots, scheduling

NONCE_MAX_AGE = timedelta(hours=2)
MAX_PHONE = 40
MAX_ADDRESS = 500
MAX_NOTES = 2000
SLOT_DAYS = 7
TAKEN_MESSAGE = "That time was just taken — please pick another."
CHANGED_MESSAGE = "Your booking was just changed. Please check it below."
LOCK_TIMEOUT_SECONDS = 15
# Re-read a technician's calendars when the page lists times, at most this often, waiting at most this long.
PAGE_REFRESH_INTERVAL_SECONDS = 120
PAGE_REFRESH_TIMEOUT_SECONDS = 4.0
_PAGE_REFRESHED: dict[int, float] = {}
# In-process locks per event loop (an asyncio.Lock belongs to the loop it first waits on).
_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, asyncio.Lock]]" = weakref.WeakKeyDictionary()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _secret() -> bytes:
    from app.core.config import get_settings

    return str(getattr(get_settings(), "secret_key", "") or "change-me-in-production").encode("utf-8")


def form_nonce(token: str, issued: datetime) -> str:
    """A per-render form value bound to the booking token, valid for two hours (stands in for session CSRF)."""

    stamp = str(int(issued.replace(tzinfo=timezone.utc).timestamp()))
    digest = hmac.new(_secret(), f"public-booking-form:{token}:{stamp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{stamp}.{digest}"


def check_form_nonce(token: str, nonce: str, *, now: datetime | None = None) -> bool:
    stamp, _, digest = str(nonce or "").partition(".")
    if not stamp.isdigit() or not digest:
        return False
    issued = datetime.fromtimestamp(int(stamp), tz=timezone.utc).replace(tzinfo=None)
    now = now or _utcnow()
    if not timedelta(minutes=-5) <= now - issued <= NONCE_MAX_AGE:
        return False
    expected = form_nonce(token, issued).partition(".")[2]
    return hmac.compare_digest(expected, digest)


@dataclass
class Context:
    """What the booking page works from. ``requester`` and ``company`` are never sent to the page."""

    ticket: dict[str, Any]
    settings: scheduling.Settings
    technician: dict[str, Any] | None
    kinds: list[dict[str, Any]]
    requester: dict[str, Any] | None = None
    requester_staff: dict[str, Any] | None = None
    company: dict[str, Any] | None = None
    appointments: list[dict[str, Any]] = field(default_factory=list)

    @property
    def held_phone(self) -> str:
        for record in (self.requester, self.requester_staff):
            phone = str((record or {}).get("mobile_phone") or "").strip()
            if phone:
                return phone
        return ""

    @property
    def held_address(self) -> str:
        return " ".join(str((self.company or {}).get("address") or "").split())

    def kind(self, key: str | None) -> dict[str, Any] | None:
        return next((kind for kind in self.kinds if kind["kind_key"] == key), None)

    def needs_phone(self, kind: Mapping[str, Any] | None) -> bool:
        return bool(kind and kind.get("requires_phone") and not self.held_phone)

    def needs_address(self, kind: Mapping[str, Any] | None) -> bool:
        return bool(kind and kind.get("requires_address") and not self.held_address)

    @property
    def current_booking(self) -> dict[str, Any] | None:
        """The ticket's upcoming booking the customer made, if any."""

        now = _utcnow()
        upcoming = [item for item in self.appointments if item.get("booking_source") == "customer"
                    and item.get("status") == "scheduled" and item["ends_at"] > now]
        return min(upcoming, key=lambda item: item["starts_at"]) if upcoming else None

    @property
    def other_appointments(self) -> list[dict[str, Any]]:
        now = _utcnow()
        return sorted((item for item in self.appointments if item.get("booking_source") != "customer"
                       and item.get("status") == "scheduled" and item["ends_at"] > now),
                      key=lambda item: item["starts_at"])


async def load(ticket: Mapping[str, Any], settings: scheduling.Settings) -> Context:
    technician_id = ticket.get("assigned_user_id")
    technician = await user_repo.get_user_by_id(int(technician_id)) if technician_id else None
    requester = await user_repo.get_user_by_id(int(ticket["requester_id"])) if ticket.get("requester_id") else None
    staff_id = ticket.get("requester_staff_id")
    requester_staff = await staff_repo.get_staff_by_id(int(staff_id)) if staff_id else None
    company = await company_repo.get_company_by_id(int(ticket["company_id"])) if ticket.get("company_id") else None
    return Context(ticket=dict(ticket), settings=settings, technician=technician,
                   kinds=await scheduling.customer_kinds(), requester=requester,
                   requester_staff=requester_staff, company=company,
                   appointments=await repo.list_for_ticket(int(ticket["id"])))


def choose_duration(kind: Mapping[str, Any], value: Any) -> int:
    """The requested length if the kind offers it, otherwise the kind's default."""

    options = list(kind.get("duration_options") or [])
    try:
        minutes = int(str(value))
    except (TypeError, ValueError):
        minutes = -1
    if minutes in options:
        return minutes
    default = kind.get("default_duration_minutes")
    return int(default) if default in options else int(options[0])


def duration_label(minutes: int) -> str:
    if minutes >= 60 and minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours != 1 else ''}"
    if minutes > 60:
        return f"{minutes // 60} h {minutes % 60} min"
    return f"{minutes} min"


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_start(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


def local_day(start: Any, settings: scheduling.Settings) -> str:
    """The scheduling-zone day (ISO) of a posted start time, or ``""``: keeps a re-shown form on that day."""

    parsed = _parse_start(start)
    return scheduling.to_local(parsed, settings.zone).date().isoformat() if parsed else ""


def public_booking(appointment: Mapping[str, Any] | None, settings: scheduling.Settings) -> dict[str, Any] | None:
    """A booking as the page shows it: kind, technician and time only (never location or phone)."""

    if not appointment:
        return None
    start = scheduling.to_local(appointment["starts_at"], settings.zone)
    end = scheduling.to_local(appointment["ends_at"], settings.zone)
    return {"id": appointment.get("id"), "kind": appointment.get("kind"),
            "kind_label": scheduling.kind_label(appointment.get("kind")),
            "technician": scheduling.technician_name(appointment),
            "date_label": f"{start:%A %d %B %Y}" if start else "",
            "time_label": f"{start:%H:%M}–{end:%H:%M}" if start and end else "",
            "starts_at_utc": _iso(appointment["starts_at"])}


async def slot_days(context: Context, kind: Mapping[str, Any], duration: int, day_from: date, days: int = SLOT_DAYS,
                    *, exclude_appointment_id: int | None = None) -> list[dict[str, Any]]:
    """Bookable starts per local day, ready for the page and its JSON. Days with no free time are left out."""

    zone = context.settings.zone
    grouped = await booking_slots.technician_slots(int(context.ticket["assigned_user_id"]), day_from, days, duration,
                                                   context.settings, now=_utcnow(),
                                                   exclude_appointment_id=exclude_appointment_id)
    result = []
    for day, starts in grouped.items():
        if not starts:
            continue
        result.append({"date": day.isoformat(), "label": f"{day:%a} {day.day} {day:%b}",
                       "heading": f"{day:%a} {_ordinal(day.day)}",
                       "starts": [_start_entry(start, zone) for start in starts]})
    return result


def _ordinal(number: int) -> str:
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def _start_entry(start: datetime, zone: Any) -> dict[str, str]:
    local = scheduling.to_local(start, zone)
    hour = local.hour % 12 or 12
    return {"utc": _iso(start), "label": f"{local:%H:%M}",
            "label_12": f"{hour}:{local:%M}{'am' if local.hour < 12 else 'pm'}"}


def _month_start(value: Any) -> date | None:
    try:
        year, month = (int(part) for part in str(value or "").split("-"))
        return date(year, month, 1)
    except ValueError:
        return None


def _shift_month(month: date, step: int) -> date:
    index = month.year * 12 + month.month - 1 + step
    return date(index // 12, index % 12 + 1, 1)


async def month_view(context: Context, kind: Mapping[str, Any], duration: int, *, month: Any = None,
                     day: Any = None) -> dict[str, Any]:
    """One calendar month of bookable days, as the page and its JSON show it.

    The month is ``month`` (``YYYY-MM``), else the month holding ``day``, kept between today and the
    booking horizon. Every bookable day of the month is listed whichever day is chosen, so a customer
    can always go back to an earlier day. The chosen day falls back to the month's first free day.
    """

    settings = context.settings
    today = first_day(settings)
    last = today + timedelta(days=settings.booking_horizon_days)
    chosen = _clamp_day(day, settings) if day else None
    shown = _month_start(month) or (chosen or today).replace(day=1)
    shown = min(max(shown, today.replace(day=1)), last.replace(day=1))
    month_end = _shift_month(shown, 1) - timedelta(days=1)
    window_start, window_end = max(shown, today), min(month_end, last)
    current = context.current_booking
    free = await slot_days(context, kind, duration, window_start, (window_end - window_start).days + 1,
                           exclude_appointment_id=current.get("id") if current else None)
    free_dates = {item["date"] for item in free}
    selected = chosen.isoformat() if chosen and chosen.isoformat() in free_dates else (
        free[0]["date"] if free else "")
    weeks = []
    for week in calendar.Calendar(firstweekday=calendar.SUNDAY).monthdatescalendar(shown.year, shown.month):
        weeks.append([{"date": cell.isoformat(), "number": cell.day, "available": cell.isoformat() in free_dates,
                       "selected": cell.isoformat() == selected, "today": cell == today,
                       "label": f"{cell:%A} {cell.day} {cell:%B} {cell.year}"}
                      if cell.month == shown.month else None for cell in week])
    previous, following = _shift_month(shown, -1), _shift_month(shown, 1)
    return {"month": f"{shown:%Y-%m}", "month_name": f"{shown:%B}", "year": shown.year,
            "prev_month": f"{previous:%Y-%m}" if previous >= today.replace(day=1) else None,
            "next_month": f"{following:%Y-%m}" if following <= last else None,
            "weekdays": ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
            "weeks": weeks, "days": free, "day": selected}


def first_day(settings: scheduling.Settings) -> date:
    return scheduling.to_local(_utcnow(), settings.zone).date()


def _clamp_day(value: Any, settings: scheduling.Settings) -> date:
    today = first_day(settings)
    try:
        day = date.fromisoformat(str(value or ""))
    except ValueError:
        return today
    return min(max(day, today), today + timedelta(days=settings.booking_horizon_days))


async def page_state(context: Context, *, token: str, kind_key: str | None = None, duration: Any = None,
                     day: Any = None, month: Any = None) -> dict[str, Any]:
    """Everything the page renders. Holds no contact details."""

    settings = context.settings
    kind = (context.kind(kind_key) or next((item for item in context.kinds if item.get("is_default")), None)
            or (context.kinds[0] if context.kinds else None))
    chosen_duration = choose_duration(kind, duration) if kind else None
    chosen_day = _clamp_day(day, settings)
    current = context.current_booking
    state: dict[str, Any] = {
        "token": token,
        "ticket_number": context.ticket.get("ticket_number") or context.ticket.get("id"),
        "ticket_subject": context.ticket.get("subject") or "",
        "technician_name": scheduling.technician_name(context.technician) if context.technician else "",
        "technician_user_id": int(context.technician["id"]) if context.technician else None,
        "timezone": settings.timezone,
        "kinds": [{"key": item["kind_key"], "label": item["label"], "tone": item.get("tone") or "accent",
                   "durations": [{"minutes": minutes, "label": duration_label(minutes)}
                                 for minutes in item["duration_options"]],
                   "default_duration": choose_duration(item, None),
                   "needs_phone": context.needs_phone(item), "needs_address": context.needs_address(item)}
                  for item in context.kinds],
        "kind": kind["kind_key"] if kind else None,
        "duration": chosen_duration,
        "day": chosen_day.isoformat(),
        "needs_phone": context.needs_phone(kind),
        "needs_address": context.needs_address(kind),
        "current_booking": public_booking(current, settings),
        "other_appointments": [public_booking(item, settings) for item in context.other_appointments],
        "form_nonce": form_nonce(token, _utcnow()),
        "days": [],
        "calendar": None,
    }
    if kind and context.technician:
        view = await month_view(context, kind, chosen_duration, month=month, day=day)
        state["calendar"] = view
        state["days"] = view["days"]
        state["day"] = view["day"]
    return state


async def _email(action: str, appointment: Mapping[str, Any], context: Context) -> None:
    """Email the requester; a failure never undoes the booking."""

    try:
        await booking_emails.send(action, appointment, settings=context.settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Booking email for appointment {} failed: {}", appointment.get("id"), exc)


async def _notify_technician(appointment: Mapping[str, Any], context: Context) -> None:
    """Email the assigned technician about a new booking; a failure never undoes the booking."""

    person = context.requester or context.requester_staff or {}
    name = " ".join(str(person.get(key) or "").strip() for key in ("first_name", "last_name")).strip()
    try:
        await booking_emails.notify_technician(appointment, settings=context.settings, customer_name=name,
                                               company_name=str((context.company or {}).get("name") or ""))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Technician email for appointment {} failed: {}", appointment.get("id"), exc)


async def _audit(action: str, appointment: Mapping[str, Any]) -> None:
    from app.services import audit as audit_service

    try:
        await audit_service.log_action(action=action, user_id=None, entity_type="appointment",
                                       entity_id=appointment.get("id"),
                                       metadata={"ticket_id": appointment.get("ticket_id"), "via": "booking_link"})
    except Exception as exc:  # noqa: BLE001 - the booking stands
        logger.warning("Could not audit {} for appointment {}: {}", action, appointment.get("id"), exc)


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


async def validate(context: Context, form: Mapping[str, Any], *,
                   exclude_appointment_id: int | None = None) -> dict[str, Any]:
    """Check a submitted booking. Returns appointment values; raises :class:`scheduling.AppointmentError`."""

    technician = context.technician
    if not technician:
        raise scheduling.AppointmentError({"technician_changed": "No technician is assigned to this ticket yet."})
    if str(form.get("technician_user_id") or "") != str(technician["id"]):
        raise scheduling.AppointmentError({"technician_changed": (
            f"This ticket is now with {scheduling.technician_name(technician)}. Please pick one of their times.")})
    kind = context.kind(str(form.get("kind") or ""))
    if not kind:
        raise scheduling.AppointmentError({"kind": "Choose what you need."})
    errors: dict[str, str] = {}
    duration = choose_duration(kind, form.get("duration"))
    if str(form.get("duration") or "").strip() and str(form.get("duration")).strip() != str(duration):
        errors["duration"] = "Choose one of the lengths shown."
    phone = _clean(form.get("phone"), MAX_PHONE)
    address = _clean(form.get("address"), MAX_ADDRESS)
    if context.needs_phone(kind) and len("".join(ch for ch in phone if ch.isdigit())) < 6:
        errors["phone"] = "What number should we call? Enter a phone number we can reach you on."
    if context.needs_address(kind) and len(address) < 5:
        errors["address"] = "Where should we visit? Enter the street address."
    start = _parse_start(form.get("start"))
    if start is None:
        errors["start"] = "Pick a time."
    if errors:
        raise scheduling.AppointmentError(errors)
    zone = context.settings.zone
    local_day = scheduling.to_local(start, zone).date()
    offered = await booking_slots.technician_slots(int(technician["id"]), local_day, 1, duration, context.settings,
                                                   now=_utcnow(), exclude_appointment_id=exclude_appointment_id)
    if start not in offered.get(local_day, []):
        raise scheduling.AppointmentError({"conflict": TAKEN_MESSAGE})
    return {
        "ticket_id": int(context.ticket["id"]),
        "technician_user_id": int(technician["id"]),
        "kind": kind["kind_key"],
        "starts_at": start,
        "ends_at": start + timedelta(minutes=duration),
        "location": (address or context.held_address or None) if kind.get("requires_address") else None,
        "notes": str(form.get("notes") or "").strip()[:MAX_NOTES] or None,
        "status": "scheduled",
        "booking_source": "customer",
        "contact_phone": (phone or context.held_phone or None) if kind.get("requires_phone") else None,
        "_entered_phone": phone if context.needs_phone(kind) else "",
    }


async def refresh_busy_for_page(context: Context) -> None:
    """Re-read the technician's calendars before times are listed, so entries made since the last
    background import are left out. Throttled per technician; a slow calendar is skipped (best effort)."""

    if not context.technician:
        return
    technician_id = int(context.technician["id"])
    clock = time.monotonic()
    if clock - _PAGE_REFRESHED.get(technician_id, float("-inf")) < PAGE_REFRESH_INTERVAL_SECONDS:
        return
    _PAGE_REFRESHED[technician_id] = clock
    now = _utcnow()
    await scheduling.refresh_technician_busy(technician_id, timeout=PAGE_REFRESH_TIMEOUT_SECONDS,
                                             start=now - REFRESH_BEFORE,
                                             end=now + timedelta(days=context.settings.booking_horizon_days + 1))


REFRESH_BEFORE = timedelta(days=1)
REFRESH_AFTER = timedelta(days=2)


async def _refresh_busy(context: Context, form: Mapping[str, Any]) -> None:
    """Re-read the technician's calendars around the chosen time (slow, so before taking the booking lock)."""

    if not context.technician:
        return
    start = _parse_start(form.get("start"))
    if start is None:
        return  # validation refuses it; nothing to check against
    await scheduling.refresh_technician_busy(int(context.technician["id"]), start=start - REFRESH_BEFORE,
                                             end=start + REFRESH_AFTER)


@asynccontextmanager
async def _booking_lock(context: Context) -> AsyncIterator[None]:
    """One booking change at a time per technician, in this worker and across workers.

    Checking a time and saving it happen inside, after re-reading the ticket's bookings, so two
    confirms for the same time (or a double-click) can't both succeed.
    """

    technician_id = int((context.technician or {}).get("id") or 0)
    local = _LOCKS.setdefault(asyncio.get_running_loop(), {}).setdefault(technician_id, asyncio.Lock())
    async with local:
        async with db.acquire_lock(f"customer_booking:technician:{technician_id}",
                                   timeout=LOCK_TIMEOUT_SECONDS) as acquired:
            if not acquired:
                raise scheduling.AppointmentError({"conflict": TAKEN_MESSAGE})
            context.appointments = await repo.list_for_ticket(int(context.ticket["id"]))
            yield


async def _check_free(values: Mapping[str, Any], context: Context, *, appointment_id: int | None) -> None:
    try:
        await scheduling.check_available(values, context.settings, appointment_id=appointment_id)
    except scheduling.AppointmentError as exc:
        raise scheduling.AppointmentError({"conflict": TAKEN_MESSAGE}) from exc


async def _remember_phone(context: Context, phone: str) -> None:
    """Keep a number the customer typed on their user account and staff contact, where either has none."""

    if not phone:
        return
    requester = context.requester
    if requester and not str(requester.get("mobile_phone") or "").strip():
        try:
            await user_repo.update_user(int(requester["id"]), mobile_phone=phone)
        except Exception as exc:  # noqa: BLE001 - the booking stands; the number is on the appointment
            logger.warning("Could not save the phone number for user {}: {}", requester.get("id"), exc)
    staff = context.requester_staff
    if staff and not str(staff.get("mobile_phone") or "").strip():
        try:
            await staff_repo.update_mobile_phone(int(staff["id"]), phone)
        except Exception as exc:  # noqa: BLE001 - the booking stands; the number is on the appointment
            logger.warning("Could not save the phone number for staff {}: {}", staff.get("id"), exc)


def _same_booking(current: Mapping[str, Any], form: Mapping[str, Any]) -> bool:
    return (str(form.get("kind") or "") == current.get("kind")
            and _parse_start(form.get("start")) == current["starts_at"])


async def _move(context: Context, form: Mapping[str, Any], current: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    values = await validate(context, form, exclude_appointment_id=int(current["id"]))
    entered_phone = values.pop("_entered_phone")
    if not values.get("contact_phone") and current.get("contact_phone") and values["kind"] == current.get("kind"):
        values["contact_phone"] = current["contact_phone"]
    await _check_free(values, context, appointment_id=int(current["id"]))
    saved = await scheduling.save(values, appointment_id=int(current["id"]), user=None, settings=context.settings)
    return saved, entered_phone


async def _set_ticket_status(context: Context) -> None:
    """Move the ticket to the status admins chose for new customer bookings. The booking stands if this fails."""

    from app.repositories import ticket_statuses as status_repo
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    status = context.settings.booking_ticket_status
    if not status:
        return
    ticket_id = int(context.ticket["id"])
    try:
        ticket = await tickets_repo.get_ticket(ticket_id)
        if not ticket or ticket.get("status") == status:
            return
        if not await status_repo.status_exists(status) or await booking_links.is_closed_status(status):
            logger.warning("Booking ticket status {} is no longer an open status; ticket {} left as it is",
                           status, ticket_id)
            return
        await tickets_repo.update_ticket(ticket_id, status=status)
        await tickets_service.broadcast_ticket_event(action="updated", ticket_id=ticket_id)
        await tickets_service.emit_ticket_updated_event(ticket_id, actor_type="requester")
    except Exception as exc:  # noqa: BLE001 - the booking stands
        logger.warning("Could not set ticket {} to {} after a customer booking: {}", ticket_id, status, exc)


async def _after(action: str, context: Context, saved: dict[str, Any], entered_phone: str = "") -> dict[str, Any]:
    audit = {"confirmed": "appointment.customer_booked", "updated": "appointment.customer_rescheduled",
             "cancelled": "appointment.customer_cancelled"}[action]
    if action == "confirmed":
        await _set_ticket_status(context)
    await _remember_phone(context, entered_phone)
    await _audit(audit, saved)
    await _email(action, saved, context)
    if action == "confirmed":
        await _notify_technician(saved, context)
    return saved


async def book(context: Context, form: Mapping[str, Any]) -> dict[str, Any]:
    """Book a new time, or move the customer's booking. Submitting the same booking again returns it unchanged."""

    await _refresh_busy(context, form)
    async with _booking_lock(context):
        current = context.current_booking
        if current and _same_booking(current, form):
            return current
        if current:
            saved, entered_phone = await _move(context, form, current)
            action = "updated"
        else:
            values = await validate(context, form)
            entered_phone = values.pop("_entered_phone")
            await _check_free(values, context, appointment_id=None)
            saved = await scheduling.save(values, appointment_id=None, user=None, settings=context.settings)
            action = "confirmed"
    return await _after(action, context, saved, entered_phone)


async def reschedule(context: Context, form: Mapping[str, Any]) -> dict[str, Any]:
    """Move the ticket's upcoming customer booking to a new kind, length or time with the current technician."""

    await _refresh_busy(context, form)
    async with _booking_lock(context):
        current = context.current_booking
        if not current:
            raise scheduling.AppointmentError({"conflict": CHANGED_MESSAGE})
        if _same_booking(current, form) and str(form.get("duration") or "") == str(
                int((current["ends_at"] - current["starts_at"]).total_seconds() // 60)):
            return current
        saved, entered_phone = await _move(context, form, current)
    return await _after("updated", context, saved, entered_phone)


async def cancel(context: Context) -> dict[str, Any]:
    """Cancel the ticket's upcoming customer booking."""

    async with _booking_lock(context):
        current = context.current_booking
        if not current:
            raise scheduling.AppointmentError({"conflict": CHANGED_MESSAGE})
        saved = await scheduling.set_status(int(current["id"]), "cancelled", user=None, settings=context.settings)
        saved = saved or {**current, "status": "cancelled"}
    return await _after("cancelled", context, saved)
