"""The asset page's Power-on alert section and its API."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from jinja2 import Environment, FileSystemLoader
from starlette.requests import Request
from starlette.responses import Response

from app.features.assets import PACK, power_alert_routes as alert_routes, routes

ROOT = Path(__file__).resolve().parent.parent
READ_ONLY = {"menu_permissions": {"menu.assets": "read"}}
READ_WRITE = {"menu_permissions": {"menu.assets": "write"}}
SAVED = {
    "asset_id": 1, "mode": "once", "min_offline_minutes": 60, "channels": ["email", "sms"],
    "last_triggered_at": datetime(2026, 12, 21, 23, 4), "updated_by_user_id": 8,
    "last_result": {"channels": {"email": {"sent": 2, "failed": 0, "missing": 0},
                                 "sms": {"sent": 0, "failed": 1, "missing": 1}}},
}
PEOPLE = [
    {"id": 1, "user_id": 8, "staff_id": None, "name": None, "email": None, "mobile": None},
    {"id": 2, "user_id": None, "staff_id": 7, "name": None, "email": None, "mobile": None},
    {"id": 3, "user_id": None, "staff_id": None, "name": "Pat <b>", "email": "pat@example.net", "mobile": None},
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _request(body: bytes = b"", query: str = "") -> Request:
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http", "method": "POST", "path": "/assets/1", "query_string": query.encode(),
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")]}, receive)


@pytest.fixture
def env(monkeypatch):
    main = routes._main()
    state = SimpleNamespace(
        flashes=[], save=AsyncMock(), delete=AsyncMock(), audit=AsyncMock(),
        context=AsyncMock(return_value=({"id": 8, "company_id": 4, "is_super_admin": False}, READ_WRITE, {"id": 4}, 4, None)),
    )
    monkeypatch.setattr(main, "_is_helpdesk_technician", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "flash_redirect", lambda url, message, level="success": (
        state.flashes.append((url, message, level)) or Response(status_code=303)))
    monkeypatch.setattr(routes, "_load_asset_context", state.context)
    monkeypatch.setattr(alert_routes.asset_repo, "get_asset_by_id", AsyncMock(
        return_value={"id": 1, "company_id": 4, "name": "RECEPTION-PC"}))
    monkeypatch.setattr(alert_routes.companies_repo, "get_company_by_id", AsyncMock(return_value={"id": 4, "name": "Acme"}))
    monkeypatch.setattr(alert_routes.repo, "get", AsyncMock(return_value=dict(SAVED)))
    monkeypatch.setattr(alert_routes.repo, "list_recipients", AsyncMock(return_value=[dict(row) for row in PEOPLE]))
    monkeypatch.setattr(alert_routes.repo, "save", state.save)
    monkeypatch.setattr(alert_routes.repo, "delete", state.delete)
    monkeypatch.setattr(alert_routes.audit_service, "record", state.audit)
    service = alert_routes.alerts
    monkeypatch.setattr(service, "channel_status", AsyncMock(return_value={
        "in_app": {"label": "In-app", "available": True, "reason": ""},
        "email": {"label": "Email", "available": True, "reason": ""},
        "sms": {"label": "SMS", "available": False, "reason": "SMS sending is not set up."},
        "ntfy": {"label": "ntfy", "available": False, "reason": "Turn on the ntfy module and give it a topic."},
    }))
    user = {"id": 8, "first_name": "Sam", "last_name": "Lee", "email": "sam@example.com",
            "mobile_phone": None, "is_active": 1, "is_super_admin": 1}
    contact = {"id": 7, "company_id": 4, "first_name": "Jo", "last_name": "Fox", "email": "jo@example.com",
               "mobile_phone": None, "enabled": 1, "is_ex_staff": 0}
    monkeypatch.setattr(service.users_repo, "get_user_by_id", AsyncMock(
        side_effect=lambda user_id: user if user_id == 8 else None))
    monkeypatch.setattr(service.staff_repo, "get_staff_by_id", AsyncMock(
        side_effect=lambda staff_id: contact if staff_id == 7 else None))
    monkeypatch.setattr(service, "eligible_users", AsyncMock(return_value=[
        {"id": 8, "name": "Sam Lee", "email": "sam@example.com", "mobile": ""},
        {"id": 9, "name": "Kim Ng", "email": "kim@example.com", "mobile": "0400 000 002"}]))
    monkeypatch.setattr(service, "eligible_contacts", AsyncMock(return_value=[
        {"id": 7, "name": "Jo Fox", "email": "jo@example.com", "mobile": ""}]))
    return state


def _form(**changes) -> bytes:
    fields = {"mode": "always", "min_offline_minutes": "15", "channels": ["email"], "user_ids": ["8", ""],
              "staff_ids": ["7"], "contact_name": ["Pat", ""], "contact_email": ["pat@example.net", ""],
              "contact_mobile": ["", ""], **changes}
    return urlencode(fields, doseq=True).encode()


def _calls():
    return [
        lambda: alert_routes.save_power_alert_form(_request(_form()), 1),
        lambda: alert_routes.get_power_alert(_request(), 1),
        lambda: alert_routes.list_power_alert_people(_request(), 1),
        lambda: alert_routes.put_power_alert(_request(), 1, alert_routes.PowerAlertInput(mode="off")),
        lambda: alert_routes.delete_power_alert(_request(), 1),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("index", range(5))
async def test_read_only_and_non_staff_are_refused(env, monkeypatch, index):
    env.context.return_value = (*env.context.return_value[:1], READ_ONLY, {"id": 4}, 4, None)
    with pytest.raises(HTTPException) as error:
        await _calls()[index]()
    assert error.value.status_code == 403

    env.context.return_value = (*env.context.return_value[:1], READ_WRITE, {"id": 4}, 4, None)
    monkeypatch.setattr(routes._main(), "_is_helpdesk_technician", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as error:
        await _calls()[index]()
    assert error.value.status_code == 403
    env.save.assert_not_awaited()
    env.delete.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("index", range(5))
async def test_another_companys_asset_is_not_found(env, monkeypatch, index):
    monkeypatch.setattr(alert_routes.asset_repo, "get_asset_by_id", AsyncMock(return_value={"id": 1, "company_id": 5}))
    with pytest.raises(HTTPException) as error:
        await _calls()[index]()
    assert error.value.status_code == 404
    env.save.assert_not_awaited()
    env.delete.assert_not_awaited()


@pytest.mark.anyio
async def test_signed_out_api_calls_get_401(env):
    env.context.return_value = (None, None, None, None, Response(status_code=303))
    for call in _calls()[1:]:
        with pytest.raises(HTTPException) as error:
            await call()
        assert error.value.status_code == 401
    assert (await _calls()[0]()).status_code == 303


@pytest.mark.anyio
async def test_the_form_saves_and_the_audit_entry_has_no_contact_details(env):
    await alert_routes.save_power_alert_form(_request(_form()), 1)
    saved = env.save.await_args
    assert saved.args == (1,)
    assert saved.kwargs == {
        "mode": "always", "min_offline_minutes": 15, "channels": ["email"], "updated_by_user_id": 8,
        "recipients": [{"user_id": 8}, {"staff_id": 7}, {"name": "Pat", "email": "pat@example.net", "mobile": None}],
    }
    assert env.flashes == [("/assets/1#power-on-alert", "Power-on alert saved.", "success")]
    entry = env.audit.await_args.kwargs
    assert entry["before"] == {"mode": "once", "min_offline_minutes": 60, "channels": ["email", "sms"],
                               "portal_staff": 1, "outside_contacts": 2}
    assert entry["after"]["mode"] == "always"
    assert "pat" not in str(entry).lower()


@pytest.mark.anyio
async def test_the_form_explains_what_is_wrong(env):
    await alert_routes.save_power_alert_form(_request(_form(channels=[])), 1)
    assert env.flashes == [("/assets/1#power-on-alert", "Choose at least one way to send the alert.", "error")]
    env.save.assert_not_awaited()


@pytest.mark.anyio
async def test_api_reads_saves_and_deletes(env):
    body = await alert_routes.get_power_alert(_request(), 1)
    assert (body.mode, body.user_ids, body.staff_ids) == ("once", [8], [7])
    assert body.contacts[0].email == "pat@example.net"
    assert body.last_alert.at == "2026-12-21T23:04:00Z"
    assert body.last_alert.channels["email"].sent == 2

    payload = alert_routes.PowerAlertInput(mode="once", channels=["email"], contacts=[{"email": "bad"}])
    with pytest.raises(HTTPException) as error:
        await alert_routes.put_power_alert(_request(), 1, payload)
    assert error.value.status_code == 422
    assert error.value.detail == {"field": "contacts", "message": "Enter a valid email address for bad."}

    await alert_routes.put_power_alert(
        _request(), 1, alert_routes.PowerAlertInput(mode="once", channels=["in_app"], user_ids=[8]))
    assert env.save.await_args.kwargs["recipients"] == [{"user_id": 8}]

    assert (await alert_routes.delete_power_alert(_request(), 1)).status_code == 204
    env.delete.assert_awaited_once_with(1)
    assert env.audit.await_args.kwargs["action"] == "asset.power_on_alert.delete"


@pytest.mark.anyio
async def test_the_people_list_does_not_hand_out_mobile_numbers(env):
    people = await alert_routes.list_power_alert_people(_request(), 1)
    assert [person.name for person in people.users] == ["Sam Lee", "Kim Ng"]
    assert people.users[1].has_mobile is True
    assert "0400" not in people.model_dump_json()


def test_routes_are_part_of_the_pack():
    paths = {(route.path, method) for router in PACK.routers for route in router.routes for method in route.methods}
    assert ("/assets/{asset_id}/power-on-alert", "POST") in paths
    for method in ("GET", "PUT", "DELETE"):
        assert ("/api/assets/{asset_id}/power-on-alert", method) in paths


# --------------------------------------------------------------------------- #
# The section
# --------------------------------------------------------------------------- #


def _render(context) -> str:
    env = Environment(loader=FileSystemLoader(str(ROOT / "app" / "templates")), autoescape=True)
    return env.get_template("assets/_power_on_alert.html").render(
        power_alert=context, asset={"id": 1}, csrf_token="token")


def _input(html: str, name: str, value: str) -> str:
    start = html.index(f'name="{name}" value="{value}"')
    return html[html.rindex("<input", 0, start): html.index(">", start)]


@pytest.mark.anyio
async def test_the_section_shows_what_is_saved(env):
    user = {"id": 8}
    html = _render(await alert_routes.section_context(_request(), {"id": 1, "company_id": 4, "name": "RECEPTION-PC"}, user, has_agent=True))
    assert 'method="post" action="/assets/1/power-on-alert"' in html and 'name="_csrf"' in html
    assert "checked" in _input(html, "mode", "once") and "checked" not in _input(html, "mode", "off")
    assert "Sam Lee" in html and "Jo Fox" in html
    assert "Pat &lt;b&gt;" in html and "Pat <b>" not in html
    # Already chosen, so it stays in the form although it no longer works.
    sms = _input(html, "channels", "sms")
    assert "checked" in sms and "disabled" not in sms
    assert "disabled" in _input(html, "channels", "ntfy")
    assert "SMS sending is not set up." in html
    assert "2 sent" in html and "1 failed" in html and "1 without a mobile number" in html
    assert "RECEPTION-PC came online at" in html
    # People to add are fetched when wanted, or on request without JavaScript.
    assert "Kim Ng" not in html and "power_alert_people=1" in html
    alert_routes.alerts.eligible_users.assert_not_awaited()
    html = _render(await alert_routes.section_context(
        _request(query="power_alert_people=1"), {"id": 1, "company_id": 4, "name": "PC"}, user, has_agent=True))
    assert '<option value="9">Kim Ng' in html
    assert '<option value="8"' not in html  # already chosen


@pytest.mark.anyio
async def test_a_new_alert_starts_with_the_person_setting_it_up(env, monkeypatch):
    monkeypatch.setattr(alert_routes.repo, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(alert_routes.repo, "list_recipients", AsyncMock(return_value=[]))
    context = await alert_routes.section_context(
        _request(), {"id": 1, "company_id": 4, "name": "PC"}, {"id": 8}, has_agent=False)
    html = _render(context)
    assert "checked" in _input(html, "mode", "off")
    assert "checked" in _input(html, "user_ids", "8")
    assert '<option value="15" selected' in html
    assert "tray agent" in html  # nothing will be sent without one


@pytest.mark.anyio
async def test_people_who_left_are_pointed_out_and_dropped_on_save(env, monkeypatch):
    monkeypatch.setattr(alert_routes.repo, "list_recipients", AsyncMock(return_value=[
        {"user_id": 50, "staff_id": None, "name": None, "email": None, "mobile": None}]))
    html = _render(await alert_routes.section_context(
        _request(), {"id": 1, "company_id": 4, "name": "PC"}, {"id": 8}, has_agent=True))
    assert 'value="50"' not in html
    assert "1 person" in html


@pytest.mark.anyio
async def test_a_section_that_cannot_load_is_left_out(env, monkeypatch):
    monkeypatch.setattr(alert_routes.repo, "get", AsyncMock(side_effect=RuntimeError("database away")))
    assert await alert_routes.section_context(
        _request(), {"id": 1, "company_id": 4, "name": "PC"}, {"id": 8}, has_agent=True) is None


def test_the_asset_page_links_the_section_for_managers_only():
    page = (ROOT / "app/templates/assets/detail.html").read_text()
    assert '"power-on-alert", "Power-on alert"' in page
    assert '{% if power_alert %}{% include "assets/_power_on_alert.html" %}{% endif %}' in page
    source = (ROOT / "app/features/assets/routes.py").read_text()
    assert "if can_manage else None" in source[source.index("power_alert = "):][:300]
