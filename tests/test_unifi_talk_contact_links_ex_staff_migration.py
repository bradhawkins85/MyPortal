from pathlib import Path

import pytest

MIGRATION = (
    Path(__file__).parent.parent
    / "migrations"
    / "640_unifi_talk_contact_links_keep_as_ex_staff.sql"
)


def test_migration_adds_keep_as_ex_staff_flag():
    sql = MIGRATION.read_text(encoding="utf-8")

    assert sql.startswith("-- phase: expand")
    assert "ALTER TABLE unifi_talk_contact_links" in sql
    assert "ADD COLUMN IF NOT EXISTS keep_as_ex_staff TINYINT(1) NOT NULL DEFAULT 0" in sql


class _FakeDb:
    def __init__(self, existing):
        self.existing = existing
        self.executed = []

    async def fetch_one(self, sql, params):
        if "avatar_hash" in sql:
            assert "WHERE talk_uuid = %s" in sql and params == ("u",)
            return None
        assert "WHERE staff_id = %s" in sql and params == (5,)
        return self.existing

    async def execute(self, sql, params):
        self.executed.append((sql, params))


async def _saved_flag(monkeypatch, existing, **kwargs):
    from app.repositories import unifi_talk_contact_links as links_repo

    fake = _FakeDb(existing)
    monkeypatch.setattr(links_repo, "db", fake)
    await links_repo.save_link(staff_id=5, talk_id=1, talk_uuid="u", content_hash="h", **kwargs)
    sql, params = fake.executed[-1]
    assert "keep_as_ex_staff" in sql and sql.count("%s") == len(params)
    return params[-1]


@pytest.mark.asyncio
async def test_save_link_keeps_the_ex_staff_flag_unless_told(monkeypatch):
    assert await _saved_flag(monkeypatch, {"keep_as_ex_staff": 1}) == 1
    assert await _saved_flag(monkeypatch, None) == 0
    assert await _saved_flag(monkeypatch, {"keep_as_ex_staff": 1}, keep_as_ex_staff=False) == 0
    assert await _saved_flag(monkeypatch, None, keep_as_ex_staff=True) == 1


@pytest.mark.asyncio
async def test_clear_ex_staff_flags_targets_enabled_staff_only(monkeypatch):
    from app.repositories import unifi_talk_contact_links as links_repo

    executed = []

    class Db:
        async def execute(self, sql, params=None):
            executed.append((sql, params))

    monkeypatch.setattr(links_repo, "db", Db())
    await links_repo.clear_ex_staff_flags_of_enabled_staff()

    (sql, params), = executed
    assert sql.startswith("UPDATE unifi_talk_contact_links SET keep_as_ex_staff = 0")
    assert "staff_id IN (SELECT id FROM staff WHERE enabled = 1)" in sql
    assert params is None
