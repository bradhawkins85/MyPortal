"""Technicians' Google calendars as free/busy time (OAuth connection).

A super admin sets up a Google OAuth client once (scheduling settings). Each
technician then connects their own Google account from their profile and
chooses which of its calendars count as busy. The scopes only allow listing
calendars and reading free/busy: Google never gives MyPortal event titles,
attendees or places.

The OAuth ``state`` is a single-use server-side transaction bound to the
technician and their session (:mod:`app.services.m365_oauth_transactions`),
which also keeps the PKCE verifier off the browser. Refresh tokens are stored
encrypted. A refresh Google refuses with ``invalid_grant`` (revoked, expired
or password changed) marks the connection ``needs_reconnect``.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

import httpx
from loguru import logger

from app.repositories import google_calendars as google_repo
from app.security.encryption import decrypt_secret, encrypt_secret
from app.services import m365_oauth_transactions as oauth_transactions
from app.services.scheduling import Settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CALENDAR_LIST_URL = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
SCOPES = (
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.freebusy",
)
CALLBACK_PATH = "/admin/profile/google-calendar/callback"
FLOW = "google_calendar"
TIMEOUT = 15.0
MAX_CALENDARS = 50


class GoogleError(Exception):
    """Google refused or failed a request."""


class GoogleReconnectRequired(GoogleError):
    """The technician must connect their Google account again."""


def redirect_uri(portal_url: str) -> str:
    return portal_url.rstrip("/") + CALLBACK_PATH


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorization_url(*, client_id: str, redirect_uri: str, state: str, code_challenge: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    })


async def start(*, user_id: int, session_id: int) -> tuple[str, str]:
    """Begin a connection: returns the ``state`` to send and the PKCE challenge."""

    verifier, challenge = pkce_pair()
    state = await oauth_transactions.create(flow=FLOW, user_id=user_id, session_id=session_id, verifier=verifier)
    return state, challenge


async def finish(state: str | None, *, user_id: int, session_id: int) -> str | None:
    """Consume the ``state`` for this technician and session; the PKCE verifier, or ``None`` if it doesn't match."""

    if not state:
        return None
    transaction = await oauth_transactions.consume(state)
    if not transaction or transaction.get("flow") != FLOW:
        return None
    if int(transaction.get("user_id") or 0) != user_id or int(transaction.get("session_id") or 0) != session_id:
        return None
    verifier = transaction.get("verifier")
    return verifier if isinstance(verifier, str) and verifier else None


def _client_secret(settings: Settings) -> str:
    if not settings.google_configured:
        raise GoogleError("Google Calendar isn't set up.")
    return decrypt_secret(settings.google_client_secret_enc or "")


def _error(response: httpx.Response) -> tuple[str, str]:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    error = body.get("error")
    if isinstance(error, dict):  # Calendar API errors
        return str(error.get("status") or error.get("code") or ""), str(error.get("message") or "")
    return str(error or ""), str(body.get("error_description") or "")


async def _post_token(form: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        return await client.post(TOKEN_URL, data=form, headers={"Accept": "application/json"})


async def exchange_code(code: str, *, verifier: str, redirect_uri: str, settings: Settings) -> dict[str, Any]:
    response = await _post_token({
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
        "redirect_uri": redirect_uri, "client_id": settings.google_client_id or "",
        "client_secret": _client_secret(settings),
    })
    if response.status_code != 200:
        error, description = _error(response)
        raise GoogleError(f"Google refused the connection: {description or error or response.status_code}")
    data = response.json()
    if not data.get("refresh_token") or not data.get("access_token"):
        raise GoogleError("Google didn't return an offline token. Try connecting again.")
    return data


async def access_token(user_id: int, settings: Settings) -> str:
    """A fresh access token for the technician's connection."""

    row = await google_repo.get(user_id)
    if not row:
        raise GoogleReconnectRequired("Google Calendar isn't connected.")
    response = await _post_token({
        "grant_type": "refresh_token", "refresh_token": decrypt_secret(row["refresh_token"]),
        "client_id": settings.google_client_id or "", "client_secret": _client_secret(settings),
    })
    if response.status_code != 200:
        error, description = _error(response)
        # invalid_client is the admin's OAuth client, not this technician's connection.
        if error in {"invalid_grant", "unauthorized_client"}:
            message = "Google no longer accepts this connection. Connect your Google account again."
            await google_repo.set_status(user_id, "needs_reconnect", error=message)
            raise GoogleReconnectRequired(message)
        raise GoogleError(f"Google refused a token refresh: {description or error or response.status_code}")
    token = response.json().get("access_token")
    if not token:
        raise GoogleError("Google didn't return an access token.")
    return str(token)


async def list_calendars(token: str) -> list[dict[str, Any]]:
    """The account's calendars whose free/busy can be read: ``[{"id", "summary", "primary"}]``."""

    calendars: list[dict[str, Any]] = []
    params: dict[str, str] = {"minAccessRole": "freeBusyReader", "maxResults": "250"}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for _ in range(4):
            response = await client.get(CALENDAR_LIST_URL, params=params,
                                        headers={"Authorization": f"Bearer {token}"})
            if response.status_code != 200:
                error, description = _error(response)
                raise GoogleError(f"Google wouldn't list calendars: {description or error or response.status_code}")
            data = response.json()
            for item in data.get("items") or []:
                if isinstance(item, Mapping) and item.get("id") and not item.get("deleted"):
                    calendars.append({"id": str(item["id"]),
                                      "summary": str(item.get("summaryOverride") or item.get("summary") or item["id"]),
                                      "primary": bool(item.get("primary"))})
            if not data.get("nextPageToken") or len(calendars) >= MAX_CALENDARS:
                break
            params["pageToken"] = str(data["nextPageToken"])
    calendars.sort(key=lambda item: (not item["primary"], item["summary"].lower()))
    return calendars[:MAX_CALENDARS]


async def revoke(refresh_token: str) -> None:
    """Ask Google to revoke the token; failures are logged, not raised."""

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(REVOKE_URL, data={"token": refresh_token})
        if response.status_code not in (200, 400):  # 400: already revoked
            logger.warning("Google token revoke returned {}", response.status_code)
    except httpx.HTTPError as exc:
        logger.warning("Google token revoke failed: {}", exc)


async def connect(user_id: int, code: str, *, verifier: str, redirect_uri: str, settings: Settings) -> dict[str, Any]:
    """Exchange the code, list calendars and store the connection (primary calendar counts as busy)."""

    tokens = await exchange_code(code, verifier=verifier, redirect_uri=redirect_uri, settings=settings)
    calendars = await list_calendars(str(tokens["access_token"]))
    primary = next((item for item in calendars if item["primary"]), None)
    previous = await google_repo.get(user_id)
    known = {item["id"] for item in calendars}
    selected = [item for item in (previous or {}).get("selected_calendar_ids", []) if item in known]
    if not selected and primary:
        selected = [primary["id"]]
    await google_repo.save_connection(user_id, google_email=primary["id"] if primary else None,
                                      refresh_token_enc=encrypt_secret(str(tokens["refresh_token"])),
                                      calendars=calendars, selected_calendar_ids=selected)
    return {"google_email": primary["id"] if primary else None, "calendars": calendars, "selected": selected}


async def disconnect(user_id: int) -> bool:
    """Revoke and forget the technician's connection. Returns whether there was one."""

    from app.repositories import appointments as appointments_repo

    row = await google_repo.get(user_id)
    if row:
        try:
            await revoke(decrypt_secret(row["refresh_token"]))
        except Exception as exc:  # noqa: BLE001 - forgetting the token matters more
            logger.warning("Could not revoke Google token for user {}: {}", user_id, exc)
        await google_repo.delete(user_id)
    await appointments_repo.clear_busy_times(source="google", technician_user_id=user_id)
    return bool(row)


def profile_state(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the profile card shows (no tokens)."""

    if not row:
        return {"connected": False}
    selected = set(row.get("selected_calendar_ids") or [])
    return {
        "connected": True,
        "google_email": row.get("google_email") or "",
        "needs_reconnect": row.get("status") == "needs_reconnect",
        "synced_at": row.get("synced_at"),
        "sync_error": row.get("sync_error") or "",
        "calendars": [{**item, "selected": item.get("id") in selected} for item in row.get("calendars") or []],
    }
