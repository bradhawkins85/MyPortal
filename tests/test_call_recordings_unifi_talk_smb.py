"""Tests for the Unifi Talk SMB share layout in the Call Recordings module."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.services import call_recordings as service
from app.services import modules as modules_service

CALL_NAME = "20261202_143202_61407638672_0004_51a7a4.mp3"
VOICEMAIL_NAME = "20261202_143409_61407638672_61756195185_f484a5.mp3"


def _make_layout(base, server: str = "Office Talk", period: str = "2026-12"):
    month = base / "Unifi Talk" / server / period
    (month / "Calls").mkdir(parents=True)
    (month / "Voicemails").mkdir(parents=True)
    call = month / "Calls" / CALL_NAME
    voicemail = month / "Voicemails" / VOICEMAIL_NAME
    call.write_bytes(b"fake audio")
    voicemail.write_bytes(b"fake audio")
    return call, voicemail


def test_unifi_talk_is_a_supported_phone_system():
    assert "unifi-talk" in modules_service.CALL_RECORDINGS_PHONE_SYSTEM_TYPES
    assert service._normalize_phone_system_type("Unifi-Talk") == "unifi-talk"
    normalised = modules_service._coerce_settings(
        "call-recordings",
        {"phone_system_type": "unifi-talk", "recordings_path": "/tmp/x"},
    )
    assert normalised["phone_system_type"] == "unifi-talk"


def test_env_selects_unifi_talk(monkeypatch):
    monkeypatch.setenv("CALL_RECORDINGS_PHONE_SYSTEM", "unifi-talk")
    normalised = modules_service._coerce_settings(
        "call-recordings", {"phone_system_type": "generic", "recordings_path": "/tmp/x"}
    )
    assert normalised["phone_system_type"] == "unifi-talk"


@pytest.mark.parametrize(
    ("name", "target"),
    [(CALL_NAME, "0004"), (VOICEMAIL_NAME, "61756195185")],
)
def test_parse_unifi_talk_file_name(name, target):
    parsed = service._parse_unifi_talk_file_name(name)
    assert parsed == {
        "phone_number": "61407638672",
        "target": target,
        "local_time": datetime(2026, 12, 2, 14, 32 if name == CALL_NAME else 34,
                               2 if name == CALL_NAME else 9),
    }


@pytest.mark.parametrize(
    "name", ["recording.mp3", "20261202_143202_61407638672_0004.mp3", "2026120_143202_a_b_c.mp3"]
)
def test_parse_unifi_talk_rejects_other_names(name):
    assert service._parse_unifi_talk_file_name(name) is None


def test_recording_kind_requires_month_and_kind_folder(tmp_path):
    call, voicemail = _make_layout(tmp_path)
    assert service._unifi_talk_recording_kind(call) == "call"
    assert service._unifi_talk_recording_kind(voicemail) == "voicemail"
    assert service._unifi_talk_recording_kind(tmp_path / "Calls" / CALL_NAME) is None
    assert service._unifi_talk_recording_kind(tmp_path / "2026-12" / "Other" / CALL_NAME) is None


def test_call_date_converts_local_time_to_utc():
    with patch("app.services.business_hours.default_timezone_name", return_value="Australia/Brisbane"):
        result = service._unifi_talk_call_date(datetime(2026, 12, 2, 14, 32, 2))
    assert result == datetime(2026, 12, 2, 4, 32, 2, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_sync_unifi_talk_creates_calls_and_voicemails(tmp_path):
    call, voicemail = _make_layout(tmp_path)
    (tmp_path / "Unifi Talk" / "notes.mp3").write_bytes(b"ignored")

    with patch.object(service.call_recordings_repo, "get_call_recording_by_file_path",
                      AsyncMock(return_value=None)), \
         patch.object(service.call_recordings_repo, "create_call_recording",
                      AsyncMock(return_value={"id": 1})) as create, \
         patch("app.services.business_hours.default_timezone_name", return_value="UTC"):
        result = await service.sync_recordings_from_filesystem(
            str(tmp_path), phone_system_type="unifi-talk", trusted_base=str(tmp_path)
        )

    assert result["created"] == 2
    assert result["errors"] == []
    by_path = {c.kwargs["file_path"]: c.kwargs for c in create.await_args_list}
    assert set(by_path) == {str(call.resolve()), str(voicemail.resolve())}
    for kwargs in by_path.values():
        assert kwargs["phone_number"] == "61407638672"
        assert kwargs["transcription_status"] == "pending"
    assert by_path[str(call.resolve())]["call_date"] == datetime(
        2026, 12, 2, 14, 32, 2, tzinfo=timezone.utc
    )


@pytest.mark.asyncio
async def test_sync_unifi_talk_skips_existing_and_reports_missing_layout(tmp_path):
    _make_layout(tmp_path)
    with patch.object(service.call_recordings_repo, "get_call_recording_by_file_path",
                      AsyncMock(return_value={"id": 9})), \
         patch.object(service.call_recordings_repo, "create_call_recording", AsyncMock()) as create:
        result = await service.sync_recordings_from_filesystem(
            str(tmp_path), phone_system_type="unifi-talk", trusted_base=str(tmp_path)
        )
    assert result["skipped"] == 2
    create.assert_not_awaited()

    empty = tmp_path / "empty"
    empty.mkdir()
    result = await service.sync_recordings_from_filesystem(
        str(empty), phone_system_type="unifi-talk", trusted_base=str(empty)
    )
    assert result["created"] == 0
    assert "No Unifi Talk recordings" in result["errors"][0]
