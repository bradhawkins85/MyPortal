from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import HTMLResponse
from starlette.requests import Request

from app.features.chat import routes as chat_routes
from app.security.session import SessionData


async def _dummy_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def _make_request(path: str = "/chat", query_string: str = "") -> Request:
    scope = {"type": "http", "method": "GET", "path": path, "headers": [], "query_string": query_string.encode()}
    return Request(scope, _dummy_receive)


def _session(user_id: int = 10) -> SessionData:
    now = datetime.now(timezone.utc)
    return SessionData(
        id=1,
        user_id=user_id,
        session_token="token",
        csrf_token="csrf",
        created_at=now,
        expires_at=now + timedelta(hours=1),
        last_seen_at=now,
        ip_address=None,
        user_agent=None,
    )


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio("asyncio")
async def test_chat_index_defaults_to_open_only(monkeypatch):
    request = _make_request()
    session = _session()

    monkeypatch.setattr(chat_routes, "get_settings", lambda: SimpleNamespace(matrix_enabled=True))
    monkeypatch.setattr(
        chat_routes.user_repo,
        "get_user_by_id",
        AsyncMock(return_value={"id": session.user_id, "company_id": 4, "is_super_admin": 0, "is_helpdesk_technician": 0}),
    )
    monkeypatch.setattr(
        chat_routes.user_company_repo,
        "get_user_company",
        AsyncMock(return_value={"can_access_chat": 1}),
    )
    list_rooms = AsyncMock(return_value=[])
    monkeypatch.setattr(chat_routes.chat_repo, "list_rooms", list_rooms)

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(chat_routes, "_main", lambda: SimpleNamespace(_render_template=fake_render_template))

    response = await chat_routes.chat_index(request, session=session)

    assert isinstance(response, HTMLResponse)
    list_rooms.assert_awaited_once()
    assert list_rooms.await_args.kwargs["status"] == "open"
    assert captured["template"] == "chat/index.html"
    assert captured["extra"]["show_closed_filter"] is False
    assert captured["extra"]["current_user_id"] == session.user_id


@pytest.mark.anyio("asyncio")
async def test_chat_index_show_closed_filter_includes_closed(monkeypatch):
    request = _make_request()
    session = _session()

    monkeypatch.setattr(chat_routes, "get_settings", lambda: SimpleNamespace(matrix_enabled=True))
    monkeypatch.setattr(
        chat_routes.user_repo,
        "get_user_by_id",
        AsyncMock(return_value={"id": session.user_id, "company_id": 4, "is_super_admin": 0, "is_helpdesk_technician": 0}),
    )
    monkeypatch.setattr(
        chat_routes.user_company_repo,
        "get_user_company",
        AsyncMock(return_value={"can_access_chat": 1}),
    )
    list_rooms = AsyncMock(return_value=[])
    monkeypatch.setattr(chat_routes.chat_repo, "list_rooms", list_rooms)

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(chat_routes, "_main", lambda: SimpleNamespace(_render_template=fake_render_template))

    response = await chat_routes.chat_index(request, show_closed="1", session=session)

    assert isinstance(response, HTMLResponse)
    list_rooms.assert_awaited_once()
    assert list_rooms.await_args.kwargs["status"] is None
    assert captured["template"] == "chat/index.html"
    assert captured["extra"]["show_closed_filter"] is True


def test_chat_index_template_exposes_device_company_console_user_columns():
    source = __import__('pathlib').Path('app/templates/chat/index.html').read_text()

    assert 'data-column="device"' in source
    assert 'data-column="company"' in source
    assert 'data-column="console-user"' in source
    assert 'data-chat-columns' in source
    assert "js/chat_columns.js" in source


def test_chat_index_template_exposes_close_chat_row_action():
    source = __import__('pathlib').Path('app/templates/chat/index.html').read_text()

    assert 'class="button button--sm button--danger btn-close-chat"' in source
    assert "room.created_by_user_id == current_user_id" in source
    script = __import__('pathlib').Path('app/static/js/chat_list.js').read_text()
    assert "js/chat_list.js" in source
    assert "fetch(`/api/chat/rooms/${roomId}/close`" in script


def test_chat_room_list_query_includes_device_company_console_user_metadata():
    source = __import__('pathlib').Path('app/repositories/chat.py').read_text()

    assert 'AS device_name' in source
    assert 'c.name AS company_name' in source
    assert 'td.console_user AS console_user' in source
    assert 'LEFT JOIN tray_devices td ON td.id = r.tray_device_id' in source
