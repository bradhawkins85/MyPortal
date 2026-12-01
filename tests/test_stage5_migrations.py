from pathlib import Path

MIGRATIONS = Path(__file__).parent.parent / "migrations"


def test_company_report_summaries_migration():
    sql = (MIGRATIONS / "604_company_report_summaries.sql").read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand\n")
    assert "CREATE TABLE IF NOT EXISTS company_report_summaries" in sql
    assert "company_id INT NOT NULL PRIMARY KEY" in sql


def test_ticket_sentiment_migration():
    sql = (MIGRATIONS / "605_ticket_sentiment.sql").read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand\n")
    assert "CREATE TABLE IF NOT EXISTS ticket_sentiment" in sql
    assert "reply_id INT NOT NULL" in sql
