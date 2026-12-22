"""AI call summaries shown above call transcriptions."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.repositories import call_recordings as repo
from app.schemas.call_recordings import CallRecordingResponse
from app.services import call_recordings as service

ROOT = Path(__file__).resolve().parents[1]


def _recording(**overrides: Any) -> dict[str, Any]:
    now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    record = {
        "id": 7,
        "file_path": "/recordings/7.wav",
        "file_name": "7.wav",
        "phone_number": "0400000000",
        "call_date": now,
        "transcription": "**Caller:** My printer is offline.\n**Callee:** I'll restart the spooler tonight.",
        "transcription_status": "completed",
        "caller_first_name": "Jane",
        "caller_last_name": "Smith",
        "callee_first_name": None,
        "callee_last_name": None,
        "ai_summary": None,
        "ai_summary_status": None,
        "created_at": now,
        "updated_at": now,
    }
    record.update(overrides)
    return record


_GOOD_SUMMARY = {
    "overview": "Jane reported her printer was offline. The technician will restart the spooler.",
    "responsibilities": [
        {"party": "Callee", "actions": ["Restart the print spooler tonight"]},
        {"party": "Jane Smith", "actions": []},
    ],
}


def test_migration_adds_summary_columns() -> None:
    sql = (ROOT / "migrations" / "609_call_recordings_ai_summary.sql").read_text()
    assert sql.startswith("-- phase: expand")
    for column in ("ai_summary TEXT", "ai_summary_status VARCHAR(20)", "ai_summary_updated_at DATETIME"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql


def test_parse_call_summary_validates_and_trims() -> None:
    raw = "```json\n" + json.dumps(_GOOD_SUMMARY) + "\n```"
    parsed = service.parse_call_summary(raw)
    assert parsed["overview"].startswith("Jane reported")
    # Parties with no actions are dropped.
    assert parsed["responsibilities"] == [
        {"party": "Callee", "actions": ["Restart the print spooler tonight"]}
    ]


def test_parse_call_summary_rejects_empty_overview() -> None:
    with pytest.raises(ValueError):
        service.parse_call_summary(json.dumps({"overview": "  ", "responsibilities": []}))


def test_row_mapping_decodes_stored_summary() -> None:
    mapped = repo._map_recording_row({"id": 1, "ai_summary": json.dumps(_GOOD_SUMMARY)})
    assert mapped["ai_summary"]["overview"] == _GOOD_SUMMARY["overview"]
    assert repo._map_recording_row({"id": 1, "ai_summary": "not json"})["ai_summary"] is None


def test_response_schema_exposes_summary() -> None:
    response = CallRecordingResponse.model_validate(
        _recording(ai_summary=service.parse_call_summary(json.dumps(_GOOD_SUMMARY)), ai_summary_status="completed")
    )
    assert response.ai_summary is not None
    assert response.ai_summary.responsibilities[0].party == "Callee"
    assert response.ai_summary_status == "completed"


@pytest.mark.asyncio
async def test_generate_call_summary_stores_structured_summary() -> None:
    stored = {}

    async def fake_set(recording_id: int, *, status: str | None, summary: dict | None = None) -> None:
        stored.update(recording_id=recording_id, status=status, summary=summary)

    with patch.object(repo, "get_call_recording_by_id", AsyncMock(side_effect=[_recording(), _recording(ai_summary_status="completed")])), \
         patch.object(repo, "set_ai_summary", side_effect=fake_set), \
         patch.object(service.ai_consent, "is_ai_allowed_for_call", AsyncMock(return_value=True)), \
         patch.object(service.modules_service, "trigger_module", AsyncMock(
             return_value={"status": "succeeded", "response": {"response": json.dumps(_GOOD_SUMMARY)}}
         )) as trigger:
        await service.generate_call_summary(7)

    assert stored["status"] == "completed"
    assert stored["summary"]["responsibilities"][0]["actions"] == ["Restart the print spooler tonight"]
    payload = trigger.await_args.args[1]
    assert payload["format"] == "json"
    user_content = payload["messages"][1]["content"]
    assert "BEGIN_UNTRUSTED_RECORDS" in user_content
    assert "Jane Smith" in user_content
    assert "restart the spooler" in user_content


@pytest.mark.asyncio
async def test_generate_call_summary_skips_opted_out_calls() -> None:
    set_summary = AsyncMock()
    trigger = AsyncMock()
    with patch.object(repo, "get_call_recording_by_id", AsyncMock(return_value=_recording())), \
         patch.object(repo, "set_ai_summary", set_summary), \
         patch.object(service.ai_consent, "is_ai_allowed_for_call", AsyncMock(return_value=False)), \
         patch.object(service.modules_service, "trigger_module", trigger):
        await service.generate_call_summary(7)

    trigger.assert_not_awaited()
    set_summary.assert_awaited_once_with(7, status="skipped")


@pytest.mark.asyncio
async def test_generate_call_summary_keeps_existing_summary_unless_forced() -> None:
    existing = _recording(ai_summary=_GOOD_SUMMARY, ai_summary_status="completed")
    trigger = AsyncMock()
    with patch.object(repo, "get_call_recording_by_id", AsyncMock(return_value=existing)), \
         patch.object(service.modules_service, "trigger_module", trigger):
        result = await service.generate_call_summary(7)
    assert result is existing
    trigger.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_call_summary_requires_transcription() -> None:
    with patch.object(repo, "get_call_recording_by_id", AsyncMock(return_value=_recording(transcription=""))):
        with pytest.raises(ValueError):
            await service.generate_call_summary(7)


@pytest.mark.asyncio
async def test_unconfigured_ai_stores_nothing() -> None:
    set_summary = AsyncMock()
    with patch.object(repo, "get_call_recording_by_id", AsyncMock(return_value=_recording())), \
         patch.object(repo, "set_ai_summary", set_summary), \
         patch.object(service.ai_consent, "is_ai_allowed_for_call", AsyncMock(return_value=True)), \
         patch.object(service.modules_service, "trigger_module", AsyncMock(side_effect=ValueError("no module"))):
        with pytest.raises(service.CallSummaryUnavailable) as excinfo:
            await service.generate_call_summary(7)
    assert excinfo.value.code == "not_configured"
    set_summary.assert_not_awaited()


@pytest.mark.asyncio
async def test_unusable_answer_is_marked_failed() -> None:
    set_summary = AsyncMock()
    with patch.object(repo, "get_call_recording_by_id", AsyncMock(return_value=_recording())), \
         patch.object(repo, "set_ai_summary", set_summary), \
         patch.object(service.ai_consent, "is_ai_allowed_for_call", AsyncMock(return_value=True)), \
         patch.object(service.modules_service, "trigger_module", AsyncMock(
             return_value={"status": "succeeded", "response": "I cannot help with that"}
         )):
        with pytest.raises(service.CallSummaryUnavailable) as excinfo:
            await service.generate_call_summary(7)
    assert excinfo.value.code == "unusable"
    set_summary.assert_awaited_once_with(7, status="failed")


@pytest.mark.asyncio
async def test_backfill_summarises_existing_transcriptions_and_stops_without_ai() -> None:
    generate = AsyncMock(side_effect=[
        _recording(id=1, ai_summary_status="completed"),
        service.CallSummaryUnavailable("unusable"),
        service.CallSummaryUnavailable("not_configured"),
        _recording(id=4, ai_summary_status="completed"),
    ])
    with patch.object(repo, "list_recordings_needing_ai_summary", AsyncMock(
        return_value=[{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}]
    )), patch.object(service, "generate_call_summary", generate):
        result = await service.summarise_unsummarised_recordings()

    assert result == {"summarised": 1, "failed": 1, "stopped": "not_configured"}
    assert generate.await_count == 3


@pytest.mark.asyncio
async def test_idle_transcription_job_backfills_summaries() -> None:
    with patch.object(repo, "list_call_recordings", AsyncMock(return_value=[])), \
         patch.object(service, "summarise_unsummarised_recordings", AsyncMock(
             return_value={"summarised": 2, "failed": 0}
         )) as backfill:
        result = await service.process_queued_transcriptions()
    backfill.assert_awaited_once()
    assert result["ai_summaries"] == {"summarised": 2, "failed": 0}


@pytest.mark.asyncio
async def test_new_transcription_summary_failure_never_fails_transcription() -> None:
    fallback = _recording()
    with patch.object(service, "generate_call_summary", AsyncMock(side_effect=service.CallSummaryUnavailable("disabled"))), \
         patch.object(repo, "set_ai_summary", AsyncMock()) as set_summary:
        result = await service._summarise_new_transcription(7, fallback)
    assert result is fallback
    set_summary.assert_awaited_once_with(7, status=None)


def test_summary_feature_is_attributed_for_llm_usage() -> None:
    from app.services import llm_usage

    feature = llm_usage.FEATURES_BY_KEY["call_summaries"]
    assert ("app.services.call_recordings", "generate_call_summary") in feature.callers


def test_both_transcript_views_render_the_summary() -> None:
    admin = (ROOT / "app/templates/admin/call_recordings.html").read_text()
    admin_js = (ROOT / "app/static/js/call_recordings.js").read_text()
    ticket = (ROOT / "app/templates/admin/ticket_detail.html").read_text()
    ticket_js = (ROOT / "app/static/js/ticket_detail.js").read_text()
    for html in (admin, ticket):
        assert "data-call-summary" in html
        assert "/static/js/call_summary.js" in html
        # The summary sits above the transcription.
        assert html.index("data-call-summary-body") < html.index("transcript-content" if html is admin else "data-call-transcript-content")
    assert "'ai_summary': recording.ai_summary" in ticket
    assert "MyPortalCallSummary.mount" in admin_js
    assert "MyPortalCallSummary.mount" in ticket_js
    script = (ROOT / "app/static/js/call_summary.js").read_text()
    assert "/summarize" in script
    assert "innerHTML" not in script
