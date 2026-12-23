"""Stored secrets must not come out of a report under another name."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import reporting


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeDb:
    """Runs report SQL on SQLite; ``mysql`` picks how the check reads quotes."""

    def __init__(self, mysql: bool):
        self.mysql = mysql
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE users (id INTEGER, email TEXT, password_hash TEXT);
            INSERT INTO users VALUES (1, 'a@example.com', 'HASHED');
            CREATE TABLE assets (id INTEGER, name TEXT, serial TEXT);
            INSERT INTO assets VALUES (1, 'Laptop', 'S1');
            """
        )

    def is_sqlite(self):
        return not self.mysql

    async def fetch_many(self, sql, size):
        return self.connection.execute(sql).fetchmany(size)

    async def fetch_all(self, sql, params=None):
        if not self.mysql:
            return self.connection.execute(sql).fetchall()
        assert "information_schema" in sql.lower()
        return [
            {"table_name": table, "column_name": row["name"]}
            for table in ("users", "assets")
            for row in self.connection.execute(f"PRAGMA table_info({table})")
        ]


@pytest.fixture(params=[True, False], ids=["mysql", "sqlite"])
def database(request, monkeypatch):
    fake = FakeDb(request.param)
    monkeypatch.setattr(reporting, "db", fake)
    return fake


HIDDEN = [
    "SELECT password_hash AS x FROM users",
    "SELECT u.password_hash x FROM users u",
    "SELECT `password_hash` AS x FROM users",
    "SELECT PASSWORD_HASH AS x FROM users",
    "SELECT UPPER(password_hash) AS x FROM users",
    "SELECT email || password_hash AS x FROM users",
    "SELECT (SELECT password_hash FROM users) AS x",
    "SELECT x FROM (SELECT password_hash AS x FROM users) t",
    "SELECT email FROM users WHERE password_hash LIKE 'H%'",
    "SELECT email FROM users ORDER BY password_hash",
    "SELECT 'x' AS x UNION SELECT password_hash FROM users",
    "WITH t(x) AS (SELECT password_hash FROM users) SELECT x FROM t",
]
HIDDEN_BY_POSITION = [
    "SELECT 1 AS a, 2 AS b, 3 AS c UNION ALL SELECT * FROM users",
    "SELECT 1 AS a, 2 AS b, 3 AS c UNION ALL SELECT u.* FROM users u",
    "WITH t(a, b, c) AS (SELECT * FROM users) SELECT * FROM t",
    "WITH s AS (SELECT * FROM users), t(a, b, c) AS (SELECT * FROM s) SELECT c FROM t",
    "SELECT 1 AS x WHERE (1, 'a@example.com', 'I') > (SELECT * FROM `users` LIMIT 1)",
]


@pytest.mark.anyio
@pytest.mark.parametrize("sql", HIDDEN + HIDDEN_BY_POSITION)
async def test_renaming_a_secret_is_refused(database, sql):
    with pytest.raises(reporting.ReportingQueryError) as exc:
        await reporting.run_query(sql)
    assert exc.value.client_code == "secret_column"


@pytest.mark.parametrize("sql", HIDDEN)
def test_such_a_report_cannot_be_saved(database, sql):
    with pytest.raises(reporting.ReportingQueryError):
        reporting.validate_select_query(sql)


@pytest.mark.parametrize(
    ("mysql", "sql"),
    [
        # A backslash escapes a quote in MySQL, so the name is outside a string.
        (True, r"SELECT '\'', password_hash AS x, '\'' FROM users"),
        (True, "SELECT to\u212Aen AS x FROM sessions"),
        # SQLite has no such escape and reads double quotes as a column name.
        (False, r"SELECT '\', password_hash AS x, '\' FROM users"),
        (False, 'SELECT "password_hash" AS x FROM users'),
    ],
)
def test_quoting_does_not_hide_a_secret(monkeypatch, mysql, sql):
    monkeypatch.setattr(reporting, "db", FakeDb(mysql))
    with pytest.raises(reporting.ReportingQueryError):
        reporting.validate_select_query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        r"SELECT '\'', id INTO OUTFILE '/tmp/x', '\'' FROM users",
        "SELECT * FROM users PROCEDURE ANALYSE()",
    ],
)
def test_other_mysql_ways_out_are_refused(monkeypatch, sql):
    monkeypatch.setattr(reporting, "db", FakeDb(True))
    with pytest.raises(reporting.ReportingQueryError):
        reporting.validate_select_query(sql)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM users", {"id": 1, "email": "a@example.com", "password_hash": "[REDACTED]"}),
        ("SELECT password_hash, email FROM users", {"password_hash": "[REDACTED]", "email": "a@example.com"}),
        ("SELECT u.email, u.password_hash FROM users u", {"email": "a@example.com", "password_hash": "[REDACTED]"}),
        ("SELECT email FROM users WHERE password_hash IS NOT NULL", {"email": "a@example.com"}),
        ("SELECT 'password_hash' AS x", {"x": "password_hash"}),
        ("SELECT COUNT(*) AS n FROM users", {"n": 1}),
        ("SELECT id FROM users UNION SELECT id FROM users", {"id": 1}),
        ("SELECT id, name, serial FROM assets UNION SELECT * FROM assets", {"id": 1, "name": "Laptop", "serial": "S1"}),
        ("SELECT * FROM (SELECT id FROM assets UNION SELECT id FROM assets) t", {"id": 1}),
        ("SELECT SUM(id) * 2 AS total_tokens FROM users ORDER BY total_tokens", {"total_tokens": "[REDACTED]"}),
    ],
)
async def test_ordinary_reports_still_run(database, sql, expected):
    result = await reporting.run_query(sql)
    assert result["rows"] == [expected]


@pytest.mark.parametrize(
    "name",
    ["input_tokens", "token_count", "client_secret_expires_at", "api_key_id", "credential_version"],
)
def test_facts_about_secrets_can_be_used_freely(database, name):
    reporting.validate_select_query(f"SELECT SUM(u.{name}) AS x FROM t u ORDER BY u.{name}")


def _shipped_reports():
    pattern = re.compile(r"'((?:SELECT|WITH)\b(?:[^']|'')*)'", re.IGNORECASE)
    for path in sorted(Path("migrations").glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        if "reporting_queries" in text:
            for match in pattern.finditer(text):
                yield path.name, match[1].replace("''", "'")


def test_every_report_we_ship_is_still_accepted(monkeypatch):
    monkeypatch.setattr(reporting, "db", SimpleNamespace(is_sqlite=lambda: False))
    reports = list(_shipped_reports())
    assert len(reports) > 50
    for name, sql in reports:
        try:
            reporting.validate_select_query(sql)
        except reporting.ReportingQueryError as exc:
            assert exc.client_code != "secret_column", (name, sql, str(exc))
