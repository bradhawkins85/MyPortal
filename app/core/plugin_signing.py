"""Signatures on plugin ZIP files.

A plugin runs with the portal's own privileges. When ``PLUGIN_TRUSTED_KEYS``
lists one or more Ed25519 public keys, only ZIP files signed by one of them can
be installed, so a stolen administrator session is not enough to run new code.
"""

from __future__ import annotations

import base64
import binascii

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# Signed together with the file, so a signature made for something else with
# the same key is never accepted here.
SIGNING_CONTEXT = b"myportal-plugin-v1\n"


def parse_trusted_keys(raw: str) -> list[Ed25519PublicKey]:
    """Return the configured keys, or raise ``ValueError`` if any is malformed."""
    keys: list[Ed25519PublicKey] = []
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            keys.append(Ed25519PublicKey.from_public_bytes(base64.b64decode(entry, validate=True)))
        except (binascii.Error, ValueError) as exc:
            raise ValueError("PLUGIN_TRUSTED_KEYS contains an invalid key") from exc
    return keys


def is_signed_by(keys: list[Ed25519PublicKey], content: bytes, signature: str) -> bool:
    """Return whether base64 ``signature`` over ``content`` was made by one of ``keys``."""
    try:
        raw = base64.b64decode(signature.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    for key in keys:
        try:
            key.verify(raw, SIGNING_CONTEXT + content)
        except InvalidSignature:
            continue
        return True
    return False
