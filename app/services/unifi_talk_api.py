"""Read-only client for the unofficial Unifi Talk web API.

Ubiquiti publishes no API for Unifi Talk. This client follows the community
reverse-engineered notes at https://github.com/millsbrandon/UniFi-Talk-API:
sign in to the UniFi OS console with a local account, then call the Talk
endpoints under ``/proxy/talk/api`` with the session cookie and CSRF token.

Only the sign-in request is a POST. Everything this module reads from Talk is
a GET; it never creates, changes or deletes anything on the phone system.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx
from loguru import logger

LOGIN_PATH = "/api/auth/login"
TALK_API_PREFIX = "/proxy/talk/api"
CONTACT_ENDPOINTS: tuple[str, ...] = ("contacts", "contact_list")
REQUEST_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
# Whole sign-in + reads must finish inside nginx's 60s /api/ proxy timeout,
# otherwise nginx answers 504 and shows its "upgrade in progress" page.
OVERALL_TIMEOUT_SECONDS = 45.0
_MAX_TEXT_PREVIEW = 2000


class UnifiTalkConfigurationError(Exception):
    """The module is missing settings needed to reach the Talk console."""


class UnifiTalkAPIError(Exception):
    """The Talk console could not be reached or refused the request."""


def normalise_console_url(value: Any) -> str:
    """Return ``scheme://host[:port]`` for the console, defaulting to https."""

    raw = str(value or "").strip()
    if not raw:
        raise UnifiTalkConfigurationError("Unifi Talk console URL is not configured")
    if "://" not in raw:
        raw = f"https://{raw}"
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise UnifiTalkConfigurationError(
            "Unifi Talk console URL must be an http(s) address such as https://192.168.1.1"
        )
    return f"{parts.scheme}://{parts.netloc}"


def _csrf_from_jwt(token: str) -> str:
    try:
        payload_segment = token.split(".")[1]
        padded = payload_segment + "=" * (-len(payload_segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (IndexError, ValueError, TypeError):
        return ""
    if not isinstance(claims, Mapping):
        return ""
    return str(claims.get("csrfToken") or "")


def _summarise_payload(data: Any) -> dict[str, Any]:
    """Describe an unknown JSON shape so the contact format can be learned."""

    items: Any = data
    container_key: str | None = None
    if isinstance(data, Mapping):
        for key in ("data", "contacts", "items", "results", "list"):
            if isinstance(data.get(key), list):
                items = data[key]
                container_key = key
                break
    if not isinstance(items, list):
        return {
            "type": type(data).__name__,
            "top_level_keys": sorted(data.keys()) if isinstance(data, Mapping) else None,
        }
    first = next((item for item in items if isinstance(item, Mapping)), None)
    return {
        "type": "list",
        "container_key": container_key,
        "count": len(items),
        "item_keys": sorted(first.keys()) if first else [],
    }


def _set_cookies(response: httpx.Response) -> dict[str, str]:
    """Read cookies straight from Set-Cookie headers.

    httpx's cookie jar silently drops cookies whose Domain does not match the
    host that was requested, which would lose the console's session token.
    """

    cookies: dict[str, str] = {}
    for header in response.headers.get_list("set-cookie"):
        name, sep, rest = header.partition("=")
        if sep and name.strip():
            cookies[name.strip()] = rest.split(";", 1)[0].strip()
    return cookies


def _describe_sign_in_response(response: httpx.Response, cookies: Mapping[str, str]) -> str:
    content_type = response.headers.get("content-type", "").split(";", 1)[0] or "none"
    cookie_names = ", ".join(sorted(cookies)) or "none"
    return (
        f"The console answered HTTP {response.status_code} with content type "
        f"{content_type} and set cookies: {cookie_names}. Check that the console "
        "URL points at the UniFi OS console itself (not a proxy or the UniFi "
        "Network application on another port)."
    )


async def _sign_in(
    client: httpx.AsyncClient, username: str, password: str
) -> tuple[str, str]:
    try:
        response = await client.post(
            LOGIN_PATH,
            json={"username": username, "password": password, "rememberMe": False},
        )
    except httpx.HTTPError as exc:
        raise UnifiTalkAPIError(f"Could not reach the Unifi console: {exc}") from exc

    if response.status_code == 429:
        raise UnifiTalkAPIError(
            "The Unifi console is rate limiting sign-in after repeated failures. "
            "Wait a few minutes before trying again."
        )
    if response.status_code in {401, 403}:
        raise UnifiTalkAPIError(
            "The Unifi console rejected the sign-in. Check the username and password "
            "of a local UniFi OS account (cloud/SSO accounts cannot sign in here)."
        )
    if response.is_redirect:
        location = response.headers.get("location") or "another address"
        raise UnifiTalkAPIError(
            f"The Unifi console redirected sign-in (HTTP {response.status_code}) to "
            f"{location}. Set the console URL to the address it redirects to, "
            "usually the https:// form."
        )
    if response.status_code >= 400:
        raise UnifiTalkAPIError(
            f"Unifi console sign-in failed with HTTP {response.status_code}"
        )

    cookies = _set_cookies(response)
    token = cookies.get("TOKEN", "")
    if not token:
        raise UnifiTalkAPIError(
            "The Unifi console accepted the sign-in but returned no session token. "
            + _describe_sign_in_response(response, cookies)
        )
    csrf = (
        response.headers.get("x-updated-csrf-token")
        or response.headers.get("x-csrf-token")
        or _csrf_from_jwt(token)
    )
    return token, csrf


async def _get_talk_endpoint(
    client: httpx.AsyncClient, name: str, headers: Mapping[str, str]
) -> dict[str, Any]:
    path = f"{TALK_API_PREFIX}/{name}"
    result: dict[str, Any] = {"path": path}
    try:
        response = await client.get(path, headers=dict(headers))
    except httpx.HTTPError as exc:
        result.update(ok=False, status_code=None, error=str(exc))
        return result
    result["status_code"] = response.status_code
    result["ok"] = response.is_success
    try:
        data = response.json()
    except ValueError:
        result["data"] = None
        result["text"] = response.text[:_MAX_TEXT_PREVIEW]
        return result
    result["data"] = data
    result["summary"] = _summarise_payload(data)
    return result


async def fetch_contacts(
    settings: Mapping[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Read the Talk contact endpoints, giving up after ``OVERALL_TIMEOUT_SECONDS``."""

    try:
        return await asyncio.wait_for(
            _fetch_contacts(settings, transport=transport),
            timeout=OVERALL_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        raise UnifiTalkAPIError(
            f"The Unifi console did not answer within {int(OVERALL_TIMEOUT_SECONDS)} seconds"
        ) from exc


async def _fetch_contacts(
    settings: Mapping[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Sign in to the console and GET each known Talk contact endpoint.

    Returns the raw JSON from each endpoint alongside a short summary of its
    shape. Endpoint failures are reported per endpoint rather than raised, so
    one unsupported path does not hide the other.
    """

    base_url = normalise_console_url(settings.get("console_url"))
    username = str(settings.get("console_username") or "").strip()
    password = str(settings.get("console_password") or "")
    if not username or not password:
        raise UnifiTalkConfigurationError(
            "Unifi Talk console username and password are not configured"
        )
    verify = bool(settings.get("console_verify_ssl"))

    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=REQUEST_TIMEOUT,
        verify=verify,
        follow_redirects=False,
        transport=transport,
    ) as client:
        token, csrf = await _sign_in(client, username, password)
        client.cookies.clear()
        headers = {"Accept": "application/json", "Cookie": f"TOKEN={token}"}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        endpoints = {
            name: await _get_talk_endpoint(client, name, headers)
            for name in CONTACT_ENDPOINTS
        }

    logger.info(
        "Read Unifi Talk contact endpoints",
        console=base_url,
        statuses={name: item.get("status_code") for name, item in endpoints.items()},
    )
    return {
        "console_url": base_url,
        "ok": any(item.get("ok") for item in endpoints.values()),
        "endpoints": endpoints,
    }
