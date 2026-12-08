"""Pictures attached to SMS Gate messages.

The file name is encrypted with the SMS key ring; the picture itself lives in
encrypted private storage under ``storage_name``.
"""
from __future__ import annotations

import uuid
from typing import Any

from app.core.database import db
from app.repositories.sms_messages import _utc_naive
from app.security.sms_crypto import SMSCryptoNotConfigured, decrypt_text, encrypt_text

_SELECT_COLUMNS = (
    "SELECT id, public_id, message_id, storage_name, filename_enc, "
    "content_type, size_bytes FROM sms_message_attachments "
)


async def create_attachment(
    *,
    message_id: int,
    storage_name: str,
    filename: str,
    content_type: str,
    size_bytes: int,
) -> int:
    """Insert an attachment row (file name encrypted) and return its id."""
    public_id = uuid.uuid4().hex
    filename_enc = encrypt_text(filename, purpose="filename", record_id=public_id)
    return int(
        await db.execute_returning_lastrowid(
            "INSERT INTO sms_message_attachments (public_id, message_id, "
            "storage_name, filename_enc, content_type, size_bytes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                public_id, message_id, storage_name, filename_enc,
                content_type, size_bytes, _utc_naive(None),
            ),
        )
    )


def _decrypt_attachment(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    token = data.pop("filename_enc", None)
    data["filename"] = None
    if token is not None:
        try:
            data["filename"] = decrypt_text(
                token, purpose="filename", record_id=data["public_id"]
            )
        except (ValueError, SMSCryptoNotConfigured):
            data["decrypt_error"] = True
    return data


async def list_for_message(message_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        _SELECT_COLUMNS + "WHERE message_id = ? ORDER BY id ASC", (message_id,)
    )
    return [_decrypt_attachment(dict(row)) for row in rows]


async def get_attachment(message_id: int, attachment_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        _SELECT_COLUMNS + "WHERE id = ? AND message_id = ?",
        (attachment_id, message_id),
    )
    if not row:
        return None
    return _decrypt_attachment(dict(row))
