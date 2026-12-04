"""Staff choose whether a booking they make or change emails the customer a confirmation."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import FormData

from app.repositories import appointments as repo
from app.services import booking_emails, scheduling

SETTINGS = scheduling.Settings(timezone="UTC")


def _appointment(**overrides):
    record = {"id": 5, "ticket_id": 42, "ticket_number": "42", "ticket_subject": "Printer", "technician_user_id": 3,
              "kind": "onsite", "starts_at": datetime(2026, 12, 1, 9, 0), "ends_at": datetime(2026, 12, 1, 10, 0),
              "location": "Reception", "notes": "", "status": "scheduled", "booking_source": "staff",
              "technician_first_name": "Sam", "requester_first_name": "Jo", "requester_last_name": "Bloggs",
              "requester_email": "jo@customer.example"}
    record.update(overrides)
    return record


def _form(**values):
    return FormData(list(values.items()))


@pytest.fixture
def env(monkeypatch):
    from app.features.scheduling import routes

    sent = []

    async def send(action, appointment, *, settings):
        sent.append((action, appointment["id"]))
        return True

    state = SimpleNamespace(sent=sent, record=_appointment(), routes=routes)
    monkeypatch.setattr(booking_emails, "send", send)
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_helpdesk_page=AsyncMock(return_value=({"id": 1}, None))))
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=SETTINGS))
    monkeypatch.setattr(routes, "_technicians", AsyncMock(return_value=[{"id": 3, "first_name": "Sam"}]))
    monkeypatch.setattr(scheduling, "conflicts", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduling, "busy_conflicts", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "get", AsyncMock(side_effect=lambda _id: dict(state.record)))
    monkeypatch.setattr(scheduling, "save", AsyncMock(side_effect=lambda values, **k: {**state.record, **values}))
    monkeypatch.setattr(scheduling, "set_status", AsyncMock(
        side_effect=lambda _id, value, **k: {**state.record, "status": value}))
    monkeypatch.setattr(routes.audit_service, "log_action", AsyncMock())
    return state


def _booking_form(**extra):
    return _form(ticket_id="42", technician_user_id="3", kind="onsite", date="2026-12-01", start_time="09:00",
                 duration_minutes="60", location="Reception", **extra)


@pytest.mark.asyncio
async def test_staff_create_sends_confirmation_only_when_ticked(env):
    request = SimpleNamespace(form=AsyncMock(return_value=_booking_form(notify_customer="1")))
    await env.routes.create_appointment(request)
    assert env.sent == [("confirmed", 5)]
    request = SimpleNamespace(form=AsyncMock(return_value=_booking_form()))
    await env.routes.create_appointment(request)
    assert env.sent == [("confirmed", 5)]


@pytest.mark.asyncio
async def test_staff_edit_of_time_sends_update_but_notes_only_does_not(env):
    moved = SimpleNamespace(form=AsyncMock(return_value=_form(
        ticket_id="42", technician_user_id="3", kind="onsite", date="2026-12-01", start_time="11:00",
        duration_minutes="60", location="Reception", status="scheduled", notify_customer="1")))
    await env.routes.update_appointment(5, moved)
    assert env.sent == [("updated", 5)]
    notes_only = SimpleNamespace(form=AsyncMock(return_value=_form(
        ticket_id="42", technician_user_id="3", kind="onsite", date="2026-12-01", start_time="09:00",
        duration_minutes="60", location="Reception", notes="Bring a ladder", status="scheduled",
        notify_customer="1")))
    await env.routes.update_appointment(5, notes_only)
    assert env.sent == [("updated", 5)]


@pytest.mark.asyncio
async def test_staff_cancel_sends_cancellation_when_ticked(env):
    request = SimpleNamespace(form=AsyncMock(return_value=_form(status="cancelled", notify_customer="1")))
    await env.routes.appointment_status(5, request)
    assert env.sent == [("cancelled", 5)]
    request = SimpleNamespace(form=AsyncMock(return_value=_form(status="completed", notify_customer="1")))
    await env.routes.appointment_status(5, request)
    assert env.sent == [("cancelled", 5)]


@pytest.mark.asyncio
async def test_move_api_sends_update_when_asked(env):
    payload = env.routes.AppointmentMoveIn(technician_user_id=3, date="2026-12-01", start_time="13:00",
                                           notify_customer=True)
    await env.routes.api_move(5, payload, SimpleNamespace(), user={"id": 1})
    assert env.sent == [("updated", 5)]
    quiet = env.routes.AppointmentMoveIn(technician_user_id=3, date="2026-12-01", start_time="14:00")
    await env.routes.api_move(5, quiet, SimpleNamespace(), user={"id": 1})
    assert env.sent == [("updated", 5)]


def test_editor_state_defaults_ticked_for_customer_bookings():
    staff = scheduling.editor_state(_appointment(), SETTINGS)
    assert staff["notify_customer_available"] is True and staff["notify_customer_default"] is False
    assert staff["requester_name"] == "Jo Bloggs"
    customer = scheduling.editor_state(_appointment(booking_source="customer"), SETTINGS)
    assert customer["notify_customer_default"] is True


def test_no_option_without_requester_email_or_with_emails_off():
    assert scheduling.editor_state(_appointment(requester_email=None), SETTINGS)["notify_customer_available"] is False
    off = scheduling.Settings(timezone="UTC", booking_emails=False)
    assert scheduling.editor_state(_appointment(), off)["notify_customer_available"] is False
    new = scheduling.editor_state(None, SETTINGS, ticket_id=42,
                                  requester={"first_name": "Jo", "email": "jo@customer.example"})
    assert new["notify_customer_available"] is True and new["requester_name"] == "Jo"


def test_editor_shows_checkbox_only_when_available():
    from jinja2 import Environment, FileSystemLoader

    env = Environment(loader=FileSystemLoader("app/templates"))
    env.globals.update(static_url=lambda path: path, csrf_token=lambda: "t")
    template = env.get_template("scheduling/_appointment_editor.html")
    base = {"settings": SETTINGS, "technicians": [], "kinds": {"onsite": "Onsite visit"}, "durations": [60],
            "statuses": scheduling.STATUSES, "sync_labels": scheduling.SYNC_LABELS, "close_href": "/admin/schedule",
            "errors": {}, "day": datetime(2026, 12, 1).date(), "request": SimpleNamespace(state=SimpleNamespace(csrf_token="t"))}
    shown = template.render(editing=scheduling.editor_state(_appointment(booking_source="customer"), SETTINGS), **base)
    assert 'name="notify_customer"' in shown and "Send confirmation to Jo Bloggs" in shown
    assert "Emails the time and a calendar entry." in shown
    assert 'form="sch-cancel-form"' in shown
    hidden = template.render(editing=scheduling.editor_state(_appointment(requester_email=None), SETTINGS), **base)
    assert 'name="notify_customer"' not in hidden


def test_board_blocks_carry_notification_data():
    day = datetime(2026, 12, 1).date()
    board = scheduling.board(day, [{"id": 3, "first_name": "Sam"}], [_appointment(booking_source="customer")],
                             SETTINGS, [])
    block = board["rows"][0]["items"][0]
    assert block["notify_customer_available"] is True and block["requester_name"] == "Jo Bloggs"
    assert block["booking_source"] == "customer"


@pytest.mark.asyncio
async def test_appointment_query_joins_requester(monkeypatch):
    captured = []

    async def capture(sql, params=None):
        captured.append((sql, tuple(params or ())))
        return None

    monkeypatch.setattr(repo.db, "fetch_one", capture)
    await repo.get(5)
    sql, params = captured[0]
    assert "requester_email" in sql and sql.count("%s") == len(params)


@pytest.mark.asyncio
async def test_ticket_card_offers_confirmation_to_the_requester(monkeypatch):
    from app.features.scheduling import routes
    from app.repositories import tickets as tickets_repo
    from app.repositories import users as user_repo

    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=SETTINGS))
    monkeypatch.setattr(repo, "list_for_ticket", AsyncMock(return_value=[]))
    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 42, "requester_id": 11}))
    monkeypatch.setattr(user_repo, "get_user_by_id", AsyncMock(return_value={"id": 11, "first_name": "Jo",
                                                                            "email": "jo@customer.example"}))
    monkeypatch.setattr(routes, "_technicians", AsyncMock(return_value=[]))
    context = await routes.ticket_appointments_context(42)
    assert context["ticket"]["requester_name"] == "Jo" and context["ticket"]["notify_available"] is True
