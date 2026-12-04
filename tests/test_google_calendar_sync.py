"""Google free/busy is imported as each technician's busy time (source 'google'), next to Microsoft 365's."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from app.core.database import db
from app.repositories import appointments as repo
from app.repositories import google_calendars as google_repo
from app.security.encryption import encrypt_secret
from app.services import google_calendar, scheduling

NOW = datetime(2026, 12, 7, 0, 0)
START, END = NOW - timedelta(days=1), NOW + timedelta(days=60)
GOOGLE_ONLY = scheduling.Settings(timezone="UTC", google_client_id="cid",
                                  google_client_secret="secret")


def _row(user_id, *, selected=("primary@gmail.com",), status="connected", token="rt"):
    return {"user_id": user_id, "google_email": "primary@gmail.com", "refresh_token": encrypt_secret(token),
            "calendars": [{"id": "primary@gmail.com", "summary": "Me", "primary": True},
                          {"id": "fam@group.calendar.google.com", "summary": "Family", "primary": False}],
            "selected_calendar_ids": list(selected), "status": status, "synced_at": None, "sync_error": None}


def _freebusy(calendars, errors=None):
    body = {"kind": "calendar#freeBusy", "calendars": {}}
    for calendar_id, busy in calendars.items():
        body["calendars"][calendar_id] = {"busy": [{"start": s, "end": e} for s, e in busy]}
    for calendar_id, reason in (errors or {}).items():
        body["calendars"][calendar_id] = {"errors": [{"domain": "global", "reason": reason}]}
    return httpx.Response(200, json=body)


@respx.mock
@pytest.mark.asyncio
async def test_free_busy_merges_calendars_into_utc_blocks():
    route = respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy({
        "a": [("2026-12-07T23:00:00Z", "2026-12-08T00:00:00Z"), ("2026-12-08T10:30:00+10:00", "2026-12-08T10:45:00+10:00")],
        "b": [("2026-12-07T23:30:00Z", "2026-12-08T01:00:00Z")],
    }))
    blocks = await google_calendar.free_busy("tok", ["a", "b"], datetime(2026, 12, 7), datetime(2026, 12, 9))
    assert blocks == [(datetime(2026, 12, 7, 23, 0), datetime(2026, 12, 8, 1, 0), "busy")]
    body = json.loads(route.calls[0].request.content)
    assert body["items"] == [{"id": "a"}, {"id": "b"}]
    assert body["timeMin"] == "2026-12-07T00:00:00Z" and body["timeMax"] == "2026-12-09T00:00:00Z"
    assert route.calls[0].request.headers["authorization"] == "Bearer tok"


@respx.mock
@pytest.mark.asyncio
async def test_free_busy_splits_long_windows():
    route = respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy({"a": []}))
    await google_calendar.free_busy("tok", ["a"], START, END)
    windows = [json.loads(call.request.content) for call in route.calls]
    assert len(windows) > 1 and windows[0]["timeMin"] == "2026-12-06T00:00:00Z"
    assert windows[-1]["timeMax"] == "2027-02-05T00:00:00Z"
    for first, second in zip(windows, windows[1:]):
        assert first["timeMax"] == second["timeMin"]


@pytest.fixture
def google(monkeypatch):
    rows = {3: _row(3), 4: _row(4, token="rt-4")}
    replaced, synced = [], {}

    async def replace(technician_user_id, start, end, blocks, *, synced_at, source="m365"):
        replaced.append((technician_user_id, source, list(blocks)))

    async def record_sync(user_id, *, synced_at, error):
        synced[user_id] = (synced_at, error)

    async def set_status(user_id, status_value, *, error=None):
        rows[user_id].update(status=status_value, sync_error=error)

    monkeypatch.setattr(google_repo, "list_all", AsyncMock(side_effect=lambda: [dict(r) for r in rows.values()]))
    monkeypatch.setattr(google_repo, "get", AsyncMock(side_effect=lambda user_id: dict(rows[user_id])
                                                      if user_id in rows else None))
    monkeypatch.setattr(google_repo, "record_sync", record_sync)
    monkeypatch.setattr(google_repo, "set_status", set_status)
    monkeypatch.setattr(repo, "replace_busy_times", replace)
    monkeypatch.setattr(repo, "record_busy_sync", AsyncMock())
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=GOOGLE_ONLY))
    return {"rows": rows, "replaced": replaced, "synced": synced}


def _tokens(request):
    form = dict(item.split("=") for item in request.content.decode().split("&"))
    if form.get("refresh_token") == "rt-4":
        return httpx.Response(400, json={"error": "invalid_grant"})
    return httpx.Response(200, json={"access_token": "at"})


@respx.mock
@pytest.mark.asyncio
async def test_google_imports_without_microsoft_365_and_one_revoked_user_does_not_stop_others(google):
    respx.post(google_calendar.TOKEN_URL).mock(side_effect=_tokens)
    freebusy = respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy({
        "primary@gmail.com": [("2026-12-07T01:00:00Z", "2026-12-07T02:00:00Z")]}))
    assert await scheduling.sync_busy_times(now=NOW) == 1
    assert google["replaced"][0][0] == 3 and google["replaced"][0][1] == "google"
    assert (datetime(2026, 12, 7, 1), datetime(2026, 12, 7, 2), "busy") in google["replaced"][0][2]
    # user 4's token was revoked: marked, and their existing google blocks are left alone
    assert all(user_id != 4 for user_id, *_ in google["replaced"])
    assert google["rows"][4]["status"] == "needs_reconnect"
    assert google["synced"][3] == (NOW, None)
    # only the selected calendar is asked about
    assert all(json.loads(call.request.content)["items"] == [{"id": "primary@gmail.com"}] for call in freebusy.calls)


@respx.mock
@pytest.mark.asyncio
async def test_connections_needing_reconnect_are_skipped(google):
    google["rows"][3]["status"] = "needs_reconnect"
    del google["rows"][4]
    token = respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "at"}))
    assert await scheduling.sync_busy_times(now=NOW) == 0
    assert not token.called and google["replaced"] == []


@respx.mock
@pytest.mark.asyncio
async def test_no_calendars_selected_clears_google_blocks(google):
    google["rows"][3]["selected_calendar_ids"] = []
    del google["rows"][4]
    freebusy = respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy({}))
    await google_calendar.sync_user(3, GOOGLE_ONLY, start=START, end=END, now=NOW)
    assert google["replaced"] == [(3, "google", [])] and not freebusy.called


@respx.mock
@pytest.mark.asyncio
async def test_a_calendar_error_is_recorded_not_fatal(google):
    google["rows"][3]["selected_calendar_ids"] = ["primary@gmail.com", "fam@group.calendar.google.com"]
    respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "at"}))
    respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy(
        {"primary@gmail.com": [("2026-12-07T01:00:00Z", "2026-12-07T02:00:00Z")]},
        errors={"fam@group.calendar.google.com": "notFound"}))
    await google_calendar.sync_user(3, GOOGLE_ONLY, start=START, end=END, now=NOW)
    assert google["replaced"][0][2]
    synced_at, error = google["synced"][3]
    assert synced_at == NOW and "Family" in error and "notFound" in error


@respx.mock
@pytest.mark.asyncio
async def test_google_failure_keeps_blocks_and_records_error(google):
    del google["rows"][4]
    respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "at"}))
    respx.post(google_calendar.FREEBUSY_URL).mock(return_value=httpx.Response(503, json={
        "error": {"code": 503, "message": "Backend Error"}}))
    assert await scheduling.sync_busy_times(now=NOW) == 0
    assert google["replaced"] == []
    assert "Backend Error" in google["synced"][3][1]


@respx.mock
@pytest.mark.asyncio
async def test_refresh_before_booking_reads_google_for_that_technician_only(google):
    respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "at"}))
    respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy({"primary@gmail.com": []}))
    await scheduling.refresh_technician_busy(3, now=NOW)
    assert [user_id for user_id, *_ in google["replaced"]] == [3]


@pytest.mark.asyncio
async def test_sync_does_nothing_when_neither_calendar_is_set_up(monkeypatch):
    monkeypatch.setattr(scheduling, "load_settings", AsyncMock(return_value=scheduling.Settings()))
    listed = AsyncMock(return_value=[])
    monkeypatch.setattr(google_repo, "list_all", listed)
    cleared = AsyncMock()
    monkeypatch.setattr(repo, "clear_busy_times", cleared)
    assert await scheduling.sync_busy_times(now=NOW) == 0
    listed.assert_not_awaited()
    cleared.assert_awaited_once_with(source="google")  # Google is off: no stale Google busy time stays


def test_only_busy_times_are_stored():
    """The busy table holds times and a show-as word: no column could hold an event's details."""

    connection = sqlite3.connect(":memory:")
    for table in ("tickets", "companies", "users"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for name in ("582_technician_scheduling.sql", "584_technician_busy_times.sql", "612_technician_busy_time_source.sql"):
        for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(Path("migrations", name).read_text("utf-8"))):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))
    columns = {row[1] for row in connection.execute("PRAGMA table_info(technician_busy_times)")}
    assert columns <= {"id", "technician_user_id", "starts_at", "ends_at", "show_as", "synced_at", "source",
                       "created_at", "updated_at"}


@respx.mock
@pytest.mark.asyncio
async def test_a_temporary_calendar_error_keeps_stored_busy_time(google):
    google["rows"][3]["selected_calendar_ids"] = ["primary@gmail.com", "fam@group.calendar.google.com"]
    respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "at"}))
    respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy(
        {"primary@gmail.com": [("2026-12-07T01:00:00Z", "2026-12-07T02:00:00Z")]},
        errors={"fam@group.calendar.google.com": "backendError"}))
    with pytest.raises(google_calendar.GoogleError):
        await google_calendar.sync_user(3, GOOGLE_ONLY, start=START, end=END, now=NOW)
    assert google["replaced"] == []
    synced_at, error = google["synced"][3]
    assert synced_at is None and "Family" in error and "backendError" in error


@respx.mock
@pytest.mark.asyncio
async def test_refresh_before_booking_skips_a_connection_needing_reconnect(google):
    google["rows"][3]["status"] = "needs_reconnect"
    token = respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "at"}))
    await scheduling.refresh_technician_busy(3, now=NOW)
    assert not token.called and google["replaced"] == []


@respx.mock
@pytest.mark.asyncio
async def test_refresh_before_booking_reads_only_the_window_asked_for(google):
    respx.post(google_calendar.TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "at"}))
    freebusy = respx.post(google_calendar.FREEBUSY_URL).mock(return_value=_freebusy({"primary@gmail.com": []}))
    await scheduling.refresh_technician_busy(3, now=NOW, start=NOW + timedelta(days=2), end=NOW + timedelta(days=4))
    assert len(freebusy.calls) == 1
    body = json.loads(freebusy.calls[0].request.content)
    assert (body["timeMin"], body["timeMax"]) == ("2026-12-09T00:00:00Z", "2026-12-11T00:00:00Z")
