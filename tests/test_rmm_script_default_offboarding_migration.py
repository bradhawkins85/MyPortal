from pathlib import Path


MIGRATION = Path(__file__).parent.parent / "migrations" / "648_rmm_script_default_offboarding.sql"


def test_default_offboarding_migration_adds_the_flag():
    sql = MIGRATION.read_text(encoding="utf-8")

    assert sql.startswith("-- phase: expand")
    assert (
        "ALTER TABLE rmm_scripts ADD COLUMN IF NOT EXISTS is_default_offboarding TINYINT(1) NOT NULL DEFAULT 0" in sql
    )
