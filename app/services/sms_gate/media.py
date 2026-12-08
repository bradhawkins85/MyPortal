"""Encrypted on-disk storage for pictures sent from the SMS inbox."""
from __future__ import annotations

import asyncio
import base64
import binascii
import os
import re
import uuid
from pathlib import Path
from typing import Any, Sequence

from loguru import logger

from app.repositories import sms_message_attachments
from app.security.sms_crypto import SMSCryptoNotConfigured, decrypt_text, encrypt_text
from app.services.sms_gate.client import OutboundAttachment

_PURPOSE = "media"
_STORAGE_NAME = re.compile(r"^[0-9a-f]{32}\.bin$")


def _storage_dir() -> Path:
    path = Path(__file__).resolve().parents[3] / "private_uploads" / "sms"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_encrypted(directory: Path, storage_name: str, data: bytes) -> None:
    token = encrypt_text(
        base64.b64encode(data).decode("ascii"),
        purpose=_PURPOSE,
        record_id=storage_name.removesuffix(".bin"),
    )
    target = directory / storage_name
    temporary = directory / f"{storage_name}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(token.encode("ascii"))
    os.replace(temporary, target)


def _read_decrypted(directory: Path, storage_name: str) -> bytes:
    token = (directory / storage_name).read_text(encoding="ascii")
    plain = decrypt_text(
        token, purpose=_PURPOSE, record_id=storage_name.removesuffix(".bin")
    )
    return base64.b64decode(plain, validate=True)


async def store_pictures(
    message_ids: Sequence[int], pictures: Sequence[OutboundAttachment]
) -> int:
    """Store each picture once (encrypted) and link it to every message row.

    Returns the number of files written.
    """
    directory = _storage_dir()
    written = 0
    created: list[str] = []
    try:
        for picture in pictures:
            storage_name = f"{uuid.uuid4().hex}.bin"
            created.append(storage_name)
            await asyncio.to_thread(_write_encrypted, directory, storage_name, picture.data)
            written += 1
            for message_id in message_ids:
                await sms_message_attachments.create_attachment(
                    message_id=int(message_id),
                    storage_name=storage_name,
                    filename=picture.filename,
                    content_type=picture.content_type,
                    size_bytes=len(picture.data),
                )
    except Exception:
        await asyncio.to_thread(_remove_files, directory, created)
        raise
    return written


def _remove_files(directory: Path, storage_names: Sequence[str]) -> None:
    for name in storage_names:
        for candidate in (directory / name, directory / f"{name}.tmp"):
            try:
                candidate.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("SMS picture cleanup failed", error=type(exc).__name__)


async def load_picture(
    message_id: int, attachment_id: int
) -> tuple[dict[str, Any], bytes] | None:
    """Return the attachment row and decrypted bytes, or ``None`` if unavailable."""
    try:
        row = await sms_message_attachments.get_attachment(message_id, attachment_id)
        if not row:
            return None
        storage_name = str(row.get("storage_name") or "")
        if not _STORAGE_NAME.match(storage_name):
            return None
        data = await asyncio.to_thread(_read_decrypted, _storage_dir(), storage_name)
    except (OSError, ValueError, SMSCryptoNotConfigured, binascii.Error) as exc:
        logger.warning(
            "SMS picture could not be loaded",
            attachment_id=attachment_id,
            error=type(exc).__name__,
        )
        return None
    return row, data
