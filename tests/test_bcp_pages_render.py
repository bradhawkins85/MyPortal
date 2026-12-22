"""The Continuity pages use the shared page parts and render with real data."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.api.routes import bcp

BCP_TEMPLATES = sorted(
    (Path(__file__).resolve().parent.parent / "app" / "templates" / "bcp").glob("*.html")
)
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("due_date", "completed_at", "expected"),
    [
        (None, None, False),
        (datetime(2026, 6, 14), None, True),
        (NOW - timedelta(days=1), None, True),
        (datetime(2026, 6, 16), None, False),
        (datetime(2026, 6, 14), datetime(2026, 6, 15), False),
    ],
)
def test_overdue_accepts_dates_with_and_without_a_time_zone(due_date, completed_at, expected) -> None:
    assert bcp._is_overdue(due_date, completed_at, NOW) is expected


def test_recovery_page_does_not_call_the_clock_from_the_template() -> None:
    # `now` was a datetime in the page context, so `now()` failed for every
    # action that had a due date.
    recovery = next(path for path in BCP_TEMPLATES if path.name == "recovery.html")
    source = recovery.read_text(encoding="utf-8")
    assert "now()" not in source
    assert "action.is_overdue" in source


@pytest.mark.parametrize("path", BCP_TEMPLATES, ids=lambda path: path.name)
def test_continuity_pages_use_shared_dialogs_and_headings(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    assert "<dialog" not in source
    assert "<h1" not in source
    assert "onclick=" not in source
    assert "onsubmit=" not in source
    assert 'class="btn' not in source
