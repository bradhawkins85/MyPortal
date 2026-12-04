"""Customers get an email with a calendar entry when their booking is made, moved or cancelled."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import db
from app.repositories import appointments as repo
from app.repositories import users as user_repo
from app.services import booking_emails, booking_links, scheduling

SETTINGS = scheduling.Settings(timezone="Australia/Brisbane", booking_mode="native")
APPOINTMENT = {"id": 42, "ticket_id": 7, "ticket_number": "1234", "ticket_subject": "Printer offline",
               "kind": "onsite", "starts_at": datetime(2026, 12, 7, 23, 0), "ends_at": datetime(2026, 12, 8, 1, 0),
               "location": "1 Main St, Level 2; Rear", "contact_phone": None, "status": "scheduled",
               "technician_first_name": "Alex", "technician_last_name": "Smith",
               "technician_email": "alex@msp.example", "ics_sequence": 0, "booking_source": "customer"}


def _ics_text(ics: bytes) -> str:
    return ics.decode("utf-8")


def _unfold(text: str) -> str:
    return text.replace("\r\n ", "")


def test_request_has_stable_uid_and_utc_times():
    text = _ics_text(booking_emails.build_ics(APPOINTMENT, method="REQUEST", sequence=0, portal_host="portal.example.com",
                                              settings=SETTINGS))
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n")
    assert "METHOD:REQUEST\r\n" in text and "UID:appointment-42@portal.example.com\r\n" in text
    assert "SEQUENCE:0\r\n" in text
    assert "DTSTART:20261207T230000Z\r\n" in text and "DTEND:20261208T010000Z\r\n" in text
    assert "SUMMARY:Onsite visit — Ticket #1234" in _unfold(text)
    assert "STATUS:CONFIRMED" in text


def test_text_is_escaped():
    text = _unfold(_ics_text(booking_emails.build_ics(APPOINTMENT, method="REQUEST", sequence=0,
                                                       portal_host="p", settings=SETTINGS)))
    assert "LOCATION:1 Main St\\, Level 2\; Rear\r\n" in text


def test_lines_are_folded_at_75_octets():
    long = {**APPOINTMENT, "location": "x" * 300}
    text = _ics_text(booking_emails.build_ics(long, method="REQUEST", sequence=0, portal_host="p", settings=SETTINGS))
    assert all(len(line.encode("utf-8")) <= 75 for line in text.split("\r\n"))


def test_cancel_keeps_uid():
    text = _ics_text(booking_emails.build_ics(APPOINTMENT, method="CANCEL", sequence=2, portal_host="portal.example.com",
                                              settings=SETTINGS))
    assert "METHOD:CANCEL" in text and "STATUS:CANCELLED" in text and "SEQUENCE:2" in text
    assert "UID:appointment-42@portal.example.com" in text


def test_phone_call_location_is_the_number():
    phone = {**APPOINTMENT, "kind": "phone", "location": None, "contact_phone": "0400 111 222"}
    text = _ics_text(booking_emails.build_ics(phone, method="REQUEST", sequence=0, portal_host="p", settings=SETTINGS))
    assert "LOCATION:0400 111 222" in text


@pytest.fixture
def mail(monkeypatch):
    sent = []

    async def send_email(**kwargs):
        sent.append(kwargs)
        return True, None

    monkeypatch.setattr(booking_emails, "_send_email", send_email)
    monkeypatch.setattr(booking_emails, "_requester", AsyncMock(return_value={"id": 11, "first_name": "Jo",
                                                                           "email": "jo@customer.example"}))
    monkeypatch.setattr(booking_emails, "_portal_url", lambda: "https://portal.example.com")
    monkeypatch.setattr(booking_links, "link_for_ticket", AsyncMock(return_value="https://portal.example.com/public/book/T"))
    monkeypatch.setattr(repo, "next_ics_sequence", AsyncMock(return_value=1))
    return sent


@pytest.mark.asyncio
async def test_send_confirmed(mail):
    assert await booking_emails.send("confirmed", APPOINTMENT, settings=SETTINGS) is True
    assert len(mail) == 1
    message = mail[0]
    assert message["recipients"] == ["jo@customer.example"]
    assert message["subject"] == "Booked: Onsite visit on Tuesday 08 December 2026 at 09:00"
    assert "Alex Smith" in message["html_body"] and "https://portal.example.com/public/book/T" in message["html_body"]
    assert "1 Main St" in message["text_body"] and "You're booked" in message["text_body"]
    assert "You&#39;re booked" in message["html_body"] or "You're booked" in message["html_body"]
    [attachment] = message["attachments"]
    assert attachment["filename"] == "appointment.ics" and attachment["mime_type"] == "text/calendar"
    assert b"METHOD:REQUEST" in attachment["content"] and b"SEQUENCE:0" in attachment["content"]


@pytest.mark.asyncio
async def test_send_updated_bumps_sequence(mail):
    await booking_emails.send("updated", APPOINTMENT, settings=SETTINGS)
    assert mail[0]["subject"].startswith("Updated: Onsite visit on")
    assert b"SEQUENCE:1" in mail[0]["attachments"][0]["content"]
    repo.next_ics_sequence.assert_awaited_once_with(42)


@pytest.mark.asyncio
async def test_send_cancelled(mail):
    await booking_emails.send("cancelled", {**APPOINTMENT, "status": "cancelled"}, settings=SETTINGS)
    assert mail[0]["subject"] == "Cancelled: Onsite visit on Tuesday 08 December 2026"
    assert b"METHOD:CANCEL" in mail[0]["attachments"][0]["content"]
    assert "Your booking is cancelled" in mail[0]["text_body"] and "1 Main St" not in mail[0]["text_body"]


@pytest.mark.asyncio
async def test_no_email_when_switched_off(mail):
    off = scheduling.Settings(booking_emails=False)
    assert await booking_emails.send("confirmed", APPOINTMENT, settings=off) is False
    assert mail == []


@pytest.mark.asyncio
async def test_no_email_without_requester_email(mail, monkeypatch):
    monkeypatch.setattr(booking_emails, "_requester", AsyncMock(return_value={"id": 11, "email": ""}))
    assert await booking_emails.send("confirmed", APPOINTMENT, settings=SETTINGS) is False
    assert mail == []


@pytest.mark.asyncio
async def test_send_failure_is_logged_not_raised(mail, monkeypatch):
    monkeypatch.setattr(booking_emails, "_send_email", AsyncMock(side_effect=RuntimeError("smtp down")))
    assert await booking_emails.send("confirmed", APPOINTMENT, settings=SETTINGS) is False


@pytest.mark.asyncio
async def test_requester_lookup(monkeypatch):
    from app.repositories import tickets as tickets_repo

    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 7, "requester_id": 11}))
    monkeypatch.setattr(user_repo, "get_user_by_id", AsyncMock(return_value={"id": 11, "email": "jo@x"}))
    assert (await booking_emails._requester(7))["email"] == "jo@x"


@pytest.mark.asyncio
async def test_sequence_query_binds_values(monkeypatch):
    calls = []

    async def capture(sql, params=None):
        calls.append((sql, tuple(params or ())))
        return {"ics_sequence": 3}

    monkeypatch.setattr(db, "execute", capture)
    monkeypatch.setattr(db, "fetch_one", capture)
    assert await repo.next_ics_sequence(42) == 3
    for sql, params in calls:
        assert sql.count("%s") == len(params)


def test_migration_runs_on_sqlite():
    connection = sqlite3.connect(":memory:")
    for table in ("tickets", "companies", "users"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for name in ("582_technician_scheduling.sql", "617_appointment_ics_sequence.sql"):
        for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(Path("migrations", name).read_text("utf-8"))):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))
    connection.execute("INSERT INTO appointments (ticket_id, technician_user_id, kind, starts_at, ends_at) "
                       "VALUES (1, 1, 'phone', '2026-01-01', '2026-01-01')")
    assert connection.execute("SELECT ics_sequence FROM appointments").fetchone() == (0,)


@pytest.mark.asyncio
async def test_no_booking_link_in_external_mode(mail):
    external = scheduling.Settings(timezone="Australia/Brisbane", booking_mode="external")
    assert await booking_emails.send("confirmed", APPOINTMENT, settings=external) is True
    assert "/public/book/" not in mail[0]["html_body"] and "/public/book/" not in mail[0]["text_body"]
    booking_links.link_for_ticket.assert_not_awaited()


@pytest.mark.asyncio
async def test_emailed_entry_names_the_customer_as_attendee(mail):
    await booking_emails.send("confirmed", APPOINTMENT, settings=SETTINGS)
    text = _unfold(_ics_text(mail[0]["attachments"][0]["content"]))
    assert 'ORGANIZER;CN="Alex Smith":mailto:alex@msp.example\r\n' in text
    assert ('ATTENDEE;CN="Jo";ROLE=REQ-PARTICIPANT;PARTSTAT=ACCEPTED;RSVP=FALSE:mailto:jo@customer.example\r\n'
            in text)
    await booking_emails.send("cancelled", {**APPOINTMENT, "status": "cancelled"}, settings=SETTINGS)
    assert "ATTENDEE;" in _unfold(_ics_text(mail[1]["attachments"][0]["content"]))


def test_names_are_quoted_and_cannot_add_parameters():
    odd = {**APPOINTMENT, "technician_first_name": 'Alex "AJ"', "technician_last_name": "Smith; Jr:\r\nX-EVIL:1"}
    text = _unfold(_ics_text(booking_emails.build_ics(odd, method="REQUEST", sequence=0, portal_host="p",
                                                      settings=SETTINGS, attendee_email="jo@customer.example",
                                                      attendee_name='Jo "Boss"')))
    assert 'ORGANIZER;CN="Alex AJ Smith; Jr: X-EVIL:1":mailto:alex@msp.example\r\n' in text
    assert 'ATTENDEE;CN="Jo Boss";' in text
    assert "\r\nX-EVIL" not in text


def test_published_entry_has_no_attendee():
    text = _ics_text(booking_emails.build_ics(APPOINTMENT, method="PUBLISH", sequence=3, portal_host="p",
                                              settings=SETTINGS))
    assert "METHOD:PUBLISH\r\n" in text and "STATUS:CONFIRMED" in text and "ATTENDEE" not in text


@pytest.mark.asyncio
async def test_reinstated_booking_gets_a_newer_sequence_than_its_cancellation(mail):
    """A booking cancelled (SEQUENCE 2 sent) and then booked again must not reuse 2, or calendars ignore it."""

    repo.next_ics_sequence.return_value = 3
    await booking_emails.send("confirmed", {**APPOINTMENT, "ics_sequence": 2}, settings=SETTINGS)
    assert b"SEQUENCE:3" in mail[0]["attachments"][0]["content"]
    repo.next_ics_sequence.assert_awaited_once_with(42)


NOTIFY = scheduling.Settings(timezone="Australia/Brisbane", booking_mode="native", booking_notify_technician=True)


@pytest.mark.asyncio
async def test_technician_is_told_about_a_new_booking(mail):
    phone = {**APPOINTMENT, "kind": "phone", "location": None, "contact_phone": "0400 111 222",
             "notes": "Call after <lunch>"}
    assert await booking_emails.notify_technician(phone, settings=NOTIFY, customer_name="Jo Bloggs",
                                                  company_name="Acme") is True
    [message] = mail
    assert message["recipients"] == ["alex@msp.example"]
    assert message["subject"] == "New booking: Phone call on Tuesday 08 December 2026 at 09:00 (ticket #1234)"
    for body in (message["html_body"], message["text_body"]):
        assert "Hi Alex" in body and "Jo Bloggs (Acme)" in body and "0400 111 222" in body
        assert "https://portal.example.com/admin/tickets/7" in body and "/public/book/" not in body
    assert "Call after &lt;lunch&gt;" in message["html_body"] and "Call after <lunch>" in message["text_body"]
    assert not message.get("attachments")


@pytest.mark.asyncio
async def test_no_technician_email_when_switched_off_or_no_address(mail):
    assert await booking_emails.notify_technician(APPOINTMENT, settings=SETTINGS) is False
    assert await booking_emails.notify_technician({**APPOINTMENT, "technician_email": " "}, settings=NOTIFY) is False
    assert mail == []


@pytest.mark.asyncio
async def test_technician_email_failure_is_logged_not_raised(mail, monkeypatch):
    monkeypatch.setattr(booking_emails, "_send_email", AsyncMock(side_effect=RuntimeError("smtp down")))
    assert await booking_emails.notify_technician(APPOINTMENT, settings=NOTIFY) is False
