from pathlib import Path


def test_staff_on_premises_sid_migration_adds_column():
    migration = Path("migrations/649_staff_m365_on_premises_sid.sql")

    assert migration.exists()
    sql = migration.read_text(encoding="utf-8")

    assert sql.startswith("-- phase: expand")
    assert "ALTER TABLE staff" in sql
    assert "ADD COLUMN IF NOT EXISTS m365_on_premises_sid VARCHAR(184) NULL" in sql
