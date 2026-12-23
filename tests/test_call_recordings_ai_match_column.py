"""The admin call recordings table shows the AI ticket match outcome."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.schemas.call_recordings import CallRecordingResponse

TEMPLATE = Path(__file__).resolve().parents[1] / "app" / "templates" / "admin" / "call_recordings.html"


def _template() -> str:
    return TEMPLATE.read_text(encoding="utf-8") + (
        TEMPLATE.parents[2] / "static" / "js" / "call_recordings.js"
    ).read_text(encoding="utf-8")


def test_table_has_ai_ticket_match_column_and_consistent_colspans() -> None:
    html = _template()
    assert 'data-column-key="ai_ticket_match">AI Ticket Match</th>' in html
    header_count = html.count("<th ", html.index('id="recordings-table"'), html.index("</thead>"))
    assert header_count == 10
    assert 'colspan="6"' not in html
    assert 'colspan="7"' not in html
    assert 'colspan="8"' not in html
    assert 'colspan="9"' not in html
    assert "${aiMatch.html}" in html


def test_list_response_exposes_ai_match_fields() -> None:
    now = datetime.now(timezone.utc)
    record = CallRecordingResponse.model_validate(
        {
            "id": 1, "file_path": "/x.mp3", "file_name": "x.mp3", "call_date": now,
            "transcription_status": "completed", "created_at": now, "updated_at": now,
            "linked_ticket_id": 5, "linked_ticket_number": 1234,
            "ai_match_status": "matched", "ai_match_reason": "Same printer issue",
            "ai_matched_ticket_id": 5, "ai_matched_ticket_number": "1234",
        }
    )
    dumped = record.model_dump()
    assert dumped["ai_match_status"] == "matched"
    assert dumped["ai_match_reason"] == "Same printer issue"
    assert dumped["ai_matched_ticket_id"] == 5
    assert dumped["ai_matched_ticket_number"] in (1234, "1234")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ai_match_cell_links_ticket_and_escapes_reason(tmp_path: Path) -> None:
    html = _template()
    start = html.index("    function escapeHtml(value)")
    end = html.index("    function getStatusBadge(status)")
    cases = [
        {"ai_match_status": "matched", "linked_ticket_id": 5, "linked_ticket_number": 1234,
         "ai_match_reason": "<img src=x onerror=alert(1)>"},
        {"ai_match_status": "matched", "linked_ticket_id": None,
         "ai_matched_ticket_id": 7, "ai_matched_ticket_number": 4321},
        {"ai_match_status": "matched", "ai_matched_ticket_id": 8},
        {"ai_match_status": "no_match", "ai_match_reason": "New topic"},
        {},
    ]
    script = tmp_path / "cell.js"
    script.write_text(
        html[start:end]
        + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(getAiMatchCell)));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True)  # nosec B603
    matched, unlinked, no_number, no_match, not_run = json.loads(result.stdout)

    assert '<a href="/admin/tickets/5" class="badge badge--success cr-ticket-badge"' in matched["html"]
    assert 'aria-label="Filed: ticket #1234">#1234</a>' in matched["html"]
    assert ">Filed<" not in matched["html"]
    assert "<img" not in matched["html"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in matched["html"]
    assert '<a href="/admin/tickets/7" class="badge badge--success cr-ticket-badge"' in unlinked["html"]
    assert ">#4321</a>" in unlinked["html"]
    assert '<a href="/admin/tickets/8" class="badge badge--success cr-ticket-badge"' in no_number["html"]
    assert ">#8</a>" in no_number["html"]
    assert "since unlinked" not in html
    assert "No matching ticket" in no_match["html"]
    assert not_run["value"] == ""


MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "608_call_recordings_ai_matched_ticket.sql"


def test_migration_backfills_ai_matched_ticket_on_sqlite() -> None:
    import sqlite3

    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    backfill = sql[sql.index("UPDATE call_recordings"):]

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE ticket_replies (id INTEGER PRIMARY KEY, ticket_id INTEGER, external_reference TEXT);
        CREATE TABLE call_recordings (
            id INTEGER PRIMARY KEY, linked_ticket_id INTEGER, ai_match_status TEXT,
            ai_matched_ticket_id INTEGER
        );
        INSERT INTO ticket_replies VALUES (1, 40, 'call-recording:12'), (2, 41, 'call-recording:123'),
            (3, 42, 'sms:614');
        INSERT INTO call_recordings VALUES
            (12, NULL, 'matched', NULL),
            (13, 55, 'matched', NULL),
            (14, 56, 'no_match', NULL);
        """
    )
    conn.executescript(backfill)
    rows = dict(conn.execute("SELECT id, ai_matched_ticket_id FROM call_recordings").fetchall())

    assert rows == {12: 40, 13: 55, 14: None}
