"""Super admins hear about events that can mean an account or key was taken over."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import main
from app.api.dependencies import api_keys as api_key_dependencies
from app.api.routes import api_keys as api_key_routes
from app.api.routes import users as user_routes
from app.core.config import get_settings
from app.core.notifications import DEFAULT_NOTIFICATION_EVENTS
from app.services import security_alerts


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def sent(monkeypatch):
    """Alerts, delivered at once instead of in the background."""
    emitted: list[dict] = []

    async def emit(**kwargs):
        emitted.append(kwargs)

    people = {
        1: {"id": 1, "email": "ada@example.com", "first_name": "Ada", "last_name": "Admin", "is_super_admin": 1},
        2: {"id": 2, "email": "sam@example.com", "first_name": "Sam", "last_name": "Super", "is_super_admin": 1},
        7: {"id": 7, "email": "jo@example.com", "first_name": "Jo", "last_name": None, "is_super_admin": 0},
    }
    monkeypatch.setattr(security_alerts.notifications, "emit_notification", emit)
    monkeypatch.setattr(security_alerts.user_repo, "get_user_by_id", AsyncMock(side_effect=lambda uid: people.get(uid)))
    monkeypatch.setattr(
        security_alerts.user_repo, "list_active_super_admin_ids", AsyncMock(return_value=[1, 2])
    )
    monkeypatch.setattr(security_alerts.audit_service, "record", AsyncMock())
    monkeypatch.setattr(security_alerts.auth_repo, "register_login_attempt", AsyncMock(return_value=True))
    security_alerts._refusals.clear()
    waiting = []
    monkeypatch.setattr(
        security_alerts, "queue_background_task", lambda factory, **_: waiting.append(factory) or "id"
    )

    async def deliver():
        while waiting:
            await waiting.pop(0)()
        return emitted

    return deliver


def _request(path="/api/tickets/5", *, method="GET", path_params=None, session=None, api_key_id=None) -> Request:
    request = Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "path_params": path_params or {},
            "query_string": b"",
            "headers": [(b"accept", b"application/json")],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "scheme": "http",
        }
    )
    if session is not None:
        request.state.session = session
    if api_key_id is not None:
        request.state.api_key_id = api_key_id
        request.state.api_key_label = "abcd1234"
    return request


def test_every_alert_is_an_event_people_can_choose_and_is_emailed_by_default():
    for event in (
        "security.super_admin_added",
        "security.impersonation_started",
        "security.api_key_created",
        "security.access_refused",
        "security.rmm_volume",
    ):
        assert DEFAULT_NOTIFICATION_EVENTS[event]["default_channel_in_app"] is True
        assert DEFAULT_NOTIFICATION_EVENTS[event]["default_channel_email"] is True


@pytest.mark.anyio
async def test_every_active_super_admin_is_told_about_a_new_one(sent):
    security_alerts.super_admin_added(actor_id=1, user_id=7)
    emitted = await sent()
    assert [item["user_id"] for item in emitted] == [1, 2]
    assert {item["event_type"] for item in emitted} == {"security.super_admin_added"}
    assert "Ada Admin (ada@example.com)" in emitted[0]["message"]
    assert "Jo (jo@example.com)" in emitted[0]["message"]


@pytest.mark.anyio
async def test_one_failed_delivery_does_not_stop_the_others(sent, monkeypatch):
    told = []

    async def emit(**kwargs):
        if kwargs["user_id"] == 1:
            raise RuntimeError("mail server down")
        told.append(kwargs["user_id"])

    monkeypatch.setattr(security_alerts.notifications, "emit_notification", emit)
    security_alerts.impersonation_started(actor_id=1, user_id=7)
    await sent()
    assert told == [2]


# --------------------------------------------------------------------------- #
# Where the alerts come from
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
@pytest.mark.parametrize(("before", "after", "alerts"), [(0, True, 1), (1, True, 0), (1, False, 0)])
async def test_only_gaining_super_admin_access_alerts(monkeypatch, before, after, alerts):
    added = []
    monkeypatch.setattr(user_routes.security_alerts, "super_admin_added", lambda **kwargs: added.append(kwargs))
    user = {"id": 7, "email": "jo@example.com", "is_super_admin": before}
    monkeypatch.setattr(user_routes.user_repo, "get_user_by_id", AsyncMock(return_value=user))
    monkeypatch.setattr(
        user_routes.user_repo, "update_user", AsyncMock(return_value={**user, "is_super_admin": int(after)})
    )
    monkeypatch.setattr(user_routes.audit_service, "record", AsyncMock())
    payload = user_routes.UserUpdate(is_super_admin=after)
    await user_routes.update_user(7, payload, _request(), None, {"id": 1, "is_super_admin": 1})
    assert len(added) == alerts
    if alerts:
        assert added == [{"actor_id": 1, "user_id": 7}]


@pytest.mark.anyio
async def test_creating_an_api_key_alerts_without_showing_the_key(sent, monkeypatch):
    row = {
        "id": 12, "description": "Sync", "key_prefix": "abcd1234", "expiry_date": None, "permissions": [],
        "ip_restrictions": [], "allowed_company_ids": [], "is_enabled": 1,
        "created_at": datetime(2026, 1, 1), "last_used_at": None, "usage_count": 0, "usage": [],
    }
    monkeypatch.setattr(
        api_key_routes.api_key_repo, "create_api_key", AsyncMock(return_value=("raw-secret-key-" + "x" * 32, row))
    )
    monkeypatch.setattr(api_key_routes.audit_service, "record_create", AsyncMock())
    payload = api_key_routes.ApiKeyCreateRequest(description="Sync", expiry_date=None)
    await api_key_routes.create_api_key(payload, _request(method="POST"), None, {"id": 1})
    emitted = await sent()
    assert len(emitted) == 2
    assert "Sync" in emitted[0]["message"] and "every company" in emitted[0]["message"]
    assert "raw-secret-key" not in str(emitted)


# --------------------------------------------------------------------------- #
# Repeated refusals
# --------------------------------------------------------------------------- #


def _person(user_id=7, impersonator=None):
    return SimpleNamespace(id=3, user_id=user_id, impersonator_user_id=impersonator)


@pytest.mark.anyio
async def test_being_refused_many_different_records_alerts_once(sent):
    for number in range(security_alerts.REFUSAL_THRESHOLD + 5):
        security_alerts.note_refusal(
            _request(f"/api/tickets/{number}", path_params={"ticket_id": number}, session=_person()), 404
        )
    emitted = await sent()
    assert [item["user_id"] for item in emitted] == [1, 2]
    assert emitted[0]["event_type"] == "security.access_refused"
    assert "Jo (jo@example.com)" in emitted[0]["message"]
    assert security_alerts.audit_service.record.await_args.kwargs["action"] == "security.access_refused"


@pytest.mark.anyio
async def test_a_page_asking_for_the_same_record_again_and_again_does_not_alert(sent):
    for _ in range(200):
        security_alerts.note_refusal(_request(path_params={"ticket_id": 5}, session=_person()), 404)
    assert await sent() == []


@pytest.mark.anyio
async def test_addresses_that_name_no_record_and_visitors_do_not_count(sent):
    for number in range(50):
        security_alerts.note_refusal(_request(f"/no-such-page-{number}", session=_person()), 404)
        security_alerts.note_refusal(_request(f"/api/tickets/{number}", path_params={"ticket_id": number}), 404)
        security_alerts.note_refusal(
            _request(f"/api/tickets/{number}", path_params={"ticket_id": number}, session=_person()), 409
        )
    assert await sent() == []


@pytest.mark.anyio
async def test_a_super_admin_opening_missing_records_does_not_alert(sent):
    for number in range(50):
        security_alerts.note_refusal(
            _request(f"/api/tickets/{number}", path_params={"ticket_id": number}, session=_person(1)), 404
        )
    assert await sent() == []


@pytest.mark.anyio
async def test_a_limited_api_key_reaching_for_other_companies_alerts(sent):
    record = {"id": 12, "allowed_company_ids": [1]}
    for company in range(2, 2 + security_alerts.REFUSAL_THRESHOLD):
        with pytest.raises(api_key_dependencies.CompanyAccessDenied) as refused:
            api_key_dependencies.require_api_key_company_access(record, company)
        assert refused.value.status_code == 403
        response = await main.handle_http_exception(
            _request("/api/staff", api_key_id=12), refused.value
        )
        assert response.status_code == 403
    emitted = await sent()
    assert len(emitted) == 2 and "API key abcd1234" in emitted[0]["message"]


@pytest.mark.anyio
async def test_refusals_are_noted_wherever_the_app_refuses(monkeypatch):
    noted = []
    monkeypatch.setattr(main.security_alerts, "note_refusal", lambda *args, **kwargs: noted.append(args[1]))
    await main.handle_http_exception(_request(), HTTPException(status_code=404, detail="Ticket not found"))
    assert noted == [404]


def test_a_broken_alert_never_breaks_the_request(monkeypatch):
    monkeypatch.setattr(security_alerts, "_record_refusal", lambda *a: 1 / 0)
    security_alerts.note_refusal(_request(path_params={"ticket_id": 5}, session=_person()), 404)


# --------------------------------------------------------------------------- #
# RMM volume
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_running_scripts_on_many_devices_in_an_hour_alerts_once(sent, monkeypatch):
    monkeypatch.setattr(get_settings(), "rmm_volume_alert_devices", 50)
    query = AsyncMock(return_value=[{"user_id": 7, "devices": 60, "runs": 75, "companies": 4}])
    monkeypatch.setattr(security_alerts.rmm_repo, "busiest_requesters", query)
    await security_alerts.rmm_volume_tick()
    emitted = await sent()
    assert query.await_args.kwargs["min_devices"] == 50
    assert "60 devices" in emitted[0]["message"] and "4 companies" in emitted[0]["message"]

    emitted.clear()
    security_alerts.auth_repo.register_login_attempt.return_value = False
    await security_alerts.rmm_volume_tick()
    assert await sent() == []


@pytest.mark.anyio
async def test_volume_alerts_can_be_turned_off(sent, monkeypatch):
    monkeypatch.setattr(get_settings(), "rmm_volume_alert_devices", 0)
    monkeypatch.setattr(security_alerts.rmm_repo, "busiest_requesters", AsyncMock(side_effect=AssertionError))
    await security_alerts.rmm_volume_tick()
