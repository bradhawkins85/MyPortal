"""The scheduling settings workspace (/admin/schedule/settings) and its single save."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.repositories import appointments as repo
from app.repositories import companies as company_repo
from app.services import scheduling

SETTINGS_FORM = {"m365_company_id": "", "timezone": "Australia/Brisbane", "day_start_hour": "9", "day_end_hour": "17",
                 "default_duration_minutes": "15"}
BOOKING_FORM = {"booking_mode": "native", "booking_min_notice_minutes": "120", "booking_horizon_days": "30",
                "booking_ticket_status": "booked", "booking_emails": "1"}


def _wire(monkeypatch):
    from app.features.scheduling import routes

    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_super_admin_page=AsyncMock(return_value=({"id": 1}, None))))
    monkeypatch.setattr(routes, "_booking_ticket_statuses", AsyncMock(return_value=[
        {"tech_status": "booked", "tech_label": "Booked"}]))
    monkeypatch.setattr(routes.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(repo, "clear_busy_times", AsyncMock())
    monkeypatch.setattr(company_repo, "get_company_by_id", AsyncMock(return_value={"id": 4}))
    saves = {"settings": AsyncMock(), "booking": AsyncMock()}
    monkeypatch.setattr(repo, "save_settings", saves["settings"])
    monkeypatch.setattr(repo, "save_booking_settings", saves["booking"])
    flashed = []
    monkeypatch.setattr(routes, "flash_redirect", lambda url, message, kind: flashed.append((url, message, kind)) or "r")
    return routes, saves, flashed


def test_settings_page_route_registered():
    from app.features.scheduling import PACK

    routes = {(route.path, method) for router in PACK.routers for route in router.routes
              for method in getattr(route, "methods", ())}
    assert ("/admin/schedule/settings", "GET") in routes and ("/admin/schedule/settings", "POST") in routes


@pytest.mark.asyncio
async def test_settings_page_requires_super_admin(monkeypatch):
    from fastapi.responses import RedirectResponse

    from app.features.scheduling import routes

    redirect = RedirectResponse("/login")
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(_require_super_admin_page=AsyncMock(return_value=(None, redirect))))
    assert await routes.settings_page(SimpleNamespace()) is redirect


@pytest.mark.asyncio
async def test_one_save_stores_working_day_and_customer_booking(monkeypatch):
    routes, saves, flashed = _wire(monkeypatch)
    request = SimpleNamespace(form=AsyncMock(return_value={**SETTINGS_FORM, **BOOKING_FORM}))
    await routes.save_settings(request)
    saves["settings"].assert_awaited_once()
    saved_booking = saves["booking"].await_args.args[0]
    assert saved_booking["booking_mode"] == "native" and saved_booking["booking_ticket_status"] == "booked"
    assert flashed == [("/admin/schedule/settings", "Saved. Calendar sync is off.", "success")]


@pytest.mark.asyncio
async def test_invalid_booking_choice_saves_nothing_and_opens_its_section(monkeypatch):
    routes, saves, flashed = _wire(monkeypatch)
    form = {**SETTINGS_FORM, **BOOKING_FORM, "booking_ticket_status": "closed"}
    await routes.save_settings(SimpleNamespace(form=AsyncMock(return_value=form)))
    saves["settings"].assert_not_awaited()
    saves["booking"].assert_not_awaited()
    assert flashed[0][0] == "/admin/schedule/settings#sch-booking-follow-up" and flashed[0][2] == "error"


@pytest.mark.asyncio
async def test_settings_without_booking_fields_leave_booking_alone(monkeypatch):
    routes, saves, flashed = _wire(monkeypatch)
    await routes.save_settings(SimpleNamespace(form=AsyncMock(return_value={**SETTINGS_FORM, "day_end_hour": "8"})))
    assert flashed[0][0] == "/admin/schedule/settings#sch-working-day"
    await routes.save_settings(SimpleNamespace(form=AsyncMock(return_value=SETTINGS_FORM)))
    saves["settings"].assert_awaited_once()
    saves["booking"].assert_not_awaited()


KINDS = [
    {"id": 1, "key": "onsite", "label": "Onsite visit", "tone": "accent", "is_default": True, "is_archived": False,
     "appointment_count": 4, "customer_bookable": False, "duration_options": [], "default_duration_minutes": None,
     "default_labour_type_id": None, "requires_phone": False, "requires_address": False},
    {"id": 2, "key": "phone", "label": "Phone call", "tone": "success", "is_default": False, "is_archived": False,
     "appointment_count": 0, "customer_bookable": True, "duration_options": [15, 30], "default_duration_minutes": 15,
     "default_labour_type_id": None, "requires_phone": True, "requires_address": False},
]


def _render_settings(**overrides):
    import app.main as main_module

    context = {
        "settings": scheduling.Settings(booking_mode="native", m365_company_id=4, google_client_id="id",
                                        google_client_secret="secret"),
        "busy_sync": {"busy_synced_at": "2026-12-04T00:51:49", "busy_sync_error": None},
        "sync_interval_minutes": 10, "companies": [{"id": 4, "name": "Hawkins IT"}],
        "timezones": ["UTC", "Australia/Brisbane"], "durations": scheduling.DURATIONS,
        "booking_modes": scheduling.BOOKING_MODES,
        "booking_ticket_statuses": [{"tech_status": "booked", "tech_label": "Customer replied"}],
        "booking_kind_count": 3, "booking_kinds": KINDS, "tones": scheduling.TONES, "labour_types": [],
        "kind_editing": None, "kind_errors": {}, "google_redirect_uri": "https://portal.example.com/cb",
        "google_summary": {"connected": 1, "needs_reconnect": 0},
        "request": SimpleNamespace(state=SimpleNamespace(csrf_token="t")), "csrf_token": "t",
        "static_url": lambda path: path,
    }
    context.update(overrides)
    template = main_module.templates.env.get_template("scheduling/settings.html")
    return template.blocks["content"](template.new_context(context))


def test_settings_page_is_a_workspace_with_one_shared_form():
    html = "".join(_render_settings())
    assert 'data-ae-workspace' in html and 'data-ae-form="sch-settings-form"' in html
    assert html.count('id="sch-settings-form"') == 1
    for key in ("working-day", "kinds", "m365", "google", "booking-system", "booking-follow-up"):
        assert f'data-ae-section="{key}"' in html and f'data-ae-link="{key}"' in html
    for name in ("m365_company_id", "booking_mode", "booking_min_notice_minutes", "booking_horizon_days",
                 "booking_ticket_status", "booking_emails", "booking_notify_technician"):
        assert f'name="{name}"' in html
    assert html.count('form="sch-settings-form"') >= 8
    assert "stf-choice-card" in html and "ce-savebar" in html and "Find a setting" in html


def test_booking_kinds_are_a_section_of_the_settings_page():
    html = "".join(_render_settings())
    section = html.split('data-ae-section="kinds"')[1].split("</section>")[0]
    assert "Onsite visit" in section and "Phone call" in section and "Default for new bookings" in section
    assert 'action="/admin/schedule/kinds/2/default"' in section
    assert "/admin/schedule/settings?kind=new#sch-kinds" in section
    assert 'href="#sch-kinds"' in html and "/admin/schedule?kinds=1" not in html
    assert 'id="sch-kinds-modal"' not in html
    # The editor is a focused modal on this page, closed until asked for, and outside the shared form.
    settings_form = html.split('id="sch-settings-form"')[1].split("</form>")[0]
    assert 'id="sch-kind-modal"' in html and "sch-kind-modal" not in settings_form.split("aria-controls")[0]
    assert 'data-sch-kind-modal' in html and 'data-sch-open-on-load' not in html
    assert 'data-ae-initial' not in html


def test_settings_page_opens_the_kind_editor_on_its_section():
    html = "".join(_render_settings(kind_editing=KINDS[1]))
    assert 'data-ae-initial="kinds"' in html and "data-sch-open-on-load" in html
    assert 'action="/admin/schedule/kinds/2"' in html and 'value="Phone call"' in html


@pytest.mark.asyncio
async def test_old_board_kind_links_go_to_the_settings_page(monkeypatch):
    from app.features.scheduling import routes

    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_helpdesk_page=AsyncMock(return_value=({"id": 1, "is_super_admin": True}, None))))
    for query, expected in (({"kinds": True}, "/admin/schedule/settings#sch-kinds"),
                            ({"kind": "new"}, "/admin/schedule/settings?kind=new#sch-kinds"),
                            ({"kind": "7"}, "/admin/schedule/settings?kind=7#sch-kinds"),
                            ({"kind": "x'><"}, "/admin/schedule/settings#sch-kinds")):
        params = {"day": None, "appointment": None, "new": False, "ticket_id": None, "technician_id": None,
                  "start": None, "kinds": False, "kind": None, "return_to": None, **query}
        response = await routes.board_page(SimpleNamespace(), **params)
        assert response.status_code == 303 and response.headers["location"] == expected


@pytest.mark.asyncio
async def test_kind_saves_return_to_the_settings_section(monkeypatch):
    routes, _, flashed = _wire(monkeypatch)
    monkeypatch.setattr(routes, "_store_kind", AsyncMock(return_value=5))
    request = SimpleNamespace(form=AsyncMock(return_value={"label": "Workshop", "tone": "warning"}))
    await routes._save_kind(request, None)
    assert flashed[-1][0] == "/admin/schedule/settings#sch-kinds"


@pytest.mark.asyncio
async def test_invalid_kind_reopens_the_editor_on_the_settings_page(monkeypatch):
    routes, _, _ = _wire(monkeypatch)
    rendered = {}

    async def render(request, user, **kwargs):
        rendered.update(kwargs)
        return "page"

    monkeypatch.setattr(routes, "_render_settings", render)
    await routes._save_kind(SimpleNamespace(form=AsyncMock(return_value={"label": "", "tone": "accent"})), None)
    assert rendered["kind_errors"] and rendered["kind_editing"]["id"] is None
    assert rendered["status_code"] == 400


def test_settings_template_posts_with_csrf_and_no_dialog():
    source = Path("app/templates/scheduling/settings.html").read_text(encoding="utf-8")
    assert source.count('method="post"') == source.count('{% include "partials/csrf.html" %}') == 1
    assert "<dialog" not in source and "onclick=" not in source and "strftime" not in source


def test_board_links_to_settings_instead_of_holding_them():
    source = Path("app/templates/scheduling/board.html").read_text(encoding="utf-8")
    assert "/admin/schedule/settings" in source
    for gone in ('id="schedule-settings"', 'id="booking-settings"', "_google_settings.html", "booking-settings\"",
                 "_booking_kinds.html", "scheduling_kinds.js", "?kinds=1", "?kind=new", "Default booking kind",
                 "Manage booking kinds"):
        assert gone not in source
