"""An asset's last_sync is the latest time any source heard from it.

Tray and MyPortal RMM agent check-ins write it, and a Tactical RMM or Syncro
sync never moves it backwards, so raw-SQL reports match the Assets table.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.repositories import assets as assets_repo
from app.repositories import rmm as rmm_repo
from app.repositories import tray as tray_repo

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "600_backfill_asset_last_sync_from_agents.sql"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _sqlite() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE assets (id INTEGER PRIMARY KEY, last_sync TEXT);
        CREATE TABLE tray_devices (id INTEGER PRIMARY KEY, asset_id INTEGER, status TEXT,
                                   last_seen_utc TEXT, ws_last_seen_utc TEXT);
        CREATE TABLE rmm_agents (id INTEGER PRIMARY KEY, asset_id INTEGER, status TEXT, last_seen_utc TEXT);
        """
    )
    return conn


def _run_on(conn: sqlite3.Connection, monkeypatch) -> None:
    async def fake_execute(sql, params=None):
        conn.execute(sql, params or ())

    monkeypatch.setattr(assets_repo.db, "execute", fake_execute)


def _last_sync(conn: sqlite3.Connection, asset_id: int):
    return conn.execute("SELECT last_sync FROM assets WHERE id = ?", (asset_id,)).fetchone()[0]


@pytest.mark.anyio
async def test_tray_check_in_moves_last_sync_forward(monkeypatch):
    conn = _sqlite()
    conn.execute("INSERT INTO assets VALUES (1, '2026-01-02 03:04:05')")
    conn.execute("INSERT INTO tray_devices VALUES (7, 1, 'active', NULL, NULL)")
    _run_on(conn, monkeypatch)

    await assets_repo.record_tray_device_sync(7, datetime(2026, 11, 30, 9, 0, 0))

    assert _last_sync(conn, 1) == "2026-11-30 09:00:00"


@pytest.mark.anyio
async def test_agent_check_in_never_moves_last_sync_back(monkeypatch):
    conn = _sqlite()
    conn.execute("INSERT INTO assets VALUES (1, '2026-11-30 10:00:00')")
    conn.execute("INSERT INTO rmm_agents VALUES (3, 1, 'active', NULL)")
    _run_on(conn, monkeypatch)

    await assets_repo.record_rmm_agent_sync(3, datetime(2026, 11, 30, 9, 0, 0))

    assert _last_sync(conn, 1) == "2026-11-30 10:00:00"


@pytest.mark.anyio
async def test_check_in_ignores_unlinked_or_retired_agents(monkeypatch):
    conn = _sqlite()
    conn.execute("INSERT INTO assets VALUES (1, NULL)")
    conn.execute("INSERT INTO tray_devices VALUES (7, 1, 'revoked', NULL, NULL)")
    conn.execute("INSERT INTO rmm_agents VALUES (3, NULL, 'active', NULL)")
    _run_on(conn, monkeypatch)

    await assets_repo.record_tray_device_sync(7, datetime(2026, 11, 30, 9, 0, 0))
    await assets_repo.record_rmm_agent_sync(3, datetime(2026, 11, 30, 9, 0, 0))

    assert _last_sync(conn, 1) is None


@pytest.mark.anyio
async def test_frequent_check_ins_are_not_rewritten(monkeypatch):
    conn = _sqlite()
    conn.execute("INSERT INTO assets VALUES (1, '2026-11-30 08:59:30')")
    conn.execute("INSERT INTO tray_devices VALUES (7, 1, 'active', NULL, NULL)")
    _run_on(conn, monkeypatch)

    await assets_repo.record_tray_device_sync(7, datetime(2026, 11, 30, 9, 0, 0))

    assert _last_sync(conn, 1) == "2026-11-30 08:59:30"


@pytest.mark.anyio
async def test_check_in_failure_does_not_raise(monkeypatch):
    monkeypatch.setattr(assets_repo.db, "execute", AsyncMock(side_effect=RuntimeError("db down")))

    await assets_repo.record_tray_device_sync(7)
    await assets_repo.record_rmm_agent_sync(3)


@pytest.mark.anyio
async def test_tray_heartbeat_and_websocket_record_last_sync(monkeypatch):
    monkeypatch.setattr(tray_repo.db, "execute", AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(assets_repo, "record_tray_device_sync", record)

    await tray_repo.update_device_heartbeat(7, console_user=None, last_ip=None, agent_version=None)
    await tray_repo.touch_device_websocket(7)

    assert [call.args[0] for call in record.await_args_list] == [7, 7]


@pytest.mark.anyio
async def test_rmm_check_in_records_last_sync(monkeypatch):
    monkeypatch.setattr(rmm_repo.db, "execute", AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(assets_repo, "record_rmm_agent_sync", record)

    await rmm_repo.record_agent_checkin(3, {})

    assert record.await_args.args[0] == 3


def test_integration_sync_keeps_newer_last_sync():
    source = Path(assets_repo.__file__).read_text()

    assert "last_sync = CASE WHEN last_sync IS NULL OR last_sync < %s THEN %s ELSE last_sync END" in source


@pytest.mark.anyio
async def test_integration_sync_update_binds_last_sync_twice(monkeypatch):
    calls: list[tuple[str, tuple]] = []

    async def fake_fetch_one(sql, params=None):
        return {"id": 5} if "syncro_asset_id" in sql else None

    async def fake_execute(sql, params=None):
        calls.append((sql, params))

    monkeypatch.setattr(assets_repo.db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(assets_repo.db, "execute", fake_execute)
    monkeypatch.setattr(assets_repo, "_refresh_auto_tags", AsyncMock())

    await assets_repo.upsert_asset(
        company_id=1, name="PC-01", syncro_asset_id="9", last_sync="2026-01-02T03:04:05Z"
    )

    sql, params = next(call for call in calls if call[0].lstrip().startswith("UPDATE assets"))
    assert sql.count("%s") == len(params)
    index = params.index("2026-01-02 03:04:05")
    assert params[index + 1] == "2026-01-02 03:04:05"


def test_backfill_migration_moves_last_sync_to_latest_check_in():
    conn = _sqlite()
    conn.executemany("INSERT INTO assets VALUES (?, ?)", [
        (1, "2026-01-02 03:04:05"),  # stale Tactical RMM value
        (2, "2026-11-30 10:00:00"),  # already newer than any agent
        (3, None),                   # never synced
        (4, "2026-01-02 03:04:05"),  # only a retired tray agent
    ])
    conn.executemany("INSERT INTO tray_devices VALUES (?, ?, ?, ?, ?)", [
        (1, 1, "active", "2026-11-20 09:00:00", "2026-11-21 09:00:00"),
        (2, 2, "active", "2026-11-20 09:00:00", None),
        (3, 4, "revoked", "2026-11-20 09:00:00", None),
    ])
    conn.executemany("INSERT INTO rmm_agents VALUES (?, ?, ?, ?)", [
        (1, 1, "active", "2026-11-22 09:00:00"),
        (2, 3, "active", "2026-11-19 09:00:00"),
    ])
    sql = MIGRATION.read_text()
    assert sql.startswith("-- phase: backfill")

    conn.executescript(sql)
    conn.executescript(sql)  # idempotent

    assert _last_sync(conn, 1) == "2026-11-22 09:00:00"
    assert _last_sync(conn, 2) == "2026-11-30 10:00:00"
    assert _last_sync(conn, 3) == "2026-11-19 09:00:00"
    assert _last_sync(conn, 4) == "2026-01-02 03:04:05"
