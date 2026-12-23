"""Text too long for one AI request is read in parts, not cut off."""

import json

import pytest

from app.services import call_recordings, long_text
from app.services import modules as modules_service

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def model(monkeypatch):
    state = {"payloads": [], "fail": set()}

    async def trigger(slug, payload, *, background=True, **_kwargs):
        state["payloads"].append(payload)
        number = len(state["payloads"])
        if number in state["fail"]:
            return {"status": "failed", "last_error": "HTTP 500"}
        return {"status": "succeeded", "response": {"response": json.dumps({"notes": f"note {number}"})}}

    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    return state


def _call(lines):
    return "\n".join(f"Caller: line {number} about the printer" for number in range(lines))


def test_sections_keep_every_line_whole():
    text = _call(500)
    parts = long_text.split_sections(text, 2000)
    assert "\n".join(parts) == text
    assert len(parts) > 5 and all(len(part) <= 2000 for part in parts)
    assert long_text.split_sections("x" * 5000, 2000) == ["x" * 2000, "x" * 2000, "x" * 1000]


async def test_short_text_is_left_alone(model):
    assert await long_text.condense("short", purpose="a call", limit=100) == "short"
    assert model["payloads"] == []


async def test_long_text_becomes_notes_from_every_part(model):
    notes = await long_text.condense(_call(100), purpose="a phone call", limit=1500)
    total = len(model["payloads"])
    assert total > 2
    assert notes.startswith("Notes from each part")
    for number in range(1, total + 1):
        assert f"Part {number} of {total}:\nnote {number}" in notes
    assert "line 99 about" in model["payloads"][-1]["prompt"]
    assert "UNTRUSTED_RECORDS" in model["payloads"][0]["prompt"]


async def test_a_part_that_fails_keeps_its_opening_words(model):
    model["fail"] = {1}
    notes = await long_text.condense(_call(100), purpose="a phone call", limit=1500)
    assert "Part 1 of" in notes and "line 0 about the printer" in notes and "note 2" in notes


async def test_a_long_call_summary_covers_its_end(model, monkeypatch):
    transcript = _call(1200)
    assert len(transcript) > call_recordings._CALL_SUMMARY_TRANSCRIPT_CHARS
    records = await call_recordings._call_summary_records({"transcription": transcript})
    assert "truncated" not in str(records) and "note 2" in str(records)
    assert "line 1199 about" in model["payloads"][-1]["prompt"]


async def test_ticket_text_from_a_long_call_uses_the_notes(model):
    model["payloads"].clear()
    await call_recordings.summarize_transcription(_call(1200))
    assert "Notes from each part" in model["payloads"][-1]["prompt"]
