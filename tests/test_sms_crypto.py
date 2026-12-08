from __future__ import annotations

import base64

import pytest

from app.core.config import get_settings
from app.security import sms_crypto


def _key(byte: bytes) -> str:
    return base64.b64encode(byte * 32).decode()


@pytest.fixture
def sms_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(
        settings, "sms_encryption_keys", f"k1:{_key(b'a')},k0:{_key(b'b')}"
    )
    monkeypatch.setattr(settings, "sms_encryption_active_key_id", "k1")
    monkeypatch.setattr(settings, "sms_fingerprint_key", _key(b"c"))
    return settings


def test_round_trip_unicode(sms_settings):
    text = "Printer 日本語 🙂"
    token = sms_crypto.encrypt_text(text, purpose="body", record_id="abc")
    assert token.startswith("v1:k1:")
    assert text not in token
    assert sms_crypto.decrypt_text(token, purpose="body", record_id="abc") == text


def test_wrong_record_id_fails(sms_settings):
    token = sms_crypto.encrypt_text("hi", purpose="body", record_id="abc")
    with pytest.raises(ValueError):
        sms_crypto.decrypt_text(token, purpose="body", record_id="other")


def test_wrong_purpose_fails(sms_settings):
    token = sms_crypto.encrypt_text("hi", purpose="body", record_id="abc")
    with pytest.raises(ValueError):
        sms_crypto.decrypt_text(token, purpose="number", record_id="abc")


def test_old_key_still_decrypts(sms_settings, monkeypatch):
    monkeypatch.setattr(sms_settings, "sms_encryption_active_key_id", "k0")
    token = sms_crypto.encrypt_text("old", purpose="body", record_id="1")
    assert token.startswith("v1:k0:")
    monkeypatch.setattr(sms_settings, "sms_encryption_active_key_id", "k1")
    assert sms_crypto.decrypt_text(token, purpose="body", record_id="1") == "old"


def test_missing_keys_raise(sms_settings, monkeypatch):
    monkeypatch.setattr(sms_settings, "sms_encryption_keys", "")
    with pytest.raises(sms_crypto.SMSCryptoNotConfigured):
        sms_crypto.ensure_configured()
    with pytest.raises(sms_crypto.SMSCryptoNotConfigured):
        sms_crypto.encrypt_text("x", purpose="body", record_id="1")


def test_missing_fingerprint_key_raises(sms_settings, monkeypatch):
    monkeypatch.setattr(sms_settings, "sms_fingerprint_key", "")
    with pytest.raises(sms_crypto.SMSCryptoNotConfigured):
        sms_crypto.ensure_configured()
    with pytest.raises(sms_crypto.SMSCryptoNotConfigured):
        sms_crypto.phone_fingerprint("+61400123456")


def test_malformed_token_is_value_error(sms_settings):
    with pytest.raises(ValueError):
        sms_crypto.decrypt_text("garbage", purpose="body", record_id="1")


def test_fingerprint_ignores_formatting(sms_settings):
    fp = sms_crypto.phone_fingerprint("+61 400 123 456")
    assert fp == sms_crypto.phone_fingerprint("61400123456")
    assert len(fp) == 64
    assert fp != sms_crypto.phone_fingerprint("+61400123457")


def test_redact_number():
    assert sms_crypto.redact_number("+61 400 123 456") == "…456"
