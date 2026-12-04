"""The public booking page: customers book a time with their ticket's technician from the ticket's link."""

from __future__ import annotations

import html
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.database import db
from app.repositories import appointments as repo
from app.repositories import companies as company_repo
from app.repositories import staff as staff_repo
from app.repositories import users as user_repo
from app.services import booking_emails, booking_links, booking_slots, customer_booking, scheduling

SETTINGS = scheduling.Settings(timezone="UTC", booking_mode="native", booking_min_notice_minutes=0)
NOW = datetime(2026, 12, 7, 0, 0)
DAY = date(2026, 12, 7)
TOKEN = "tok-" + "x" * 40
PHONE = "0400 111 222"
ADDRESS = "1 Main St, Springfield"
KINDS = [
    {"id": 1, "kind_key": "phone", "label": "Phone call", "tone": "success", "customer_bookable": True,
     "duration_options": [15, 30, 60], "default_duration_minutes": 15, "requires_phone": True,
     "requires_address": False, "is_archived": False},
    {"id": 2, "kind_key": "onsite", "label": "Onsite visit", "tone": "warning", "customer_bookable": True,
     "duration_options": [60, 120], "default_duration_minutes": 60, "requires_phone": False,
     "requires_address": True, "is_archived": False},
]


def T(hour, minute=0):
    return datetime(2026, 12, 7, hour, minute)


class World:
    def __init__(self, monkeypatch):
        self.ticket = {"id": 7, "ticket_number": "1234", "subject": "Printer offline in reception", "status": "open",
                       "company_id": 1, "requester_id": 11, "assigned_user_id": 3}
        self.users = {3: {"id": 3, "first_name": "Alex", "last_name": "Smith", "email": "alex@msp.example"},
                      11: {"id": 11, "first_name": "Jo", "email": "jo@customer.example", "mobile_phone": PHONE}}
        self.company = {"id": 1, "name": "Acme", "address": ADDRESS}
        self.appointments: list[dict] = []
        self.busy = [(T(10), T(10, 30))]
        self.saved: list[tuple[dict, int | None]] = []
        self.phone_updates: list[tuple[int, str]] = []
        self.staff: dict[int, dict] = {}
        self.staff_phone_updates: list[tuple[int, str]] = []
        self.emails: list[tuple[str, int]] = []
        monkeypatch.setattr(booking_links, "resolve", self.resolve)
        monkeypatch.setattr(user_repo, "get_user_by_id", self.get_user)
        monkeypatch.setattr(user_repo, "update_user", self.update_user)
        monkeypatch.setattr(staff_repo, "get_staff_by_id", AsyncMock(side_effect=lambda _id: self.staff.get(int(_id))))
        monkeypatch.setattr(staff_repo, "update_mobile_phone", AsyncMock(
            side_effect=lambda staff_id, phone: self.staff_phone_updates.append((staff_id, phone))))
        monkeypatch.setattr(company_repo, "get_company_by_id", AsyncMock(side_effect=lambda _id: self.company))
        monkeypatch.setattr(scheduling, "customer_kinds", AsyncMock(return_value=KINDS))
        monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=SETTINGS))
        self.refresh = AsyncMock()
        monkeypatch.setattr(scheduling, "refresh_technician_busy", self.refresh)
        monkeypatch.setattr(customer_booking, "_PAGE_REFRESHED", {})
        monkeypatch.setattr(scheduling, "save", self.save)
        monkeypatch.setattr(repo, "list_for_ticket", AsyncMock(side_effect=lambda _id: list(self.appointments)))
        monkeypatch.setattr(repo, "list_between", AsyncMock(side_effect=self.list_between))
        monkeypatch.setattr(repo, "list_busy_between", AsyncMock(side_effect=lambda start, end, **k: [
            {"starts_at": s, "ends_at": e} for s, e in self.busy if s < end and e > start]))
        monkeypatch.setattr(repo, "list_overlapping", AsyncMock(side_effect=self.overlapping))
        monkeypatch.setattr(booking_slots, "open_intervals", AsyncMock(return_value=[(T(9), T(17))]))
        monkeypatch.setattr(customer_booking, "_utcnow", lambda: NOW)
        monkeypatch.setattr(customer_booking, "_audit", AsyncMock())
        monkeypatch.setattr(booking_emails, "send", self.send_email)

    async def send_email(self, action, appointment, *, settings):
        self.emails.append((action, appointment["id"]))
        return True

    async def resolve(self, token):
        return dict(self.ticket) if token == TOKEN and self.ticket["status"] == "open" else None

    async def get_user(self, user_id):
        return self.users.get(int(user_id))

    async def update_user(self, user_id, **fields):
        self.phone_updates.append((user_id, fields.get("mobile_phone")))
        return self.users[user_id]

    async def list_between(self, start, end, *, technician_user_id=None, include_cancelled=False):
        return [a for a in self.appointments if a["starts_at"] < end and a["ends_at"] > start
                and (include_cancelled or a["status"] != "cancelled")]

    async def overlapping(self, technician_user_id, start, end, exclude_id):
        return [a for a in self.appointments if a["status"] == "scheduled" and a["starts_at"] < end
                and a["ends_at"] > start and a["id"] != exclude_id]

    async def save(self, values, *, appointment_id, user, settings):
        self.saved.append((values, appointment_id))
        record = {**values, "id": appointment_id or 100 + len(self.appointments),
                  "technician_first_name": "Alex", "technician_last_name": "Smith"}
        self.appointments = [a for a in self.appointments if a["id"] != record["id"]] + [record]
        return record


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


@pytest.fixture
def client(world):
    from app.features.scheduling import booking_routes

    app = FastAPI()
    app.include_router(booking_routes.router)
    return TestClient(app)


def _post(client, **fields):
    page = client.get(f"/public/book/{TOKEN}")
    nonce = page.text.split('name="form_nonce" value="')[1].split('"')[0]
    data = {"form_nonce": nonce, "technician_user_id": "3", "kind": "phone", "duration": "15",
            "start": "2026-12-07T09:00:00Z", **fields}
    return client.post(f"/public/book/{TOKEN}", data=data)


def test_page_renders_kinds_and_no_contact_details(client, world):
    response = client.get(f"/public/book/{TOKEN}")
    assert response.status_code == 200
    text = response.text
    assert "Book time with Alex Smith" in text and "Ticket #1234" in text and "Printer offline in reception" in text
    assert "Phone call" in text and "Onsite visit" in text
    for secret in (PHONE, "0400", ADDRESS, "Main St", "jo@customer.example", "alex@msp.example"):
        assert secret not in text
    assert 'name="phone"' not in text and 'name="address"' not in text
    assert 'name="robots" content="noindex' in text


def test_page_preselects_the_default_kind(client, world, monkeypatch):
    kinds = [dict(KINDS[0], is_default=False), dict(KINDS[1], is_default=True)]
    monkeypatch.setattr(scheduling, "customer_kinds", AsyncMock(return_value=kinds))
    text = client.get(f"/public/book/{TOKEN}").text
    assert 'value="onsite" checked' in text and 'value="phone" checked' not in text
    assert 'value="60" checked' in text


def test_page_falls_back_to_first_kind_when_default_is_not_bookable(client, world):
    text = client.get(f"/public/book/{TOKEN}").text
    assert 'value="phone" checked' in text


def test_days_without_free_times_are_hidden(client, world, monkeypatch):
    async def only_wednesday(start, end, settings):
        wednesday = datetime(2026, 12, 9, 9)
        return [(wednesday, wednesday + timedelta(hours=2))] if start <= wednesday < end else []

    monkeypatch.setattr(booking_slots, "open_intervals", only_wednesday)
    data = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "15",
                                                             "from": "2026-12-07"}).json()
    assert [day["date"] for day in data["days"]] == ["2026-12-09"]
    text = client.get(f"/public/book/{TOKEN}").text
    assert 'data-pb-day="2026-12-09"' in text and 'data-pb-day="2026-12-07"' not in text
    assert 'name="day" value="2026-12-09"' in text and "09:00" in text


def test_month_without_free_times_offers_next_month(client, world, monkeypatch):
    monkeypatch.setattr(booking_slots, "open_intervals", AsyncMock(return_value=[]))
    text = client.get(f"/public/book/{TOKEN}").text
    assert "data-pb-day=" not in text
    assert "No free times in December" in text and "month=2027-01" in text


async def _weekdays(start, end, settings):
    """Open 9-17 on every weekday between ``start`` and ``end``."""

    result, day = [], start.date()
    while datetime.combine(day, datetime.min.time()) < end:
        if day.weekday() < 5:
            result.append((datetime.combine(day, datetime.min.time()) + timedelta(hours=9),
                           datetime.combine(day, datetime.min.time()) + timedelta(hours=17)))
        day += timedelta(days=1)
    return result


def test_choosing_a_later_day_keeps_earlier_days_bookable(client, world, monkeypatch):
    # Regression: choosing 10 Dec showed only the 7 days from 10 Dec, so 7-9 Dec could not be chosen again.
    monkeypatch.setattr(booking_slots, "open_intervals", _weekdays)
    text = client.get(f"/public/book/{TOKEN}", params={"kind": "phone", "duration": "15", "day": "2026-12-10"}).text
    for earlier in ("2026-12-07", "2026-12-08", "2026-12-09"):
        assert f'data-pb-day="{earlier}"' in text
    assert 'name="day" value="2026-12-10"' in text
    assert 'data-pb-day="2026-12-10" aria-label="Thursday 10 December 2026, free times" aria-current="date"' in text
    assert 'data-pb-day="2026-12-31"' in text and 'data-pb-day="2026-12-12"' not in text
    assert "<strong>Thu</strong> 10th" in text and "9:00am" in text and "09:00" in text


def test_month_json_lists_the_whole_month(client, world, monkeypatch):
    monkeypatch.setattr(booking_slots, "open_intervals", _weekdays)
    data = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "15",
                                                             "month": "2026-12", "day": "2026-12-22"}).json()
    view = data["calendar"]
    assert view["month"] == "2026-12" and view["day"] == "2026-12-22"
    assert view["prev_month"] is None and view["next_month"] == "2027-01"
    assert data["days"][0]["date"] == "2026-12-07" and data["days"][-1]["date"] == "2026-12-31"
    cells = [cell for week in view["weeks"] for cell in week if cell]
    assert len(cells) == 31 and not next(c for c in cells if c["date"] == "2026-12-04")["available"]
    assert view["weeks"][0][0] is None  # 1 Dec 2026 is a Tuesday; weeks start on Sunday
    assert data["days"][0]["starts"][0]["label_12"] == "9:00am"
    assert data["days"][0]["heading"] == "Mon 7th"


def test_month_outside_the_booking_window_is_kept_inside_it(client, world, monkeypatch):
    monkeypatch.setattr(booking_slots, "open_intervals", _weekdays)
    early = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "month": "2020-01"}).json()
    assert early["calendar"]["month"] == "2026-12"
    late = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "month": "2030-01"}).json()
    assert late["calendar"]["month"] == "2027-01" and late["calendar"]["next_month"] is None
    assert all(day["date"] <= "2027-01-06" for day in late["days"])
    assert client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "month": "bad"}).status_code == 422


def test_slots_json_has_no_contact_details(client, world):
    response = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "15", "from": "2026-12-07",
                                                                 "days": "1"})
    body = response.text
    assert response.status_code == 200 and PHONE not in body and ADDRESS not in body
    data = response.json()
    assert data["timezone"] == "UTC"
    labels = [s["label"] for s in data["days"][0]["starts"]]
    assert "09:45" in labels and "10:00" not in labels and "10:30" in labels


def test_slots_json_respects_duration(client, world):
    data = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "60", "from": "2026-12-07",
                                                             "days": "1"}).json()
    labels = [s["label"] for s in data["days"][0]["starts"]]
    assert "09:00" in labels and "09:30" not in labels


def test_slots_reject_a_length_the_kind_does_not_offer(client, world):
    data = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "45", "from": "2026-12-07",
                                                             "days": "1"}).json()
    assert data["duration"] == 15


def test_phone_used_silently_when_held(client, world):
    response = _post(client)
    assert response.status_code == 200, response.text
    values, appointment_id = world.saved[0]
    assert appointment_id is None
    assert values["booking_source"] == "customer" and values["contact_phone"] == PHONE
    assert values["kind"] == "phone" and values["technician_user_id"] == 3 and values["ticket_id"] == 7
    assert values["starts_at"] == T(9) and values["ends_at"] == T(9, 15)
    assert PHONE not in response.text and "You're booked" in response.text
    assert world.phone_updates == []


def test_phone_required_when_none_held(client, world):
    world.users[11]["mobile_phone"] = ""
    page = client.get(f"/public/book/{TOKEN}", params={"kind": "phone"})
    assert 'name="phone"' in page.text
    response = _post(client)
    assert response.status_code == 400 and "What number should we call?" in response.text
    assert world.saved == []
    response = _post(client, phone="07 3000 1234")
    assert response.status_code == 200
    assert world.saved[0][0]["contact_phone"] == "07 3000 1234"
    assert world.phone_updates == [(11, "07 3000 1234")]


def test_page_rereads_calendars_before_listing_times_throttled(client, world):
    client.get(f"/public/book/{TOKEN}")
    assert world.refresh.await_count == 1
    call = world.refresh.await_args
    assert call.args == (3,) and call.kwargs["timeout"] == customer_booking.PAGE_REFRESH_TIMEOUT_SECONDS
    assert call.kwargs["start"] < NOW < call.kwargs["end"]
    client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "15"})
    client.get(f"/public/book/{TOKEN}")
    assert world.refresh.await_count == 1


def test_slots_reread_calendars_once_the_interval_passes(client, world, monkeypatch):
    client.get(f"/public/book/{TOKEN}")
    monkeypatch.setitem(customer_booking._PAGE_REFRESHED, 3,
                        customer_booking._PAGE_REFRESHED[3] - customer_booking.PAGE_REFRESH_INTERVAL_SECONDS - 1)
    client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "15"})
    assert world.refresh.await_count == 2


def test_refused_booking_keeps_the_chosen_day_and_time(client, world, monkeypatch):
    async def every_day(start, end, settings):
        days = [start.date() + timedelta(days=n) for n in range((end - start).days + 2)]
        return [(datetime.combine(day, datetime.min.time()) + timedelta(hours=9),
                 datetime.combine(day, datetime.min.time()) + timedelta(hours=17)) for day in days]

    monkeypatch.setattr(booking_slots, "open_intervals", every_day)
    world.users[11]["mobile_phone"] = ""
    response = _post(client, start="2026-12-09T09:30:00Z", notes="Side door", day="2026-12-07")
    assert response.status_code == 400 and "What number should we call?" in response.text
    assert 'name="day" value="2026-12-09"' in response.text
    assert 'value="2026-12-09T09:30:00Z" checked' in response.text
    assert "Side door" in response.text


def test_phone_saved_on_staff_requester_without_portal_login(client, world):
    world.ticket.update(requester_id=None, requester_staff_id=21)
    world.staff[21] = {"id": 21, "first_name": "Jo", "mobile_phone": ""}
    response = _post(client)
    assert response.status_code == 400 and "What number should we call?" in response.text
    response = _post(client, phone="07 3000 1234")
    assert response.status_code == 200
    assert world.saved[0][0]["contact_phone"] == "07 3000 1234"
    assert world.staff_phone_updates == [(21, "07 3000 1234")] and world.phone_updates == []


def test_staff_requester_phone_counts_as_held(client, world):
    world.ticket.update(requester_id=None, requester_staff_id=21)
    world.staff[21] = {"id": 21, "first_name": "Jo", "mobile_phone": PHONE}
    page = client.get(f"/public/book/{TOKEN}", params={"kind": "phone"})
    assert 'name="phone"' not in page.text and PHONE not in page.text
    assert _post(client).status_code == 200
    assert world.saved[0][0]["contact_phone"] == PHONE and world.staff_phone_updates == []


def test_ticket_note_shows_the_number_to_call():
    note = scheduling._note("booked", {"kind": "phone", "starts_at": T(9), "ends_at": T(9, 15),
                                       "contact_phone": "07 3000 <1234>"}, "Alex Smith", SETTINGS.zone)
    assert "<strong>Call:</strong> 07 3000 &lt;1234&gt;" in note
    cancelled = scheduling._note("cancelled", {"kind": "phone", "starts_at": T(9), "ends_at": T(9, 15),
                                               "contact_phone": "07 3000 1234"}, "Alex Smith", SETTINGS.zone)
    assert "Call:" not in cancelled


def test_company_address_used_silently(client, world):
    response = _post(client, kind="onsite", duration="60", start="2026-12-07T11:00:00Z")
    assert response.status_code == 200
    assert world.saved[0][0]["location"] == ADDRESS
    assert ADDRESS not in response.text


def test_address_required_when_company_has_none(client, world):
    world.company["address"] = ""
    response = _post(client, kind="onsite", duration="60", start="2026-12-07T11:00:00Z")
    assert response.status_code == 400 and "Where should we visit?" in response.text
    response = _post(client, kind="onsite", duration="60", start="2026-12-07T11:00:00Z", address="9 Side Rd")
    assert response.status_code == 200 and world.saved[0][0]["location"] == "9 Side Rd"


def test_notes_are_kept(client, world):
    _post(client, notes="Please call my mobile 0411 000 000 instead")
    assert world.saved[0][0]["notes"] == "Please call my mobile 0411 000 000 instead"


def test_start_off_the_grid_or_busy_is_refused(client, world):
    assert _post(client, start="2026-12-07T09:05:00Z").status_code == 409
    assert _post(client, start="2026-12-07T10:00:00Z").status_code == 409
    assert world.saved == []


def test_taken_slot_rejected(client, world):
    world.appointments.append({"id": 50, "status": "scheduled", "starts_at": T(9), "ends_at": T(9, 30),
                               "booking_source": "staff", "kind": "onsite", "ticket_id": 99})
    response = _post(client)
    assert response.status_code == 409 and "That time was just taken" in response.text
    assert world.saved == []


def test_double_submit_creates_one_booking(client, world):
    page = client.get(f"/public/book/{TOKEN}")
    nonce = page.text.split('name="form_nonce" value="')[1].split('"')[0]
    data = {"form_nonce": nonce, "technician_user_id": "3", "kind": "phone", "duration": "15",
            "start": "2026-12-07T09:00:00Z"}
    assert client.post(f"/public/book/{TOKEN}", data=data).status_code == 200
    second = client.post(f"/public/book/{TOKEN}", data=data)
    assert second.status_code == 200 and "You're booked" in second.text
    assert len(world.saved) == 1


def test_reassigned_ticket_asks_to_pick_again(client, world):
    world.users[9] = {"id": 9, "first_name": "Kim", "last_name": "Ng"}
    page = client.get(f"/public/book/{TOKEN}")
    nonce = page.text.split('name="form_nonce" value="')[1].split('"')[0]
    world.ticket["assigned_user_id"] = 9
    response = client.post(f"/public/book/{TOKEN}", data={"form_nonce": nonce, "technician_user_id": "3",
                                                          "kind": "phone", "duration": "15",
                                                          "start": "2026-12-07T09:00:00Z"})
    assert response.status_code == 409 and "Kim Ng" in response.text and world.saved == []


def test_unknown_token_404(client, world):
    response = client.get("/public/book/nope")
    assert response.status_code == 404 and "This booking link isn't available" in html.unescape(response.text)


def test_closed_ticket_link_404(client, world):
    world.ticket["status"] = "closed"
    assert client.get(f"/public/book/{TOKEN}").status_code == 404


def test_unassigned_ticket_explains(client, world):
    world.ticket["assigned_user_id"] = None
    response = client.get(f"/public/book/{TOKEN}")
    assert response.status_code == 200 and "No technician is assigned yet" in response.text
    assert 'name="form_nonce"' not in response.text


def test_bad_form_nonce_rejected(client, world):
    response = client.post(f"/public/book/{TOKEN}", data={"form_nonce": "forged", "technician_user_id": "3",
                                                          "kind": "phone", "duration": "15",
                                                          "start": "2026-12-07T09:00:00Z"})
    assert response.status_code == 400 and world.saved == []


def test_form_nonce_bound_to_token_and_expires():
    nonce = customer_booking.form_nonce(TOKEN, NOW)
    assert customer_booking.check_form_nonce(TOKEN, nonce, now=NOW)
    assert not customer_booking.check_form_nonce("other", nonce, now=NOW)
    assert not customer_booking.check_form_nonce(TOKEN, nonce, now=datetime(2026, 12, 7, 2, 1))


def test_booking_page_without_javascript_shows_times(client, world):
    page = client.get(f"/public/book/{TOKEN}", params={"kind": "phone", "duration": "15", "day": "2026-12-07"})
    assert 'value="2026-12-07T09:00:00Z"' in page.text
    assert 'value="2026-12-07T10:00:00Z"' not in page.text


def test_appointment_columns_bind_every_value(monkeypatch):
    calls = []

    async def capture(sql, params=None):
        calls.append((sql, tuple(params or ())))
        return 1

    monkeypatch.setattr(db, "execute", capture)
    monkeypatch.setattr(db, "execute_returning_lastrowid", capture)
    values = {"ticket_id": 7, "company_id": 1, "technician_user_id": 3, "kind": "phone", "starts_at": T(9),
              "ends_at": T(9, 15), "location": None, "notes": None, "status": "scheduled",
              "booking_source": "customer", "contact_phone": PHONE}
    asyncio_run = __import__("asyncio").run
    asyncio_run(repo.create(values, user_id=None, sync_status="off"))
    asyncio_run(repo.update(100, {**values, "contact_phone": None}, sync_status="off"))
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
    assert "customer" in calls[0][1] and PHONE in calls[0][1]
    assert "COALESCE" in calls[1][0]


def test_migration_runs_on_sqlite():
    connection = sqlite3.connect(":memory:")
    for table in ("tickets", "companies", "users"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for name in ("582_technician_scheduling.sql", "616_appointment_booking_source.sql"):
        text = Path("migrations", name).read_text(encoding="utf-8")
        for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(text)):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))
    connection.execute("INSERT INTO appointments (ticket_id, technician_user_id, kind, starts_at, ends_at) "
                       "VALUES (1, 1, 'phone', '2026-01-01', '2026-01-01')")
    assert connection.execute("SELECT booking_source, contact_phone FROM appointments").fetchone() == ("staff", None)


@pytest.mark.asyncio
async def test_booking_saves_through_scheduling_and_fires_event(monkeypatch):
    from app.repositories import tickets as tickets_repo
    from app.services import automations as automations_service
    from app.services import tickets as tickets_service

    created = {}

    async def create(values, *, user_id, sync_status):
        created.update(values, user_id=user_id)
        return 100

    monkeypatch.setattr(repo, "create", create)
    monkeypatch.setattr(repo, "get", AsyncMock(return_value={
        "id": 100, "ticket_id": 7, "kind": "phone", "starts_at": T(9), "ends_at": T(9, 15), "status": "scheduled",
        "booking_source": "customer", "technician_first_name": "Alex"}))
    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 7, "company_id": 1}))
    monkeypatch.setattr(tickets_repo, "create_reply", AsyncMock())
    monkeypatch.setattr(tickets_service, "broadcast_ticket_event", AsyncMock())
    monkeypatch.setattr(tickets_service, "_enrich_ticket_context", AsyncMock(return_value={"id": 7}))
    handle = AsyncMock()
    monkeypatch.setattr(automations_service, "handle_event", handle)
    values = {"ticket_id": 7, "technician_user_id": 3, "kind": "phone", "starts_at": T(9), "ends_at": T(9, 15),
              "location": None, "notes": None, "status": "scheduled", "booking_source": "customer",
              "contact_phone": PHONE}
    await scheduling.save(values, appointment_id=None, user=None, settings=SETTINGS)
    assert created["booking_source"] == "customer" and created["user_id"] is None
    assert handle.await_args.args[0] == "appointments.scheduled"


def test_csrf_exempts_public_booking():
    from app.security.csrf import DEFAULT_EXEMPT_PREFIXES

    assert "/public/book/" in DEFAULT_EXEMPT_PREFIXES


def test_router_registered_in_pack():
    from app.features.scheduling import PACK, booking_routes

    assert booking_routes.router in PACK.routers


def test_public_booking_rate_limits_registered():
    import app.main as main

    configs = [(path, method, prefix) for path, method, _limiter, _key, prefix in main.endpoint_limiter._path_configs]
    # each method twice: once per address, once per booking link
    assert configs.count(("/public/book/", "POST", True)) == 2 and configs.count(("/public/book/", "GET", True)) == 2


def _book(client, world, **fields):
    response = _post(client, **fields)
    assert response.status_code == 200, response.text
    return world.appointments[-1]


def _nonce(client):
    page = client.get(f"/public/book/{TOKEN}")
    return page.text.split('name="form_nonce" value="')[1].split('"')[0]


def test_existing_booking_shows_move_and_cancel(client, world):
    _book(client, world)
    page = client.get(f"/public/book/{TOKEN}")
    assert "Current booking" in page.text
    footer = page.text.split('<footer class="pb-card__footer pb-checkout"')[1].split("</footer>")[0]
    assert "Your new time" in footer and 'data-pb-summary="time"' in footer and "Move booking" in footer
    assert f'action="/public/book/{TOKEN}/reschedule"' in page.text
    assert f'action="/public/book/{TOKEN}/cancel"' in page.text
    assert "Cancel this booking?" in page.text


def test_reschedule_moves_the_same_appointment(client, world):
    booked = _book(client, world)
    response = client.post(f"/public/book/{TOKEN}/reschedule", data={
        "form_nonce": _nonce(client), "technician_user_id": "3", "kind": "phone", "duration": "30",
        "start": "2026-12-07T11:00:00Z"})
    assert response.status_code == 200, response.text
    values, appointment_id = world.saved[-1]
    assert appointment_id == booked["id"] and values["starts_at"] == T(11) and values["ends_at"] == T(11, 30)
    assert values["booking_source"] == "customer"
    # its old time is free again
    data = client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone", "duration": "15",
                                                             "from": "2026-12-07", "days": "1"}).json()
    assert "09:00" in [s["label"] for s in data["days"][0]["starts"]]


def test_book_with_a_different_time_reschedules(client, world):
    booked = _book(client, world)
    response = client.post(f"/public/book/{TOKEN}", data={
        "form_nonce": _nonce(client), "technician_user_id": "3", "kind": "phone", "duration": "15",
        "start": "2026-12-07T12:00:00Z"})
    assert response.status_code == 200
    assert world.saved[-1][1] == booked["id"] and len([a for a in world.appointments if a["status"] == "scheduled"]) == 1


def test_cancel_then_book_again(client, world, monkeypatch):
    booked = _book(client, world)
    cancelled = []

    async def set_status(appointment_id, status_value, *, user, settings):
        cancelled.append((appointment_id, status_value, user))
        for item in world.appointments:
            if item["id"] == appointment_id:
                item["status"] = status_value
        return next(item for item in world.appointments if item["id"] == appointment_id)

    monkeypatch.setattr(scheduling, "set_status", set_status)
    response = client.post(f"/public/book/{TOKEN}/cancel", data={"form_nonce": _nonce(client)})
    assert response.status_code == 200 and "Your booking is cancelled" in response.text
    assert cancelled == [(booked["id"], "cancelled", None)]
    page = client.get(f"/public/book/{TOKEN}")
    assert "Confirm booking" in page.text


def test_staff_appointment_cannot_be_moved_or_cancelled(client, world, monkeypatch):
    world.appointments.append({"id": 60, "status": "scheduled", "starts_at": T(14), "ends_at": T(15),
                               "booking_source": "staff", "kind": "onsite", "ticket_id": 7,
                               "technician_first_name": "Alex", "technician_last_name": "Smith"})
    set_status = AsyncMock()
    monkeypatch.setattr(scheduling, "set_status", set_status)
    page = client.get(f"/public/book/{TOKEN}")
    assert "Also booked for this ticket" in page.text
    response = client.post(f"/public/book/{TOKEN}/cancel", data={"form_nonce": _nonce(client)})
    assert response.status_code == 404
    response = client.post(f"/public/book/{TOKEN}/reschedule", data={
        "form_nonce": _nonce(client), "technician_user_id": "3", "kind": "phone", "duration": "15",
        "start": "2026-12-07T11:00:00Z"})
    assert response.status_code == 404
    set_status.assert_not_awaited()
    assert world.saved == []


def test_cancel_needs_a_valid_nonce(client, world, monkeypatch):
    _book(client, world)
    set_status = AsyncMock()
    monkeypatch.setattr(scheduling, "set_status", set_status)
    assert client.post(f"/public/book/{TOKEN}/cancel", data={"form_nonce": "x"}).status_code == 400
    set_status.assert_not_awaited()


def _cancel_status(world):
    async def set_status(appointment_id, status_value, *, user, settings):
        for item in world.appointments:
            if item["id"] == appointment_id:
                item["status"] = status_value
        return next(item for item in world.appointments if item["id"] == appointment_id)

    return set_status


def test_customer_actions_email_the_requester(client, world, monkeypatch):
    booked = _book(client, world)
    assert world.emails == [("confirmed", booked["id"])]
    _post(client, start="2026-12-07T09:00:00Z")  # the same booking again: no second email
    assert world.emails == [("confirmed", booked["id"])]
    client.post(f"/public/book/{TOKEN}/reschedule", data={
        "form_nonce": _nonce(client), "technician_user_id": "3", "kind": "phone", "duration": "15",
        "start": "2026-12-07T11:00:00Z"})
    assert world.emails[-1] == ("updated", booked["id"])
    monkeypatch.setattr(scheduling, "set_status", _cancel_status(world))
    client.post(f"/public/book/{TOKEN}/cancel", data={"form_nonce": _nonce(client)})
    assert world.emails[-1] == ("cancelled", booked["id"])


def test_email_failure_keeps_the_booking(client, world, monkeypatch):
    monkeypatch.setattr(booking_emails, "send", AsyncMock(side_effect=RuntimeError("boom")))
    response = _post(client)
    assert response.status_code == 200 and "You're booked" in html.unescape(response.text)


def test_calendar_file_for_the_customer_booking(client, world, monkeypatch):
    assert client.get(f"/public/book/{TOKEN}/appointment.ics").status_code == 404
    booked = _book(client, world)
    page = client.get(f"/public/book/{TOKEN}")
    assert f'href="/public/book/{TOKEN}/appointment.ics"' in page.text
    response = client.get(f"/public/book/{TOKEN}/appointment.ics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/calendar")
    assert response.headers["cache-control"] == "no-store"
    body = response.text
    assert f"UID:appointment-{booked['id']}@" in body and "DTSTART:20261207T090000Z" in body
    assert PHONE not in body and ADDRESS not in body  # held contact details never leave through the link
    assert "METHOD:PUBLISH" in body and "ATTENDEE" not in body and "jo@customer.example" not in body
    assert client.get("/public/book/nope/appointment.ics").status_code == 404


async def _slow_world(world, monkeypatch):
    """Let other requests run between checking a time and saving it, as real I/O does."""

    import asyncio

    async def refresh(*args, **kwargs):
        await asyncio.sleep(0)

    plain_save = world.save

    async def save(values, **kwargs):
        await asyncio.sleep(0)
        return await plain_save(values, **kwargs)

    monkeypatch.setattr(scheduling, "refresh_technician_busy", refresh)
    monkeypatch.setattr(scheduling, "save", save)
    monkeypatch.setattr(repo, "list_for_ticket", AsyncMock(side_effect=lambda ticket_id: [
        a for a in world.appointments if int(a.get("ticket_id") or 7) == int(ticket_id)]))


FORM = {"technician_user_id": "3", "kind": "phone", "duration": "15", "start": "2026-12-07T09:00:00Z"}


@pytest.mark.asyncio
async def test_simultaneous_confirms_on_one_ticket_make_one_booking(world, monkeypatch):
    import asyncio

    await _slow_world(world, monkeypatch)
    first = await customer_booking.load(world.ticket, SETTINGS)
    second = await customer_booking.load(world.ticket, SETTINGS)
    await asyncio.gather(customer_booking.book(first, FORM), customer_booking.book(second, FORM))
    assert len([a for a in world.appointments if a["status"] == "scheduled"]) == 1
    assert [action for action, _ in world.emails] == ["confirmed"]


@pytest.mark.asyncio
async def test_two_customers_racing_for_one_slot_get_one_booking(world, monkeypatch):
    import asyncio

    await _slow_world(world, monkeypatch)
    other = {**world.ticket, "id": 8, "ticket_number": "1235"}
    first = await customer_booking.load(world.ticket, SETTINGS)
    second = await customer_booking.load(other, SETTINGS)
    results = await asyncio.gather(customer_booking.book(first, FORM), customer_booking.book(second, FORM),
                                   return_exceptions=True)
    assert len(world.appointments) == 1
    [refused] = [r for r in results if isinstance(r, scheduling.AppointmentError)]
    assert refused.errors == {"conflict": customer_booking.TAKEN_MESSAGE}


def test_booking_page_is_off_in_external_mode(client, world, monkeypatch):
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=scheduling.Settings(
        timezone="UTC", booking_mode="external")))
    assert client.get(f"/public/book/{TOKEN}").status_code == 404
    assert client.get(f"/public/book/{TOKEN}/slots", params={"kind": "phone"}).status_code == 404
    assert client.post(f"/public/book/{TOKEN}", data=FORM).status_code == 404
    assert world.saved == []


def test_a_length_the_kind_does_not_offer_is_refused_not_changed(client, world):
    response = _post(client, duration="45")
    assert response.status_code == 400 and "Choose one of the lengths shown" in response.text
    assert world.saved == []
    assert _post(client, duration="30").status_code == 200 and world.saved[0][0]["ends_at"] == T(9, 30)


def test_confirm_refreshes_busy_time_only_around_the_chosen_time(client, world):
    _post(client)
    call = scheduling.refresh_technician_busy.await_args
    assert call.args == (3,)
    assert call.kwargs["start"] <= T(9) and call.kwargs["end"] >= T(9, 15)
    assert call.kwargs["end"] - call.kwargs["start"] <= timedelta(days=3)


@pytest.mark.asyncio
async def test_read_google_busy_reads_now_and_reports_failure(monkeypatch):
    from app.services import google_calendar

    configured = scheduling.Settings(timezone="UTC", google_client_id="id", google_client_secret="secret")
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=configured))
    sync_user = AsyncMock()
    monkeypatch.setattr(google_calendar, "sync_user", sync_user)
    assert await scheduling.read_google_busy(5, now=NOW) is True
    args, kwargs = sync_user.await_args
    assert args == (5, configured) and kwargs["start"] < NOW < kwargs["end"] and kwargs["now"] == NOW
    sync_user.side_effect = google_calendar.GoogleError("nope")
    assert await scheduling.read_google_busy(5, now=NOW) is False
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=SETTINGS))
    sync_user.reset_mock()
    assert await scheduling.read_google_busy(5, now=NOW) is False and sync_user.await_count == 0


class StatusWorld:
    def __init__(self, monkeypatch, world, *, status="booked", current="open", closed=()):
        from app.repositories import ticket_statuses as status_repo
        from app.repositories import tickets as tickets_repo
        from app.services import tickets as tickets_service

        monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=scheduling.Settings(
            timezone="UTC", booking_mode="native", booking_min_notice_minutes=0, booking_ticket_status=status)))
        monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={**world.ticket, "status": current}))
        self.update = AsyncMock()
        monkeypatch.setattr(tickets_repo, "update_ticket", self.update)
        monkeypatch.setattr(status_repo, "status_exists", AsyncMock(side_effect=lambda slug: slug != "gone"))
        monkeypatch.setattr(booking_links, "is_closed_status", AsyncMock(side_effect=lambda slug: slug in closed))
        self.emit = AsyncMock()
        monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", self.emit)
        monkeypatch.setattr(tickets_service, "broadcast_ticket_event", AsyncMock())


def test_new_booking_sets_the_chosen_ticket_status(client, world, monkeypatch):
    statuses = StatusWorld(monkeypatch, world)
    assert _post(client).status_code == 200
    statuses.update.assert_awaited_once_with(7, status="booked")
    assert statuses.emit.await_args.kwargs["actor_type"] == "requester"


def test_rescheduling_leaves_the_ticket_status_alone(client, world, monkeypatch):
    assert _post(client).status_code == 200
    statuses = StatusWorld(monkeypatch, world)
    assert _post(client, start="2026-12-07T11:00:00Z").status_code == 200
    assert len(world.saved) == 2 and world.saved[1][1] is not None  # moved, not a new booking
    statuses.update.assert_not_awaited()


@pytest.mark.parametrize("status, current, closed", [
    (None, "open", ()),             # no status chosen
    ("booked", "booked", ()),       # already there
    ("gone", "open", ()),           # status since deleted
    ("booked", "open", ("booked",)),  # status now counts as closed
])
def test_ticket_status_left_alone(client, world, monkeypatch, status, current, closed):
    statuses = StatusWorld(monkeypatch, world, status=status, current=current, closed=closed)
    assert _post(client).status_code == 200
    statuses.update.assert_not_awaited()


def test_ticket_status_failure_keeps_the_booking(client, world, monkeypatch):
    statuses = StatusWorld(monkeypatch, world)
    statuses.update.side_effect = RuntimeError("db down")
    response = _post(client)
    assert response.status_code == 200 and "You're booked" in response.text and len(world.saved) == 1


class TechnicianMail:
    def __init__(self, monkeypatch, *, on=True):
        monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=scheduling.Settings(
            timezone="UTC", booking_mode="native", booking_min_notice_minutes=0, booking_notify_technician=on)))
        self.sent: list[dict] = []
        monkeypatch.setattr(booking_emails, "_send_email", self.send_email)
        monkeypatch.setattr(booking_emails, "_portal_url", lambda: "https://portal.example.com")

    async def send_email(self, **kwargs):
        self.sent.append(kwargs)
        return True, None


def _with_technician_email(world):
    original = world.save

    async def save(values, **kwargs):
        return {**await original(values, **kwargs), "technician_email": "alex@msp.example", "ticket_number": "1234"}

    return save


def test_new_booking_emails_the_assigned_technician(client, world, monkeypatch):
    mail = TechnicianMail(monkeypatch)
    monkeypatch.setattr(scheduling, "save", _with_technician_email(world))
    assert _post(client).status_code == 200
    [message] = mail.sent
    assert message["recipients"] == ["alex@msp.example"] and "Jo" in message["text_body"]
    assert "Acme" in message["text_body"] and PHONE in message["text_body"]


def test_technician_email_off_by_default(client, world, monkeypatch):
    mail = TechnicianMail(monkeypatch, on=False)
    monkeypatch.setattr(scheduling, "save", _with_technician_email(world))
    assert _post(client).status_code == 200
    assert mail.sent == []


def test_moving_or_cancelling_does_not_email_the_technician(client, world, monkeypatch):
    monkeypatch.setattr(scheduling, "save", _with_technician_email(world))
    assert _post(client).status_code == 200
    mail = TechnicianMail(monkeypatch)
    assert _post(client, start="2026-12-07T11:00:00Z").status_code == 200
    assert mail.sent == []


def test_technician_email_failure_keeps_the_booking(client, world, monkeypatch):
    TechnicianMail(monkeypatch)
    monkeypatch.setattr(booking_emails, "_send_email", AsyncMock(side_effect=RuntimeError("smtp down")))
    monkeypatch.setattr(scheduling, "save", _with_technician_email(world))
    response = _post(client)
    assert response.status_code == 200 and "You're booked" in response.text and len(world.saved) == 1
