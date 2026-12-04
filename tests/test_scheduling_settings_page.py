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
        "booking_kind_count": 3, "google_redirect_uri": "https://portal.example.com/cb",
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
    assert html.count("<form") == 1 and 'id="sch-settings-form"' in html
    for key in ("working-day", "m365", "google", "booking-system", "booking-follow-up"):
        assert f'data-ae-section="{key}"' in html and f'data-ae-link="{key}"' in html
    for name in ("m365_company_id", "booking_mode", "booking_min_notice_minutes", "booking_horizon_days",
                 "booking_ticket_status", "booking_emails", "booking_notify_technician"):
        assert f'name="{name}"' in html
    assert html.count('form="sch-settings-form"') >= 8
    assert "stf-choice-card" in html and "ce-savebar" in html and "Find a setting" in html


def test_settings_template_posts_with_csrf_and_no_dialog():
    source = Path("app/templates/scheduling/settings.html").read_text(encoding="utf-8")
    assert source.count('method="post"') == source.count('{% include "partials/csrf.html" %}') == 1
    assert "<dialog" not in source and "onclick=" not in source and "strftime" not in source


def test_board_links_to_settings_instead_of_holding_them():
    source = Path("app/templates/scheduling/board.html").read_text(encoding="utf-8")
    assert "/admin/schedule/settings" in source
    for gone in ('id="schedule-settings"', 'id="booking-settings"', "_google_settings.html", "booking-settings\""):
        assert gone not in source
