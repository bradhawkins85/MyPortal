"""Compare email addresses without regard to case, in a way an index can serve."""

from __future__ import annotations

from app.core.database import db


def email_match(column: str, other: str = "%s") -> str:
    """Return SQL that is true when ``column`` and ``other`` are the same address.

    MySQL text columns already ignore case, and wrapping one in ``LOWER()``
    makes the database read every row. SQLite compares case unless told not to.
    Both arguments are SQL written in code, never user input.
    """
    if db.is_sqlite():
        return "LOWER(" + column + ") = LOWER(" + other + ")"
    return column + " = " + other
