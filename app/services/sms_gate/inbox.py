"""Send SMS/MMS from the SMS inbox with validation and encrypted picture storage."""
from __future__ import annotations

import asyncio
import warnings
from io import BytesIO
from typing import Sequence

from loguru import logger
from PIL import Image

from app.repositories.phone_contacts import MIN_NUMBER_DIGITS, phone_digits
from app.services import modules as modules_service
from app.services.sms_gate import ticket_replies
from app.services.sms_gate.client import OutboundAttachment
from app.services.sms_gate.config import SMSGateNotConfigured
from app.services.sms_gate.media import store_pictures
from app.services.sms_gate.sending import SendResult, clean_numbers, is_enabled, send_message

MAX_RECIPIENTS = 20
MAX_TEXT_CHARS = 1600
MAX_NUMBER_DIGITS = 15
MAX_PICTURES = 5
MAX_PICTURE_BYTES = 10_485_760

ERR_NO_NUMBERS = "Enter at least one phone number."
ERR_BAD_NUMBER = f"Each phone number needs between {MIN_NUMBER_DIGITS} and {MAX_NUMBER_DIGITS} digits."
ERR_TOO_MANY_NUMBERS = f"You can send to at most {MAX_RECIPIENTS} numbers at once."
ERR_EMPTY = "Write a message or attach a picture."
ERR_TEXT_TOO_LONG = f"The message is too long (limit {MAX_TEXT_CHARS} characters)."
ERR_TOO_MANY_PICTURES = f"You can attach at most {MAX_PICTURES} pictures."
ERR_NOT_A_PICTURE = "Only pictures (JPEG, PNG, GIF, WebP or HEIC) can be attached."
ERR_PICTURE_TOO_BIG = "A picture is too large (limit 10 MB per picture)."
ERR_NOT_CONFIGURED = "SMS Gate is not set up or the SMS Gateway module is disabled."

_DECODE_FORMATS = ("JPEG", "PNG", "GIF", "WEBP")
_HEIC_BRANDS = frozenset(
    {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs", b"mif1", b"msf1"}
)


class InboxSendError(ValueError):
    """A send request was rejected; the message is safe to show to the user."""


def looks_like_picture(picture: OutboundAttachment) -> bool:
    """True when the bytes decode as a picture (the declared type is not trusted)."""
    data = picture.data
    if data[4:8] == b"ftyp":
        return data[8:12] in _HEIC_BRANDS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=_DECODE_FORMATS) as opened:
                width, height = opened.size
                if width * height > ticket_replies.MAX_IMAGE_PIXELS:
                    return False
                opened.verify()
    except Exception:
        return False
    return True


def _validate_numbers(numbers: Sequence[str]) -> list[str]:
    cleaned = clean_numbers(numbers)
    if not cleaned:
        raise InboxSendError(ERR_NO_NUMBERS)
    if any(
        not MIN_NUMBER_DIGITS <= len(phone_digits(number)) <= MAX_NUMBER_DIGITS
        for number in cleaned
    ):
        raise InboxSendError(ERR_BAD_NUMBER)
    if len(cleaned) > MAX_RECIPIENTS:
        raise InboxSendError(ERR_TOO_MANY_NUMBERS)
    return cleaned


async def _validate_pictures(pictures: Sequence[OutboundAttachment]) -> None:
    if len(pictures) > MAX_PICTURES:
        raise InboxSendError(ERR_TOO_MANY_PICTURES)
    for picture in pictures:
        if (picture.content_type or "").strip().lower() not in ticket_replies.IMAGE_MIME_TYPES:
            raise InboxSendError(ERR_NOT_A_PICTURE)
        if len(picture.data) > MAX_PICTURE_BYTES:
            raise InboxSendError(ERR_PICTURE_TOO_BIG)
        if not await asyncio.to_thread(looks_like_picture, picture):
            raise InboxSendError(ERR_NOT_A_PICTURE)


async def send_inbox_message(
    *,
    numbers: Sequence[str],
    text: str,
    pictures: Sequence[OutboundAttachment],
    sent_by_user_id: int | None,
) -> SendResult:
    module = await modules_service.get_module("sms-gateway")
    if not (module and module.get("enabled")) or not is_enabled():
        raise SMSGateNotConfigured(ERR_NOT_CONFIGURED)

    recipients = _validate_numbers(numbers)
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(body) > MAX_TEXT_CHARS:
        raise InboxSendError(ERR_TEXT_TOO_LONG)
    pictures = list(pictures)
    if not body and not pictures:
        raise InboxSendError(ERR_EMPTY)
    await _validate_pictures(pictures)

    to_send = pictures
    if pictures:
        try:
            to_send, dropped = await asyncio.to_thread(
                ticket_replies.shrink_pictures_report, pictures
            )
        except ticket_replies.MMSTooLarge as exc:
            raise InboxSendError(ticket_replies.TOO_LARGE_ERROR) from exc
        if dropped:
            raise InboxSendError(ticket_replies.PICTURE_DROPPED_ERROR)

    result = await send_message(
        phone_numbers=recipients,
        text=body,
        source="inbox",
        attachments=to_send,
        sent_by_user_id=sent_by_user_id,
    )

    if to_send and result.log_ids:
        try:
            await store_pictures(result.log_ids, to_send)
        except Exception as exc:
            logger.warning(
                "SMS inbox pictures could not be stored",
                error=type(exc).__name__,
                log_ids=list(result.log_ids),
            )
    return result
