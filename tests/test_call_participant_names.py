"""Names spoken at the start of a call are shown on call recordings."""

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
from app.services import call_participants
from app.services import call_recordings as service

TEMPLATE = Path(__file__).resolve().parents[1] / "app" / "templates" / "admin" / "call_recordings.html"

TIMED = "\n".join([
    "[00:01] **Callee:** Thanks for calling, you're speaking with Tom.",
    "[00:04] **Caller:** Hi Tom, it's Sarah Lee from Acme.",
    "[00:29] **Caller:** The printer is jammed.",
    "[00:30] **Callee:** Let me put you through to Priya.",
    "[00:59] **Caller:** Is Ben there?",
    "[01:00] **Callee:** Hold on, Graham.",
    "[01:10] **Caller:** Thanks Graham.",
])


def _ai_result(payload: dict) -> dict:
    return {"status": "succeeded", "response": json.dumps(payload)}


# --- opening of the transcript -----------------------------------------------


@pytest.fixture(autouse=True)
def _default_name_window(monkeypatch):
    monkeypatch.delenv("CALL_NAME_DETECTION_SECONDS", raising=False)


def test_opening_keeps_only_first_60_seconds_of_timed_transcript():
    opening = call_participants.transcript_opening(TIMED)

    assert "Sarah Lee" in opening
    assert "Priya" in opening
    assert "Ben" in opening
    assert "Graham" not in opening


def test_opening_window_follows_env_override(monkeypatch):
    monkeypatch.setenv("CALL_NAME_DETECTION_SECONDS", "30")
    opening = call_participants.transcript_opening(TIMED)

    assert "printer is jammed" in opening
    assert "Priya" not in opening

    monkeypatch.setenv("CALL_NAME_DETECTION_SECONDS", "120")
    assert "Graham" in call_participants.transcript_opening(TIMED)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", 60), ("  ", 60), ("abc", 60), ("45", 45), ("90.0", 90), ("1", 10), ("100000", 600)],
)
def test_opening_seconds_reads_and_clamps_env(monkeypatch, raw, expected):
    monkeypatch.setenv("CALL_NAME_DETECTION_SECONDS", raw)
    assert call_participants.opening_seconds() == expected


def test_opening_of_untimed_transcript_is_cut_per_speaker():
    caller = " ".join(f"c{i}" for i in range(200))
    callee = " ".join(f"e{i}" for i in range(200))
    opening = call_participants.transcript_opening(f"**Caller:** {caller}\n**Callee:** {callee}")

    caller_line, callee_line = opening.splitlines()
    assert caller_line.startswith("**Caller:** c0 ")
    assert caller_line.endswith(" c149")
    assert callee_line.startswith("**Callee:** e0 ")
    assert callee_line.endswith(" e149")


def test_opening_of_empty_transcript_is_empty():
    assert call_participants.transcript_opening("") == ""
    assert call_participants.transcript_opening("  \n ") == ""


# --- AI answer validation ----------------------------------------------------


def test_validated_people_drops_unspoken_names_and_normalises():
    excerpt = call_participants.transcript_opening(TIMED)
    people = call_participants.validated_people(
        [
            {"name": "Sarah Lee", "role": "Caller", "organisation": "Acme"},
            {"name": "Tom", "role": "callee"},
            {"name": "tom", "role": "callee"},
            {"name": "Graham", "role": "unknown"},
            {"name": "Bob", "role": "caller"},
            {"name": "12345"},
            "SARAH LEE",
            42,
        ],
        excerpt,
    )

    assert people == [
        {"name": "Sarah Lee", "role": "caller", "organisation": "Acme"},
        {"name": "Tom", "role": "callee", "organisation": ""},
    ]
    assert call_participants.validated_people(["Tom"], excerpt) == [
        {"name": "Tom", "role": "unknown", "organisation": ""}
    ]
    assert call_participants.validated_people("nope", excerpt) == []


def test_extract_sends_only_the_opening(monkeypatch):
    captured = {}

    async def fake_trigger(slug, payload, background=True):
        captured["prompt"] = payload["prompt"]
        return _ai_result({"people": [{"name": "Sarah Lee", "role": "caller", "organisation": "Acme"}]})

    monkeypatch.setattr(call_participants.modules_service, "trigger_module", fake_trigger)

    people = asyncio.run(call_participants.extract_participant_names(call_participants.transcript_opening(TIMED)))

    assert people == [{"name": "Sarah Lee", "role": "caller", "organisation": "Acme"}]
    assert "Graham" not in captured["prompt"]
    assert "first 60 seconds" in captured["prompt"]
    assert "BEGIN_UNTRUSTED_RECORDS" in captured["prompt"]


@pytest.mark.parametrize("result", [{"status": "failed"}, _ai_result({"names": []}), {"status": "succeeded", "response": "not json"}])
def test_extract_returns_none_when_answer_unusable(monkeypatch, result):
    async def fake_trigger(*_args, **_kwargs):
        return result

    monkeypatch.setattr(call_participants.modules_service, "trigger_module", fake_trigger)

    assert asyncio.run(call_participants.extract_participant_names("hello Tom")) is None


# --- service -----------------------------------------------------------------


@pytest.fixture
def env(monkeypatch):
    state: dict = {
        "recording": {"id": 3, "transcription": TIMED, "transcription_status": "completed"},
        "stored": [], "allowed": True, "people": [{"name": "Tom", "role": "callee", "organisation": ""}],
        "calls": 0,
    }

    async def get_recording(_rid):
        return dict(state["recording"])

    async def set_names(rid, *, status, people=None):
        state["stored"].append((rid, status, people))
        state["recording"]["ai_participant_names_status"] = status
        state["recording"]["ai_participant_names"] = people

    async def consent(_recording):
        return state["allowed"]

    async def extract(excerpt):
        state["calls"] += 1
        state["excerpt"] = excerpt
        return state["people"]

    monkeypatch.setattr(service.call_recordings_repo, "get_call_recording_by_id", get_recording)
    monkeypatch.setattr(service.call_recordings_repo, "set_participant_names", set_names)
    monkeypatch.setattr(service.ai_consent, "is_ai_allowed_for_call", consent)
    monkeypatch.setattr(call_participants, "extract_participant_names", extract)
    return state


def test_identify_stores_names_from_opening(env):
    updated = asyncio.run(service.identify_call_participants(3))

    assert env["stored"] == [(3, "completed", [{"name": "Tom", "role": "callee", "organisation": ""}])]
    assert "Graham" not in env["excerpt"]
    assert updated["ai_participant_names_status"] == "completed"

    asyncio.run(service.identify_call_participants(3))
    assert env["calls"] == 1
    asyncio.run(service.identify_call_participants(3, force=True))
    assert env["calls"] == 2


def test_identify_skips_opted_out_calls(env):
    env["allowed"] = False

    asyncio.run(service.identify_call_participants(3))

    assert env["calls"] == 0
    assert env["stored"] == [(3, "skipped", None)]


def test_identify_raises_without_storing_when_ai_unusable(env):
    env["people"] = None

    with pytest.raises(service.ParticipantNamesUnavailable):
        asyncio.run(service.identify_call_participants(3))
    assert env["stored"] == []


def test_new_transcription_failure_resets_names_and_keeps_transcription(env):
    env["people"] = None
    fallback = {"id": 3, "transcription": TIMED}

    result = asyncio.run(service._name_participants_after_transcription(3, fallback))

    assert result is fallback
    assert env["stored"] == [(3, None, None)]


def test_backfill_stops_when_ai_unavailable(env, monkeypatch):
    module = {"value": None}

    async def get_module(_slug):
        return module["value"]

    async def listed(limit=1):
        return [{"id": 3}, {"id": 4}]

    monkeypatch.setattr(service.modules_service, "get_module", get_module)
    monkeypatch.setattr(service.call_recordings_repo, "list_recordings_needing_participant_names", listed)

    assert asyncio.run(service.name_unnamed_recordings()) == {"named": 0, "stopped": "not_configured"}
    module["value"] = {"enabled": True}
    env["people"] = None
    assert asyncio.run(service.name_unnamed_recordings()) == {"named": 0, "stopped": "unusable"}
    env["people"] = []
    assert asyncio.run(service.name_unnamed_recordings()) == {"named": 2}


# --- repository, schema, page ------------------------------------------------


def test_repository_parses_names_and_searches_them(monkeypatch):
    captured = {}

    async def fetch_all(sql, params):
        captured["sql"], captured["params"] = sql, params
        return [{"id": 1, "ai_participant_names": json.dumps([{"name": "Sarah", "role": "caller"}, {"x": 1}])}]

    monkeypatch.setattr(call_recordings_repo.db, "fetch_all", fetch_all)

    rows = asyncio.run(call_recordings_repo.list_call_recordings(search="Sarah"))

    assert rows[0]["ai_participant_names"] == [{"name": "Sarah", "role": "caller", "organisation": ""}]
    assert "cr.ai_participant_names LIKE %s" in captured["sql"]
    assert captured["sql"].count("%s") == len(captured["params"])
    assert call_recordings_repo._parse_participant_names("garbage") is None


def test_response_exposes_participant_names():
    now = datetime.now(timezone.utc)
    record = CallRecordingResponse.model_validate({
        "id": 1, "file_path": "/x.mp3", "file_name": "x.mp3", "call_date": now,
        "transcription_status": "completed", "created_at": now, "updated_at": now,
        "ai_participant_names": [{"name": "Sarah", "role": "caller", "organisation": "Acme"}],
        "ai_participant_names_status": "completed",
    })

    assert record.model_dump()["ai_participant_names"][0]["organisation"] == "Acme"


def test_page_has_people_on_call_column():
    html = TEMPLATE.read_text(encoding="utf-8") + (
        TEMPLATE.parents[2] / "static" / "js" / "call_recordings.js"
    ).read_text(encoding="utf-8")
    assert 'data-column-key="participants">People on Call</th>' in html
    assert '{"key": "participants", "label": "People on Call"}' in html
    assert "identify-participants" in html


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_participants_cell_escapes_and_labels(tmp_path: Path) -> None:
    html = TEMPLATE.read_text(encoding="utf-8") + (
        TEMPLATE.parents[2] / "static" / "js" / "call_recordings.js"
    ).read_text(encoding="utf-8")
    start = html.index("    function escapeHtml(value)")
    end = html.index("    function getStatusBadge(status)")
    cases = [
        {"ai_participant_names_status": "completed",
         "ai_participant_names": [{"name": "<b>Sarah</b>", "role": "caller", "organisation": "Acme"},
                                  {"name": "Tom", "role": "callee", "organisation": ""}]},
        {"ai_participant_names_status": "completed", "ai_participant_names": []},
        {"ai_participant_names_status": "skipped", "ai_participant_names": None},
        {},
    ]
    script = tmp_path / "cells.js"
    script.write_text(
        html[start:end] + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(getParticipantsCell)));\n",
        encoding="utf-8",
    )
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True)  # nosec B603
    named, empty, skipped, unread = json.loads(result.stdout)

    assert named["value"] == "<b>Sarah</b>, Tom"
    assert "<b>Sarah" not in named["html"] and "&lt;b&gt;Sarah&lt;/b&gt;" in named["html"]
    assert "(caller, Acme)" in named["html"] and "(answered)" in named["html"]
    assert "No names given" in empty["html"]
    assert "first minute" in empty["html"]
    assert "AI opted out" in skipped["html"]
    assert unread["value"] == ""
