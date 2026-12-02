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
    return TEMPLATE.read_text(encoding="utf-8")


def test_table_has_ai_ticket_match_column_and_consistent_colspans() -> None:
    html = _template()
    assert 'data-column-key="ai_ticket_match">AI Ticket Match</th>' in html
    header_count = html.count("<th ", html.index('id="recordings-table"'), html.index("</thead>"))
    assert header_count == 7
    assert 'colspan="6"' not in html
    assert "${aiMatch.html}" in html


def test_list_response_exposes_ai_match_fields() -> None:
    now = datetime.now(timezone.utc)
    record = CallRecordingResponse.model_validate(
        {
            "id": 1, "file_path": "/x.mp3", "file_name": "x.mp3", "call_date": now,
            "transcription_status": "completed", "created_at": now, "updated_at": now,
            "linked_ticket_id": 5, "linked_ticket_number": 1234,
            "ai_match_status": "matched", "ai_match_reason": "Same printer issue",
        }
    )
    dumped = record.model_dump()
    assert dumped["ai_match_status"] == "matched"
    assert dumped["ai_match_reason"] == "Same printer issue"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ai_match_cell_links_ticket_and_escapes_reason(tmp_path: Path) -> None:
    html = _template()
    start = html.index("    function escapeHtml(value)")
    end = html.index("    function getStatusBadge(status)")
    cases = [
        {"ai_match_status": "matched", "linked_ticket_id": 5, "linked_ticket_number": 1234,
         "ai_match_reason": "<img src=x onerror=alert(1)>"},
        {"ai_match_status": "matched"},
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
    matched, unlinked, no_match, not_run = json.loads(result.stdout)

    assert '<a href="/admin/tickets/5" class="link">#1234</a>' in matched["html"]
    assert "<img" not in matched["html"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in matched["html"]
    assert "since unlinked" in unlinked["html"]
    assert "No matching ticket" in no_match["html"]
    assert not_run["value"] == ""
