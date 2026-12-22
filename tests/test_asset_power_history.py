"""Per-asset power and sign-in history (the asset page's 7-day chart)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from app.repositories import asset_power as repo
from app.services import asset_power_history as history

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "migrations" / "658_asset_power_sessions.sql"
T0 = datetime(2026, 12, 21, 8, 0, 0)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def conn(monkeypatch) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE asset_power_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id INTEGER,
            started_at TEXT, ended_at TEXT, console_user TEXT NOT NULL DEFAULT '');
        CREATE TABLE tray_devices (id INTEGER PRIMARY KEY, asset_id INTEGER, status TEXT,
            console_user TEXT, console_user_active INTEGER);
        """
    )

    def _params(params):
        return tuple(
            value.strftime("%Y-%m-%d %H:%M:%S") if isinstance(value, datetime) else value
            for value in (params or ())
        )

    async def execute(sql, params=None):
        conn.execute(sql, _params(params))

    async def fetch_one(sql, params=None):
        row = conn.execute(sql, _params(params)).fetchone()
        return dict(row) if row else None

    async def fetch_all(sql, params=None):
        return [dict(row) for row in conn.execute(sql, _params(params)).fetchall()]

    monkeypatch.setattr(repo.db, "execute", execute)
    monkeypatch.setattr(repo.db, "fetch_one", fetch_one)
    monkeypatch.setattr(repo.db, "fetch_all", fetch_all)
    return conn


def _rows(conn):
    return [
        (row["started_at"], row["ended_at"], row["console_user"])
        for row in conn.execute("SELECT * FROM asset_power_sessions ORDER BY id")
    ]


def test_migration_creates_idempotent_table():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS asset_power_sessions" in sql
    assert "REFERENCES assets(id) ON DELETE CASCADE" in sql
    assert "CREATE INDEX IF NOT EXISTS ix_asset_power_sessions_asset_end" in sql


@pytest.mark.parametrize(
    ("user", "active", "expected"),
    [("bob", 1, "bob"), ("bob", None, "bob"), ("bob", 0, ""), ("PC01$", 1, ""),
     ("SYSTEM", 1, ""), (None, 1, ""), ("  carol ", 1, "carol")],
)
def test_signed_in_user(user, active, expected):
    assert repo.signed_in_user(user, active) == expected


@pytest.mark.anyio
async def test_check_ins_extend_split_and_restart(conn):
    await repo.record_check_in(1, T0, "bob")
    await repo.record_check_in(1, T0 + timedelta(seconds=10), "bob")  # throttled
    await repo.record_check_in(1, T0 + timedelta(minutes=2), "bob")
    assert _rows(conn) == [("2026-12-21 08:00:00", "2026-12-21 08:02:00", "bob")]

    # Signed out: the stretch ends and the next starts at the same moment.
    await repo.record_check_in(1, T0 + timedelta(minutes=3), "")
    # A late, out-of-order check-in changes nothing.
    await repo.record_check_in(1, T0 + timedelta(minutes=1), "bob")
    # Silence longer than the gap: turned off, then back on.
    await repo.record_check_in(1, T0 + timedelta(hours=2), "carol")
    assert _rows(conn) == [
        ("2026-12-21 08:00:00", "2026-12-21 08:03:00", "bob"),
        ("2026-12-21 08:03:00", "2026-12-21 08:03:00", ""),
        ("2026-12-21 10:00:00", "2026-12-21 10:00:00", "carol"),
    ]


@pytest.mark.anyio
async def test_old_history_is_pruned(conn):
    await repo.record_check_in(1, T0 - timedelta(days=120), "bob")
    await repo.record_check_in(2, T0 - timedelta(days=120), "bob")
    await repo.record_check_in(1, T0, "bob")
    assert [row["asset_id"] for row in conn.execute("SELECT asset_id FROM asset_power_sessions")] == [2, 1]


@pytest.mark.anyio
async def test_tray_check_in_uses_device_user_and_skips_unlinked(conn):
    conn.execute("INSERT INTO tray_devices VALUES (7, 3, 'active', 'dave', 0)")
    conn.execute("INSERT INTO tray_devices VALUES (8, NULL, 'active', 'erin', 1)")
    conn.execute("INSERT INTO tray_devices VALUES (9, 4, 'revoked', 'erin', 1)")
    await repo.record_tray_check_in(7, T0)
    await repo.record_tray_check_in(8, T0)
    await repo.record_tray_check_in(9, T0)
    assert [tuple(r) for r in conn.execute("SELECT asset_id, console_user FROM asset_power_sessions")] == [(3, "")]


@pytest.mark.anyio
async def test_tray_check_in_never_raises(monkeypatch):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("no table")

    monkeypatch.setattr(repo.db, "fetch_one", boom)
    await repo.record_tray_check_in(7, T0)


def test_build_context_runs_online_session_to_now_and_summarises():
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    rows = [
        {"started_at": "2026-12-14 09:00:00", "ended_at": "2026-12-16 11:00:00", "console_user": "bob"},
        {"started_at": datetime(2026, 12, 22, 9, 0), "ended_at": datetime(2026, 12, 22, 11, 58), "console_user": ""},
    ]
    ctx = history.build_context(rows, now=now)
    assert ctx["online"] is True
    assert ctx["sessions"][-1] == {
        "start": "2026-12-22T09:00:00Z", "end": "2026-12-22T12:00:00Z", "user": "", "ongoing": True,
    }
    # Only the part of the first session inside the 7 days counts.
    assert ctx["on_time"] == "1 d 2 h 00 min"
    assert ctx["signed_in_time"] == "23 h 00 min"
    assert ctx["users"] == ["bob"]
    assert [item["ongoing"] for item in ctx["recent"]] == [True, False]


def test_build_context_offline_and_empty():
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    ctx = history.build_context(
        [{"started_at": "2026-12-22 09:00:00", "ended_at": "2026-12-22 10:00:00", "console_user": "bob"}],
        now=now,
    )
    assert ctx["online"] is False and ctx["sessions"][0]["ongoing"] is False
    assert history.build_context([], now=now)["sessions"] == []
    assert history.format_duration(30) == "under 1 min"
    assert history.format_duration(125 * 60) == "2 h 05 min"


def _render(power_history):
    env = Environment(loader=FileSystemLoader(str(ROOT / "app" / "templates")), autoescape=True)
    return env.get_template("assets/_power_history.html").render(power_history=power_history)


def test_partial_renders_chart_data_and_empty_state():
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    html = _render(history.build_context(
        [{"started_at": "2026-12-22 09:00:00", "ended_at": "2026-12-22 10:00:00", "console_user": "<bob>"}],
        now=now,
    ))
    assert 'id="power-history"' in html and 'data-asset-edit-section="power"' in html
    assert "data-asset-power-data" in html and "data-asset-power-chart" in html
    assert "<bob>" not in html
    assert "No power history yet" in _render(history.build_context([], now=now))


def test_asset_page_links_the_section():
    template = (ROOT / "app" / "templates" / "assets" / "detail.html").read_text(encoding="utf-8")
    assert '("power", "power-history", "Power & sign-ins"' in template
    assert '{% include "assets/_power_history.html" %}' in template
    assert "asset_power_history.js" in template
