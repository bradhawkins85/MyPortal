"""Sensitive identifiers are redacted from call transcriptions before storage."""
from __future__ import annotations

import pytest

from app.services import transcript_redaction as tr
from app.services.transcript_redaction import redact_sensitive_text


@pytest.mark.parametrize(
    "text",
    [
        "Sure, it's 4111 1111 1111 1111 thanks.",
        "Sure, it's 4111-1111-1111-1111 thanks.",
        "Sure, it's 4111111111111111 thanks.",
        "Amex is 3782 822463 10005 okay",
        "Sure, it's 4-1-1-1-1-1-1-1-1-1-1-1-1-1-1-1 thanks.",
        "Sure, it's 4 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 - 1 thanks.",
        "Sure, it's 4, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1 thanks.",
        "Sure, it's 4. 1. 1. 1. 1. 1. 1. 1. 1. 1. 1. 1. 1. 1. 1. 1 thanks.",
        "it's four-one-one-one-one-one-one-one-one-one-one-one-one-one-one-one ok",
        "it's four one one one one one one one one one one one one one one one ok",
        "it's four double one one, one one one one, triple one one, one one one one ok",
    ],
)
def test_luhn_valid_card_numbers_redacted_anywhere(text):
    result = redact_sensitive_text(text)
    assert tr.CARD in result
    assert "1111" not in result
    assert "one one one one" not in result
    assert result.endswith(("thanks.", "okay", "ok"))


def test_card_number_after_keyword_redacted_even_with_transcription_error():
    result = redact_sensitive_text("My card number is 4111 1111 1111 1112.")
    assert result == f"My card number is {tr.CARD}."


def test_phone_numbers_and_ordinary_numbers_kept():
    text = "Call me back on 0412 345 678 about ticket 12345, it costs $250."
    assert redact_sensitive_text(text) == text


def test_cvv_and_expiry_redacted():
    result = redact_sensitive_text(
        "Card number 4111 1111 1111 1111, expiry 12/27 and the CVV is 123."
    )
    assert result == (
        f"Card number {tr.CARD}, expiry {tr.EXPIRY} and the CVV is {tr.CVV}."
    )


def test_spoken_security_code_and_month_expiry():
    result = redact_sensitive_text(
        "It expires March 2028 and the security code is seven four two."
    )
    assert result == f"It expires {tr.EXPIRY} and the security code is {tr.CVV}."


@pytest.mark.parametrize(
    "text",
    [
        "My passport number is PA1234567.",
        "My passport number is P A 1234567.",
        "My passport is number 123456789.",
    ],
)
def test_passport_numbers_redacted(text):
    result = redact_sensitive_text(text)
    assert tr.PASSPORT in result
    assert "1234567" not in result
    assert result.endswith(".")
    assert "is" in result


@pytest.mark.parametrize(
    "text",
    [
        "My driver's licence number is 12345678 and the card number is AB1234567",
        "drivers license 098765432",
        "Driving licence: 1234 5678",
    ],
)
def test_driver_licence_numbers_redacted(text):
    result = redact_sensitive_text(text)
    assert tr.DRIVER_LICENCE in result
    assert "5678" not in result
    assert "76543" not in result


def test_other_government_and_bank_identifiers_redacted():
    result = redact_sensitive_text(
        "TFN is 123 456 782, Medicare 2123 45670 1, SSN 123-45-6789, "
        "BSB 062-000 account 12345678."
    )
    for marker in (tr.TAX_FILE_NUMBER, tr.MEDICARE, tr.SOCIAL_SECURITY, tr.BANK_ACCOUNT):
        assert marker in result
    for fragment in ("456 782", "45670", "6789", "062-000", "12345678"):
        assert fragment not in result


def test_stereo_timestamps_are_not_treated_as_numbers():
    text = "[00:12] **Caller:** my card number is\n[00:15] **Caller:** 4111 1111 1111 1112"
    result = redact_sensitive_text(text)
    assert "[00:12]" in result and "[00:15]" in result
    assert "1112" not in result


def test_redaction_is_idempotent_and_handles_empty():
    once = redact_sensitive_text("passport PA1234567 card 4111 1111 1111 1111")
    assert redact_sensitive_text(once) == once
    assert redact_sensitive_text("") == ""
    assert redact_sensitive_text(None) is None


@pytest.mark.anyio("asyncio")
async def test_repository_redacts_before_saving(monkeypatch):
    from app.repositories import call_recordings as repo

    captured: list[tuple] = []

    async def fake_execute(sql, params):
        captured.append(params)

    async def fake_insert(sql, params):
        captured.append(params)
        return 7

    async def fake_fetch_one(sql, params):
        return {"id": 7}

    async def fake_get(recording_id):
        return {"id": recording_id}

    monkeypatch.setattr(repo.db, "execute", fake_execute)
    monkeypatch.setattr(repo.db, "execute_returning_lastrowid", fake_insert)
    monkeypatch.setattr(repo.db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(repo, "get_call_recording_by_id", fake_get)
    monkeypatch.setattr(repo, "_map_recording_row", lambda row: row)

    secret = "card 4111 1111 1111 1111"
    from datetime import datetime, timezone

    await repo.create_call_recording(
        file_path="/x.wav", file_name="x.wav", call_date=datetime.now(timezone.utc),
        transcription=secret,
    )
    await repo.update_call_recording(7, transcription=secret)
    await repo.force_update_call_recording(7, transcription=secret)

    assert len(captured) == 3
    for params in captured:
        assert not any(isinstance(p, str) and "4111" in p for p in params)
        assert any(isinstance(p, str) and tr.CARD in p for p in params)
        # The transcription_redacted flag is written alongside the text.
        text_index = next(i for i, p in enumerate(params) if isinstance(p, str) and tr.CARD in p)
        assert 1 in params[text_index + 1 :]

    captured.clear()
    await repo.update_call_recording(7, transcription="no secrets here")
    assert captured[0][:2] == ("no secrets here", 0)


def test_contains_redactions():
    assert tr.contains_redactions(f"card {tr.CARD}")
    assert not tr.contains_redactions("plain text")
    assert not tr.contains_redactions(None)


@pytest.mark.anyio("asyncio")
async def test_voice_monitor_transcript_redacted_before_saving(monkeypatch):
    from app.repositories import voice_monitor as repo

    captured: list[tuple] = []

    async def fake_rowcount(sql, params):
        captured.append(params)
        return 1

    monkeypatch.setattr(repo.db, "execute_rowcount", fake_rowcount)
    await repo.store_transcript(1, 2, "my passport is PA1234567")
    assert captured[0][1] == f"my passport is {tr.PASSPORT}"


def test_recordings_are_redacted_when_read():
    from app.repositories.call_recordings import _map_recording_row

    mapped = _map_recording_row(
        {
            "id": 1,
            "transcription": "card 4111 1111 1111 1111",
            "transcription_redacted": 0,
            "ai_match_reason": "Caller read passport PA1234567",
            "ai_should_create_ticket_reason": None,
        }
    )
    assert mapped["transcription"] == f"card {tr.CARD}"
    assert mapped["transcription_redacted"] is True
    assert tr.PASSPORT in mapped["ai_match_reason"]

    clean = _map_recording_row({"id": 2, "transcription": "hello", "transcription_redacted": 0})
    assert clean["transcription_redacted"] is False


def test_recording_ai_summary_redacted_when_read():
    import json

    from app.repositories.call_recordings import _map_recording_row

    raw = json.dumps({"overview": "Caller paid with card 4111 1111 1111 1111", "responsibilities": []})
    summary = _map_recording_row({"id": 1, "ai_summary": raw})["ai_summary"]
    assert summary is not None
    rendered = json.dumps(summary)
    assert "4111" not in rendered
    assert tr.CARD in rendered
