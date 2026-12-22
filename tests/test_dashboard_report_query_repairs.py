"""Built-in dashboard reports must query tables that exist and show readable data."""

import asyncio
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import Database
from app.services import dashboard_layouts
from app.services.dashboard_layouts import validate_layout
from app.services.reporting import uses_company_context, validate_select_query

MIGRATION = (
    Path(__file__).parent.parent
    / "migrations"
    / "659_fix_dashboard_report_queries.sql"
)
REPAIRED = {
    "dashboard-backup-jobs-by-status",
    "dashboard-calls-30-days",
    "dashboard-calls-by-day",
    "dashboard-compliance-by-status",
    "dashboard-compliance-checks",
    "dashboard-forms",
    "dashboard-issues",
    "dashboard-issues-by-status",
    "dashboard-knowledge-articles",
    "dashboard-quotes",
    "dashboard-quotes-by-status",
    "dashboard-subscriptions",
}


def _statements() -> list[str]:
    return Database()._split_sql_statements(MIGRATION.read_text(encoding="utf-8"))


def _original_query(statement: str) -> str:
    return re.search(
        r"AND sql_query = '((?:[^']|'')*)'", statement
    ).group(1).replace("''", "'")


def _migrate(rows: list[tuple[str, str]]) -> dict[str, str]:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE reporting_queries (slug TEXT, sql_query TEXT, is_system INTEGER)"
    )
    conn.executemany("INSERT INTO reporting_queries VALUES (?, ?, 1)", rows)
    for _ in range(2):  # safe to run again
        for statement in _statements():
            conn.execute(statement)
    return dict(conn.execute("SELECT slug, sql_query FROM reporting_queries"))


def _originals() -> list[tuple[str, str]]:
    return [
        (
            re.search(r"WHERE slug = '([^']+)'", statement).group(1),
            _original_query(statement),
        )
        for statement in _statements()
    ]


def test_every_broken_report_is_repaired():
    migrated = _migrate(_originals())

    assert set(migrated) == REPAIRED
    for slug, query in migrated.items():
        assert query != dict(_originals())[slug]
        assert validate_select_query(query) == query
        assert uses_company_context(query), slug
        if "-by-" in slug:
            assert " AS X, " in query and " AS Y " in query, slug


def test_repaired_reports_match_the_queries_already_installed():
    released = "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(MIGRATION.parent.glob("*.sql"))
        if path.name.startswith(("309_", "310_"))
    ).replace("''", "'")

    for slug, original in _originals():
        assert original in released, slug


def test_an_administrators_own_query_is_kept():
    assert _migrate([("dashboard-forms", "SELECT 1 AS mine")]) == {
        "dashboard-forms": "SELECT 1 AS mine"
    }


def _resolve(monkeypatch, panel, *, result=None, error=None):
    monkeypatch.setattr(
        dashboard_layouts.reporting_repo,
        "get_query_by_slug",
        AsyncMock(return_value={"id": 1, "sql_query": "SELECT ..."}),
    )
    monkeypatch.setattr(
        dashboard_layouts.reporting_service,
        "run_query_with_context",
        AsyncMock(return_value=result, side_effect=error),
    )
    layout = validate_layout({"panels": [{"id": "tile", "report": "example", **panel}]})
    return asyncio.run(
        dashboard_layouts.resolve_layout(
            layout, company_id=1, can_run_all=True, user_id=9
        )
    )["panels"][0]


def test_failed_report_logs_the_database_error_without_showing_it(monkeypatch):
    logged = []
    monkeypatch.setattr(
        dashboard_layouts,
        "log_error",
        lambda message, **details: logged.append(details),
    )

    panel = _resolve(
        monkeypatch,
        {"type": "stat"},
        error=RuntimeError("(1146, \"Table 'myportal.issues' doesn't exist\")"),
    )

    assert "myportal" not in panel["error"]
    assert "report" in panel["error"]
    assert "myportal.issues" in logged[0]["error"]
    assert logged[0]["report"] == "example"


def test_graph_without_rows_is_empty_not_an_error(monkeypatch):
    panel = _resolve(
        monkeypatch, {"type": "graph"}, result={"columns": [], "rows": []}
    )

    assert "error" not in panel
    assert panel["chart_data"] == {"labels": [], "series": []}


@pytest.mark.parametrize(
    "columns, row, expected",
    [
        (["id", "name"], {"id": 7, "name": "Reception PC"}, ["Reception PC"]),
        (["name", "id"], {"name": "Reception PC", "id": 7}, ["Reception PC"]),
        (["id"], {"id": 7}, [7]),
    ],
)
def test_list_tiles_show_names_rather_than_ids(monkeypatch, columns, row, expected):
    panel = _resolve(
        monkeypatch,
        {"type": "stat", "function": "list"},
        result={"columns": columns, "rows": [row]},
    )

    assert panel["value"] == expected


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_graph_drawing():
    result = subprocess.run(  # nosec B603
        ["node", "--test", str(Path(__file__).parent / "test_dashboard_chart.js")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout
