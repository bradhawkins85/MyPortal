"""Super admins get shorter sessions and can be required to use a passkey."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import main
from app.api.dependencies import auth as auth_dependencies
from app.api.routes import auth as auth_routes
from app.core.config import Settings, get_settings
from app.schemas.auth import LoginRequest, PasskeyDeleteRequest
from app.security import admin_sign_in
from app.security import session as session_module
from app.security.session import SessionData, SessionManager

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _request(path: str = "/", method: str = "GET", cookie: str = "myportal_session=raw") -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": b"",
            "headers": [(b"cookie", cookie.encode()), (b"accept", b"text/html")],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "scheme": "http",
        }
    )


# --------------------------------------------------------------------------- #
# Session length
# --------------------------------------------------------------------------- #


def _stored_session(*, super_admin: bool, created: timedelta, seen: timedelta, now: datetime) -> dict:
    return {
        "id": 3,
        "user_id": 9,
        "session_token": "digest",
        "csrf_token": "csrf",
        "created_at": now - created,
        "last_seen_at": now - seen,
        "expires_at": now + timedelta(hours=11),
        "ip_address": None,
        "user_agent": None,
        "is_active": 1,
        "user_is_super_admin": 1 if super_admin else 0,
    }


async def _load(monkeypatch, record: dict) -> tuple[SessionData | None, list[dict]]:
    writes: list[dict] = []

    async def update_session(session_id, **values):
        writes.append(values)

    monkeypatch.setattr(session_module.auth_repo, "get_session_by_token", AsyncMock(return_value=record))
    monkeypatch.setattr(session_module.auth_repo, "update_session", update_session)
    from app.services import erasure_ledger

    monkeypatch.setattr(erasure_ledger, "blocks_session", AsyncMock(return_value=False))
    return await SessionManager().load_session(_request()), writes


@pytest.mark.anyio
async def test_an_idle_super_admin_is_signed_out_sooner(monkeypatch):
    now = datetime.utcnow()
    idle = {"created": timedelta(hours=4), "seen": timedelta(hours=3), "now": now}

    session, writes = await _load(monkeypatch, _stored_session(super_admin=True, **idle))
    assert session is None
    assert writes == [{"is_active": False}]

    session, _ = await _load(monkeypatch, _stored_session(super_admin=False, **idle))
    assert session is not None


@pytest.mark.anyio
async def test_a_busy_super_admin_session_still_ends(monkeypatch):
    now = datetime.utcnow()
    busy = {"created": timedelta(hours=13), "seen": timedelta(minutes=1), "now": now}

    session, _ = await _load(monkeypatch, _stored_session(super_admin=True, **busy))
    assert session is None

    session, _ = await _load(monkeypatch, _stored_session(super_admin=False, **busy))
    assert session is not None


@pytest.mark.anyio
async def test_a_super_admin_session_is_stored_with_the_shorter_expiry(monkeypatch):
    now = datetime.utcnow()
    session, writes = await _load(
        monkeypatch,
        _stored_session(super_admin=True, created=timedelta(hours=1), seen=timedelta(seconds=5), now=now),
    )
    assert session is not None
    assert writes and writes[0]["expires_at"] <= now + timedelta(minutes=121)


@pytest.mark.anyio
async def test_the_overall_limit_shortens_the_last_idle_period(monkeypatch):
    now = datetime.utcnow()
    session, _ = await _load(
        monkeypatch,
        _stored_session(super_admin=True, created=timedelta(hours=11, minutes=30), seen=timedelta(minutes=2), now=now),
    )
    assert session is not None
    assert session.expires_at <= now + timedelta(minutes=31)


def test_session_limits_are_settings():
    settings = get_settings()
    assert settings.super_admin_session_idle_minutes == 120
    assert settings.super_admin_session_max_hours == 12
    example = (ROOT / ".env.example").read_text()
    for name in ("SUPER_ADMIN_SESSION_IDLE_MINUTES", "SUPER_ADMIN_SESSION_MAX_HOURS", "SUPER_ADMIN_REQUIRE_PASSKEY"):
        assert f"\n{name}=" in example


# --------------------------------------------------------------------------- #
# Required passkeys
# --------------------------------------------------------------------------- #

ADMIN = {"id": 9, "email": "admin@example.com", "is_super_admin": 1, "is_active": 1, "password_hash": "hash"}
CUSTOMER = {**ADMIN, "is_super_admin": 0}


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
            "auth_method": "password",
            **values,
        }
    )


def _policy(monkeypatch, *, required: bool, passkeys: int) -> None:
    monkeypatch.setattr(
        admin_sign_in, "get_settings", lambda: SimpleNamespace(super_admin_require_passkey=required)
    )
    monkeypatch.setattr(admin_sign_in.auth_repo, "count_passkeys", AsyncMock(return_value=passkeys))


def test_required_passkeys_are_off_by_default():
    assert Settings.model_fields["super_admin_require_passkey"].default is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("required", "passkeys", "user", "session", "expected"),
    [
        (True, 0, ADMIN, _session(), True),
        (True, 0, ADMIN, _session(auth_method=None), True),
        (True, 1, ADMIN, _session(), False),
        (False, 0, ADMIN, _session(), False),
        (True, 0, CUSTOMER, _session(), False),
        # Microsoft checks the sign-in itself, so it keeps working.
        (True, 0, ADMIN, _session(auth_method="m365_sso"), False),
        # The administrator behind an impersonation has passed this already.
        (True, 0, ADMIN, _session(impersonator_user_id=1), False),
    ],
)
async def test_who_must_add_a_passkey(monkeypatch, required, passkeys, user, session, expected):
    _policy(monkeypatch, required=required, passkeys=passkeys)
    assert await admin_sign_in.must_add_passkey(user, session) is expected


def _signed_in(monkeypatch, user: dict, session: SessionData) -> None:
    monkeypatch.setattr(auth_dependencies.user_repo, "get_user_by_id", AsyncMock(return_value=dict(user)))
    monkeypatch.setattr(auth_dependencies.auth_repo, "user_has_totp_authenticator", AsyncMock(return_value=True))
    monkeypatch.setattr(main.session_manager, "load_session", AsyncMock(return_value=session))

    async def same_role(request, user, session):
        return user

    monkeypatch.setattr(auth_dependencies, "apply_selected_role", same_role)
    monkeypatch.setattr(main.role_switching, "apply_selected_role", same_role)


@pytest.mark.anyio
async def test_pages_and_the_api_wait_for_the_passkey(monkeypatch):
    session = _session(active_company_id=1)
    _signed_in(monkeypatch, ADMIN, session)
    _policy(monkeypatch, required=True, passkeys=0)

    user, redirect = await main._require_authenticated_user(_request("/admin/users"))
    assert user is None
    assert redirect.headers["location"] == "/security/passkey"

    with pytest.raises(HTTPException) as blocked:
        await auth_dependencies.get_current_user(_request("/api/users"), session)
    assert blocked.value.status_code == 403
    assert blocked.value.headers["X-MyPortal-Passkey-Required"] == "true"
    assert await auth_dependencies.get_optional_user(_request("/api/kb")) is None

    # What they need to add one, or to leave, stays open.
    for path in ("/auth/passkeys/register/options", "/auth/passkeys/register/verify", "/auth/logout", "/auth/session"):
        assert await auth_dependencies.get_current_user(_request(path, "POST"), session)
    user, redirect = await main._require_authenticated_user(_request("/security/passkey"))
    assert redirect is None and user


@pytest.mark.anyio
async def test_nothing_waits_once_a_passkey_exists(monkeypatch):
    session = _session(active_company_id=1)
    _signed_in(monkeypatch, ADMIN, session)
    _policy(monkeypatch, required=True, passkeys=1)
    user, redirect = await main._require_authenticated_user(_request("/admin/users"))
    assert redirect is None and user
    assert await auth_dependencies.get_current_user(_request("/api/users"), session)


def _login(monkeypatch, user: dict) -> AsyncMock:
    complete = AsyncMock(return_value="signed in")
    monkeypatch.setattr(auth_routes.auth_repo, "register_login_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(auth_routes.auth_repo, "get_login_attempt_count", AsyncMock(return_value=0))
    monkeypatch.setattr(auth_routes.auth_repo, "clear_login_attempts", AsyncMock())
    monkeypatch.setattr(
        auth_routes.auth_repo, "get_totp_authenticators", AsyncMock(return_value=[{"id": 1, "secret": "x"}])
    )
    monkeypatch.setattr(auth_routes, "_verify_and_claim_totp", AsyncMock(return_value=True))
    monkeypatch.setattr(auth_routes, "verify_password", lambda *_: True)
    monkeypatch.setattr(auth_routes.user_repo, "get_user_by_email", AsyncMock(return_value=dict(user)))
    monkeypatch.setattr(auth_routes.sso_policy, "password_login_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(auth_routes.audit_service, "record", AsyncMock())
    monkeypatch.setattr(auth_routes, "_complete_login_response", complete)
    return complete


async def _password_login():
    return await auth_routes.login(
        LoginRequest(email="admin@example.com", password="correct horse", totp_code="123456"),
        _request("/auth/login", "POST"),
        None,
    )


@pytest.mark.anyio
async def test_a_password_and_code_no_longer_sign_in_an_admin_with_a_passkey(monkeypatch):
    complete = _login(monkeypatch, ADMIN)
    _policy(monkeypatch, required=True, passkeys=1)
    with pytest.raises(HTTPException) as refused:
        await _password_login()
    assert refused.value.status_code == 403
    assert "passkey" in refused.value.detail
    complete.assert_not_awaited()
    assert auth_routes.audit_service.record.await_args.kwargs["metadata"]["reason"] == "passkey_required"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("required", "passkeys", "user"), [(True, 0, ADMIN), (False, 1, ADMIN), (True, 1, CUSTOMER)]
)
async def test_other_password_sign_ins_are_unchanged(monkeypatch, required, passkeys, user):
    _login(monkeypatch, user)
    _policy(monkeypatch, required=required, passkeys=passkeys)
    assert await _password_login() == "signed in"


@pytest.mark.anyio
async def test_the_last_required_passkey_cannot_be_removed(monkeypatch):
    _policy(monkeypatch, required=True, passkeys=1)
    remove = AsyncMock()
    monkeypatch.setattr(
        auth_routes.auth_repo, "get_passkey_by_id", AsyncMock(return_value={"id": 5, "credential_id": "c"})
    )
    monkeypatch.setattr(auth_routes.auth_repo, "delete_passkey", remove)
    monkeypatch.setattr(auth_routes, "require_password_reauthentication", AsyncMock())
    with pytest.raises(HTTPException) as refused:
        await auth_routes.delete_passkey(
            5, PasskeyDeleteRequest(current_password="x"), _request("/auth/passkeys/5", "DELETE"), dict(ADMIN)
        )
    assert refused.value.status_code == 400
    remove.assert_not_awaited()


@pytest.mark.anyio
async def test_a_session_records_how_its_owner_signed_in(monkeypatch):
    stored = {}

    async def create_session(**values):
        stored.update(values)
        return {**values, "id": 1}

    monkeypatch.setattr(session_module.auth_repo, "create_session", create_session)
    session = await SessionManager().create_session(9, _request(), auth_method="passkey")
    assert stored["auth_method"] == "passkey"
    assert session.auth_method == "passkey"


@pytest.mark.anyio
async def test_the_server_command_removes_every_passkey(monkeypatch):
    removed, audits, ended = [], [], []

    async def delete(user_id):
        removed.append(user_id)
        return 2

    async def record(**values):
        audits.append(values)

    async def end_sessions(user_id, **_):
        ended.append(user_id)

    monkeypatch.setattr(admin_sign_in.user_repo, "get_user_by_email", AsyncMock(return_value=dict(ADMIN)))
    monkeypatch.setattr(admin_sign_in.auth_repo, "delete_passkeys_for_user", delete)
    monkeypatch.setattr(admin_sign_in.auth_repo, "deactivate_sessions_for_user", end_sessions)
    from app.services import audit

    monkeypatch.setattr(audit, "record", record)

    assert await admin_sign_in.reset_passkeys("Admin@example.com") == 2
    assert removed == ended == [9]
    assert audits[0]["action"] == "auth.passkey.reset"
    assert audits[0]["entity_id"] == 9

    monkeypatch.setattr(admin_sign_in.user_repo, "get_user_by_email", AsyncMock(return_value=None))
    with pytest.raises(LookupError):
        await admin_sign_in.reset_passkeys("nobody@example.com")


def test_the_session_columns_migration():
    [path] = (ROOT / "migrations").glob("*_user_sessions_sign_in_details.sql")
    sql = path.read_text()
    assert "-- phase: expand" in sql
    assert "ADD COLUMN IF NOT EXISTS auth_method" in sql
    assert "ADD COLUMN IF NOT EXISTS confirmed_at" in sql




def test_the_server_command_reaches_the_reset(monkeypatch):
    import manage

    asked = []

    async def reset(args):
        asked.append(args.email)

    monkeypatch.setattr(manage, "reset_passkeys", reset)
    monkeypatch.setattr("sys.argv", ["manage.py", "reset-passkeys", "--email", "ada@example.com"])
    manage.main()
    assert asked == ["ada@example.com"]
