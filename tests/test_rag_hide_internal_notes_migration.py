"""Migration 659 hides internal notes already stored in ticket search records."""

import sqlite3
from pathlib import Path

SQL = Path("migrations/670_rag_hide_internal_notes.sql").read_text()


def test_migration_hides_only_internal_note_passages_and_can_run_twice():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE rag_chunks (id INTEGER, chunk_text TEXT, is_active INTEGER)")
    connection.executemany(
        "INSERT INTO rag_chunks VALUES (?, ?, 1)",
        [
            (1, "[Section: Reply 1] Internal note mentioned by the customer"),
            (2, "[Section: Internal note 2 by Alex] overdue account"),
            (3, "[Section: Internal note 3] call back"),
        ],
    )
    for _ in range(2):
        connection.executescript(SQL)
        active = [row[0] for row in connection.execute("SELECT id FROM rag_chunks WHERE is_active = 1")]
        assert active == [1]


def test_migration_declares_its_deployment_metadata():
    for line in ("-- phase: data", "-- compatible-from: *", "-- compatible-to: *", "-- maintenance: false"):
        assert line in SQL
