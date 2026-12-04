"""Long call recordings get a transcription timeout that scales with their length."""
from __future__ import annotations

import httpx
import pytest

from app.services import transcription


@pytest.fixture(autouse=True)
def _clear_timeout_env(monkeypatch):
    monkeypatch.delenv("TRANSCRIPTION_TIMEOUT_SECONDS", raising=False)


def test_short_recording_keeps_default_wait():
    timeout = transcription.transcription_timeout(30)
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.read >= 300
    assert timeout.read < 600
    assert timeout.connect == 30.0


def test_57_minute_recording_waits_longer_than_audio():
    duration = 57 * 60
    timeout = transcription.transcription_timeout(duration)
    assert timeout.read >= 2 * duration
    assert timeout.write >= 2 * duration


def test_unknown_duration_allows_an_hour():
    assert transcription.transcription_timeout(None).read >= 3600


def test_timeout_is_capped():
    timeout = transcription.transcription_timeout(48 * 3600)
    assert timeout.read == transcription.MAX_TRANSCRIPTION_TIMEOUT_SECONDS


def test_env_override_sets_minimum(monkeypatch):
    monkeypatch.setenv("TRANSCRIPTION_TIMEOUT_SECONDS", "900")
    assert transcription.transcription_timeout(10).read >= 900
    monkeypatch.setenv("TRANSCRIPTION_TIMEOUT_SECONDS", "not-a-number")
    assert transcription.transcription_timeout(10).read >= 300


@pytest.mark.asyncio
async def test_transcribe_recording_uses_duration_based_timeout(monkeypatch, tmp_path):
    from app.services import call_recordings

    audio = tmp_path / "long.wav"
    audio.write_bytes(b"RIFF0000WAVE")
    recording = {
        "id": 7, "file_path": str(audio), "file_name": "long.wav",
        "duration_seconds": 57 * 60, "transcription_status": "queued",
    }
    captured: dict = {}

    class _StopClient:
        def __init__(self, *args, **kwargs):
            captured["timeout"] = kwargs.get("timeout")
            raise RuntimeError("stop")

    async def _get(_id):
        return recording

    async def _update(_id, **kwargs):
        return {**recording, **kwargs}

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(call_recordings.call_recordings_repo, "get_call_recording_by_id", _get)
    monkeypatch.setattr(call_recordings.call_recordings_repo, "update_call_recording", _update)
    monkeypatch.setattr(
        call_recordings, "_transcription_env_settings",
        lambda: {"base_url": "http://asr", "api_key": "", "language": "", "stereo_split": False, "engine": "whisperx"},
    )
    monkeypatch.setattr(call_recordings.modules_service, "get_module", _noop)
    monkeypatch.setattr(call_recordings, "require_module_enabled", _noop)
    monkeypatch.setattr(call_recordings, "record_transcription_usage", _noop)
    monkeypatch.setattr(call_recordings.webhook_monitor, "create_manual_event", _noop)
    monkeypatch.setattr(call_recordings.httpx, "AsyncClient", _StopClient)

    async def _allowed(*args, **kwargs):
        return True

    monkeypatch.setattr(call_recordings.ai_consent, "is_ai_allowed_for_call", _allowed)

    with pytest.raises(RuntimeError):
        await call_recordings.transcribe_recording(7, force=True)
    assert captured["timeout"].read >= 2 * 57 * 60
