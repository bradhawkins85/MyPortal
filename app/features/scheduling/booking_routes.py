"""Public customer booking pages, reached by a ticket's booking link (no sign-in).

* ``GET /public/book/{token}`` the booking page (``kind``, ``duration`` and
  ``day`` query parameters choose what it shows without JavaScript)
* ``GET /public/book/{token}/slots`` free start times as JSON
* ``POST /public/book/{token}`` book a time (moves the customer's booking if they have one)
* ``GET /public/book/{token}/appointment.ics`` the customer's upcoming booking as a calendar file
* ``POST /public/book/{token}/reschedule`` and ``/cancel`` move or cancel the
  customer's own upcoming booking; bookings staff made are shown read-only

The token is the ticket's booking link secret. A per-render ``form_nonce``
bound to it stands in for session CSRF on the POST.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Query, Request, status
from urllib.parse import urlsplit

from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.core.config import get_settings
from app.services import booking_emails, booking_links, customer_booking, scheduling

router = APIRouter(tags=["Customer booking"])

PATH = "/public/book/{token}"
MONTH_PATTERN = r"^\d{4}-\d{2}$"
NOT_AVAILABLE = "This booking link isn't available. Reply to your ticket email and we'll sort out a time."


def _templates():
    from app import main

    return main.templates


def _render(request: Request, context: dict[str, Any], *, status_code: int = status.HTTP_200_OK) -> HTMLResponse:
    response = _templates().TemplateResponse(request, "scheduling/public_booking.html",
                                             {"title": "Book a time",
                                              "app_name": get_settings().app_name, **context}, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


async def _context(token: str) -> customer_booking.Context | None:
    """The ticket behind a link, or ``None``: an unknown or closed ticket, or MyPortal booking switched off."""

    settings = await scheduling.load_settings()
    if not settings.native_booking:
        return None
    ticket = await booking_links.resolve(token)
    if not ticket:
        return None
    return await customer_booking.load(ticket, settings)


def _unavailable(request: Request) -> HTMLResponse:
    return _render(request, {"unavailable": NOT_AVAILABLE}, status_code=status.HTTP_404_NOT_FOUND)


async def _page(request: Request, context: customer_booking.Context, token: str, *, kind: Any = None,
                duration: Any = None, day: Any = None, month: Any = None, errors: dict[str, str] | None = None,
                posted: dict[str, Any] | None = None, booked: dict[str, Any] | None = None,
                cancelled: bool = False, status_code: int = status.HTTP_200_OK) -> HTMLResponse:
    if not context.technician:
        return _render(request, {"unassigned": True, "ticket_number": context.ticket.get("ticket_number")
                                 or context.ticket.get("id"), "ticket_subject": context.ticket.get("subject") or ""})
    state = await customer_booking.page_state(context, token=token, kind_key=kind, duration=duration, day=day,
                                               month=month)
    return _render(request, {"state": state, "errors": errors or {}, "posted": posted or {},
                             "booked": customer_booking.public_booking(booked, context.settings),
                             "cancelled": cancelled},
                   status_code=status_code)


@router.get(PATH, response_class=HTMLResponse, summary="Customer booking page",
            description="Book, move or cancel a time with the ticket's assigned technician. Reached by the ticket's "
                        "booking link; no sign-in. Never shows the customer's contact details.")
async def booking_page(request: Request, token: str, kind: str | None = Query(default=None, max_length=16),
                       duration: int | None = Query(default=None, ge=1, le=1440),
                       day: date | None = Query(default=None),
                       month: str | None = Query(default=None, pattern=MONTH_PATTERN)):
    context = await _context(token)
    if context is None:
        return _unavailable(request)
    await customer_booking.refresh_busy_for_page(context)
    return await _page(request, context, token, kind=kind, duration=duration, day=day, month=month)


@router.get(PATH + "/slots", summary="Free start times for a booking",
            description="Start times (UTC, with 24- and 12-hour local labels) the customer can book for a kind "
                        "and length, grouped by day in the scheduling time zone. With ``month`` (YYYY-MM) the "
                        "answer covers that whole calendar month and adds a ``calendar`` of its weeks; "
                        "otherwise ``days`` days from ``from``.")
async def booking_slots(token: str, kind: str = Query(..., max_length=16), duration: int | None = Query(default=None),
                        start_day: date | None = Query(default=None, alias="from"),
                        days: int = Query(default=customer_booking.SLOT_DAYS, ge=1, le=14),
                        month: str | None = Query(default=None, pattern=MONTH_PATTERN),
                        day: date | None = Query(default=None)):
    context = await _context(token)
    if context is None or not context.technician:
        return JSONResponse({"detail": NOT_AVAILABLE}, status_code=status.HTTP_404_NOT_FOUND)
    await customer_booking.refresh_busy_for_page(context)
    chosen = context.kind(kind)
    if not chosen:
        return JSONResponse({"detail": "Choose what you need."}, status_code=status.HTTP_400_BAD_REQUEST)
    minutes = customer_booking.choose_duration(chosen, duration)
    if month or day:
        view = await customer_booking.month_view(context, chosen, minutes, month=month, day=day)
        return JSONResponse({"timezone": context.settings.timezone, "kind": chosen["kind_key"], "duration": minutes,
                             "days": view["days"], "calendar": view}, headers={"Cache-Control": "no-store"})
    current = context.current_booking
    day_from = customer_booking._clamp_day(start_day, context.settings)
    result = await customer_booking.slot_days(context, chosen, minutes, day_from, days,
                                              exclude_appointment_id=current.get("id") if current else None)
    return JSONResponse({"timezone": context.settings.timezone, "kind": chosen["kind_key"], "duration": minutes,
                         "days": result}, headers={"Cache-Control": "no-store"})


@router.get(PATH + "/appointment.ics", summary="Calendar file for the booking",
            description="The customer's upcoming booking on the ticket as an iCalendar file. Leaves out the "
                        "address and phone number, as the booking page does.")
async def booking_calendar_file(request: Request, token: str):
    context = await _context(token)
    current = context.current_booking if context else None
    if not current:
        return JSONResponse({"detail": NOT_AVAILABLE}, status_code=status.HTTP_404_NOT_FOUND,
                            headers={"Cache-Control": "no-store"})
    public = {**current, "location": None, "contact_phone": None}
    host = urlsplit(booking_links._portal_url() or str(request.base_url)).hostname or "myportal"
    body = booking_emails.build_ics(public, method="PUBLISH", sequence=int(current.get("ics_sequence") or 0),
                                    portal_host=host, settings=context.settings)
    return Response(body, media_type="text/calendar; charset=utf-8", headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow",
        "Content-Disposition": 'attachment; filename="appointment.ics"'})


def _posted(form: Any, settings: scheduling.Settings) -> dict[str, Any]:
    """What the customer sent, to show again if the booking is refused (chosen day included)."""

    posted = {key: str(form.get(key) or "") for key in ("kind", "duration", "day", "start", "notes", "phone",
                                                         "address")}
    posted["day"] = customer_booking.local_day(posted["start"], settings) or posted["day"]
    return posted


async def _submit(request: Request, token: str, action: str):
    context = await _context(token)
    if context is None:
        return _unavailable(request)
    form = await request.form()
    posted = _posted(form, context.settings)
    if not customer_booking.check_form_nonce(token, str(form.get("form_nonce") or "")):
        return await _page(request, context, token, kind=posted["kind"], duration=posted["duration"],
                           day=posted["day"], errors={"form": "This page has expired. Please choose your time again."}, posted=posted,
                           status_code=status.HTTP_400_BAD_REQUEST)
    if action in {"reschedule", "cancel"} and not context.current_booking:
        return _render(request, {"unavailable": "There's no booking of yours on this ticket to change."},
                       status_code=status.HTTP_404_NOT_FOUND)
    try:
        if action == "cancel":
            await customer_booking.cancel(context)
            context = await _context(token) or context
            return await _page(request, context, token, cancelled=True)
        handler = customer_booking.reschedule if action == "reschedule" else customer_booking.book
        saved = await handler(context, form)
    except scheduling.AppointmentError as exc:
        conflict = bool({"conflict", "technician_changed"} & set(exc.errors))
        context = await _context(token) or context
        return await _page(request, context, token, kind=posted["kind"], duration=posted["duration"],
                           day=posted["day"], errors=exc.errors, posted=posted,
                           status_code=status.HTTP_409_CONFLICT if conflict else status.HTTP_400_BAD_REQUEST)
    context = await _context(token) or context
    return await _page(request, context, token, booked=saved)


@router.post(PATH, response_class=HTMLResponse, summary="Book a time",
             description="Book the chosen time with the ticket's assigned technician. If the customer already has "
                         "a booking on the ticket, it is moved instead.")
async def book_time(request: Request, token: str):
    return await _submit(request, token, "book")


@router.post(PATH + "/reschedule", response_class=HTMLResponse, summary="Move a booking",
             description="Move the customer's own upcoming booking on the ticket. Bookings staff made can't be "
                         "changed here.")
async def reschedule_time(request: Request, token: str):
    return await _submit(request, token, "reschedule")


@router.post(PATH + "/cancel", response_class=HTMLResponse, summary="Cancel a booking",
             description="Cancel the customer's own upcoming booking on the ticket.")
async def cancel_time(request: Request, token: str):
    return await _submit(request, token, "cancel")
