"""An impersonated session must end with the administrator's own access."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.repositories import auth as auth_repo
from app.repositories import users as user_repo
from app.security.session import SessionManager
from app.services import erasure_ledger

ADMIN, TARGET = 1, 2


@pytest.fixture
def sessions_db(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE user_sessions (id INTEGER, user_id INTEGER, impersonator_user_id INTEGER, is_active INTEGER)"
    )
    connection.executemany(
        "INSERT INTO user_sessions VALUES (?, ?, ?, 1)",
        [(11, ADMIN, None), (12, ADMIN, None), (22, TARGET, ADMIN), (23, TARGET, None), (33, 3, None)],
    )

    async def execute(sql, params=()):
        connection.execute(sql.replace("%s", "?"), params)

    monkeypatch.setattr(auth_repo.db, "execute", execute)
    return lambda: {row[0] for row in connection.execute("SELECT id FROM user_sessions WHERE is_active = 1")}


@pytest.mark.asyncio
async def test_revoking_an_admin_revokes_sessions_they_opened_as_others(sessions_db):
    await auth_repo.deactivate_sessions_for_user(ADMIN)
    assert sessions_db() == {23, 33}


@pytest.mark.asyncio
async def test_password_change_keeps_only_the_current_session(sessions_db):
    await auth_repo.deactivate_sessions_for_user(ADMIN, except_session_id=11)
    assert sessions_db() == {11, 23, 33}


@pytest.fixture
def load(monkeypatch):
    """Load a session cookie against in-memory session and user records."""

    updates: list[dict] = []
    monkeypatch.setattr(erasure_ledger, "blocks_session", AsyncMock(return_value=False))

    async def run(*, started_minutes_ago=5, admin=None, original=None, impersonating=True):
        now = datetime.utcnow()
        started = now - timedelta(minutes=started_minutes_ago)
        record = {
            "id": 22, "user_id": TARGET, "session_token": "digest", "csrf_token": "csrf", "is_active": 1,
            "created_at": started, "expires_at": now + timedelta(hours=12),
            "last_seen_at": now - timedelta(minutes=5),
            "impersonator_user_id": ADMIN if impersonating else None,
            "impersonator_session_id": 11 if impersonating else None,
            "impersonation_started_at": started if impersonating else None,
        }
        users = {ADMIN: {"id": ADMIN, "is_active": 1, "is_super_admin": 1, **(admin or {})}}
        originals = {11: {"id": 11, "user_id": ADMIN, "is_active": 1, **(original or {})}}

        async def update_session(session_id, **values):
            updates.append({"id": session_id, **values})

        monkeypatch.setattr(auth_repo, "get_session_by_token", AsyncMock(return_value=record))
        monkeypatch.setattr(auth_repo, "get_session_by_id", AsyncMock(side_effect=originals.get))
        monkeypatch.setattr(auth_repo, "update_session", update_session)
        monkeypatch.setattr(user_repo, "get_user_by_id", AsyncMock(side_effect=users.get))
        manager = SessionManager()
        request = SimpleNamespace(
            state=SimpleNamespace(), cookies={manager.session_cookie_name: "raw"}, headers={}
        )
        return await manager.load_session(request)

    run.updates = updates
    return run


@pytest.mark.asyncio
async def test_active_admin_keeps_impersonating(load):
    session = await load()
    assert session is not None
    assert session.impersonator_user_id == ADMIN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        {"admin": {"is_active": 0}},
        {"admin": {"is_super_admin": 0}},
        {"original": {"is_active": 0}},
        {"original": {"user_id": 99}},
        {"started_minutes_ago": 61},
    ],
    ids=["admin-disabled", "admin-demoted", "original-session-revoked", "original-session-mismatch", "over-an-hour"],
)
async def test_impersonated_session_ends(load, state):
    assert await load(**state) is None
    assert {"id": 22, "is_active": False} in load.updates


@pytest.mark.asyncio
async def test_activity_does_not_extend_impersonation_past_the_limit(load):
    session = await load(started_minutes_ago=50)
    remaining = session.expires_at - datetime.utcnow()
    assert timedelta(minutes=9) < remaining <= timedelta(minutes=10)


@pytest.mark.asyncio
async def test_ordinary_sessions_are_not_shortened(load):
    session = await load(started_minutes_ago=120, impersonating=False)
    assert session is not None
    assert session.expires_at - datetime.utcnow() > timedelta(hours=11)


@pytest.mark.asyncio
async def test_new_impersonated_session_expires_at_the_limit(monkeypatch):
    async def create_session(**values):
        return {"id": 22, **values}

    monkeypatch.setattr(auth_repo, "create_session", create_session)
    request = SimpleNamespace(headers={}, client=None)
    session = await SessionManager().create_session(
        TARGET, request, impersonator_user_id=ADMIN, impersonator_session_id=11
    )
    assert session.expires_at - session.created_at == timedelta(hours=1)
