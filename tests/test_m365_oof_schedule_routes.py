"""Page and API routes for scheduled out-of-office replies."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import FormData

from app.features.m365_admin import PACK, api_routes, routes
from app.schemas.m365_out_of_office import OutOfOfficeCreate

SCHEDULE = {"id": 5, "mailboxes": [{"mailbox": "amy@example.com"}], "start_time": datetime(2027, 1, 5, tzinfo=timezone.utc)}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _form(**values):
    pairs = [
        ("mailboxes", "amy@example.com"), ("start_time", "2027-01-05T00:00:00Z"),
        ("end_time", "2027-01-09T00:00:00Z"), ("internal_message", "Back soon"),
        ("same_message", "on"), ("external_audience", "none"), ("intent", "schedule"),
        *values.items(),
    ]
    return SimpleNamespace(form=AsyncMock(return_value=FormData(pairs)), state=SimpleNamespace())


@pytest.fixture
def flashed(monkeypatch):
    monkeypatch.setattr(routes, "_oof_context", AsyncMock(return_value=({"id": 3}, 7, None)))
    flashes = []

    def flash(url, message, variant="info"):
        flashes.append((url, message, variant))
        return flashes[-1]

    monkeypatch.setattr(routes, "flash_redirect", flash)
    return flashes


@pytest.fixture
def allowed(monkeypatch):
    access = AsyncMock()
    monkeypatch.setattr(api_routes, "_require_oof_access", access)
    monkeypatch.setattr(api_routes, "_company_id", AsyncMock(return_value=7))
    return access


def _payload():
    return OutOfOfficeCreate(
        mailboxes=["amy@example.com"], start_time=SCHEDULE["start_time"],
        end_time=datetime(2027, 1, 9, tzinfo=timezone.utc), internal_message="Back soon",
    )


@pytest.mark.anyio
async def test_page_schedules_without_touching_microsoft_365(flashed, monkeypatch):
    create, send = AsyncMock(return_value=SCHEDULE), AsyncMock()
    monkeypatch.setattr(routes.schedule_service, "create_schedule", create)
    monkeypatch.setattr(routes.oof_service, "set_automatic_replies", send)
    await routes.set_out_of_office(_form(mode="later"))
    assert create.await_args.args[:2] == (7, 3)
    assert create.await_args.args[2].internal_message == "Back soon"
    send.assert_not_awaited()
    assert flashed[0][2] == "success"


@pytest.mark.anyio
async def test_page_saves_an_edit_and_reports_problems(flashed, monkeypatch):
    update = AsyncMock(return_value=SCHEDULE)
    monkeypatch.setattr(routes.schedule_service, "update_schedule", update)
    await routes.set_out_of_office(_form(mode="later", schedule_id="5"))
    assert update.await_args.args[:3] == (7, 3, 5)
    update.side_effect = LookupError("Scheduled reply not found")
    await routes.set_out_of_office(_form(mode="later", schedule_id="5"))
    update.side_effect = ValueError("already started")
    await routes.set_out_of_office(_form(mode="later", schedule_id="5"))
    await routes.set_out_of_office(_form(mode="later", schedule_id="x"))
    assert [flash[2] for flash in flashed] == ["success", "error", "error", "error"]


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["cancel", "retry"])
async def test_page_cancel_and_retry(flashed, monkeypatch, name):
    action = AsyncMock()
    monkeypatch.setattr(routes.schedule_service, f"{name}_schedule", action)
    handler = getattr(routes, f"{name}_scheduled_out_of_office")
    await handler(5, SimpleNamespace())
    assert action.await_args.args == (7, 3, 5)
    action.side_effect = LookupError("Scheduled reply not found")
    await handler(5, SimpleNamespace())
    assert [flash[2] for flash in flashed] == ["success", "error"]


@pytest.mark.anyio
async def test_api_requires_write_permission_to_change_anything(allowed, monkeypatch):
    allowed.side_effect = HTTPException(status_code=403)
    create = AsyncMock()
    monkeypatch.setattr(api_routes.schedule_service, "create_schedule", create)
    user = {"id": 3}
    for call in (
        api_routes.create_scheduled_reply(_payload(), None, user),
        api_routes.update_scheduled_reply(5, _payload(), None, user),
        api_routes.cancel_scheduled_reply(5, None, user),
        api_routes.retry_scheduled_reply(5, None, user),
    ):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 403
        assert allowed.await_args.kwargs == {"write": True}
    create.assert_not_awaited()


@pytest.mark.anyio
async def test_api_translates_errors(allowed, monkeypatch):
    update = AsyncMock(side_effect=LookupError("Scheduled reply not found"))
    monkeypatch.setattr(api_routes.schedule_service, "update_schedule", update)
    with pytest.raises(HTTPException) as error:
        await api_routes.update_scheduled_reply(5, _payload(), None, {"id": 3})
    assert error.value.status_code == 404
    update.side_effect = ValueError("already started")
    with pytest.raises(HTTPException) as error:
        await api_routes.update_scheduled_reply(5, _payload(), None, {"id": 3})
    assert error.value.status_code == 422


def test_api_covers_every_operation():
    found = {
        (method, route.path) for router in PACK.routers for route in router.routes
        for method in route.methods if "/out-of-office/api/scheduled" in route.path
    }
    base = "/m365/out-of-office/api/scheduled"
    assert found == {
        ("GET", base), ("POST", base), ("GET", base + "/{schedule_id}"), ("PUT", base + "/{schedule_id}"),
        ("DELETE", base + "/{schedule_id}"), ("POST", base + "/{schedule_id}/retry"),
    }
