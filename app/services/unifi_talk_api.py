"""Read-only client for the unofficial Unifi Talk web API.

Ubiquiti publishes no API for Unifi Talk. This client follows the community
reverse-engineered notes at https://github.com/millsbrandon/UniFi-Talk-API:
sign in to the UniFi OS console with a local account, then call the Talk
endpoints under ``/proxy/talk/api`` with the session cookie and CSRF token.

``fetch_contacts`` only reads. ``TalkSession`` also creates, updates and
deletes contacts; it is used by the staff contact sync, which only changes
contacts it has linked to MyPortal staff.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import secrets
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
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
# UniFi OS throttles sign-in, so a session token is reused until shortly
# before it expires instead of signing in for every request.
_TOKEN_FALLBACK_LIFETIME_SECONDS = 30 * 60
_TOKEN_EXPIRY_MARGIN_SECONDS = 120
_RATE_LIMIT_BACKOFF_SECONDS = 5 * 60
_REJECTED_BACKOFF_SECONDS = 60


class UnifiTalkConfigurationError(Exception):
    """The module is missing settings needed to reach the Talk console."""


class UnifiTalkAPIError(Exception):
    """The Talk console could not be reached or refused the request."""


class _SignInBlocked(UnifiTalkAPIError):
    """Sign-in was refused; MyPortal waits ``retry_after`` seconds before trying again."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class _CachedSession:
    token: str
    csrf: str
    expires_at: float


# Per worker process, keyed by console and credentials.
_sessions: dict[tuple[str, str, str], _CachedSession] = {}
_blocked: dict[tuple[str, str, str], tuple[float, str]] = {}
_sign_in_locks: dict[tuple[str, str, str], tuple[Any, asyncio.Lock]] = {}
# The password last seen for each console login, with an opaque random id that
# stands in for it in the keys above, so a changed password gets a fresh key
# without the password itself (or a hash of it) being used as a key.
_credential_ids: dict[tuple[str, str], tuple[str, str]] = {}


def reset_session_cache() -> None:
    """Forget reused sessions and sign-in back-offs (for tests and settings changes)."""
    _sessions.clear()
    _blocked.clear()
    _sign_in_locks.clear()
    _credential_ids.clear()


def _session_key(base_url: str, username: str, password: str) -> tuple[str, str, str]:
    login = (base_url, username)
    known = _credential_ids.get(login)
    if known and hmac.compare_digest(known[0].encode(), password.encode()):
        return base_url, username, known[1]
    if known:
        stale = (base_url, username, known[1])
        _sessions.pop(stale, None)
        _blocked.pop(stale, None)
    credential_id = secrets.token_hex(16)
    _credential_ids[login] = (password, credential_id)
    return base_url, username, credential_id


def _sign_in_lock(key: tuple[str, str, str]) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = _sign_in_locks.get(key)
    if entry is None or entry[0] is not loop:
        entry = (loop, asyncio.Lock())
        _sign_in_locks[key] = entry
    return entry[1]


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


def _jwt_claims(token: str) -> Mapping[str, Any]:
    try:
        payload_segment = token.split(".")[1]
        padded = payload_segment + "=" * (-len(payload_segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (IndexError, ValueError, TypeError):
        return {}
    return claims if isinstance(claims, Mapping) else {}


def _csrf_from_jwt(token: str) -> str:
    return str(_jwt_claims(token).get("csrfToken") or "")


def _token_expires_at(token: str, now: float) -> float:
    """When to stop reusing ``token``: its ``exp`` claim less a margin, or a fallback."""
    try:
        exp = float(_jwt_claims(token).get("exp"))
    except (TypeError, ValueError):
        return now + _TOKEN_FALLBACK_LIFETIME_SECONDS
    remaining = min(exp - now, 12 * 60 * 60)
    if remaining <= 0:
        return now
    return now + remaining - min(_TOKEN_EXPIRY_MARGIN_SECONDS, remaining / 2)


def _retry_after_seconds(response: httpx.Response) -> float:
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return _RATE_LIMIT_BACKOFF_SECONDS
    return min(max(seconds, 30.0), 60.0 * 60)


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
        raise _SignInBlocked(
            "The Unifi console is limiting sign-ins (too many recent sign-in attempts).",
            _retry_after_seconds(response),
        )
    if response.status_code in {401, 403}:
        raise _SignInBlocked(
            "The Unifi console rejected the sign-in. Check the username and password "
            "of a local UniFi OS account (cloud/SSO accounts cannot sign in here).",
            _REJECTED_BACKOFF_SECONDS,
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


async def _get_talk_endpoint(session: "TalkSession", name: str) -> dict[str, Any]:
    path = f"{TALK_API_PREFIX}/{name}"
    result: dict[str, Any] = {"path": path}
    try:
        response = await session.send("GET", path)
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


def _connection_settings(settings: Mapping[str, Any]) -> tuple[str, str, str, bool]:
    base_url = normalise_console_url(settings.get("console_url"))
    username = str(settings.get("console_username") or "").strip()
    password = str(settings.get("console_password") or "")
    if not username or not password:
        raise UnifiTalkConfigurationError(
            "Unifi Talk console username and password are not configured"
        )
    return base_url, username, password, bool(settings.get("console_verify_ssl"))


def _contacts_from_payload(data: Any) -> list[dict[str, Any]]:
    """Contacts from a Talk response, whether a bare list or wrapped in an object."""
    if isinstance(data, Mapping):
        for key in ("data", "contacts", "items", "results", "list"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data] if data.get("uuid") else []
    if not isinstance(data, list):
        return []
    return [dict(item) for item in data if isinstance(item, Mapping)]


class _ConsoleAuth:
    """Signs in to the console only when no reusable session token is held."""

    def __init__(self, client: httpx.AsyncClient, base_url: str, username: str, password: str) -> None:
        self._client = client
        self._base_url = base_url
        self._username = username
        self._password = password
        self._key = _session_key(base_url, username, password)
        self._current: _CachedSession | None = None

    def _cached(self) -> _CachedSession | None:
        cached = _sessions.get(self._key)
        if cached and cached.expires_at > time.time():
            return cached
        return None

    def _check_blocked(self) -> None:
        blocked = _blocked.get(self._key)
        if not blocked:
            return
        until, reason = blocked
        remaining = until - time.monotonic()
        if remaining <= 0:
            _blocked.pop(self._key, None)
            return
        minutes = max(1, int(remaining // 60) + (1 if remaining % 60 else 0))
        raise UnifiTalkAPIError(
            f"{reason} MyPortal will not try to sign in again for about "
            f"{minutes} minute{'' if minutes == 1 else 's'}."
        )

    async def session(self, *, stale: _CachedSession | None = None) -> _CachedSession:
        """A usable session, signing in if there is none (or only ``stale``).

        Once this session has a token it keeps using it until the console
        answers 401; expiry is only checked when picking up a shared token.
        """
        if self._current and self._current is not stale:
            return self._current
        cached = self._cached()
        if cached and cached is not stale:
            self._current = cached
            return cached
        async with _sign_in_lock(self._key):
            cached = self._cached()
            if cached and cached is not stale:
                self._current = cached
                return cached
            self._check_blocked()
            try:
                token, csrf = await _sign_in(self._client, self._username, self._password)
            except _SignInBlocked as exc:
                _sessions.pop(self._key, None)
                _blocked[self._key] = (time.monotonic() + exc.retry_after, str(exc))
                raise
            finally:
                self._client.cookies.clear()
            fresh = _CachedSession(token=token, csrf=csrf, expires_at=_token_expires_at(token, time.time()))
            _sessions[self._key] = fresh
            self._current = fresh
            logger.info("Signed in to the Unifi console", console=self._base_url)
            return fresh

    def headers(self, session: _CachedSession) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Cookie": f"TOKEN={session.token}",
            "Origin": self._base_url,
        }
        if session.csrf:
            headers["X-CSRF-Token"] = session.csrf
        return headers

    def forget(self, session: _CachedSession) -> None:
        if self._current is session:
            self._current = None
        if _sessions.get(self._key) is session:
            _sessions.pop(self._key, None)


class TalkSession:
    """A signed-in session against the Talk contact API.

    Paths and bodies follow requests captured from the Talk web UI: contacts
    are created in bulk under ``contacts``, updated by numeric id under
    ``contact/{id}`` and deleted by uuid through ``contact/delete``.

    The console's session token is shared between sessions in this worker and
    reused until it expires; a 401 signs in again once and repeats the request.
    """

    def __init__(self, client: httpx.AsyncClient, auth: _ConsoleAuth) -> None:
        self._client = client
        self._auth = auth

    async def send(self, method: str, url: str, body: Any = None) -> httpx.Response:
        session = await self._auth.session()
        response = await self._client.request(
            method, url, headers=self._auth.headers(session), json=body
        )
        if response.status_code == 401:
            self._auth.forget(session)
            session = await self._auth.session(stale=session)
            response = await self._client.request(
                method, url, headers=self._auth.headers(session), json=body
            )
            if response.status_code == 401:
                self._auth.forget(session)
        updated_csrf = response.headers.get("x-updated-csrf-token")
        if updated_csrf:
            session.csrf = updated_csrf
        self._client.cookies.clear()
        return response

    async def _request(self, method: str, path: str, body: Any = None) -> Any:
        url = f"{TALK_API_PREFIX}/{path}"
        try:
            response = await self.send(method, url, body)
        except httpx.HTTPError as exc:
            raise UnifiTalkAPIError(f"Could not reach the Unifi console: {exc}") from exc
        if not response.is_success:
            raise UnifiTalkAPIError(
                f"Unifi Talk {method} {url} failed with HTTP {response.status_code}: "
                f"{response.text[:300]}"
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    async def list_contacts(self) -> list[dict[str, Any]]:
        return _contacts_from_payload(await self._request("GET", "contacts"))

    async def create_contact(self, contact: Mapping[str, Any]) -> dict[str, Any] | None:
        """Create one contact; return Talk's copy of it when the response includes it."""
        body = {"contacts": [{"id": "", "avatar_filename": "", **contact}]}
        created = _contacts_from_payload(await self._request("POST", "contacts", body))
        return next((item for item in created if item.get("uuid")), None)

    async def update_contact(
        self,
        talk_id: int,
        contact: Mapping[str, Any],
        *,
        avatar_filename: Any = None,
        picture: bytes | None = None,
    ) -> None:
        """Replace a contact's details, and its picture when ``picture`` (a PNG) is given.

        Talk stores a new picture under a name of its own choosing and answers
        with no body; read the contacts again to learn the name. Without
        ``picture``, ``avatar_filename`` keeps the current one and ``None``
        leaves the contact with none.
        """
        body = {"id": talk_id, "avatar_filename": avatar_filename, **contact}
        if picture is not None:
            body["temporary_avatar"] = base64.b64encode(picture).decode("ascii")
        await self._request("PUT", f"contact/{int(talk_id)}", body)

    async def delete_contacts(self, uuids: list[str]) -> None:
        if uuids:
            await self._request("POST", "contact/delete", {"ids": list(uuids)})


@asynccontextmanager
async def open_session(
    settings: Mapping[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[TalkSession]:
    """Yield a :class:`TalkSession`, reusing this worker's console session if valid."""

    base_url, username, password, verify = _connection_settings(settings)
    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=REQUEST_TIMEOUT,
        verify=verify,
        follow_redirects=False,
        transport=transport,
    ) as client:
        auth = _ConsoleAuth(client, base_url, username, password)
        await auth.session()
        yield TalkSession(client, auth)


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
    async with open_session(settings, transport=transport) as session:
        endpoints = {
            name: await _get_talk_endpoint(session, name)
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
