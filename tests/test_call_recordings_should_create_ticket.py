"""AI assessment of whether an unfiled call should have become a ticket.

Also covers the Call Recordings table's column picker and the ticket number
shown after a ticket is created from a call.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.repositories import call_recordings as call_recordings_repo
from app.schemas.call_recordings import CallRecordingResponse
from app.services import ai_ticket_matching
from app.services import call_recordings as service

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "app" / "templates" / "admin" / "call_recordings.html"
MIGRATION = ROOT / "migrations" / "611_call_recordings_ticket_need_and_names.sql"


def _ai_result(payload: dict) -> dict:
    return {"status": "succeeded", "response": json.dumps(payload)}


# --- AI prompt and parsing ---------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(True, True), (False, False), ("yes", True), ("No", False), ("true", True), (1, True),
     (0, False), (None, None), ("maybe", None), (5, None), ([], None)],
)
def test_validated_needs_ticket(value, expected):
    assert ai_ticket_matching._validated_needs_ticket(value) is expected


def test_assess_call_needs_ticket_parses_answer(monkeypatch):
    captured = {}

    async def fake_trigger(slug, payload, background=True):
        captured["prompt"] = payload["prompt"]
        return _ai_result({"needs_ticket": True, "reason": "Caller reported email outage"})

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    result = asyncio.run(ai_ticket_matching.assess_call_needs_ticket("Email is down for everyone"))

    assert result == {"needs_ticket": True, "reason": "Caller reported email outage"}
    assert "BEGIN_UNTRUSTED_RECORDS" in captured["prompt"]
    assert "wrong numbers" in captured["prompt"]


@pytest.mark.parametrize("answer", [{"needs_ticket": "perhaps", "reason": "x"}, {"reason": "no field"}])
def test_assess_call_needs_ticket_rejects_unclear_answer(monkeypatch, answer):
    async def fake_trigger(*_args, **_kwargs):
        return _ai_result(answer)

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    assert asyncio.run(ai_ticket_matching.assess_call_needs_ticket("hello")) is None


def test_analyse_call_returns_needs_ticket(monkeypatch):
    async def fake_excerpt(_ticket_id):
        return ""

    async def fake_trigger(*_args, **_kwargs):
        return _ai_result({
            "ticket_id": None, "reason": "New topic", "notes": "", "tasks": [],
            "needs_ticket": True, "needs_ticket_reason": "Caller needs a new laptop quote",
        })

    monkeypatch.setattr(ai_ticket_matching, "_latest_reply_excerpt", fake_excerpt)
    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    result = asyncio.run(ai_ticket_matching.analyse_call_for_ticket(
        "I need a quote", [{"id": 10, "subject": "Printer", "status": "open"}]
    ))

    assert result["ticket_id"] is None
    assert result["needs_ticket"] is True
    assert result["needs_ticket_reason"] == "Caller needs a new laptop quote"
    assert '"needs_ticket"' in ai_ticket_matching._CALL_INSTRUCTIONS


# --- filing and assessment ---------------------------------------------------


@pytest.fixture
def env(monkeypatch):
    state: dict = {
        "recording": {
            "id": 3, "transcription": "My email stopped working this morning.",
            "transcription_status": "completed", "linked_ticket_id": None, "ai_match_status": None,
            "phone_number": "+61400123456", "caller_staff_id": 8, "caller_first_name": "Sam",
            "call_date": datetime(2026, 6, 16, 3, 0, tzinfo=timezone.utc), "duration_seconds": 125,
        },
        "needs": [], "results": [], "assess_calls": 0, "allowed": True, "candidates": [],
    }

    async def get_recording(_recording_id):
        return dict(state["recording"])

    async def set_result(recording_id, *, status, reason=None, ticket_id=None):
        state["results"].append((recording_id, status))

    async def set_need(recording_id, *, should_create, reason=None):
        state["needs"].append((recording_id, should_create, reason))
        state["recording"]["ai_should_create_ticket"] = should_create
        state["recording"]["ai_should_create_ticket_reason"] = reason
        state["recording"]["ai_should_create_ticket_at"] = datetime(2026, 6, 16)

    async def contact(_recording):
        return {"requester_id": None, "requester_staff_id": 8, "company_id": 4}

    async def consent(_recording):
        return state["allowed"]

    async def candidates(**_kwargs):
        return state["candidates"]

    async def assess(_transcript, call_context=None):
        state["assess_calls"] += 1
        return state.get("assessment", {"needs_ticket": True, "reason": "Email outage reported"})

    monkeypatch.setattr(service.call_recordings_repo, "get_call_recording_by_id", get_recording)
    monkeypatch.setattr(service.call_recordings_repo, "set_ai_match_result", set_result)
    monkeypatch.setattr(service.call_recordings_repo, "set_should_create_ticket", set_need)
    monkeypatch.setattr(service, "_call_contact", contact)
    monkeypatch.setattr(service.ai_consent, "is_ai_allowed_for_call", consent)
    monkeypatch.setattr(ai_ticket_matching, "find_open_ticket_candidates", candidates)
    monkeypatch.setattr(ai_ticket_matching, "assess_call_needs_ticket", assess)
    return state


def test_call_without_open_tickets_is_assessed(env):
    result = asyncio.run(service.file_recording_to_open_ticket(3))

    assert result["status"] == "no_candidates"
    assert result["should_create_ticket"] is True
    assert env["needs"] == [(3, True, "Email outage reported")]
    assert env["results"] == [(3, "no_candidates")]


def test_unmatched_call_reuses_matching_answer(env, monkeypatch):
    env["candidates"] = [{"id": 10}]

    async def analyse(*_args, **_kwargs):
        return {"ticket_id": None, "reason": "Different issue", "notes": "", "tasks": [],
                "needs_ticket": False, "needs_ticket_reason": "Wrong number"}

    monkeypatch.setattr(ai_ticket_matching, "analyse_call_for_ticket", analyse)

    result = asyncio.run(service.file_recording_to_open_ticket(3))

    assert result["status"] == "no_match"
    assert env["needs"] == [(3, False, "Wrong number")]
    assert env["assess_calls"] == 0


def test_unmatched_call_without_answer_asks_separately(env, monkeypatch):
    env["candidates"] = [{"id": 10}]

    async def analyse(*_args, **_kwargs):
        return {"ticket_id": None, "reason": "Different issue", "notes": "", "tasks": [], "needs_ticket": None}

    monkeypatch.setattr(ai_ticket_matching, "analyse_call_for_ticket", analyse)

    asyncio.run(service.file_recording_to_open_ticket(3))

    assert env["assess_calls"] == 1
    assert env["needs"] == [(3, True, "Email outage reported")]


def test_assessment_failure_leaves_call_unassessed(env):
    env["assessment"] = None

    result = asyncio.run(service.file_recording_to_open_ticket(3))

    assert result["status"] == "no_candidates"
    assert "should_create_ticket" not in result
    assert env["needs"] == []


def test_assess_recording_opted_out_is_not_sent_to_ai(env):
    env["allowed"] = False

    updated = asyncio.run(service.assess_recording_ticket_need(3))

    assert env["assess_calls"] == 0
    assert env["needs"] == [(3, None, "A party to the call opted out of AI processing")]
    assert updated["ai_should_create_ticket"] is None


def test_assess_recording_skips_linked_and_assessed_calls(env):
    env["recording"]["linked_ticket_id"] = 9
    asyncio.run(service.assess_recording_ticket_need(3, force=True))
    env["recording"]["linked_ticket_id"] = None
    env["recording"]["ai_should_create_ticket_at"] = datetime(2026, 6, 1)
    asyncio.run(service.assess_recording_ticket_need(3))

    assert env["assess_calls"] == 0

    asyncio.run(service.assess_recording_ticket_need(3, force=True))
    assert env["assess_calls"] == 1


def test_assess_recording_raises_when_ai_unusable(env):
    env["assessment"] = None

    with pytest.raises(service.TicketNeedUnavailable):
        asyncio.run(service.assess_recording_ticket_need(3))
    assert env["needs"] == []


def test_backfill_stops_when_ai_not_configured_or_unusable(env, monkeypatch):
    async def listed(limit=1):
        return [{"id": 3}, {"id": 4}]

    module = {"value": None}

    async def get_module(_slug):
        return module["value"]

    monkeypatch.setattr(service.call_recordings_repo, "list_recordings_needing_ticket_assessment", listed)
    monkeypatch.setattr(service.modules_service, "get_module", get_module)

    assert asyncio.run(service.assess_unassessed_recordings()) == {"assessed": 0, "stopped": "not_configured"}

    module["value"] = {"enabled": True}
    env["assessment"] = None
    assert asyncio.run(service.assess_unassessed_recordings()) == {"assessed": 0, "stopped": "unusable"}
    assert env["assess_calls"] == 1

    env["assessment"] = {"needs_ticket": False, "reason": "Social call"}
    assert asyncio.run(service.assess_unassessed_recordings()) == {"assessed": 2}


# --- repository and API ------------------------------------------------------


def test_repository_maps_and_filters_should_create_ticket(monkeypatch):
    captured = {}

    async def fetch_all(sql, params):
        captured["sql"], captured["params"] = sql, params
        return [{"id": 1, "ai_should_create_ticket": 1, "linked_ticket_number": 42}]

    monkeypatch.setattr(call_recordings_repo.db, "fetch_all", fetch_all)

    rows = asyncio.run(call_recordings_repo.list_call_recordings(should_create_ticket=True, search="a"))

    assert rows[0]["ai_should_create_ticket"] is True
    assert "cr.linked_ticket_id IS NULL AND cr.ai_should_create_ticket = 1" in captured["sql"]
    assert "COALESCE(t.ticket_number, t.id) AS linked_ticket_number" in captured["sql"]
    assert captured["sql"].count("%s") == len(captured["params"])


def test_response_accepts_text_ticket_numbers_and_assessment():
    now = datetime.now(timezone.utc)
    record = CallRecordingResponse.model_validate({
        "id": 1, "file_path": "/x.mp3", "file_name": "x.mp3", "call_date": now,
        "transcription_status": "completed", "created_at": now, "updated_at": now,
        "linked_ticket_id": 5, "linked_ticket_number": "T-77",
        "ai_should_create_ticket": True, "ai_should_create_ticket_reason": "Outage",
    })
    dumped = record.model_dump()
    assert dumped["linked_ticket_number"] == "T-77"
    assert dumped["ai_should_create_ticket"] is True


def test_create_ticket_response_falls_back_to_ticket_id(monkeypatch):
    from app.api.routes import call_recordings as api

    async def create(_recording_id, *, company_id, user_id):
        return {"id": 512, "ticket_number": None, "ai_summary_pending": True}

    monkeypatch.setattr(api.call_recordings_service, "create_ticket_from_recording", create)

    result = asyncio.run(api.create_ticket_from_recording(3, company_id=1, _=None, current_user={"id": 1}))

    assert result.ticket_id == 512
    assert result.ticket_number == 512
    assert result.ai_summary_pending is True


def test_migration_adds_columns_idempotently():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    for column in ("ai_should_create_ticket ", "ai_should_create_ticket_reason", "ai_should_create_ticket_at",
                   "ai_participant_names ", "ai_participant_names_status", "ai_participant_names_at"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_call_recordings_ai_should_create_ticket" in sql


# --- page ----------------------------------------------------------------------


def test_page_has_column_picker_and_should_create_column():
    html = TEMPLATE.read_text(encoding="utf-8") + (
        TEMPLATE.parents[2] / "static" / "js" / "call_recordings.js"
    ).read_text(encoding="utf-8")
    assert 'data-column-key="should_create_ticket">Should Create Ticket</th>' in html
    assert '{{ table_column_picker("recordings", [' in html
    assert 'data-table-id="recordings"' in html
    assert '<option value="needs_ticket">Should create ticket</option>' in html
    assert "assess-ticket-need" in html
    for key in ("datetime", "phone_number", "participants", "duration", "transcription_status", "linked_ticket",
                "should_create_ticket", "ai_ticket_match", "actions"):
        assert f'<td data-column-key="{key}"' in html


def test_table_columns_reapplies_layout_to_new_rows():
    js = (ROOT / "app" / "static" / "js" / "table_columns.js").read_text(encoding="utf-8")
    assert "table.addEventListener('table:rows-updated'" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_cells_render_ticket_number_and_assessment(tmp_path: Path) -> None:
    html = TEMPLATE.read_text(encoding="utf-8") + (
        TEMPLATE.parents[2] / "static" / "js" / "call_recordings.js"
    ).read_text(encoding="utf-8")
    start = html.index("    function escapeHtml(value)")
    end = html.index("    function getStatusBadge(status)")
    cases = [
        {"linked_ticket_id": 77, "linked_ticket_number": None},
        {"linked_ticket_id": 77, "linked_ticket_number": "T-9"},
        {"ai_should_create_ticket": True, "ai_should_create_ticket_reason": "<b>Outage</b>"},
        {"ai_should_create_ticket": False},
        {"ai_should_create_ticket": None, "ai_should_create_ticket_at": "2026-01-01T00:00:00"},
        {},
    ]
    script = tmp_path / "cells.js"
    script.write_text(
        html[start:end]
        + f"\nconst cases = {json.dumps(cases)};"
        + "\nconsole.log(JSON.stringify({"
        + "linked: cases.slice(0, 2).map(getLinkedTicketCell),"
        + "should: cases.map(getShouldCreateTicketCell)}));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True)  # nosec B603
    out = json.loads(result.stdout)

    assert ">#77</a>" in out["linked"][0]["html"]
    assert ">#T-9</a>" in out["linked"][1]["html"]
    linked, yes, no, unassessable, untouched = (out["should"][0], *out["should"][2:])
    assert linked["value"] == "linked"
    assert yes["value"] == "yes" and "status--warning" in yes["html"]
    assert "<b>" not in yes["html"] and "&lt;b&gt;Outage&lt;/b&gt;" in yes["html"]
    assert no["value"] == "no"
    assert unassessable["value"] == "unknown"
    assert untouched["value"] == ""
