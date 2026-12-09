from pathlib import Path

MIGRATION = Path(__file__).resolve().parents[1] / "migrations/633_rmm_rustdesk_conversions.sql"


def test_migration_creates_the_tracking_table_idempotently():
    sql = MIGRATION.read_text()
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS rmm_rustdesk_conversions" in sql
    assert "CREATE INDEX IF NOT EXISTS" in sql
