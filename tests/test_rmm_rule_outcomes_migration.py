"""Migrations 704/705: outcomes per company, and the company scoped reports that read them."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.core.database import Database
from app.services.reporting import validate_select_query

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
REPORTS = {
    "rmm-event-log-rules-activity-company-scoped": "last_run_summary",
    "rmm-script-result-rules-activity-company-scoped": "last_run_summary",
    "health-check-remediations-company-scoped": "last_summary",
    "rmm-check-health-by-check-company-scoped": "last_failed_at",
}


def _run(conn: sqlite3.Connection, name: str) -> None:
    conn.executescript(Database()._adapt_sql_for_sqlite((MIGRATIONS / name).read_text(encoding="utf-8")))


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    rule = ("(id INTEGER PRIMARY KEY, name TEXT, company_id INT, action TEXT, is_enabled INT DEFAULT 1, "
            "script_id INT, next_script_id INT, cooldown_minutes INT, match_count INT, last_matched_at TEXT, "
            "last_run_summary TEXT);")
    conn.executescript(f"""
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE rmm_agents (id INTEGER PRIMARY KEY, company_id INT);
        CREATE TABLE tickets (id INTEGER PRIMARY KEY, company_id INT, status TEXT);
        CREATE TABLE rmm_scripts (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE rmm_event_log_rules {rule}
        CREATE TABLE rmm_script_result_rules {rule}
        CREATE TABLE rmm_event_log_rule_triggers (rule_id INT, agent_id INT);
        CREATE TABLE rmm_event_log_rule_tickets (rule_id INT, agent_id INT, ticket_id INT);
        CREATE TABLE rmm_script_result_rule_tickets (rule_id INT, agent_id INT, ticket_id INT);
        CREATE TABLE rmm_checks (id INTEGER PRIMARY KEY, name TEXT, company_id INT, check_type TEXT, target TEXT,
          action TEXT, is_enabled INT DEFAULT 1, last_failed_at TEXT, last_summary TEXT);
        CREATE TABLE rmm_check_states (check_id INT, agent_id INT, status TEXT);
        CREATE TABLE ai_health_check_remediations (id INTEGER PRIMARY KEY, detection_key TEXT, company_id INT,
          script_id INT, is_enabled INT DEFAULT 1, create_ticket INT DEFAULT 0, run_count INT, last_run_at TEXT,
          last_summary TEXT);
        CREATE TABLE reporting_queries (slug TEXT UNIQUE, sql_query TEXT);
        INSERT INTO companies VALUES (1, 'Contoso'), (2, 'Other');
    """)
    for table in ("rmm_event_log_rules", "rmm_script_result_rules"):
        conn.executescript(
            f"INSERT INTO {table} (id, name, company_id, match_count, last_matched_at, last_run_summary) VALUES "
            "(1, 'Every', NULL, 9, '2026-12-01', 'For OTHER-PC'), (2, 'Mine', 1, 4, '2026-12-02', 'For MY-PC');")
    conn.executescript("""
        INSERT INTO rmm_checks (id, name, company_id, last_failed_at, last_summary) VALUES
          (1, 'Every', NULL, '2026-12-01', 'For OTHER-PC'), (2, 'Mine', 1, '2026-12-02', 'For MY-PC');
        INSERT INTO ai_health_check_remediations (id, detection_key, company_id, run_count, last_run_at, last_summary)
          VALUES (1, 'every', NULL, 9, '2026-12-01', 'For OTHER-PC'), (2, 'mine', 1, 4, '2026-12-02', 'For MY-PC');
    """)
    conn.executemany("INSERT INTO reporting_queries VALUES (?, 'old')", [(slug,) for slug in REPORTS])
    return conn


def test_company_rules_keep_their_history_and_shared_ones_start_empty():
    conn = _database()
    _run(conn, "704_rmm_rule_outcomes.sql")
    _run(conn, "704_rmm_rule_outcomes.sql")
    _run(conn, "705_rmm_rule_outcomes_backfill.sql")
    _run(conn, "705_rmm_rule_outcomes_backfill.sql")  # running it again adds nothing
    rows = [tuple(row) for row in conn.execute(
        "SELECT rule_kind, company_id, agent_id, rule_id, match_count, last_matched_at, summary "
        "FROM rmm_rule_outcomes ORDER BY rule_kind")]
    assert rows == [(kind, 1, 0, 2, count, "2026-12-02", "For MY-PC")
                    for kind, count in (("check", 0), ("event_log", 4), ("remediation", 4), ("script_result", 4))]


def test_company_scoped_reports_show_only_the_companys_outcomes():
    conn = _database()
    _run(conn, "704_rmm_rule_outcomes.sql")
    _run(conn, "705_rmm_rule_outcomes_backfill.sql")
    for kind in ("event_log", "script_result", "check", "remediation"):
        conn.execute("INSERT INTO rmm_rule_outcomes VALUES (?, 2, 0, 1, 9, '2026-12-01', 'For OTHER-PC')", (kind,))
    for slug, column in REPORTS.items():
        query = conn.execute("SELECT sql_query FROM reporting_queries WHERE slug = ?", (slug,)).fetchone()[0]
        assert validate_select_query(query) == query
        mine = [dict(row) for row in conn.execute(query.replace("{{current.company}}", "1"))]
        theirs = [dict(row) for row in conn.execute(query.replace("{{current.company}}", "2"))]
        assert len(mine) == 2 and len(theirs) == 1, slug
        assert "OTHER-PC" not in str(mine) and "2026-12-01" not in str(mine), slug
        assert {row[column] for row in mine} == {None, "2026-12-02" if column == "last_failed_at" else "For MY-PC"}
        assert theirs[0][column] == ("2026-12-01" if column == "last_failed_at" else "For OTHER-PC")
