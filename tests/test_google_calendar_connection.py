"""Technicians connect a Google account so its calendars' free/busy counts as busy time."""

from __future__ import annotations

import json
from datetime import datetime
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.database import db
from app.repositories import appointments as repo
from app.repositories import google_calendars as google_repo
from app.security.encryption import decrypt_secret, encrypt_secret
from app.services import google_calendar, scheduling

SETTINGS = scheduling.Settings(timezone="UTC", google_client_id="client-1.apps.googleusercontent.com",
                               google_client_secret="shh-secret")
TECH = {"id": 3, "first_name": "Alex", "email": "alex@msp.example", "is_super_admin": False}
CALENDARS = {"items": [
    {"id": "alex@gmail.com", "summary": "Alex", "primary": True, "accessRole": "owner"},
    {"id": "family123@group.calendar.google.com", "summary": "Family", "accessRole": "reader"},
]}


class Store:
    """Stands in for the technician_google_calendars table."""

    def __init__(self, monkeypatch):
        self.rows: dict[int, dict] = {}
        monkeypatch.setattr(google_repo, "get", AsyncMock(side_effect=self.get))
        monkeypatch.setattr(google_repo, "save_connection", AsyncMock(side_effect=self.save_connection))
        monkeypatch.setattr(google_repo, "set_selected", AsyncMock(side_effect=self.set_selected))
        monkeypatch.setattr(google_repo, "set_status", AsyncMock(side_effect=self.set_status))
        monkeypatch.setattr(google_repo, "delete", AsyncMock(side_effect=lambda user_id: self.rows.pop(user_id, None)))

    async def get(self, user_id):
        row = self.rows.get(int(user_id))
        return dict(row) if row else None

    async def save_connection(self, user_id, *, google_email, refresh_token_enc, calendars, selected_calendar_ids):
        self.rows[user_id] = {"user_id": user_id, "google_email": google_email, "refresh_token": refresh_token_enc,
                              "calendars": calendars, "selected_calendar_ids": selected_calendar_ids,
                              "status": "connected", "synced_at": None, "sync_error": None}

    async def set_selected(self, user_id, ids):
        self.rows[user_id]["selected_calendar_ids"] = list(ids)

    async def set_status(self, user_id, status_value, *, error=None):
        self.rows[user_id].update(status=status_value, sync_error=error)


@pytest.fixture
def store(monkeypatch):
    return Store(monkeypatch)


@pytest.fixture
def client(monkeypatch, store):
    from app.features.scheduling import routes

    transactions: dict[str, dict] = {}

    async def create(**context):
        key = f"tx{len(transactions)}"
        transactions[key] = context
        return key

    async def consume(key):
        return transactions.pop(key, None)

    monkeypatch.setattr(google_calendar.oauth_transactions, "create", create)
    monkeypatch.setattr(google_calendar.oauth_transactions, "consume", consume)
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_helpdesk_page=AsyncMock(return_value=(dict(TECH), None))))
    monkeypatch.setattr(routes, "_session_id", AsyncMock(return_value=77))
    monkeypatch.setattr(routes, "_portal_url", lambda: "https://portal.example.com")
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=SETTINGS))
    monkeypatch.setattr(scheduling, "list_technicians", AsyncMock(return_value=[TECH]))
    monkeypatch.setattr(routes.audit_service, "log_action", AsyncMock())
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app, follow_redirects=False)


def _connect(client):
    response = client.get("/admin/profile/google-calendar/connect")
    assert response.status_code in (302, 303, 307), response.text
    return parse_qs(urlsplit(response.headers["location"]).query)


def test_authorization_url_asks_only_for_free_busy():
    url = google_calendar.authorization_url(client_id="cid", redirect_uri="https://p/cb", state="s",
                                            code_challenge="c")
    query = parse_qs(urlsplit(url).query)
    assert query["scope"] == [" ".join(google_calendar.SCOPES)]
    assert set(google_calendar.SCOPES) == {"https://www.googleapis.com/auth/calendar.calendarlist.readonly",
                                           "https://www.googleapis.com/auth/calendar.freebusy"}
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"] and query["code_challenge"] == ["c"]
    assert query["include_granted_scopes"] == ["false"]


def test_connect_redirects_to_google_with_pkce(client):
    query = _connect(client)
    assert query["client_id"] == [SETTINGS.google_client_id]
    assert query["redirect_uri"] == ["https://portal.example.com/admin/profile/google-calendar/callback"]
    assert query["state"] and query["code_challenge"]


@respx.mock
def test_callback_with_wrong_state_stores_nothing(client, store):
    _connect(client)
    token = respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={}))
    response = client.get("/admin/profile/google-calendar/callback", params={"state": "forged", "code": "c"})
    assert response.status_code == 400
    assert not token.called and store.rows == {}


@respx.mock
def test_callback_stores_encrypted_token_and_preselects_primary(client, store):
    state = _connect(client)["state"][0]
    token = respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={
        "access_token": "at-1", "refresh_token": "rt-secret", "expires_in": 3600}))
    respx.get(google_calendar.CALENDAR_LIST_URL).mock(return_value=httpx.Response(200, json=CALENDARS))
    response = client.get("/admin/profile/google-calendar/callback", params={"state": state, "code": "auth-code"})
    assert response.status_code == 303 and response.headers["location"].startswith("/admin/profile")
    sent = parse_qs(token.calls[0].request.content.decode())
    assert sent["code"] == ["auth-code"] and sent["code_verifier"][0] and sent["grant_type"] == ["authorization_code"]
    assert sent["client_secret"] == ["shh-secret"]
    row = store.rows[3]
    assert row["refresh_token"] != "rt-secret" and decrypt_secret(row["refresh_token"]) == "rt-secret"
    assert row["google_email"] == "alex@gmail.com"
    assert [c["id"] for c in row["calendars"]] == ["alex@gmail.com", "family123@group.calendar.google.com"]
    assert row["selected_calendar_ids"] == ["alex@gmail.com"]
    # the state is single use
    again = client.get("/admin/profile/google-calendar/callback", params={"state": state, "code": "auth-code"})
    assert again.status_code == 400


def test_callback_refused_for_another_session(client, store, monkeypatch):
    from app.features.scheduling import routes

    state = _connect(client)["state"][0]
    monkeypatch.setattr(routes, "_session_id", AsyncMock(return_value=78))
    assert client.get("/admin/profile/google-calendar/callback",
                      params={"state": state, "code": "c"}).status_code == 400
    assert store.rows == {}


def test_callback_when_google_says_no(client, store):
    state = _connect(client)["state"][0]
    response = client.get("/admin/profile/google-calendar/callback", params={"state": state, "error": "access_denied"})
    assert response.status_code == 303 and store.rows == {}


def _connected(store):
    store.rows[3] = {"user_id": 3, "google_email": "alex@gmail.com", "refresh_token": encrypt_secret("rt-secret"),
                     "calendars": [{"id": "alex@gmail.com", "summary": "Alex", "primary": True},
                                   {"id": "fam@group.calendar.google.com", "summary": "Family", "primary": False}],
                     "selected_calendar_ids": ["alex@gmail.com"], "status": "connected"}


def test_selecting_calendars_only_from_the_stored_list(client, store):
    _connected(store)
    ok = client.post("/admin/profile/google-calendar/calendars",
                     data={"calendar_id": ["alex@gmail.com", "fam@group.calendar.google.com"]})
    assert ok.status_code == 303
    assert store.rows[3]["selected_calendar_ids"] == ["alex@gmail.com", "fam@group.calendar.google.com"]
    bad = client.post("/admin/profile/google-calendar/calendars", data={"calendar_id": ["someone-else@gmail.com"]})
    assert bad.status_code == 400
    assert store.rows[3]["selected_calendar_ids"] == ["alex@gmail.com", "fam@group.calendar.google.com"]


@respx.mock
def test_disconnect_revokes_and_clears_google_busy_only(client, store, monkeypatch):
    _connected(store)
    revoke = respx.post(google_calendar.REVOKE_URL).mock(return_value=httpx.Response(200))
    cleared = AsyncMock()
    monkeypatch.setattr(repo, "clear_busy_times", cleared)
    response = client.post("/admin/profile/google-calendar/disconnect")
    assert response.status_code == 303
    assert parse_qs(revoke.calls[0].request.content.decode())["token"] == ["rt-secret"]
    assert 3 not in store.rows
    cleared.assert_awaited_once_with(source="google", technician_user_id=3)


def test_non_technicians_cannot_connect(client, monkeypatch):
    monkeypatch.setattr(scheduling, "list_technicians", AsyncMock(return_value=[]))
    assert client.get("/admin/profile/google-calendar/connect").status_code == 403


def test_connect_needs_google_set_up(client, monkeypatch):
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=scheduling.Settings()))
    assert client.get("/admin/profile/google-calendar/connect").status_code == 303


@respx.mock
@pytest.mark.asyncio
async def test_access_token_marks_revoked_connection(store):
    _connected(store)
    respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(400, json={
        "error": "invalid_grant", "error_description": "Token has been expired or revoked."}))
    with pytest.raises(google_calendar.GoogleReconnectRequired):
        await google_calendar.access_token(3, SETTINGS)
    assert store.rows[3]["status"] == "needs_reconnect"


@respx.mock
@pytest.mark.asyncio
async def test_access_token_refreshes(store):
    _connected(store)
    route = respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={
        "access_token": "fresh", "expires_in": 3600}))
    assert await google_calendar.access_token(3, SETTINGS) == "fresh"
    sent = parse_qs(route.calls[0].request.content.decode())
    assert sent["grant_type"] == ["refresh_token"] and sent["refresh_token"] == ["rt-secret"]


def test_google_settings_page_no_longer_accepts_the_client(client):
    assert not any(getattr(route, "path", "") == "/admin/schedule/google-settings" for route in client.app.routes)


@pytest.mark.asyncio
async def test_google_client_comes_from_env(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(scheduling, "refresh_kinds", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "get_settings", AsyncMock(return_value={
        "google_client_id": "db-client", "google_client_secret": "db-secret"}))
    monkeypatch.setattr(get_settings(), "google_calendar_client_id", " env-client.apps.googleusercontent.com ")
    monkeypatch.setattr(get_settings(), "google_calendar_client_secret", "env-secret")
    settings = await scheduling.load_settings()
    assert settings.google_client_id == "env-client.apps.googleusercontent.com"
    assert settings.google_client_secret == "env-secret" and settings.google_configured
    assert "env-secret" not in repr(settings)
    monkeypatch.setattr(get_settings(), "google_calendar_client_secret", "")
    assert not (await scheduling.load_settings()).google_configured


def _render_settings_card(settings):
    from jinja2 import Environment, FileSystemLoader

    env = Environment(loader=FileSystemLoader("app/templates"))
    return env.get_template("scheduling/_google_settings.html").render(
        settings=settings, google_redirect_uri="https://portal.example.com/admin/profile/google-calendar/callback",
        google_summary={"connected": 2, "needs_reconnect": 1}, csrf_token=lambda: "t",
        request=SimpleNamespace(state=SimpleNamespace(csrf_token="t")))


def test_settings_card_points_to_env_not_a_form():
    html = _render_settings_card(SETTINGS)
    assert "shh-secret" not in html and "<form" not in html and 'name="google_client' not in html
    assert "GOOGLE_CALENDAR_CLIENT_ID" in html and "GOOGLE_CALENDAR_CLIENT_SECRET" in html
    assert "2 technicians connected; 1 needs to reconnect" in html
    assert "https://portal.example.com/admin/profile/google-calendar/callback" in html
    assert "Off. Google Calendar isn't set up." in _render_settings_card(scheduling.Settings())


def test_profile_card_lists_calendars_and_reconnect_state():
    from jinja2 import Environment, FileSystemLoader

    env = Environment(loader=FileSystemLoader("app/templates"))
    template = env.get_template("scheduling/_google_profile.html")
    connection = google_calendar.profile_state({
        "google_email": "alex@gmail.com", "status": "needs_reconnect", "synced_at": None, "sync_error": "revoked",
        "calendars": [{"id": "alex@gmail.com", "summary": "Alex", "primary": True}],
        "selected_calendar_ids": ["alex@gmail.com"]})
    html = template.render(google=connection, request=SimpleNamespace(state=SimpleNamespace(csrf_token="t")),
                           csrf_token=lambda: "t")
    assert "Count as busy" in html and 'value="alex@gmail.com" checked' in html
    assert "Reconnect" in html and "/admin/profile/google-calendar/disconnect" in html


@pytest.mark.asyncio
async def test_repository_queries_bind_every_value(monkeypatch):
    calls = []

    async def capture(sql, params=None):
        calls.append((sql, tuple(params or ())))
        return 1

    for name in ("execute", "execute_rowcount"):
        monkeypatch.setattr(db, name, capture)
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: calls.append(
        (sql, tuple(params or ()))) or None))
    monkeypatch.setattr(db, "fetch_all", AsyncMock(side_effect=lambda sql, params=None: calls.append(
        (sql, tuple(params or ()))) or []))
    await google_repo.get(3)
    await google_repo.save_connection(3, google_email="a@b", refresh_token_enc="x", calendars=[{"id": "a"}],
                                      selected_calendar_ids=["a"])
    await google_repo.set_selected(3, ["a"])
    await google_repo.set_status(3, "connected", error=None)
    await google_repo.delete(3)
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql


def test_migration_runs_on_sqlite():
    connection = sqlite3.connect(":memory:")
    for table in ("tickets", "companies", "users"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for name in ("582_technician_scheduling.sql", "618_google_calendar_connections.sql"):
        for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(Path("migrations", name).read_text("utf-8"))):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))
    connection.execute("INSERT INTO users (id) VALUES (3)")
    connection.execute("INSERT INTO technician_google_calendars (user_id, refresh_token, calendars) VALUES (3, 'x', ?)",
                       (json.dumps([]),))
    assert connection.execute("SELECT status FROM technician_google_calendars").fetchone() == ("connected",)
    connection.execute("UPDATE scheduling_settings SET google_client_id = 'c' WHERE id = 1")


def test_profile_shows_google_card_in_integrations():
    profile = Path("app/templates/admin/profile.html").read_text(encoding="utf-8")
    assert "or profile_google_calendar %}" in profile
    assert '{% include "scheduling/_google_profile.html" %}' in profile


@pytest.mark.asyncio
async def test_profile_card_only_for_technicians_once_set_up(monkeypatch, store):
    from app import main

    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=SETTINGS))
    monkeypatch.setattr(scheduling, "list_technicians", AsyncMock(return_value=[TECH]))
    assert (await main._profile_google_calendar(TECH)) == {"connected": False}
    monkeypatch.setattr(scheduling, "list_technicians", AsyncMock(return_value=[]))
    assert await main._profile_google_calendar(TECH) is None
    monkeypatch.setattr(scheduling, "list_technicians", AsyncMock(return_value=[TECH]))
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=scheduling.Settings()))
    assert await main._profile_google_calendar(TECH) is None


@pytest.mark.asyncio
async def test_turning_google_off_clears_its_busy_time(monkeypatch):
    clear = AsyncMock()
    monkeypatch.setattr(repo, "clear_busy_times", clear)
    monkeypatch.setattr(google_repo, "list_all", AsyncMock(return_value=[]))
    now = datetime(2026, 12, 1)
    await google_calendar.sync_all(SETTINGS, start=now, end=now, now=now)
    clear.assert_not_awaited()  # still on: the busy time stays
    await google_calendar.sync_all(scheduling.Settings(), start=now, end=now, now=now)
    clear.assert_awaited_once_with(source="google")


def test_migration_clears_the_stored_google_client():
    sql = Path("migrations", "619_clear_google_client_from_scheduling_settings.sql").read_text("utf-8")
    assert "-- phase: data" in sql
    assert "SET google_client_id = NULL, google_client_secret = NULL" in sql
