"""Guards for lookups that used to repeat work for every row on a page."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.repositories import tray as tray_repo
from app.services import asset_presence, asset_types

MIGRATION = Path(__file__).resolve().parents[1] / "migrations/660_performance_indexes.sql"


@pytest.mark.asyncio
async def test_tray_devices_load_in_one_query_with_bound_ids(monkeypatch):
    rows = [
        {"id": 3, "asset_id": 1, "device_uid": "newest"},
        {"id": 2, "asset_id": 1, "device_uid": "older"},
        {"id": 1, "asset_id": 2, "device_uid": "other"},
    ]
    fetch_all = AsyncMock(return_value=rows)
    monkeypatch.setattr(tray_repo.db, "fetch_all", fetch_all)

    devices = await tray_repo.list_active_devices_by_asset_ids([1, 2, 2, 0, 3])

    assert {key: value["device_uid"] for key, value in devices.items()} == {1: "newest", 2: "other"}
    fetch_all.assert_awaited_once()
    sql, params = fetch_all.await_args.args
    assert "IN (%s, %s, %s)" in sql
    assert params == (1, 2, 3)


@pytest.mark.asyncio
async def test_tray_device_lookup_splits_very_long_lists(monkeypatch):
    fetch_all = AsyncMock(return_value=[])
    monkeypatch.setattr(tray_repo.db, "fetch_all", fetch_all)

    await tray_repo.list_active_devices_by_asset_ids(list(range(1, tray_repo._DEVICE_LOOKUP_BATCH + 2)))
    assert fetch_all.await_count == 2

    fetch_all.reset_mock()
    assert await tray_repo.list_active_devices_by_asset_ids([]) == {}
    fetch_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_presence_reuses_devices_the_caller_already_loaded(monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(asset_presence.tray_repo, "list_active_devices_by_asset_ids", lookup)
    monkeypatch.setattr(asset_presence, "module_enabled", AsyncMock(return_value=False))
    assets = [{"id": 1, "last_user": "old"}]

    await asset_presence.apply_tray_presence(
        assets, fields=("last_user",), devices={1: {"console_user": "sam"}},
    )

    assert assets[0]["last_user"] == "sam"
    lookup.assert_not_awaited()


def test_asset_type_matching_agrees_with_a_direct_search_of_the_catalogue():
    def direct(value):
        text = asset_types._words(value)
        best = None
        for item in asset_types.ASSET_TYPES:
            for alias in (item.key.replace("_", " "), item.label, *item.aliases):
                words = asset_types._words(alias)
                if words.strip() and words in text and (best is None or len(words) > best[0]):
                    best = (len(words), item.key)
        return best[1] if best else None

    aliases = [a for item in asset_types.ASSET_TYPES for a in (item.key, item.label, *item.aliases)]
    samples = [*aliases, *(f"Managed {a} 2" for a in aliases), "Windows Server 2022", "", None, "???"]
    assert [asset_types.match_text(s) for s in samples] == [direct(s) for s in samples]


def test_index_migration_covers_the_slow_counts_and_lists():
    sql = MIGRATION.read_text()
    for definition in (
        "ON tickets (merged_into_ticket_id, status)",
        "ON notifications (user_id, read_at)",
        "ON notifications (user_id, created_at, id)",
        "ON webhook_events (updated_at)",
    ):
        assert definition in sql
    assert sql.count("CREATE INDEX IF NOT EXISTS") == 4
