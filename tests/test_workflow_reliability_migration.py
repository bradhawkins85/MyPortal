"""The workflow reliability migration is repeatable and also runs on SQLite."""

from __future__ import annotations

import pytest

from app.core.database import db
from tests.staff_workflow_database import RELIABILITY_MIGRATION, create_schema, use_sqlite


def test_header_allows_running_alongside_the_previous_release():
    metadata = db._migration_metadata(RELIABILITY_MIGRATION)
    assert metadata["phase"] == "expand"
    assert "-- maintenance: false" in RELIABILITY_MIGRATION.read_text(encoding="utf-8")


def test_every_statement_can_be_repeated():
    sql = "\n".join(
        line
        for line in RELIABILITY_MIGRATION.read_text(encoding="utf-8").splitlines()
        if not line.startswith("--")
    )
    statements = [part.strip() for part in sql.split(";") if part.strip()]
    assert statements
    for statement in statements:
        assert "IF NOT EXISTS" in statement, statement


@pytest.mark.anyio("asyncio")
async def test_adds_the_columns_on_sqlite(monkeypatch, tmp_path):
    use_sqlite(monkeypatch, tmp_path / "migration.db")
    await db.connect()
    try:
        await create_schema()
        columns = {
            row["name"]
            for row in await db.fetch_all(
                "PRAGMA table_info(staff_onboarding_workflow_executions)"
            )
        }
        assert {"heartbeat_at", "run_token", "request_batch"} <= columns
    finally:
        await db.disconnect()
