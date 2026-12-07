"""Tests for the read-only Unifi Talk web API client."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from app.services import modules as modules_service
from app.services import unifi_talk_api

SETTINGS = {
    "console_url": "192.168.1.1",
    "console_username": "portal",
    "console_password": "secret",
    "console_verify_ssl": False,
}


@pytest.fixture(autouse=True)
def _fresh_console_sessions():
    """Each test signs in afresh; reused sessions and back-offs are per worker."""
    unifi_talk_api.reset_session_cache()
    yield
    unifi_talk_api.reset_session_cache()


def _jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"eyJhbGciOiJIUzI1NiJ9.{body}.sig"


def _console(*, login_status: int = 200, csrf_header: str | None = "csrf-123", contacts=None):
    token = _jwt({"csrfToken": "csrf-from-jwt"})
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/auth/login":
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "username": "portal",
                "password": "secret",
                "rememberMe": False,
            }
            if login_status != 200:
                return httpx.Response(login_status, json={"code": "AUTHENTICATION_FAILED"})
            headers = {"set-cookie": f"TOKEN={token}; Path=/; HttpOnly; SameSite=Strict"}
            if csrf_header:
                headers["x-updated-csrf-token"] = csrf_header
            return httpx.Response(200, json={"username": "portal"}, headers=headers)
        assert request.method == "GET"
        if request.url.path == "/proxy/talk/api/contacts":
            return httpx.Response(200, json=contacts if contacts is not None else {"data": []})
        if request.url.path == "/proxy/talk/api/contact_list":
            return httpx.Response(404, text="Not Found")
        return httpx.Response(500)

    return httpx.MockTransport(handler), seen, token


@pytest.mark.asyncio
async def test_fetch_contacts_signs_in_then_only_reads():
    contacts = {"data": [{"_id": "a1", "first_name": "Jo", "numbers": []}]}
    transport, seen, token = _console(contacts=contacts)

    result = await unifi_talk_api.fetch_contacts(SETTINGS, transport=transport)

    assert result["console_url"] == "https://192.168.1.1"
    assert result["ok"] is True
    contacts_result = result["endpoints"]["contacts"]
    assert contacts_result["status_code"] == 200
    assert contacts_result["data"] == contacts
    assert contacts_result["summary"] == {
        "type": "list",
        "container_key": "data",
        "count": 1,
        "item_keys": ["_id", "first_name", "numbers"],
    }
    missing = result["endpoints"]["contact_list"]
    assert missing["ok"] is False and missing["status_code"] == 404
    assert missing["text"] == "Not Found"

    assert [r.method for r in seen] == ["POST", "GET", "GET"]
    for request in seen[1:]:
        assert request.headers["cookie"] == f"TOKEN={token}"
        assert request.headers["x-csrf-token"] == "csrf-123"


@pytest.mark.asyncio
async def test_fetch_contacts_falls_back_to_jwt_csrf_claim():
    transport, seen, _ = _console(csrf_header=None, contacts=[])

    result = await unifi_talk_api.fetch_contacts(SETTINGS, transport=transport)

    assert seen[1].headers["x-csrf-token"] == "csrf-from-jwt"
    assert result["endpoints"]["contacts"]["summary"]["count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "message"),
    [(401, "rejected the sign-in"), (429, "limiting sign-ins")],
)
async def test_fetch_contacts_reports_sign_in_failures(status_code, message):
    transport, seen, _ = _console(login_status=status_code)

    with pytest.raises(unifi_talk_api.UnifiTalkAPIError, match=message):
        await unifi_talk_api.fetch_contacts(SETTINGS, transport=transport)
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [{"console_url": ""}, {"console_url": "ftp://host"}, {"console_password": ""}],
)
async def test_fetch_contacts_requires_configuration(overrides):
    with pytest.raises(unifi_talk_api.UnifiTalkConfigurationError):
        await unifi_talk_api.fetch_contacts({**SETTINGS, **overrides})


def test_normalise_console_url_drops_paths():
    assert unifi_talk_api.normalise_console_url("https://udm.local:8443/talk/") == "https://udm.local:8443"


def test_module_settings_keep_console_password_and_read_env(monkeypatch):
    for name in (
        "UNIFI_TALK_CONSOLE_URL",
        "UNIFI_TALK_CONSOLE_USERNAME",
        "UNIFI_TALK_CONSOLE_PASSWORD",
        "UNIFI_TALK_CONSOLE_VERIFY_SSL",
    ):
        monkeypatch.delenv(name, raising=False)
    existing = {"settings": {"console_password": "stored"}}

    kept = modules_service._coerce_settings(
        "unifi-talk", {"console_password": "", "console_verify_ssl": "true"}, existing
    )
    assert kept["console_password"] == "stored"
    assert kept["console_verify_ssl"] is True

    monkeypatch.setenv("UNIFI_TALK_CONSOLE_URL", "https://10.0.0.1")
    monkeypatch.setenv("UNIFI_TALK_CONSOLE_VERIFY_SSL", "false")
    from_env = modules_service._coerce_settings("unifi-talk", {}, None)
    assert from_env["console_url"] == "https://10.0.0.1"
    assert from_env["console_verify_ssl"] is False


def test_console_password_is_redacted():
    module = {"slug": "unifi-talk", "settings": {"console_password": "stored", "password": ""}}
    redacted = modules_service._redact_module_settings(module)
    assert redacted["settings"]["console_password"] == "********"


def _route_client(monkeypatch, settings, fetch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.dependencies.auth import require_super_admin
    from app.api.routes import unifi_talk as unifi_talk_routes

    async def fake_get_module(slug: str, *, redact: bool = True):
        return {"slug": slug, "enabled": True, "settings": settings}

    monkeypatch.setattr(modules_service, "get_module", fake_get_module)
    monkeypatch.setattr(unifi_talk_api, "fetch_contacts", fetch)
    app = FastAPI()
    app.include_router(unifi_talk_routes.router)
    app.dependency_overrides[require_super_admin] = lambda: {"id": 1}
    return TestClient(app)


def test_contacts_route_returns_payload(monkeypatch):
    async def fake_fetch(settings):
        assert settings == SETTINGS
        return {"ok": True, "endpoints": {}}

    client = _route_client(monkeypatch, SETTINGS, fake_fetch)
    response = client.get("/api/integration-modules/unifi-talk/contacts")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "endpoints": {}}


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (unifi_talk_api.UnifiTalkConfigurationError("not configured"), 400),
        # Never 502/503/504: nginx swaps those for its "upgrade in progress"
        # page on /api/, which hid the console's real answer.
        (unifi_talk_api.UnifiTalkAPIError("unreachable"), 424),
    ],
)
def test_contacts_route_maps_errors(monkeypatch, error, status_code):
    async def failing_fetch(settings):
        raise error

    client = _route_client(monkeypatch, SETTINGS, failing_fetch)
    response = client.get("/api/integration-modules/unifi-talk/contacts")
    assert response.status_code == status_code
    assert response.json()["detail"] == str(error)


@pytest.mark.asyncio
async def test_fetch_contacts_reports_slow_console_as_api_error(monkeypatch):
    import asyncio

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200)

    monkeypatch.setattr(unifi_talk_api, "OVERALL_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(unifi_talk_api.UnifiTalkAPIError, match="did not answer"):
        await unifi_talk_api.fetch_contacts(SETTINGS, transport=httpx.MockTransport(slow_handler))


def _login_only(response: httpx.Response) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return response
        return httpx.Response(200, json=[])

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_sign_in_keeps_token_cookie_scoped_to_another_domain():
    token = _jwt({"csrfToken": "c"})
    transport = _login_only(
        httpx.Response(200, headers={"set-cookie": f"TOKEN={token}; Domain=unifi.example; Path=/"})
    )

    result = await unifi_talk_api.fetch_contacts(
        {**SETTINGS, "console_url": "https://192.168.1.1"}, transport=transport
    )

    assert result["endpoints"]["contacts"]["ok"] is True


@pytest.mark.asyncio
async def test_sign_in_redirect_names_the_target():
    transport = _login_only(
        httpx.Response(302, headers={"location": "https://192.168.1.1/api/auth/login"})
    )

    with pytest.raises(unifi_talk_api.UnifiTalkAPIError, match="redirected sign-in .*https://192.168.1.1"):
        await unifi_talk_api.fetch_contacts(
            {**SETTINGS, "console_url": "http://192.168.1.1"}, transport=transport
        )


@pytest.mark.asyncio
async def test_missing_token_error_describes_response_without_values():
    transport = _login_only(
        httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8", "set-cookie": "unifises=secretvalue; Path=/"},
            text="<html></html>",
        )
    )

    with pytest.raises(unifi_talk_api.UnifiTalkAPIError) as raised:
        await unifi_talk_api.fetch_contacts(SETTINGS, transport=transport)

    message = str(raised.value)
    assert "returned no session token" in message
    assert "HTTP 200" in message and "text/html" in message and "unifises" in message
    assert "secretvalue" not in message


def _counting_console(*, token_claims=None, login_responses=None, contacts_status=None):
    """A console that counts sign-ins; ``contacts_status`` lists statuses to answer in turn."""
    state = {"logins": 0, "gets": 0}
    tokens = []
    login_responses = list(login_responses or [])
    contacts_status = list(contacts_status or [])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            state["logins"] += 1
            if login_responses:
                return login_responses.pop(0)
            token = _jwt({"csrfToken": f"csrf-{state['logins']}", **(token_claims or {})})
            tokens.append(token)
            return httpx.Response(200, json={}, headers={"set-cookie": f"TOKEN={token}; Path=/"})
        state["gets"] += 1
        state["last_cookie"] = request.headers.get("cookie")
        status = contacts_status.pop(0) if contacts_status else 200
        return httpx.Response(status, json=[] if status == 200 else {"error": "x"})

    return httpx.MockTransport(handler), state, tokens


async def _list(transport):
    async with unifi_talk_api.open_session(SETTINGS, transport=transport) as session:
        return await session.list_contacts()


@pytest.mark.asyncio
async def test_session_token_is_reused_between_sessions():
    import time

    transport, state, tokens = _counting_console(token_claims={"exp": int(time.time()) + 3600})

    for _ in range(5):
        await _list(transport)

    assert state["logins"] == 1
    assert state["gets"] == 5
    assert state["last_cookie"] == f"TOKEN={tokens[0]}"


@pytest.mark.asyncio
async def test_expired_token_signs_in_again():
    import time

    transport, state, _ = _counting_console(token_claims={"exp": int(time.time()) - 5})

    await _list(transport)
    await _list(transport)

    assert state["logins"] == 2  # one per session: an expired token is not shared


@pytest.mark.asyncio
async def test_unauthorised_request_signs_in_once_and_retries():
    transport, state, tokens = _counting_console(contacts_status=[401, 200])

    assert await _list(transport) == []

    assert state["logins"] == 2
    assert state["last_cookie"] == f"TOKEN={tokens[1]}"


@pytest.mark.asyncio
async def test_rate_limited_sign_in_backs_off_without_calling_console(monkeypatch):
    import time

    transport, state, _ = _counting_console(
        login_responses=[httpx.Response(429, headers={"retry-after": "120"})]
    )

    with pytest.raises(unifi_talk_api.UnifiTalkAPIError, match="limiting sign-ins"):
        await _list(transport)
    with pytest.raises(unifi_talk_api.UnifiTalkAPIError, match="about 2 minutes"):
        await _list(transport)
    assert state["logins"] == 1

    later = time.monotonic() + 121
    monkeypatch.setattr(unifi_talk_api.time, "monotonic", lambda: later)
    assert await _list(transport) == []
    assert state["logins"] == 2


@pytest.mark.asyncio
async def test_rejected_sign_in_is_not_retried_immediately():
    transport, state, _ = _counting_console(login_responses=[httpx.Response(401)])

    for _ in range(3):
        with pytest.raises(unifi_talk_api.UnifiTalkAPIError, match="rejected the sign-in"):
            await _list(transport)

    assert state["logins"] == 1


@pytest.mark.asyncio
async def test_concurrent_sessions_share_one_sign_in():
    import asyncio

    transport, state, _ = _counting_console()

    await asyncio.gather(*(_list(transport) for _ in range(4)))

    assert state["logins"] == 1


@pytest.mark.asyncio
async def test_changed_password_signs_in_again_without_hashing_it(monkeypatch):
    import time

    def _no_hashing(*_args, **_kwargs):
        raise AssertionError("the console password must not be hashed")

    monkeypatch.setattr(unifi_talk_api, "hashlib", _no_hashing, raising=False)
    transport, state, tokens = _counting_console(token_claims={"exp": int(time.time()) + 3600})

    await _list(transport)
    await _list(transport)
    assert state["logins"] == 1

    changed = {**SETTINGS, "console_password": "rotated"}
    async with unifi_talk_api.open_session(changed, transport=transport) as session:
        await session.list_contacts()
    assert state["logins"] == 2
    assert state["last_cookie"] == f"TOKEN={tokens[1]}"

    key = unifi_talk_api._session_key("https://192.168.1.1", "portal", "rotated")
    assert "rotated" not in key
    assert len(unifi_talk_api._sessions) == 1
