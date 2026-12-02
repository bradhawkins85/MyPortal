"""WAN IP history: recording tray-reported addresses and classifying log addresses."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.repositories import assets as assets_repo
from app.repositories import wan_ip_history


def test_migration_creates_history_table_and_seeds_current_addresses():
    sql = Path("migrations/610_asset_wan_ip_history.sql").read_text()
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS asset_wan_ip_history" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_wan_ip_history_asset_ip" in sql
    assert "a.wan_ipv4" in sql and "a.wan_ipv6" in sql
    assert sql.count("NOT EXISTS (") == 2


def test_normalise_address():
    assert wan_ip_history.normalise_address(" 203.0.113.5 ") == "203.0.113.5"
    assert wan_ip_history.normalise_address("2001:DB8:0::5") == "2001:db8::5"
    assert wan_ip_history.normalise_address("::ffff:203.0.113.5") == "203.0.113.5"
    assert wan_ip_history.normalise_address("not-an-ip") is None
    assert wan_ip_history.normalise_address(None) is None


@pytest.mark.asyncio
async def test_record_refreshes_then_inserts_each_valid_address(monkeypatch):
    calls = []

    async def execute(sql, params=None):
        calls.append((" ".join(sql.split()), params))

    monkeypatch.setattr(wan_ip_history.db, "execute", execute)
    await wan_ip_history.record_asset_wan_ips(42, ["203.0.113.5", None, "garbage", "2001:DB8::5"])

    assert len(calls) == 4
    update, insert = calls[0], calls[1]
    assert update[0].startswith("UPDATE asset_wan_ip_history SET last_seen_at = %s")
    assert update[1][1:] == (42, "203.0.113.5")
    assert insert[0].startswith("INSERT INTO asset_wan_ip_history")
    assert insert[0].count("%s") == len(insert[1])
    assert insert[1][0] == "203.0.113.5" and insert[1][3:] == (42, 42, "203.0.113.5")
    assert calls[3][1][0] == "2001:db8::5"


@pytest.mark.asyncio
async def test_update_asset_wan_ips_records_history(monkeypatch):
    async def execute(sql, params=None):
        return None

    recorded = []

    async def record(asset_id, addresses):
        recorded.append((asset_id, tuple(addresses)))

    monkeypatch.setattr(assets_repo.db, "execute", execute)
    monkeypatch.setattr(wan_ip_history, "safe_record_asset_wan_ips", record)
    await assets_repo.update_asset_wan_ips(7, wan_ipv4="203.0.113.5", wan_ipv6=None)
    await assets_repo.update_asset_wan_ips(7, wan_ipv4=None, wan_ipv6="2001:db8::5", replace_both=False)
    assert recorded == [(7, ("203.0.113.5", None)), (7, (None, "2001:db8::5"))]


@pytest.mark.asyncio
async def test_safe_record_never_raises(monkeypatch):
    async def execute(sql, params=None):
        raise RuntimeError("no such table: asset_wan_ip_history")

    monkeypatch.setattr(wan_ip_history.db, "execute", execute)
    await wan_ip_history.safe_record_asset_wan_ips(1, ["203.0.113.5"])


@pytest.mark.asyncio
async def test_classify_addresses_current_historical_unknown(monkeypatch):
    queries = []

    async def fetch_all(sql, params=None):
        queries.append((sql, params))
        if "FROM assets a" in sql:
            assert sql.count("%s") == len(params)
            return [{"asset_id": 1, "asset_name": "PC-01", "company_name": "Acme",
                     "wan_ipv4": "203.0.113.5", "wan_ipv6": "2001:db8::1"}]
        assert "FROM asset_wan_ip_history h" in sql
        assert sql.count("%s") == len(params)
        assert "203.0.113.5" not in params
        return [{"ip_address": "198.51.100.9", "asset_id": 2, "asset_name": None, "company_name": None}]

    monkeypatch.setattr(wan_ip_history.db, "fetch_all", fetch_all)
    result = await wan_ip_history.classify_addresses(
        ["203.0.113.5", "198.51.100.9", "192.0.2.77", "::ffff:203.0.113.5", "bogus"]
    )

    assert result["203.0.113.5"] == {"status": "current", "assets": ["PC-01 (Acme)"]}
    assert result["198.51.100.9"] == {"status": "historical", "assets": ["Asset 2"]}
    assert result["192.0.2.77"] == {"status": "unknown", "assets": []}
    assert "bogus" not in result
    assert len(queries) == 2


@pytest.mark.asyncio
async def test_classify_addresses_with_nothing_to_look_up(monkeypatch):
    async def fetch_all(sql, params=None):  # pragma: no cover - must not be called
        raise AssertionError("no query expected")

    monkeypatch.setattr(wan_ip_history.db, "fetch_all", fetch_all)
    assert await wan_ip_history.classify_addresses([]) == {}
