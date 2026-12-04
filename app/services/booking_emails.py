"""Emails to customers about their bookings, each with a calendar entry.

Booking, moving and cancelling an appointment sends the ticket's requester an
email with the time (in the scheduling time zone), technician, kind, where or
which number, the ticket link and the ticket's booking link. A calendar entry
(``appointment.ics``) is attached with a stable ``UID`` per appointment and an
increasing ``SEQUENCE``, so calendar apps move or remove the entry they
already hold. Nothing is sent when *Email customers about their bookings* is
off or the requester has no email address. Sending never undoes a booking.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

from app.repositories import appointments as repo
from app.services import booking_links, scheduling

ACTIONS = {"confirmed": ("Booked", "REQUEST"), "updated": ("Updated", "REQUEST"), "cancelled": ("Cancelled", "CANCEL")}
TEMPLATES = {"confirmed": "booking_confirmed", "updated": "booking_updated", "cancelled": "booking_cancelled"}


async def _send_email(**kwargs: Any) -> tuple[bool, dict[str, Any] | None]:
    from app.services import email as email_service

    return await email_service.send_email(**kwargs)


def _portal_url() -> str | None:
    return booking_links._portal_url()


async def _requester(ticket_id: int) -> dict[str, Any] | None:
    from app.repositories import tickets as tickets_repo
    from app.repositories import users as user_repo

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket or not ticket.get("requester_id"):
        return None
    return await user_repo.get_user_by_id(int(ticket["requester_id"]))


def _escape(value: Any) -> str:
    text = str(value or "")
    for raw, escaped in (("\\", "\\\\"), (";", "\\;"), (",", "\\,"), ("\r\n", "\\n"), ("\n", "\\n"), ("\r", "\\n")):
        text = text.replace(raw, escaped)
    return text


def _param(value: Any) -> str:
    """A quoted parameter value (RFC 5545 3.2): no double quotes or control characters, so it can't end early."""

    text = "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in str(value or "").replace('"', ""))
    return '"' + " ".join(text.split()) + '"'


def _mailto(address: Any) -> str:
    return "mailto:" + "".join(char for char in str(address or "") if ord(char) > 32 and char != '"')


def _fold(line: str) -> str:
    """Fold a content line at 75 octets without splitting a UTF-8 character (RFC 5545 3.1)."""

    parts: list[str] = []
    current, size, limit = "", 0, 75
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > limit:
            parts.append(current)
            current, size, limit = char, width, 74
        else:
            current += char
            size += width
    parts.append(current)
    return "\r\n ".join(parts)


def _stamp(value: datetime) -> str:
    if value.tzinfo:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.strftime("%Y%m%dT%H%M%SZ")


def where(appointment: Mapping[str, Any]) -> str:
    return str(appointment.get("location") or appointment.get("contact_phone") or "").strip()


def build_ics(appointment: Mapping[str, Any], *, method: str, sequence: int, portal_host: str,
              settings: scheduling.Settings, attendee_email: str | None = None,
              attendee_name: str | None = None) -> bytes:
    """An iCalendar file for the appointment.

    ``method`` is ``REQUEST`` or ``CANCEL`` for the entry emailed to the customer, who is named as
    the attendee, or ``PUBLISH`` for a plain copy with no attendee (the booking page's download).
    """

    kind = scheduling.kind_label(appointment.get("kind"))
    number = appointment.get("ticket_number") or appointment.get("ticket_id")
    technician = scheduling.technician_name(appointment)
    subject = str(appointment.get("ticket_subject") or "").strip()
    description = f"{kind} with {technician} about ticket #{number}" + (f": {subject}" if subject else "")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MyPortal//Customer booking//EN",
        "CALSCALE:GREGORIAN",
        f"METHOD:{method}",
        "BEGIN:VEVENT",
        f"UID:appointment-{appointment['id']}@{portal_host}",
        f"SEQUENCE:{int(sequence)}",
        f"DTSTAMP:{_stamp(datetime.now(timezone.utc))}",
        f"DTSTART:{_stamp(appointment['starts_at'])}",
        f"DTEND:{_stamp(appointment['ends_at'])}",
        f"SUMMARY:{_escape(f'{kind} — Ticket #{number}')}",
        f"DESCRIPTION:{_escape(description)}",
    ]
    if where(appointment):
        lines.append(f"LOCATION:{_escape(where(appointment))}")
    if appointment.get("technician_email"):
        lines.append(f"ORGANIZER;CN={_param(technician)}:{_mailto(appointment['technician_email'])}")
    if attendee_email:
        lines.append(f"ATTENDEE;CN={_param(attendee_name)};ROLE=REQ-PARTICIPANT;PARTSTAT=ACCEPTED;RSVP=FALSE:"
                     f"{_mailto(attendee_email)}")
    lines += [f"STATUS:{'CANCELLED' if method == 'CANCEL' else 'CONFIRMED'}", "TRANSP:OPAQUE", "END:VEVENT",
              "END:VCALENDAR"]
    return ("\r\n".join(_fold(line) for line in lines) + "\r\n").encode("utf-8")


def _render(name: str, context: dict[str, Any]) -> str:
    from app import main

    return main.templates.env.get_template(f"scheduling/emails/{name}").render(**context)


async def send(action: str, appointment: Mapping[str, Any], *, settings: scheduling.Settings) -> bool:
    """Email the ticket's requester about their booking. Returns whether an email went out."""

    if action not in ACTIONS or not settings.booking_emails:
        return False
    try:
        requester = await _requester(int(appointment["ticket_id"]))
        address = str((requester or {}).get("email") or "").strip()
        if not address:
            return False
        sequence = int(appointment.get("ics_sequence") or 0)
        if action != "confirmed" or sequence:
            # A change, or a booking made again after an entry was already sent (reinstated after a
            # cancellation): calendars only take an entry newer than the one they hold.
            sequence = await repo.next_ics_sequence(int(appointment["id"]))
        portal = _portal_url() or ""
        prefix, method = ACTIONS[action]
        local = scheduling.appointment_context(appointment, settings)
        kind = local["kind_label"]
        subject = (f"{prefix}: {kind} on {local['date']}" if action == "cancelled"
                   else f"{prefix}: {kind} on {local['date']} at {local['start_time']}")
        context = {
            "action": action, "requester_name": (requester or {}).get("first_name") or "",
            "kind": kind, "when": local, "technician": local["technician"], "where": where(appointment),
            "is_phone": bool(appointment.get("contact_phone")) and not appointment.get("location"),
            "ticket_number": appointment.get("ticket_number") or appointment.get("ticket_id"),
            "ticket_subject": appointment.get("ticket_subject") or "",
            "ticket_url": f"{portal}/tickets/{appointment['ticket_id']}" if portal else "",
            # Only while MyPortal booking is on: in external mode the link would not work.
            "booking_url": await booking_links.link_for_ticket(int(appointment["ticket_id"]), portal_url=portal)
            if portal and settings.native_booking else "",
        }
        attendee = " ".join(str((requester or {}).get(key) or "").strip() for key in ("first_name", "last_name"))
        ics = build_ics(appointment, method=method, sequence=sequence,
                        portal_host=urlsplit(portal).hostname or "myportal", settings=settings,
                        attendee_email=address, attendee_name=attendee.strip() or address)
        sent, _meta = await _send_email(
            subject=subject, recipients=[address],
            html_body=_render(TEMPLATES[action] + ".html", context),
            text_body=_render(TEMPLATES[action] + ".txt", context),
            attachments=[{"filename": "appointment.ics", "content": ics, "mime_type": "text/calendar"}],
        )
        return bool(sent)
    except Exception as exc:  # noqa: BLE001 - the booking stands without the email
        logger.warning("Could not email the customer about appointment {}: {}", appointment.get("id"), exc)
        return False


async def notify_technician(appointment: Mapping[str, Any], *, settings: scheduling.Settings,
                            customer_name: str = "", company_name: str = "") -> bool:
    """Email the assigned technician about a new customer booking. Returns whether an email went out.

    Sent only when *Email the assigned technician when a customer books* is on and the technician has an
    email address. Unlike the customer's email it carries the phone number or address they gave, since
    the technician needs them, and links to the staff view of the ticket. Never undoes the booking.
    """

    if not settings.booking_notify_technician:
        return False
    try:
        address = str(appointment.get("technician_email") or "").strip()
        if not address:
            return False
        portal = _portal_url() or ""
        local = scheduling.appointment_context(appointment, settings)
        number = appointment.get("ticket_number") or appointment.get("ticket_id")
        context = {
            "technician_name": str(appointment.get("technician_first_name") or "").strip(),
            "customer_name": customer_name.strip(), "company_name": company_name.strip()
            or str(appointment.get("company_name") or "").strip(),
            "kind": local["kind_label"], "when": local, "where": where(appointment),
            "is_phone": bool(appointment.get("contact_phone")) and not appointment.get("location"),
            "notes": str(appointment.get("notes") or "").strip(),
            "ticket_number": number, "ticket_subject": appointment.get("ticket_subject") or "",
            "ticket_url": f"{portal}/admin/tickets/{int(appointment['ticket_id'])}" if portal else "",
        }
        subject = f"New booking: {local['kind_label']} on {local['date']} at {local['start_time']} (ticket #{number})"
        sent, _meta = await _send_email(
            subject=subject, recipients=[address],
            html_body=_render("booking_technician.html", context),
            text_body=_render("booking_technician.txt", context),
        )
        return bool(sent)
    except Exception as exc:  # noqa: BLE001 - the booking stands without the email
        logger.warning("Could not email the technician about appointment {}: {}", appointment.get("id"), exc)
        return False
