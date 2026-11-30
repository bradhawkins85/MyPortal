"""Sync history must cover at least 30 days, not just the last 100 runs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.repositories import m365_mail_accounts as mail_repo
from app.services import m365_mail

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _patch_repo(monkeypatch, total: int) -> dict[str, Any]:
    calls: dict[str, Any] = {}

    async def fake_get_account(account_id):
        return {"id": account_id}

    async def fake_count(account_id, *, since=None):
        calls["count_since"] = since
        return total

    async def fake_list(account_id, *, limit=50, offset=0, since=None):
        calls.update(limit=limit, offset=offset, since=since)
        return [{"id": 1}]

    monkeypatch.setattr(m365_mail.mail_repo, "get_account", fake_get_account)
    monkeypatch.setattr(m365_mail.mail_repo, "count_sync_history", fake_count)
    monkeypatch.setattr(m365_mail.mail_repo, "list_sync_history", fake_list)
    return calls


async def test_history_defaults_to_last_30_days(monkeypatch):
    calls = _patch_repo(monkeypatch, total=250)

    result = await m365_mail.get_sync_history_page(1)

    expected = datetime.now(timezone.utc) - timedelta(days=30)
    assert abs((calls["since"] - expected).total_seconds()) < 5
    assert calls["count_since"] == calls["since"]
    assert result["days"] == 30
    assert result["total"] == 250
    assert result["total_pages"] == 3
    assert calls["limit"] == 100 and calls["offset"] == 0


async def test_history_pages_through_older_runs(monkeypatch):
    calls = _patch_repo(monkeypatch, total=250)

    result = await m365_mail.get_sync_history_page(1, days=30, page=3)

    assert result["page"] == 3
    assert calls["offset"] == 200


async def test_history_clamps_days_and_page(monkeypatch):
    calls = _patch_repo(monkeypatch, total=0)

    result = await m365_mail.get_sync_history_page(1, days=1000, page=9)

    assert result["days"] == m365_mail.SYNC_HISTORY_MAX_DAYS
    assert result["page"] == 1
    assert calls["offset"] == 0


async def test_history_unknown_account_raises(monkeypatch):
    async def fake_get_account(account_id):
        return None

    monkeypatch.setattr(m365_mail.mail_repo, "get_account", fake_get_account)
    with pytest.raises(LookupError):
        await m365_mail.get_sync_history_page(99)


async def test_repository_binds_window_and_paging(monkeypatch):
    captured: list[tuple[str, tuple]] = []

    async def fake_fetch_all(sql, params):
        captured.append((sql, params))
        return []

    async def fake_fetch_one(sql, params):
        captured.append((sql, params))
        return {"total": 7}

    monkeypatch.setattr(mail_repo.db, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(mail_repo.db, "fetch_one", fake_fetch_one)
    since = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)

    await mail_repo.list_sync_history(4, limit=100, offset=200, since=since)
    total = await mail_repo.count_sync_history(4, since=since)

    list_sql, list_params = captured[0]
    assert "completed_at >= %s" in list_sql
    assert "LIMIT %s OFFSET %s" in list_sql
    assert list_params == (4, datetime(2026, 11, 1, 12, 0), 100, 200)
    assert captured[1][1] == (4, datetime(2026, 11, 1, 12, 0))
    assert total == 7
