"""Password guessing limits: known devices, longer lockouts, and password re-checks."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pyotp
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.routes import auth as auth_routes
from app.repositories import auth as auth_repo
from app.schemas.auth import LoginRequest, PasswordChangeRequest
from app.security import known_devices

EMAIL = "victim@example.com"


class _Db:
    """login_rate_limits in SQLite, letting other tasks run between statements."""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE login_rate_limits (id INTEGER PRIMARY KEY, identifier TEXT NOT NULL UNIQUE,"
            " window_start TEXT NOT NULL, attempts INTEGER NOT NULL)"
        )

    def is_sqlite(self) -> bool:
        return True

    @staticmethod
    def _bind(sql, params):
        return sql.replace("%s", "?"), tuple(str(p) if isinstance(p, datetime) else p for p in params or ())

    async def execute(self, sql, params=None):
        await asyncio.sleep(0)
        self.conn.execute(*self._bind(sql, params))

    async def fetch_one(self, sql, params=None):
        row = self.conn.execute(*self._bind(sql, params)).fetchone()
        await asyncio.sleep(0)
        return dict(row) if row else None

    def age(self, **delta) -> None:
        """Move every counter back in time."""
        for row in self.conn.execute("SELECT id, window_start FROM login_rate_limits").fetchall():
            start = datetime.fromisoformat(row["window_start"]) - timedelta(**delta)
            self.conn.execute(
                "UPDATE login_rate_limits SET window_start = ? WHERE id = ?", (str(start), row["id"])
            )


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def store(monkeypatch):
    fake = _Db()
    monkeypatch.setattr(auth_repo, "db", fake)
    return fake


@pytest.fixture
def user(monkeypatch, store):
    record = {
        "id": 42, "email": EMAIL, "password_hash": "stored", "company_id": 1, "is_active": 1,
        "is_super_admin": 0, "first_name": "V", "last_name": "U",
    }
    users = SimpleNamespace(
        get_user_by_email=AsyncMock(side_effect=lambda e: dict(record) if e.lower() == EMAIL else None),
        record_login=AsyncMock(return_value=record),
        set_user_password=AsyncMock(),
        get_user_by_id=AsyncMock(return_value=record),
    )
    monkeypatch.setattr(auth_routes, "user_repo", users)
    monkeypatch.setattr(
        auth_routes, "verify_password", lambda given, stored: stored == "stored" and given == "right-password"
    )
    monkeypatch.setattr(auth_routes, "get_dummy_password_hash", lambda: "dummy")
    monkeypatch.setattr(auth_routes, "_determine_active_company_id", AsyncMock(return_value=1))
    monkeypatch.setattr(auth_routes.audit_service, "record", AsyncMock())
    monkeypatch.setattr(auth_routes.sso_policy, "password_login_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(auth_repo, "get_totp_authenticators", AsyncMock(return_value=[]))
    monkeypatch.setattr(auth_repo, "deactivate_sessions_for_user", AsyncMock())
    monkeypatch.setattr(auth_repo, "invalidate_password_reset_tokens_for_user", AsyncMock())
    now = datetime(2026, 1, 1)
    session = auth_routes.SessionData(
        id=9, user_id=42, session_token="t", csrf_token="c", created_at=now, expires_at=now,
        last_seen_at=now, ip_address=None, user_agent=None,
    )
    monkeypatch.setattr(auth_routes.session_manager, "create_session", AsyncMock(return_value=session))
    monkeypatch.setattr(auth_routes.session_manager, "revoke_session", AsyncMock())
    return record


_ip = iter(range(1, 60000))


def _request(cookie: str | None = None) -> Request:
    number = next(_ip)  # a new address each time, so only the account limits apply
    headers = [(b"user-agent", b"pytest")]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    return Request(
        {
            "type": "http", "method": "POST", "path": "/auth/login", "headers": headers,
            "client": (f"10.1.{number // 250}.{number % 250}", 1234), "server": ("testserver", 80),
            "scheme": "http", "query_string": b"",
        }
    )


async def _login(password: str, cookie: str | None = None, email: str = EMAIL):
    return await auth_routes.login(
        LoginRequest(email=email, password=password), _request(cookie), None
    )


async def _fail(times: int, cookie: str | None = None, email: str = EMAIL) -> None:
    for _ in range(times):
        with pytest.raises(HTTPException) as exc:
            await _login("wrong-password", cookie, email)
        assert exc.value.detail == "Invalid credentials"


async def _locked(cookie: str | None = None) -> bool:
    try:
        await _login("right-password", cookie)
    except HTTPException as exc:
        assert exc.status_code == 401
        return True
    return False


def _device_cookie(response) -> str:
    for name, value in response.raw_headers:
        if name == b"set-cookie" and value.decode().startswith(known_devices.COOKIE_NAME + "="):
            header = value.decode()
            assert "HttpOnly" in header and "samesite=lax" in header.lower()
            return header.split(";", 1)[0]
    raise AssertionError("no known-device cookie was set")


@pytest.mark.anyio
async def test_a_stranger_cannot_lock_the_owner_out_of_a_known_browser(user):
    cookie = _device_cookie(await _login("right-password"))
    await _fail(10)
    assert await _locked()
    assert not await _locked(cookie)
    # The owner signing in must not wipe the stranger's count.
    assert await _locked()


@pytest.mark.anyio
async def test_a_known_browser_still_has_its_own_limit(user):
    cookie = _device_cookie(await _login("right-password"))
    await _fail(10, cookie)
    assert await _locked(cookie)
    assert not await _locked()


@pytest.mark.anyio
async def test_a_known_browser_cookie_only_covers_its_own_accounts(user):
    cookie = _device_cookie(await _login("right-password"))
    forged = f"{known_devices.COOKIE_NAME}=not-signed"
    await _fail(10, cookie, "other@example.com")
    assert not await _locked(cookie)
    await _fail(10, forged)
    assert await _locked(forged)
    assert await _locked()


@pytest.mark.anyio
async def test_lockouts_get_longer_then_reset(user, store):
    for minutes in (15, 30, 60, 60):
        await _fail(10)
        store.age(minutes=minutes - 1)
        assert await _locked(), minutes
        store.age(minutes=2)
    await _fail(10)
    store.age(hours=25)
    await _fail(10)
    store.age(minutes=16)
    assert not await _locked()


@pytest.mark.anyio
async def test_resetting_the_password_ends_the_lockout(user, store, monkeypatch):
    await _fail(10)
    token = {"user_id": 42, "used": 0, "expires_at": None}
    monkeypatch.setattr(auth_repo, "get_password_reset_token", AsyncMock(return_value=token))
    monkeypatch.setattr(auth_repo, "mark_password_reset_token_used", AsyncMock())
    await auth_routes.password_reset(
        SimpleNamespace(token="t", password="new-password"), _request(), None
    )
    assert not await _locked()


@pytest.mark.anyio
async def test_parallel_guesses_are_all_counted(store):
    allowed = await asyncio.gather(
        *(auth_repo.register_login_attempt("x", window_seconds=60, max_attempts=5) for _ in range(40))
    )
    assert await auth_repo.get_login_attempt_count("x", window_seconds=60) == 40
    assert sum(allowed) <= 5


async def _change_password(user, current: str, session_id: int = 9):
    request = _request()
    request.state.session = SimpleNamespace(id=session_id, user_id=42)
    return await auth_routes.change_password(
        PasswordChangeRequest(current_password=current, new_password="another-password"),
        request,
        user,
    )


@pytest.mark.anyio
async def test_repeated_wrong_current_passwords_end_the_session(user):
    revoke = auth_routes.session_manager.revoke_session
    for _ in range(4):
        with pytest.raises(HTTPException) as exc:
            await _change_password(user, "wrong-password")
        assert (exc.value.status_code, exc.value.detail) == (400, "Current password is incorrect")
    revoke.assert_not_awaited()
    with pytest.raises(HTTPException) as exc:
        await _change_password(user, "wrong-password")
    assert exc.value.status_code == 401
    revoke.assert_awaited_once()
    assert revoke.await_args.args[0].id == 9
    actions = [c.kwargs["action"] for c in auth_routes.audit_service.record.await_args_list]
    assert actions == ["auth.reauthentication.lock"]

    # Even the right password is refused on that session; others are unaffected.
    with pytest.raises(HTTPException) as exc:
        await _change_password(user, "right-password")
    assert exc.value.status_code == 401
    await _change_password(user, "right-password", session_id=10)


@pytest.mark.anyio
async def test_a_correct_password_clears_the_count(user):
    for _ in range(3):
        for _ in range(4):
            with pytest.raises(HTTPException):
                await _change_password(user, "wrong-password")
        await _change_password(user, "right-password")
    auth_routes.session_manager.revoke_session.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["remove", "enrol"])
async def test_authenticator_changes_share_the_limit(user, monkeypatch, action):
    monkeypatch.setattr(auth_repo, "user_has_totp_authenticator", AsyncMock(return_value=True))
    session = SimpleNamespace(id=9, user_id=42, pending_totp_secret=pyotp.random_base32())
    for attempt in range(5):
        request = _request()
        request.state.session = session
        with pytest.raises(HTTPException) as exc:
            if action == "remove":
                await auth_routes.delete_totp(
                    1, SimpleNamespace(current_password="wrong"), request, user
                )
            else:
                await auth_routes.verify_totp(
                    SimpleNamespace(current_password="wrong", code="1", name=None), request, session, user
                )
    assert exc.value.status_code == 401
