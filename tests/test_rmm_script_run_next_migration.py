from pathlib import Path


MIGRATION = Path(__file__).parent.parent / "migrations" / "634_rmm_script_run_next.sql"


def test_rmm_script_run_next_migration_adds_the_run_next_column():
    sql = MIGRATION.read_text(encoding="utf-8")

    assert sql.startswith("-- phase: expand")
    assert "ALTER TABLE rmm_script_runs ADD COLUMN IF NOT EXISTS run_next_at DATETIME NULL" in sql
