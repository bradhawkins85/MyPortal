from pathlib import Path

MIGRATION = Path(__file__).parent.parent / "migrations" / "603_ticket_triage_suggestions.sql"


def test_ticket_triage_migration_is_idempotent_expand():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand\n")
    assert "CREATE TABLE IF NOT EXISTS ticket_triage_suggestions" in sql
    assert "ticket_id INT NOT NULL PRIMARY KEY" in sql
    assert "status VARCHAR(16) NOT NULL DEFAULT 'pending'" in sql
    assert "missing_info_json TEXT NULL" in sql
