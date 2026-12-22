"""The RMM agent's RustDesk idle stop: its setting and the audit record of each stop."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.features.rmm import remote_control_routes as routes
from app.services import rmm_remote_control as remote


@pytest.fixture
def anyio_backend():
    return "asyncio"


AGENT = {"id": 7, "company_id": 3, "asset_id": 42}


def test_idle_stop_defaults_to_an_hour_and_reads_the_env_file(monkeypatch):
    monkeypatch.delenv("RUSTDESK_IDLE_STOP_MINUTES", raising=False)
    assert Settings.model_fields["rustdesk_idle_stop_minutes"].default == 60
    monkeypatch.setenv("RUSTDESK_IDLE_STOP_MINUTES", "15")
    assert Settings(_env_file=None).rustdesk_idle_stop_minutes == 15
    monkeypatch.setenv("RUSTDESK_IDLE_STOP_MINUTES", "-1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("minutes", [0, 60, 240])
@pytest.mark.anyio
async def test_agent_gets_the_configured_minutes(monkeypatch, minutes):
    monkeypatch.setattr(get_settings(), "rustdesk_idle_stop_minutes", minutes)
    assert await routes.agent_rustdesk_idle_config(AGENT) == {"idle_stop_minutes": minutes}
    assert remote.rustdesk_environment()["idle_stop_minutes"] == minutes


@pytest.mark.anyio
async def test_a_stop_is_audited_against_the_asset(monkeypatch):
    record = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "record", record)
    payload = routes.RustDeskIdleStop(idle_minutes=61, stopped=True, password_replaced=True)
    assert await routes.agent_rustdesk_idle_stop(payload, None, AGENT) == {"status": "recorded"}
    kwargs = record.await_args.kwargs
    assert kwargs["action"] == "rmm.remote_control.rustdesk_idle_stop"
    assert (kwargs["entity_type"], kwargs["entity_id"], kwargs["actor"]) == ("asset", 42, "rmm-agent")
    assert kwargs["metadata"] == {
        "agent_id": 7, "company_id": 3, "idle_minutes": 61, "password_replaced": True, "error": ""}


@pytest.mark.anyio
async def test_a_failed_stop_is_audited_against_the_agent_without_an_asset(monkeypatch):
    record = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "record", record)
    payload = routes.RustDeskIdleStop(idle_minutes=60, stopped=False, error="Access is denied")
    await routes.agent_rustdesk_idle_stop(payload, None, {**AGENT, "asset_id": None})
    kwargs = record.await_args.kwargs
    assert kwargs["action"] == "rmm.remote_control.rustdesk_idle_stop_failed"
    assert (kwargs["entity_type"], kwargs["entity_id"]) == ("rmm_agent", 7)
    assert kwargs["metadata"]["error"] == "Access is denied"


def test_report_errors_are_capped():
    with pytest.raises(ValidationError):
        routes.RustDeskIdleStop(idle_minutes=60, stopped=False, error="x" * 501)


def test_idle_stop_routes_need_the_agent_token():
    paths = {
        route.path: route for route in routes.router.routes
        if route.path.startswith("/api/rmm/agent/rustdesk/")
    }
    assert set(paths) == {"/api/rmm/agent/rustdesk/idle-config", "/api/rmm/agent/rustdesk/idle-stop"}
    for route in paths.values():
        assert any(dep.call is routes.get_current_rmm_agent for dep in route.dependant.dependencies)
