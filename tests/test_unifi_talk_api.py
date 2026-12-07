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
    [(401, "rejected the sign-in"), (429, "rate limiting")],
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
