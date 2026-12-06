"""The site-wide choice of booking system and the customer booking limits."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.database import db
from app.repositories import appointments as repo
from app.services import scheduling

MIGRATIONS = (Path("migrations/582_technician_scheduling.sql"), Path("migrations/614_scheduling_booking_settings.sql"),
              Path("migrations/620_scheduling_booking_ticket_status.sql"),
              Path("migrations/621_scheduling_booking_notify_technician.sql"))


def test_defaults_keep_the_external_link():
    settings = scheduling.Settings()
    assert settings.booking_mode == "external" and not settings.native_booking
    assert (settings.booking_min_notice_minutes, settings.booking_horizon_days, settings.booking_emails) == (120, 30, True)
    assert scheduling.Settings(booking_mode="native").native_booking


def test_parse_booking_settings():
    values = scheduling.parse_booking_settings_form({"booking_mode": "native", "booking_min_notice_minutes": "60",
                                                     "booking_horizon_days": "90", "booking_emails": "1"})
    assert values == {"booking_mode": "native", "booking_min_notice_minutes": 60, "booking_horizon_days": 60,
                      "booking_emails": True, "booking_ticket_status": None, "booking_notify_technician": False}
    assert scheduling.parse_booking_settings_form({"booking_mode": "external"})["booking_emails"] is False


@pytest.mark.parametrize("form, field", [
    ({"booking_mode": "calcom"}, "booking_mode"),
    ({"booking_mode": "native", "booking_min_notice_minutes": "-5"}, "booking_min_notice_minutes"),
    ({"booking_mode": "native", "booking_min_notice_minutes": "20000"}, "booking_min_notice_minutes"),
    ({"booking_mode": "native", "booking_horizon_days": "0"}, "booking_horizon_days"),
])
def test_parse_booking_settings_rejects(form, field):
    with pytest.raises(scheduling.AppointmentError) as err:
        scheduling.parse_booking_settings_form(form)
    assert field in err.value.errors


@pytest.mark.asyncio
async def test_load_settings_reads_booking_fields(monkeypatch):
    monkeypatch.setattr(scheduling, "refresh_kinds", AsyncMock())
    monkeypatch.setattr(repo, "get_settings", AsyncMock(return_value={
        "timezone": "UTC", "booking_mode": "native", "booking_min_notice_minutes": 30,
        "booking_horizon_days": 200, "booking_emails": 0}))
    settings = await scheduling.load_settings()
    assert settings.native_booking and settings.booking_min_notice_minutes == 30
    assert settings.booking_horizon_days == 60 and settings.booking_emails is False


@pytest.mark.asyncio
async def test_load_settings_fresh_database_is_external(monkeypatch):
    monkeypatch.setattr(scheduling, "refresh_kinds", AsyncMock())
    monkeypatch.setattr(repo, "get_settings", AsyncMock(return_value={}))
    settings = await scheduling.load_settings()
    assert settings.booking_mode == "external" and settings.booking_emails is True


@pytest.mark.asyncio
async def test_save_booking_settings_binds_values(monkeypatch):
    calls = []

    async def capture(sql, params=None):
        calls.append((sql, tuple(params or ())))
        return 0

    monkeypatch.setattr(db, "fetch_one", capture)
    monkeypatch.setattr(db, "execute", capture)
    await repo.save_booking_settings({"booking_mode": "native", "booking_min_notice_minutes": 60,
                                      "booking_horizon_days": 30, "booking_emails": True})
    assert len(calls) == 2 and calls[1][0].startswith("INSERT")  # no row yet
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
    assert "native" in calls[1][1]


def test_migration_runs_on_sqlite():
    connection = sqlite3.connect(":memory:")
    for table in ("tickets", "companies", "users"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for migration in MIGRATIONS:
        for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(migration.read_text(encoding="utf-8"))):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))
    assert connection.execute("SELECT booking_mode, booking_min_notice_minutes, booking_horizon_days, booking_emails, "
                              "booking_ticket_status, booking_notify_technician FROM scheduling_settings").fetchone() == (
        "external", 120, 30, 1, None, 0)


@pytest.mark.asyncio
async def test_booking_settings_route_saves_and_audits(monkeypatch):
    from app.features.scheduling import routes

    form = {"booking_mode": "native", "booking_min_notice_minutes": "120", "booking_horizon_days": "30",
            "booking_emails": "1"}
    request = SimpleNamespace(form=AsyncMock(return_value=form))
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_super_admin_page=AsyncMock(return_value=({"id": 1}, None))))
    save = AsyncMock()
    monkeypatch.setattr(repo, "save_booking_settings", save)
    audit = AsyncMock()
    monkeypatch.setattr(routes.audit_service, "log_action", audit)
    flashed = []
    monkeypatch.setattr(routes, "flash_redirect", lambda url, message, kind: flashed.append((url, message, kind)) or "r")
    await routes.save_booking_settings(request)
    save.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "scheduling.booking_settings"
    assert flashed[0][2] == "success" and "MyPortal booking" in flashed[0][1]


@pytest.mark.asyncio
async def test_resaving_unchanged_settings_updates_not_inserts(monkeypatch):
    """MySQL reports 0 changed rows for an UPDATE that changes nothing; that must not lead to an INSERT."""

    from unittest.mock import AsyncMock as _AsyncMock

    from app.core.database import db as _db
    from app.repositories import appointments as _repo

    statements = []

    async def execute(sql, params=None):
        statements.append(sql)

    async def rowcount(sql, params=None):
        statements.append(sql)
        return 0

    monkeypatch.setattr(_db, "execute", execute)
    monkeypatch.setattr(_db, "execute_rowcount", rowcount)
    monkeypatch.setattr(_db, "fetch_one", _AsyncMock(return_value={"id": 1}))
    await _repo.save_booking_settings({"booking_mode": "native", "booking_min_notice_minutes": 120,
                                       "booking_horizon_days": 30, "booking_emails": True})
    await _repo.save_settings({"m365_company_id": None, "timezone": "UTC", "day_start_hour": 7, "day_end_hour": 19,
                               "default_duration_minutes": 60})
    assert statements and not any(sql.lstrip().upper().startswith("INSERT") for sql in statements)


def test_parse_booking_ticket_status():
    values = scheduling.parse_booking_settings_form({"booking_mode": "native", "booking_ticket_status": " booked "})
    assert values["booking_ticket_status"] == "booked"
    assert scheduling.parse_booking_settings_form({"booking_mode": "native",
                                                   "booking_ticket_status": ""})["booking_ticket_status"] is None


@pytest.mark.asyncio
async def test_load_settings_reads_booking_ticket_status(monkeypatch):
    monkeypatch.setattr(scheduling, "refresh_kinds", AsyncMock())
    monkeypatch.setattr(repo, "get_settings", AsyncMock(return_value={"booking_ticket_status": "booked"}))
    assert (await scheduling.load_settings()).booking_ticket_status == "booked"
    monkeypatch.setattr(repo, "get_settings", AsyncMock(return_value={}))
    assert (await scheduling.load_settings()).booking_ticket_status is None


@pytest.mark.asyncio
async def test_save_booking_settings_binds_ticket_status(monkeypatch):
    calls = []

    async def capture(sql, params=None):
        calls.append((sql, tuple(params or ())))
        return {"id": 1}

    monkeypatch.setattr(db, "fetch_one", capture)
    monkeypatch.setattr(db, "execute", capture)
    await repo.save_booking_settings({"booking_mode": "native", "booking_min_notice_minutes": 60,
                                      "booking_horizon_days": 30, "booking_emails": True,
                                      "booking_ticket_status": "booked"})
    sql, params = calls[-1]
    assert sql.startswith("UPDATE") and "booking_ticket_status = %s" in sql
    assert sql.count("%s") == len(params) and params[4] == "booked"


@pytest.mark.asyncio
@pytest.mark.parametrize("choice, saved", [("booked", True), ("closed", False), ("made_up", False)])
async def test_booking_settings_route_only_accepts_open_statuses(monkeypatch, choice, saved):
    from app.features.scheduling import routes

    form = {"booking_mode": "native", "booking_min_notice_minutes": "120", "booking_horizon_days": "30",
            "booking_ticket_status": choice}
    request = SimpleNamespace(form=AsyncMock(return_value=form))
    monkeypatch.setattr(routes, "_main", lambda: SimpleNamespace(
        _require_super_admin_page=AsyncMock(return_value=({"id": 1}, None))))
    monkeypatch.setattr(routes, "_booking_ticket_statuses", AsyncMock(return_value=[
        {"tech_status": "open", "tech_label": "Open"}, {"tech_status": "booked", "tech_label": "Booked"}]))
    save = AsyncMock()
    monkeypatch.setattr(repo, "save_booking_settings", save)
    monkeypatch.setattr(routes.audit_service, "log_action", AsyncMock())
    flashed = []
    monkeypatch.setattr(routes, "flash_redirect", lambda url, message, kind: flashed.append((url, message, kind)) or "r")
    await routes.save_booking_settings(request)
    assert save.await_count == (1 if saved else 0)
    assert flashed[0][2] == ("success" if saved else "error")


@pytest.mark.asyncio
async def test_booking_ticket_statuses_leave_out_closed_ones(monkeypatch):
    from app.features.scheduling import routes
    from app.repositories import ticket_statuses as status_repo
    from app.services import booking_links

    monkeypatch.setattr(status_repo, "list_statuses", AsyncMock(return_value=[
        {"tech_status": "open", "tech_label": "Open"}, {"tech_status": "booked", "tech_label": "Booked"},
        {"tech_status": "closed", "tech_label": "Closed"}]))
    monkeypatch.setattr(booking_links, "is_closed_status", AsyncMock(side_effect=lambda s: s == "closed"))
    assert [item["tech_status"] for item in await routes._booking_ticket_statuses()] == ["open", "booked"]


def test_parse_booking_notify_technician():
    assert scheduling.parse_booking_settings_form({"booking_mode": "native", "booking_notify_technician": "1"})[
        "booking_notify_technician"] is True
    assert scheduling.parse_booking_settings_form({"booking_mode": "native"})["booking_notify_technician"] is False


@pytest.mark.asyncio
async def test_load_settings_reads_booking_notify_technician(monkeypatch):
    monkeypatch.setattr(repo, "get_settings", AsyncMock(return_value={"booking_notify_technician": 1}))
    assert (await scheduling.load_settings()).booking_notify_technician is True
    monkeypatch.setattr(repo, "get_settings", AsyncMock(return_value={}))
    assert (await scheduling.load_settings()).booking_notify_technician is False


@pytest.mark.asyncio
@pytest.mark.parametrize("exists", [True, False])
async def test_save_booking_settings_binds_notify_technician(monkeypatch, exists):
    calls = []

    async def fetch_one(sql, params=None):
        return {"id": 1} if exists else None

    async def execute(sql, params=None):
        calls.append((sql, tuple(params or ())))

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    monkeypatch.setattr(db, "execute", execute)
    await repo.save_booking_settings({"booking_mode": "native", "booking_min_notice_minutes": 60,
                                      "booking_horizon_days": 30, "booking_emails": True,
                                      "booking_notify_technician": True})
    sql, params = calls[-1]
    assert "booking_notify_technician" in sql and sql.count("%s") == len(params) and params[-1] == 1


@pytest.mark.asyncio
async def test_notify_technician_survives_save_and_reload(monkeypatch):
    """Regression: turning on technician emails and saving must not read back as off."""

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    for table in ("tickets", "companies", "users"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for migration in MIGRATIONS:
        for statement in db._split_sql_statements(db._adapt_sql_for_sqlite(migration.read_text(encoding="utf-8"))):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))

    async def fetch_one(sql, params=None):
        row = connection.execute(sql.replace("%s", "?"), tuple(params or ())).fetchone()
        return dict(row) if row else None

    async def execute(sql, params=None):
        connection.execute(sql.replace("%s", "?"), tuple(params or ()))

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    monkeypatch.setattr(db, "execute", execute)
    monkeypatch.setattr(scheduling, "refresh_kinds", AsyncMock())
    await repo.save_booking_settings(scheduling.parse_booking_settings_form(
        {"booking_mode": "native", "booking_notify_technician": "1"}))
    assert (await scheduling.load_settings()).booking_notify_technician is True
    await repo.save_booking_settings(scheduling.parse_booking_settings_form({"booking_mode": "native"}))
    assert (await scheduling.load_settings()).booking_notify_technician is False
