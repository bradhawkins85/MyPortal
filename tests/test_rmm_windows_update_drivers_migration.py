import sqlite3
from pathlib import Path


MIGRATION = Path(__file__).parent.parent / "migrations" / "654_rmm_windows_update_drivers_unattended.sql"


def test_driver_updates_migration_clears_the_needs_someone_flag_on_drivers_only():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: data")

    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE rmm_windows_updates (id INTEGER PRIMARY KEY, classification TEXT, "
                       "is_interactive INTEGER NOT NULL DEFAULT 0)")
    connection.executemany("INSERT INTO rmm_windows_updates (classification, is_interactive) VALUES (?, ?)",
                           [("Drivers", 1), ("Updates", 1), ("Drivers", 0)])
    connection.executescript(sql)
    connection.executescript(sql)  # idempotent
    rows = connection.execute("SELECT classification, is_interactive FROM rmm_windows_updates ORDER BY id").fetchall()
    assert rows == [("Drivers", 0), ("Updates", 1), ("Drivers", 0)]
