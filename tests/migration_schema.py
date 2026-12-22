"""An in-memory SQLite database with every table and column the migrations define.

Types, keys and constraints are left out. It exists so a query over many
modules' tables fails in a test when it names a table or column that does not
exist, without needing a MySQL server.
"""
from __future__ import annotations

import re
import sqlite3
from functools import lru_cache
from pathlib import Path

_MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
_NOT_COLUMNS = {"PRIMARY", "KEY", "UNIQUE", "INDEX", "CONSTRAINT", "FOREIGN", "FULLTEXT", "CHECK", "SPATIAL"}
_CREATE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?\s*\(", re.I)
_ALTER = re.compile(r"ALTER\s+TABLE\s+`?(\w+)`?\s+(.*?)(?=;|\Z)", re.I | re.S)
_ADD = re.compile(r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?", re.I)
_CHANGE = re.compile(r"\b(?:CHANGE\s+(?:COLUMN\s+)?`?(\w+)`?\s+`?(\w+)`?|RENAME\s+COLUMN\s+`?(\w+)`?\s+TO\s+`?(\w+)`?)", re.I)


def _body(sql: str, start: int) -> str:
    depth, quote = 1, ""
    for position in range(start, len(sql)):
        char = sql[position]
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                return sql[start:position]
    return sql[start:]


def _parts(body: str) -> list[str]:
    parts, depth, quote, current = [], 0, "", ""
    for char in body:
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in "()":
            depth += 1 if char == "(" else -1
        if char == "," and not depth and not quote:
            parts.append(current)
            current = ""
        else:
            current += char
    return [part.strip() for part in [*parts, current] if part.strip()]


@lru_cache(maxsize=1)
def tables() -> dict[str, tuple[str, ...]]:
    found: dict[str, list[str]] = {}
    paths = sorted(_MIGRATIONS.glob("*.sql"), key=lambda path: (int(re.match(r"\d+", path.name).group()), path.name))
    for path in paths:
        sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S)
        for match in _CREATE.finditer(sql):
            columns = found.setdefault(match.group(1).lower(), [])
            for part in _parts(_body(sql, match.end())):
                name = re.match(r"`?(\w+)`?", part)
                if name and name.group(1).upper() not in _NOT_COLUMNS and name.group(1).lower() not in columns:
                    columns.append(name.group(1).lower())
        for match in _ALTER.finditer(sql):
            columns = found.setdefault(match.group(1).lower(), [])
            for part in _parts(match.group(2)):
                changed = _CHANGE.match(part)
                added = _ADD.match(part)
                if changed:
                    columns.append((changed.group(2) or changed.group(4)).lower())
                elif added and added.group(1).upper() not in _NOT_COLUMNS and added.group(1).lower() not in columns:
                    columns.append(added.group(1).lower())
    return {name: tuple(dict.fromkeys(columns)) for name, columns in found.items() if columns}


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    for name, columns in tables().items():
        listed = ", ".join(f'"{column}" INTEGER PRIMARY KEY' if column == "id" else f'"{column}"' for column in columns)
        connection.execute(f'CREATE TABLE "{name}" ({listed})')
    return connection


class FakeDatabase:
    """The parts of ``app.core.database.db`` that read and write rows."""

    def __init__(self) -> None:
        self.connection = connect()

    def add(self, table: str, **values: object) -> int:
        columns = ", ".join(f'"{name}"' for name in values)
        marks = ", ".join("?" for _ in values)
        return self.connection.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({marks})', tuple(values.values())).lastrowid

    async def fetch_all(self, sql: str, params: tuple | list | None = None) -> list[dict]:
        return [dict(row) for row in self.connection.execute(sql.replace("%s", "?"), tuple(params or ())).fetchall()]

    async def fetch_one(self, sql: str, params: tuple | list | None = None) -> dict | None:
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params: tuple | list | None = None) -> None:
        self.connection.execute(sql.replace("%s", "?"), tuple(params or ()))

    async def execute_returning_lastrowid(self, sql: str, params: tuple | list | None = None) -> int:
        return self.connection.execute(sql.replace("%s", "?"), tuple(params or ())).lastrowid
