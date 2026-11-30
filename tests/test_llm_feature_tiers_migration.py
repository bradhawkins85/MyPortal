from pathlib import Path

MIGRATION = Path(__file__).parent.parent / "migrations" / "602_llm_feature_tiers.sql"


def test_llm_feature_tiers_migration_is_idempotent_expand():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand\n")
    assert "CREATE TABLE IF NOT EXISTS llm_feature_tiers" in sql
    assert "feature VARCHAR(191) NOT NULL PRIMARY KEY" in sql
    assert "tier VARCHAR(16) NOT NULL" in sql
