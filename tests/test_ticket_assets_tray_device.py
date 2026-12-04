"""A ticket's linked assets name the tray device to use for each asset."""

from __future__ import annotations

import aiosqlite
import pytest

from app.core.database import Database
from app.repositories import tickets


class SqliteDb(Database):
    async def fetch_all(self, sql, params=None):
        return await super().fetch_all(sql.replace("%s", "?"), params)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def ticket_db(monkeypatch):
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    adapter = SqliteDb()
    adapter._use_sqlite = True
    adapter._sqlite_conn = conn
    monkeypatch.setattr(tickets, "db", adapter)
    await conn.executescript(
        """
        CREATE TABLE assets (
          id INTEGER PRIMARY KEY, company_id INT, name TEXT, serial_number TEXT, status TEXT,
          provenance TEXT, type TEXT, os_name TEXT, last_user TEXT, tactical_asset_id TEXT);
        CREATE TABLE tray_devices (
          id INTEGER PRIMARY KEY, company_id INT, asset_id INT, device_uid TEXT, status TEXT,
          serial_number TEXT, hostname TEXT, last_seen_utc TEXT, updated_at TEXT);
        CREATE TABLE ticket_assets (ticket_id INT, asset_id INT, created_at TEXT);
        INSERT INTO assets (id, company_id, name, serial_number) VALUES
          (1, 5, 'PC-LINKED', 'SN-1'), (2, 5, 'PC-MATCHED', 'SN-2'), (3, 5, 'PC-NONE', 'SN-3');
        INSERT INTO ticket_assets (ticket_id, asset_id) VALUES (9, 1), (9, 2), (9, 3);
        INSERT INTO tray_devices (id, company_id, asset_id, device_uid, status, serial_number, hostname, last_seen_utc) VALUES
          -- Asset 1: a newer serial match loses to the device linked to it.
          (1, 5, 1, 'linked-old', 'active', 'x', 'x', '2026-01-01'),
          (2, 5, NULL, 'serial-new', 'active', 'sn-1', 'x', '2026-06-01'),
          -- Asset 2: no linked device, so the newest active match wins.
          (3, 5, 0, 'host-old', 'active', NULL, 'pc-matched', '2026-01-01'),
          (4, 5, NULL, 'serial-new-2', 'active', 'SN-2', 'x', '2026-06-01'),
          (5, 5, NULL, 'revoked', 'revoked', 'SN-2', 'x', '2026-12-01'),
          (6, 7, NULL, 'other-company', 'active', 'SN-2', 'x', '2026-12-01');
        """
    )
    yield adapter
    await conn.close()


@pytest.mark.anyio
async def test_linked_device_preferred_then_newest_match(ticket_db):
    rows = await tickets.list_ticket_assets(9)

    by_name = {row["name"]: row["tray_device_uid"] for row in rows}
    assert by_name == {"PC-LINKED": "linked-old", "PC-MATCHED": "serial-new-2", "PC-NONE": None}
