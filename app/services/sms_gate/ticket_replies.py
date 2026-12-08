"""SMS for technician ticket replies: offer rules, MMS pictures, send, status, retry."""
from __future__ import annotations

import asyncio
import warnings
from dataclasses import dataclass
from enum import Enum
from datetime import datetime
from io import BytesIO
from pathlib import PurePath
from typing import Any, Literal, Mapping, Sequence

from loguru import logger
from PIL import Image, ImageOps

from app.core.database import db
from app.repositories import sms_messages
from app.repositories import ticket_attachments as attachments_repo
from app.services import modules as modules_service
from app.services import ticket_attachments as attachments_service
from app.security.sms_crypto import redact_number
from app.services import ticket_sms
from app.services.sms_gate.client import OutboundAttachment
from app.services.sms_gate.sending import SendResult, clean_numbers, is_enabled, send_message

MMS_MAX_TOTAL_BYTES = 1_048_576
MAX_IMAGE_PIXELS = 40_000_000
IMAGE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/heic",
        "image/heif",
    }
)
TOO_LARGE_ERROR = (
    "The pictures are too large to send by MMS, even after resizing (limit about 1 MB)."
)
PICTURE_DROPPED_ERROR = (
    "The picture could not be read or resized to fit, so nothing was sent "
    "(HEIC pictures over 1 MB can't be sent by MMS)."
)
PICTURE_NOTE = "A picture could not be included"
PICTURE_NOTE_LABEL = "picture left out"
NOTHING_TO_SEND_ERROR = "There was nothing to send by SMS."
PICTURE_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "HEIF")
_EDGES = (1600, 1280, 1024, 800, 640, 480)
_QUALITIES = (80, 65)

State = Literal["sending", "sent", "delivered", "failed"]

_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


class MMSTooLarge(ValueError):
    """The pictures cannot be made small enough for one MMS."""


@dataclass(frozen=True)
class ReplySMSOption:
    available: bool
    numbers: tuple[str, ...]
    default_on: bool


async def reply_sms_option(ticket: Mapping[str, Any]) -> ReplySMSOption:
    numbers = tuple(ticket_sms.sms_contact_numbers(ticket.get("sms_contact")))
    module = await modules_service.get_module("sms-gateway")
    available = bool(module and module.get("enabled")) and is_enabled() and bool(numbers)
    default_on = available and ticket_sms.is_sms_enabled(ticket.get("sms_enabled"))
    return ReplySMSOption(available=available, numbers=numbers, default_on=default_on)


def split_pictures(
    attachments: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """Split attachments into ``(pictures, not_sent)`` by stored MIME type."""
    pictures: list[Mapping[str, Any]] = []
    not_sent: list[Mapping[str, Any]] = []
    for attachment in attachments:
        mime = str(attachment.get("mime_type") or "").strip().lower()
        (pictures if mime in IMAGE_MIME_TYPES else not_sent).append(attachment)
    return pictures, not_sent


class _UnusablePicture(ValueError):
    """The picture cannot be decoded or is too big to decode safely."""


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _shrink_one(picture: OutboundAttachment, limit: int) -> OutboundAttachment:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(picture.data), formats=PICTURE_FORMATS) as opened:
                width, height = opened.size
                if width * height > MAX_IMAGE_PIXELS:
                    raise _UnusablePicture("Picture has too many pixels")
                if opened.format == "JPEG":
                    opened.draft("RGB", (_EDGES[0], _EDGES[0]))
                base = _flatten_to_rgb(ImageOps.exif_transpose(opened))
    except _UnusablePicture:
        raise
    except Exception as exc:
        raise _UnusablePicture("Picture could not be decoded") from exc
    base.thumbnail((_EDGES[0], _EDGES[0]))
    stem = PurePath(picture.filename).stem or "picture"
    for edge in _EDGES:
        candidate = base
        if max(base.size) > edge:
            candidate = base.copy()
            candidate.thumbnail((edge, edge))
        for quality in _QUALITIES:
            buffer = BytesIO()
            candidate.save(buffer, format="JPEG", quality=quality, optimize=True)
            if buffer.tell() <= limit:
                return OutboundAttachment(
                    filename=f"{stem}.jpg",
                    content_type="image/jpeg",
                    data=buffer.getvalue(),
                )
    raise MMSTooLarge("Picture is still too large after resizing")


def shrink_pictures_report(
    pictures: Sequence[OutboundAttachment], *, budget: int = MMS_MAX_TOTAL_BYTES
) -> tuple[list[OutboundAttachment], list[str]]:
    """Resize pictures to fit the MMS budget; returns ``(kept, dropped content types)``.

    A picture that cannot be decoded (or is absurdly large in pixels) is left
    out and reported; one that cannot be made small enough raises ``MMSTooLarge``.
    """
    pictures = list(pictures)
    if sum(len(p.data) for p in pictures) <= budget:
        return pictures, []
    share = budget // len(pictures)
    result: list[OutboundAttachment] = []
    dropped: list[str] = []
    for picture in pictures:
        if len(picture.data) <= share:
            result.append(picture)
            continue
        try:
            result.append(_shrink_one(picture, share))
        except _UnusablePicture:
            dropped.append(picture.content_type)
    return result, dropped


def shrink_pictures(
    pictures: Sequence[OutboundAttachment], *, budget: int = MMS_MAX_TOTAL_BYTES
) -> list[OutboundAttachment]:
    return shrink_pictures_report(pictures, budget=budget)[0]


def _read_file(path: Any) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


async def _load_pictures(
    attachment_ids: Sequence[int], *, ticket_id: int, reply_id: int
) -> list[OutboundAttachment]:
    rows: list[Mapping[str, Any]] = []
    for attachment_id in attachment_ids:
        row = await attachments_repo.get_attachment(int(attachment_id))
        if not row or row.get("ticket_id") != ticket_id:
            continue
        if row.get("reply_id") not in (None, reply_id):
            continue
        rows.append(row)
    pictures, _ = split_pictures(rows)
    loaded: list[OutboundAttachment] = []
    for row in pictures:
        data = await asyncio.to_thread(_read_file, attachments_service.attachment_path(dict(row)))
        loaded.append(
            OutboundAttachment(
                filename=str(row.get("original_filename") or row.get("filename") or "picture"),
                content_type=str(row.get("mime_type") or "application/octet-stream"),
                data=data,
            )
        )
    return loaded


async def _record_failure(
    *,
    ticket_id: int,
    reply_id: int,
    text: str,
    phone_numbers: Sequence[str],
    sent_by_user_id: int | None,
    error: str = TOO_LARGE_ERROR,
    pending_log_ids: Sequence[int] | None = None,
) -> SendResult:
    if pending_log_ids is not None and len(pending_log_ids) == len(phone_numbers):
        log_ids = [int(log_id) for log_id in pending_log_ids]
        for log_id in log_ids:
            await sms_messages.update_status(log_id, status="failed", error=error)
        return SendResult("failed", None, log_ids, error)
    log_ids = []
    for number in phone_numbers:
        log_id = await sms_messages.create_message(
            direction="outbound",
            phone_number=number,
            body=text,
            status="failed",
            source="ticket_reply",
            media_count=0,
            ticket_id=ticket_id,
            ticket_reply_id=reply_id,
            sent_by_user_id=sent_by_user_id,
        )
        await sms_messages.update_status(log_id, status="failed", error=error)
        log_ids.append(log_id)
    return SendResult("failed", None, log_ids, error)


async def queue_reply_sms(
    *,
    ticket_id: int,
    reply_id: int,
    text: str,
    phone_numbers: Sequence[str],
    sent_by_user_id: int | None,
) -> list[int]:
    """Create the ``queued`` log rows now so the reply shows a pill at once."""
    log_ids: list[int] = []
    try:
        for number in clean_numbers(phone_numbers):
            log_ids.append(
                await sms_messages.create_message(
                    direction="outbound",
                    phone_number=number,
                    body=text,
                    status="queued",
                    source="ticket_reply",
                    media_count=0,
                    ticket_id=ticket_id,
                    ticket_reply_id=reply_id,
                    sent_by_user_id=sent_by_user_id,
                )
            )
    except Exception:
        for log_id in log_ids:
            try:
                await sms_messages.update_status(
                    log_id, status="failed", error="SMS send failed unexpectedly"
                )
            except Exception as status_exc:
                logger.warning(
                    "Could not mark reply SMS as failed",
                    sms_log_id=log_id,
                    error=type(status_exc).__name__,
                )
        raise
    return log_ids


async def send_reply_sms(
    *,
    ticket_id: int,
    reply_id: int,
    text: str,
    phone_numbers: Sequence[str],
    attachment_ids: Sequence[int],
    sent_by_user_id: int | None,
    pending_log_ids: Sequence[int] | None = None,
) -> SendResult:
    dropped: list[str] = []
    phone_numbers = clean_numbers(phone_numbers)
    try:
        pictures = await _load_pictures(
            attachment_ids, ticket_id=ticket_id, reply_id=reply_id
        )
        pictures, dropped = await asyncio.to_thread(shrink_pictures_report, pictures)
    except (MMSTooLarge, OSError):
        return await _record_failure(
            ticket_id=ticket_id,
            reply_id=reply_id,
            text=text,
            phone_numbers=phone_numbers,
            sent_by_user_id=sent_by_user_id,
            pending_log_ids=pending_log_ids,
        )
    for content_type in sorted(set(dropped)):
        logger.warning(
            "Ticket reply picture left out",
            ticket_id=ticket_id,
            reply_id=reply_id,
            content_type=content_type,
            count=dropped.count(content_type),
        )
    if not pictures and not text.strip():
        return await _record_failure(
            ticket_id=ticket_id,
            reply_id=reply_id,
            text=text,
            phone_numbers=phone_numbers,
            sent_by_user_id=sent_by_user_id,
            error=PICTURE_DROPPED_ERROR if dropped else NOTHING_TO_SEND_ERROR,
            pending_log_ids=pending_log_ids,
        )
    return await send_message(
        phone_numbers=phone_numbers,
        text=text,
        source="ticket_reply",
        attachments=pictures,
        ticket_id=ticket_id,
        ticket_reply_id=reply_id,
        sent_by_user_id=sent_by_user_id,
        existing_log_ids=pending_log_ids,
        note=PICTURE_NOTE if dropped else None,
    )


async def _send_logged(**kwargs: Any) -> None:
    try:
        await send_reply_sms(**kwargs)
    except Exception as exc:
        logger.error(
            "Ticket reply SMS failed",
            error=type(exc).__name__,
            ticket_id=kwargs.get("ticket_id"),
            reply_id=kwargs.get("reply_id"),
        )
        for log_id in kwargs.get("pending_log_ids") or ():
            try:
                await sms_messages.update_status(
                    int(log_id), status="failed", error="SMS send failed unexpectedly"
                )
            except Exception as status_exc:
                logger.warning(
                    "Could not mark reply SMS as failed",
                    sms_log_id=log_id,
                    error=type(status_exc).__name__,
                )


def schedule_reply_sms(
    *,
    ticket_id: int,
    reply_id: int,
    text: str,
    phone_numbers: Sequence[str],
    attachment_ids: Sequence[int],
    sent_by_user_id: int | None,
    pending_log_ids: Sequence[int] | None = None,
) -> asyncio.Task[None]:
    task = asyncio.create_task(
        _send_logged(
            ticket_id=ticket_id,
            reply_id=reply_id,
            text=text,
            phone_numbers=list(phone_numbers),
            attachment_ids=list(attachment_ids),
            sent_by_user_id=sent_by_user_id,
            pending_log_ids=list(pending_log_ids) if pending_log_ids is not None else None,
        ),
        name=f"ticket-reply-sms:{reply_id}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


@dataclass(frozen=True)
class ReplySMSRecipient:
    phone_number: str
    state: State
    error: str | None
    at: datetime | None
    unreadable: bool = False

    @property
    def masked_number(self) -> str:
        return redact_number(self.phone_number) if self.phone_number else ""


@dataclass(frozen=True)
class ReplySMSStatus:
    reply_id: int
    state: State
    label: str
    variant: Literal["info", "neutral", "success", "danger"]
    error: str | None
    can_retry: bool
    recipients: tuple[ReplySMSRecipient, ...]
    note: str | None = None


def _row_state(row: Mapping[str, Any]) -> State:
    status = str(row.get("status") or "")
    if status in ("sent", "delivered", "failed"):
        return status  # type: ignore[return-value]
    return "sending"


def _latest_per_number(
    rows: Sequence[Mapping[str, Any]],
) -> dict[int, dict[str, Mapping[str, Any]]]:
    """``{reply_id: {fingerprint: latest row}}`` from rows ordered oldest first."""
    grouped: dict[int, dict[str, Mapping[str, Any]]] = {}
    for row in rows:
        reply_id = row.get("ticket_reply_id")
        if reply_id is None:
            continue
        grouped.setdefault(int(reply_id), {})[str(row.get("phone_fingerprint"))] = row
    return grouped


def _build_status(reply_id: int, latest: Mapping[str, Mapping[str, Any]]) -> ReplySMSStatus:
    recipients: list[ReplySMSRecipient] = []
    error: str | None = None
    for row in latest.values():
        state = _row_state(row)
        row_error = row.get("error")
        if state == "failed" and error is None:
            error = "SMS could not be read" if row.get("decrypt_error") else (row_error or None)
        recipients.append(
            ReplySMSRecipient(
                phone_number=str(row.get("phone_number") or ""),
                state=state,
                error=row_error,
                at=row.get("status_at"),
                unreadable=bool(row.get("decrypt_error")) or row.get("body") is None,
            )
        )
    states = {r.state for r in recipients}
    if "failed" in states:
        state, label, variant = "failed", "SMS failed", "danger"
    elif "sending" in states:
        state, label, variant = "sending", "SMS sending", "info"
    elif "sent" in states:
        state, label, variant = "sent", "SMS sent", "neutral"
    else:
        state, label, variant = "delivered", "SMS delivered", "success"
    note: str | None = None
    if state != "failed":
        error = None
        if any(r.error == PICTURE_NOTE for r in recipients):
            note = PICTURE_NOTE
            label = f"{label}, {PICTURE_NOTE_LABEL}"
    return ReplySMSStatus(
        reply_id=reply_id,
        state=state,  # type: ignore[arg-type]
        label=label,
        variant=variant,  # type: ignore[arg-type]
        error=error,
        can_retry=any(
            r.state == "failed" and r.phone_number and not r.unreadable for r in recipients
        ),
        recipients=tuple(recipients),
        note=note,
    )


async def reply_sms_statuses(ticket_id: int) -> dict[int, ReplySMSStatus]:
    rows = await sms_messages.list_ticket_reply_messages(ticket_id)
    return {
        reply_id: _build_status(reply_id, latest)
        for reply_id, latest in _latest_per_number(rows).items()
    }


class RetryOutcome(Enum):
    BUSY = "busy"
    NOTHING_TO_RETRY = "nothing_to_retry"


_RETRY_LOCKS: dict[int, asyncio.Lock] = {}


async def retry_reply_sms(
    *, ticket_id: int, reply_id: int, sent_by_user_id: int | None
) -> SendResult | RetryOutcome:
    # The database lock is a no-op on SQLite, so also serialise in-process.
    process_lock = _RETRY_LOCKS.setdefault(reply_id, asyncio.Lock())
    async with process_lock:
        lock_name = f"sms_reply_retry_{reply_id}"[:64]
        async with db.acquire_lock(lock_name, timeout=30) as acquired:
            if not acquired:
                return RetryOutcome.BUSY
            rows = await sms_messages.list_ticket_reply_messages(ticket_id)
            latest = _latest_per_number(rows).get(reply_id, {})
            failed = [
                row for row in latest.values()
                if _row_state(row) == "failed"
                and row.get("phone_number")
                and row.get("body") is not None
            ]
            if not failed:
                return RetryOutcome.NOTHING_TO_RETRY
            text = str(failed[0].get("body") or "")
            attachments = await attachments_repo.list_reply_attachments(reply_id)
            pictures, _ = split_pictures(attachments)
            return await send_reply_sms(
                ticket_id=ticket_id,
                reply_id=reply_id,
                text=text,
                phone_numbers=[str(row["phone_number"]) for row in failed],
                attachment_ids=[int(p["id"]) for p in pictures],
                sent_by_user_id=sent_by_user_id,
            )
