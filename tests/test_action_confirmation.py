"""Risky RMM actions need a recent passkey or authenticator check."""

from __future__ import annotations

import ast
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app import main
from app.api.routes import auth as auth_routes
from app.api.routes import identity_confirmation as routes
from app.core.config import Settings, get_settings
from app.features.rmm import automation_routes, patch_routes, remote_control_routes, software_routes
from app.features.rmm import routes as rmm_routes
from app.security import action_confirmation
from app.security.session import SessionData
from starlette.requests import Request

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _session(**values) -> SessionData:
    now = datetime.utcnow()
    return SessionData(
        **{
            "id": 3,
            "user_id": 9,
            "session_token": "t",
            "csrf_token": "c",
            "created_at": now,
            "expires_at": now + timedelta(hours=1),
            "last_seen_at": now,
            "ip_address": None,
            "user_agent": None,
            **values,
        }
    )


def _request(session=None, *, method="POST", accept="application/json", referer=None) -> Request:
    headers = [(b"accept", accept.encode()), (b"host", b"testserver")]
    if referer:
        headers.append((b"referer", referer.encode()))
    request = Request(
        {
            "type": "http",
            "method": method,
            "path": "/rmm/software/1/deploy",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "scheme": "http",
        }
    )
    request.state.session = session
    return request


# --------------------------------------------------------------------------- #
# The check
# --------------------------------------------------------------------------- #


def test_the_check_is_on_unless_the_setting_turns_it_off(monkeypatch):
    assert Settings.model_fields["rmm_require_confirmation"].default is True
    assert "RMM_REQUIRE_CONFIRMATION=true" in (ROOT / ".env.example").read_text()
    monkeypatch.setattr(get_settings(), "rmm_require_confirmation", False)
    assert action_confirmation.is_enabled() is False


@pytest.mark.anyio
async def test_only_a_recent_confirmation_lets_the_action_through(monkeypatch):
    monkeypatch.setattr(get_settings(), "rmm_require_confirmation", True)
    now = datetime.utcnow()
    for confirmed_at in (None, now - timedelta(minutes=16)):
        with pytest.raises(action_confirmation.ConfirmationRequired) as refused:
            await action_confirmation.require_confirmation(_request(_session(confirmed_at=confirmed_at)))
        assert refused.value.status_code == 403
        assert refused.value.headers == {"X-MyPortal-Confirmation-Required": "true"}
    await action_confirmation.require_confirmation(_request(_session(confirmed_at=now - timedelta(minutes=14))))

    monkeypatch.setattr(get_settings(), "rmm_require_confirmation", False)
    await action_confirmation.require_confirmation(_request(_session()))


@pytest.mark.anyio
async def test_a_request_without_a_session_is_refused(monkeypatch):
    monkeypatch.setattr(get_settings(), "rmm_require_confirmation", True)
    monkeypatch.setattr(action_confirmation.session_manager, "load_session", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as refused:
        await action_confirmation.require_confirmation(_request())
    assert refused.value.status_code == 401


# --------------------------------------------------------------------------- #
# Confirming
# --------------------------------------------------------------------------- #


@pytest.fixture
def confirming(monkeypatch):
    calls = SimpleNamespace(
        confirmed=AsyncMock(), audit=AsyncMock(), devices=AsyncMock(return_value=[{"id": 1}]),
        verify=AsyncMock(return_value=True), within=AsyncMock(return_value=True),
        attempts=AsyncMock(return_value=1), revoke=AsyncMock(),
    )
    monkeypatch.setattr(routes.session_manager, "mark_confirmed", calls.confirmed)
    monkeypatch.setattr(routes.audit_service, "record", calls.audit)
    monkeypatch.setattr(routes.auth_repo, "get_totp_authenticators", calls.devices)
    monkeypatch.setattr(routes.auth_repo, "register_login_attempt", calls.within)
    monkeypatch.setattr(routes.auth_repo, "clear_login_attempts", AsyncMock())
    monkeypatch.setattr(routes.auth_repo, "get_login_attempt_count", calls.attempts)
    monkeypatch.setattr(routes.auth_repo, "deactivate_session", calls.revoke, raising=False)
    monkeypatch.setattr(auth_routes, "_verify_and_claim_totp", calls.verify)
    return calls


@pytest.mark.anyio
async def test_a_correct_code_confirms_the_session(confirming):
    session = _session()
    await routes.confirm_with_code(_request(session), session, "123 456")
    confirming.confirmed.assert_awaited_once_with(session)
    assert confirming.verify.await_args.args[1] == "123456"
    assert confirming.audit.await_args.kwargs["action"] == "auth.identity.confirm"


@pytest.mark.anyio
async def test_while_impersonating_the_administrators_own_code_is_needed(confirming):
    session = _session(user_id=50, impersonator_user_id=9)
    await routes.confirm_with_code(_request(session), session, "123456")
    confirming.devices.assert_awaited_once_with(9)
    assert confirming.audit.await_args.kwargs["entity_id"] == 9


@pytest.mark.anyio
async def test_a_wrong_code_confirms_nothing(confirming):
    confirming.verify.return_value = False
    session = _session()
    with pytest.raises(HTTPException) as refused:
        await routes.confirm_with_code(_request(session), session, "000000")
    assert refused.value.status_code in (400, 401)
    assert "code" in refused.value.detail
    confirming.confirmed.assert_not_awaited()


@pytest.mark.anyio
async def test_codes_are_not_checked_once_the_attempts_are_used_up(confirming):
    confirming.within.return_value = False
    session = _session()
    with pytest.raises(HTTPException):
        await routes.confirm_with_code(_request(session), session, "123456")
    confirming.verify.assert_not_awaited()
    confirming.confirmed.assert_not_awaited()


@pytest.mark.anyio
async def test_a_passkey_must_belong_to_the_person_and_the_challenge_to_the_session(confirming, monkeypatch):
    session = _session()
    consume = AsyncMock(return_value=True)
    monkeypatch.setattr(routes.auth_repo, "get_passkey_challenge", AsyncMock(return_value={"challenge": "abc"}))
    monkeypatch.setattr(routes.auth_repo, "consume_passkey_challenge", consume)
    monkeypatch.setattr(routes.user_repo, "get_user_by_id", AsyncMock(return_value={"id": 9}))
    monkeypatch.setattr(
        routes.auth_repo, "get_passkey_by_credential_id",
        AsyncMock(return_value={"id": 4, "user_id": 10, "public_key": "", "sign_count": 0}),
    )
    verify = monkeypatch.setattr(routes.passkeys_service, "verify_authentication", lambda **_: pytest.fail("checked"))
    assert verify is None
    payload = routes.PasskeyCredentialRequest(challenge_id="x" * 32, credential={"id": "cred", "rawId": "cred"})
    with pytest.raises(HTTPException) as refused:
        await routes.finish_passkey_confirmation(payload, _request(session), session, {"id": 9})
    assert refused.value.status_code == 400
    confirming.confirmed.assert_not_awaited()
    assert consume.await_args.kwargs == {
        "challenge_id": "x" * 32, "ceremony": "confirmation", "user_id": 9, "session_id": 3,
    }


# --------------------------------------------------------------------------- #
# What needs it
# --------------------------------------------------------------------------- #


@pytest.fixture
def refuse(monkeypatch):
    monkeypatch.setattr(get_settings(), "rmm_require_confirmation", True)
    context = AsyncMock(return_value=({"id": 9, "is_super_admin": True}, {}, 1, True))
    for module in (rmm_routes, automation_routes, patch_routes, software_routes):
        monkeypatch.setattr(module, "_context", context)
    monkeypatch.setattr(remote_control_routes, "_super_admin_context", AsyncMock(return_value=({"id": 9}, {}, 1)))
    return _request(_session())


async def _refused(call) -> bool:
    try:
        await call
    except action_confirmation.ConfirmationRequired:
        return True
    return False


@pytest.mark.anyio
async def test_commands_and_live_tools_always_need_confirming(refuse, monkeypatch):
    monkeypatch.setattr(rmm_routes.rmm_commands, "queue_command", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(rmm_routes.rmm_live, "start_session", AsyncMock(side_effect=AssertionError))
    command = rmm_routes.CommandRequest(language="cmd", command="whoami")
    assert await _refused(rmm_routes.run_command_api(1, command, refuse))
    assert await _refused(rmm_routes.start_live_session_api(1, refuse))


@pytest.mark.anyio
async def test_several_devices_need_confirming_but_one_does_not(refuse):
    with pytest.raises(action_confirmation.ConfirmationRequired):
        await rmm_routes.confirm_if_many(refuse, 2)
    await rmm_routes.confirm_if_many(refuse, 1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("schedule", "refused"),
    [
        ({"target_mode": "assets", "target_rules": None, "asset_ids": [4]}, False),
        ({"target_mode": "assets", "target_rules": None, "asset_ids": [4, 5]}, True),
        ({"target_mode": "tags", "target_rules": None, "asset_ids": []}, True),
        ({"target_mode": "all", "asset_ids": []}, True),
        ({"target_mode": "assets", "target_rules": {"any": []}, "asset_ids": [4]}, True),
    ],
)
async def test_schedules_that_can_reach_several_devices_need_confirming(refuse, schedule, refused):
    assert await _refused(automation_routes._confirm_schedule(refuse, schedule)) is refused


def _calls_in(module, function: str) -> set[str]:
    tree = ast.parse(Path(module.__file__).read_text())
    node = next(
        item for item in ast.walk(tree)
        if isinstance(item, ast.AsyncFunctionDef) and item.name == function
    )
    return {
        getattr(call.func, "id", getattr(call.func, "attr", ""))
        for call in ast.walk(node) if isinstance(call, ast.Call)
    }


@pytest.mark.parametrize(
    ("module", "function"),
    [
        (rmm_routes, "run_command_api"),
        (rmm_routes, "start_live_session_api"),
        (rmm_routes, "run_script_api"),
        (automation_routes, "_save_schedule"),
        (automation_routes, "schedule_enabled_api"),
        (automation_routes, "schedule_run_now_api"),
        (automation_routes, "_save_step"),
        (patch_routes, "save"),
        (patch_routes, "run"),
        (patch_routes, "_bulk_install"),
        (patch_routes, "push_apps"),
        (software_routes, "_deploy"),
        (remote_control_routes, "convert_installs"),
    ],
)
def test_every_multi_device_route_checks(module, function):
    assert _calls_in(module, function) & {"require_confirmation", "confirm_if_many", "_confirm_schedule"}


# --------------------------------------------------------------------------- #
# Without JavaScript
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("referer", "next_path"),
    [
        ("http://testserver/rmm/software?deploy=1", "/rmm/software?deploy=1"),
        ("http://evil.example/rmm/software", "/"),
        (None, "/"),
    ],
)
async def test_a_posted_form_goes_to_the_page_that_asks_for_a_code(referer, next_path):
    from urllib.parse import parse_qs, urlsplit

    response = await main.handle_confirmation_required(
        _request(_session(), accept="text/html", referer=referer), action_confirmation.ConfirmationRequired()
    )
    assert response.status_code == 303
    target = urlsplit(response.headers["location"])
    assert target.path == "/security/confirm" and parse_qs(target.query)["next"] == [next_path]


@pytest.mark.anyio
async def test_an_api_call_is_told_a_confirmation_is_needed():
    response = await main.handle_confirmation_required(
        _request(_session()), action_confirmation.ConfirmationRequired()
    )
    assert response.status_code == 403
    assert response.headers["x-myportal-confirmation-required"] == "true"


def test_forms_that_change_several_devices_ask_first():
    for name, action in (
        ("patching.html", "/rmm/patching/{{ p.id }}/run"),
        ("_patch_overview.html", "/rmm/patching/install"),
        ("software.html", "/deploy"),
        ("rustdesk_installs.html", "/convert"),
    ):
        source = (ROOT / "app/templates/rmm" / name).read_text()
        assert re.search(rf'<form[^>]*{re.escape(action)}"[^>]*data-confirm-identity', source), name
