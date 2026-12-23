"""Handshake authentication for the ``/ws/refresh`` realtime websocket."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

from app import main as main_module
from app.security.session import SessionData


def _session(user_id: int = 7) -> SessionData:
    now = datetime.utcnow()
    return SessionData(
        id=1,
        user_id=user_id,
        session_token="tok",
        csrf_token="csrf",
        created_at=now,
        expires_at=now,
        last_seen_at=now,
        ip_address=None,
        user_agent=None,
    )


@pytest.fixture
def client() -> TestClient:
    return TestClient(main_module.app)


def test_refresh_socket_rejects_unauthenticated(client: TestClient) -> None:
    with patch.object(main_module.session_manager, "load_session", AsyncMock(return_value=None)):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/refresh") as ws:
                ws.receive_text()
    assert exc_info.value.code == 4401


def test_refresh_socket_rejects_cross_origin(client: TestClient) -> None:
    load = AsyncMock(return_value=_session())
    with patch.object(main_module.session_manager, "load_session", load):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                "/ws/refresh", headers={"Origin": "https://evil.example"}
            ) as ws:
                ws.receive_text()
    assert exc_info.value.code == 4403
    load.assert_not_called()


def test_refresh_socket_accepts_same_origin_session(client: TestClient) -> None:
    connect = AsyncMock()
    with patch.object(main_module.session_manager, "load_session", AsyncMock(return_value=_session())), patch.object(
        main_module.user_repo, "get_user_by_id", AsyncMock(return_value={"id": 7, "is_super_admin": False})
    ), patch.object(main_module.auth_repo, "user_has_totp_authenticator", AsyncMock(return_value=True)), patch.object(
        main_module, "_is_helpdesk_technician", AsyncMock(return_value=False)
    ), patch.object(
        main_module.refresh_notifier, "connect", connect
    ), patch.object(main_module.refresh_notifier, "disconnect", AsyncMock()):
        async def _accept(websocket, *, access=None):
            await websocket.accept()

        connect.side_effect = _accept
        with client.websocket_connect("/ws/refresh", headers={"Origin": "http://testserver"}):
            pass
    access = connect.call_args.kwargs["access"]
    assert access.user_id == 7
    assert access.is_privileged is False


@contextmanager
def _signed_in(*, user=None, record=None, totp=True, technician=False):
    """Stub a signed-in visitor; yields the stubs a test may change mid-connection."""
    live = {"is_active": 1, "expires_at": datetime.utcnow() + timedelta(hours=1)}
    users = AsyncMock(return_value={"id": 7, "is_active": 1} if user is None else user)
    records = AsyncMock(return_value=live if record is None else record)
    technicians = AsyncMock(return_value=technician)
    with patch.object(
        main_module.session_manager, "load_session", AsyncMock(return_value=_session())
    ), patch.object(main_module.user_repo, "get_user_by_id", users), patch.object(
        main_module.auth_repo, "user_has_totp_authenticator", AsyncMock(return_value=totp)
    ), patch.object(main_module.auth_repo, "get_session_by_id", records), patch.object(
        main_module, "_is_helpdesk_technician", technicians
    ), patch.object(main_module, "_REFRESH_RECHECK_SECONDS", 0.05):
        yield users, records, technicians


@pytest.mark.parametrize("stubs", [{"user": {"id": 7, "is_active": 0}}, {"totp": False}])
def test_refresh_socket_rejects_accounts_that_may_not_use_the_portal(client, stubs) -> None:
    with _signed_in(**stubs), pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/refresh") as ws:
            ws.receive_text()
    assert exc_info.value.code == 4401


def _expect_close(ws) -> None:
    with pytest.raises(WebSocketDisconnect) as exc_info:
        ws.receive_text()
    assert exc_info.value.code == 4401


@pytest.mark.parametrize(
    "ended",
    [
        None,
        {"is_active": 0, "expires_at": datetime(2999, 1, 1)},
        {"is_active": 1, "expires_at": datetime(2020, 1, 1)},
    ],
)
def test_refresh_socket_closes_when_the_session_ends(client, ended) -> None:
    with _signed_in() as (_, records, _technicians):
        with client.websocket_connect("/ws/refresh") as ws:
            records.return_value = ended
            _expect_close(ws)


def test_refresh_socket_closes_when_the_account_is_deactivated(client) -> None:
    with _signed_in() as (users, _, _technicians):
        with client.websocket_connect("/ws/refresh") as ws:
            users.return_value = {"id": 7, "is_active": 0}
            _expect_close(ws)


def test_refresh_socket_closes_when_the_role_changes(client) -> None:
    with _signed_in(technician=True) as (_, _records, technicians):
        with client.websocket_connect("/ws/refresh") as ws:
            technicians.return_value = False
            _expect_close(ws)


def test_sending_messages_does_not_put_off_the_check(client) -> None:
    with _signed_in() as (_, records, _technicians):
        with client.websocket_connect("/ws/refresh") as ws:
            records.return_value = None
            for _ in range(200):
                ws.send_text("ping")
            _expect_close(ws)


def test_refresh_socket_survives_a_failed_check(client) -> None:
    with _signed_in() as (_, records, _technicians):
        records.side_effect = RuntimeError("database unavailable")
        with client.websocket_connect("/ws/refresh") as ws:
            while records.await_count < 3:
                pass
            records.side_effect = None
            records.return_value = None
            _expect_close(ws)
