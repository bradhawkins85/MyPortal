"""Authenticated encryption and phone fingerprints for the SMS message log.

SMS keys live in their own deployment key domain and never fall back to the
TOTP or vault keys. Nothing here ever degrades to plaintext.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import get_settings
from app.repositories.phone_contacts import phone_digits

_VERSION = "v1"


class SMSCryptoNotConfigured(RuntimeError):
    """Raised when the SMS encryption or fingerprint keys are missing or invalid."""


def _decode_key(encoded: str, label: str) -> bytes:
    try:
        key = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise SMSCryptoNotConfigured(f"{label} contains invalid base64") from exc
    if len(key) != 32:
        raise SMSCryptoNotConfigured(f"{label} keys must be 32 bytes")
    return key


def _decode_keyring(raw: str) -> dict[str, bytes]:
    keys: dict[str, bytes] = {}
    for entry in filter(None, (item.strip() for item in raw.split(","))):
        key_id, separator, encoded = entry.partition(":")
        if not separator or not key_id or not encoded:
            raise SMSCryptoNotConfigured(
                "SMS_ENCRYPTION_KEYS must contain key-id:base64 entries"
            )
        keys[key_id] = _decode_key(encoded, "SMS_ENCRYPTION_KEYS")
    return keys


def _active_key() -> tuple[str, bytes]:
    settings = get_settings()
    keys = _decode_keyring(settings.sms_encryption_keys)
    key_id = settings.sms_encryption_active_key_id
    if not key_id or key_id not in keys:
        raise SMSCryptoNotConfigured("The active SMS encryption key is not configured")
    return key_id, keys[key_id]


def _fingerprint_key() -> bytes:
    raw = get_settings().sms_fingerprint_key
    if not raw:
        raise SMSCryptoNotConfigured("SMS_FINGERPRINT_KEY is not configured")
    return _decode_key(raw, "SMS_FINGERPRINT_KEY")


def ensure_configured() -> None:
    """Fail before a caller starts a write when SMS crypto is unavailable."""
    _active_key()
    _fingerprint_key()


def _associated_data(purpose: str, record_id: str) -> bytes:
    return f"myportal-sms-v1|{purpose}|{record_id}".encode("utf-8")


def encrypt_text(plaintext: str, *, purpose: str, record_id: str) -> str:
    key_id, key = _active_key()
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(
        nonce, plaintext.encode("utf-8"), _associated_data(purpose, record_id)
    )
    return ":".join(
        (
            _VERSION,
            key_id,
            base64.b64encode(nonce).decode("ascii"),
            base64.b64encode(ciphertext).decode("ascii"),
        )
    )


def decrypt_text(token: str, *, purpose: str, record_id: str) -> str:
    parts = str(token or "").split(":")
    if len(parts) != 4 or parts[0] != _VERSION:
        raise ValueError("Unrecognised SMS ciphertext format")
    _, key_id, nonce_b64, ciphertext_b64 = parts
    keys = _decode_keyring(get_settings().sms_encryption_keys)
    key = keys.get(key_id)
    if key is None:
        raise SMSCryptoNotConfigured("The required SMS encryption key is unavailable")
    try:
        nonce = base64.b64decode(nonce_b64, validate=True)
        ciphertext = base64.b64decode(ciphertext_b64, validate=True)
        return (
            AESGCM(key)
            .decrypt(nonce, ciphertext, _associated_data(purpose, record_id))
            .decode("utf-8")
        )
    except (InvalidTag, UnicodeDecodeError, ValueError, binascii.Error) as exc:
        raise ValueError("SMS ciphertext integrity verification failed") from exc


def phone_fingerprint(number: str) -> str:
    """Keyed hash of the digits of ``number``; 64 lowercase hex characters."""
    return hmac.new(
        _fingerprint_key(), phone_digits(number).encode("ascii"), hashlib.sha256
    ).hexdigest()


def redact_number(number: str) -> str:
    return "…" + phone_digits(number)[-3:]
