"""Assets record when MyPortal first saw them, and older assets get an estimate.

New assets store the time they were created. Assets that existed before the
column are estimated from the earliest record that mentions them and marked
estimated (shown with "≈"). A Syncro creation date moves first_seen_at back
and counts as a recorded date.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.features.assets import routes as asset_routes
from app.repositories import assets as assets_repo

ROOT = Path(__file__).resolve().parent.parent
EXPAND = ROOT / "migrations" / "655_asset_first_seen.sql"
BACKFILL = ROOT / "migrations" / "656_backfill_asset_first_seen.sql"

# Every table the backfill reads: (table, asset column, timestamp column).
SOURCES = [
    ("tray_devices", "asset_id", "created_at"),
    ("rmm_agents", "asset_id", "created_at"),
    ("rmm_device_inventory", "asset_id", "created_at"),
    ("rmm_agent_install_attempts", "asset_id", "created_at"),
    ("rmm_checks", "asset_id", "created_at"),
    ("asset_custom_field_values", "asset_id", "created_at"),
    ("asset_tags", "asset_id", "created_at"),
    ("asset_photos", "asset_id", "created_at"),
    ("asset_minidumps", "asset_id", "created_at"),
    ("asset_relationships", "source_asset_id", "created_at"),
    ("ticket_assets", "asset_id", "created_at"),
    ("ticket_suggested_assets", "asset_id", "created_at"),
    ("asset_wan_ip_history", "asset_id", "first_seen_at"),
    ("network_devices", "matched_asset_id", "first_seen_at"),
]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _sqlite() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE assets (id INTEGER PRIMARY KEY, first_seen_at TEXT, "
        "first_seen_estimated INT NOT NULL DEFAULT 0)"
    )
    for table, asset_column, ts_column in SOURCES:
        conn.execute(f"CREATE TABLE {table} ({asset_column} INTEGER, {ts_column} TEXT)")
    return conn


def _backfill(conn: sqlite3.Connection) -> None:
    conn.executescript(BACKFILL.read_text())


def _first_seen(conn: sqlite3.Connection, asset_id: int):
    return conn.execute(
        "SELECT first_seen_at, first_seen_estimated FROM assets WHERE id = ?", (asset_id,)
    ).fetchone()


def test_expand_migration_adds_columns_idempotently():
    sql = EXPAND.read_text()
    assert re.search(r"^-- phase: expand$", sql, re.M)
    assert "ADD COLUMN IF NOT EXISTS first_seen_at DATETIME NULL" in sql
    assert "ADD COLUMN IF NOT EXISTS first_seen_estimated TINYINT(1) NOT NULL DEFAULT 0" in sql


def test_backfill_reads_every_source():
    sql = BACKFILL.read_text()
    assert re.search(r"^-- phase: backfill$", sql, re.M)
    for table, asset_column, ts_column in SOURCES:
        assert f"MIN(src.{ts_column}) FROM {table} src WHERE src.{asset_column} = assets.id" in sql


def test_backfill_takes_earliest_record_and_marks_it_estimated():
    conn = _sqlite()
    conn.execute("INSERT INTO assets (id) VALUES (1)")
    conn.execute("INSERT INTO tray_devices VALUES (1, '2025-06-01 00:00:00')")
    conn.execute("INSERT INTO ticket_assets VALUES (1, '2024-02-03 04:05:06')")
    conn.execute("INSERT INTO asset_relationships VALUES (1, '2025-01-01 00:00:00')")
    conn.execute("INSERT INTO network_devices VALUES (1, '2024-09-09 00:00:00')")

    _backfill(conn)

    assert _first_seen(conn, 1) == ("2024-02-03 04:05:06", 1)


def test_backfill_leaves_recorded_dates_and_unknown_assets_alone():
    conn = _sqlite()
    conn.execute("INSERT INTO assets VALUES (1, '2026-03-01 00:00:00', 0)")
    conn.execute("INSERT INTO assets (id) VALUES (2)")
    conn.execute("INSERT INTO asset_tags VALUES (1, '2020-01-01 00:00:00')")
    conn.execute("INSERT INTO asset_tags VALUES (3, '2020-01-01 00:00:00')")

    _backfill(conn)

    assert _first_seen(conn, 1) == ("2026-03-01 00:00:00", 0)
    assert _first_seen(conn, 2) == (None, 0)


def test_backfill_is_safe_to_rerun_and_only_moves_estimates_earlier():
    conn = _sqlite()
    conn.execute("INSERT INTO assets (id) VALUES (1)")
    conn.execute("INSERT INTO asset_photos VALUES (1, '2025-05-05 00:00:00')")
    _backfill(conn)
    conn.execute("INSERT INTO asset_minidumps VALUES (1, '2025-12-01 00:00:00')")
    _backfill(conn)
    assert _first_seen(conn, 1) == ("2025-05-05 00:00:00", 1)

    conn.execute("INSERT INTO rmm_agents VALUES (1, '2023-01-01 00:00:00')")
    _backfill(conn)
    assert _first_seen(conn, 1) == ("2023-01-01 00:00:00", 1)


def _run_on(conn: sqlite3.Connection, monkeypatch) -> None:
    async def fake_execute(sql, params=None):
        conn.execute(sql.replace("%s", "?"), params or ())

    monkeypatch.setattr(assets_repo.db, "execute", fake_execute)


@pytest.mark.anyio
async def test_reported_first_seen_moves_date_back_and_clears_estimate(monkeypatch):
    conn = _sqlite()
    conn.execute("INSERT INTO assets VALUES (1, '2025-05-05 00:00:00', 1)")
    conn.execute("INSERT INTO assets VALUES (2, '2026-12-01 00:00:00', 0)")
    conn.execute("INSERT INTO assets VALUES (3, '2021-01-01 00:00:00', 0)")
    _run_on(conn, monkeypatch)

    await assets_repo._record_reported_first_seen(1, "2022-02-02 00:00:00")
    await assets_repo._record_reported_first_seen(2, "2022-02-02 00:00:00")
    await assets_repo._record_reported_first_seen(3, "2022-02-02 00:00:00")

    assert _first_seen(conn, 1) == ("2022-02-02 00:00:00", 0)
    assert _first_seen(conn, 2) == ("2022-02-02 00:00:00", 0)
    assert _first_seen(conn, 3) == ("2021-01-01 00:00:00", 0)


@pytest.mark.anyio
async def test_manual_asset_records_first_seen(monkeypatch):
    insert = AsyncMock(return_value=5)
    monkeypatch.setattr(assets_repo.db, "execute_returning_lastrowid", insert)
    monkeypatch.setattr(assets_repo, "_refresh_auto_tags", AsyncMock())
    monkeypatch.setattr(assets_repo, "_record_unchecked_checkboxes", AsyncMock())
    monkeypatch.setattr(assets_repo, "_utc_now_db", lambda: "2026-12-21 01:02:03")

    await assets_repo.create_manual_asset(
        company_id=1, name="Printer", type=None, status=None,
        serial_number=None, location=None, created_by=2,
    )

    sql, params = insert.await_args.args
    assert "first_seen_at" in sql
    assert sql.count("%s") == len(params)
    assert params[-1] == "2026-12-21 01:02:03"


@pytest.mark.anyio
async def test_synced_asset_records_first_seen_and_syncro_creation_date(monkeypatch):
    insert = AsyncMock(return_value=9)
    monkeypatch.setattr(assets_repo.db, "fetch_one", AsyncMock(return_value=None))
    monkeypatch.setattr(assets_repo.db, "fetch_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(assets_repo.db, "execute_returning_lastrowid", insert)
    execute = AsyncMock()
    monkeypatch.setattr(assets_repo.db, "execute", execute)
    monkeypatch.setattr(assets_repo, "_refresh_auto_tags", AsyncMock())
    monkeypatch.setattr(assets_repo, "_record_unchecked_checkboxes", AsyncMock())
    monkeypatch.setattr(assets_repo, "_utc_now_db", lambda: "2026-12-21 01:02:03")

    await assets_repo.upsert_asset(
        company_id=1, name="PC-1", syncro_asset_id="77",
        first_seen_at="2023-04-05T10:00:00+10:00",
    )

    sql, params = insert.await_args.args
    assert sql.count("%s") == len(params)
    assert params[-1] == "2026-12-21 01:02:03"
    update_sql, update_params = execute.await_args.args
    assert "first_seen_estimated = 0" in update_sql
    assert update_params == ("2023-04-05 00:00:00", 9, "2023-04-05 00:00:00")


def test_assets_table_offers_first_seen_column():
    columns = {column["key"]: column for column in asset_routes._ASSET_TABLE_COLUMNS}
    assert columns["first_seen_at"]["label"] == "First seen"
    assert columns["first_seen_at"]["sort"] == "date"
    template = (ROOT / "app" / "templates" / "assets" / "index.html").read_text()
    assert "key == 'first_seen_at'" in template
    assert "asset.first_seen_estimated" in template
