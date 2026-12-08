"""Outbound SMS/MMS sending through SMS Gate with an encrypted message log."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence

import httpx
from loguru import logger

from app.repositories import sms_messages
from app.repositories.phone_contacts import phone_digits
from app.security.sms_crypto import redact_number
from app.core.config import get_settings
from app.services import webhook_monitor
from app.services.sms_gate.client import OutboundAttachment, SMSGateClient, SMSGateError
from app.services.sms_gate.config import SMSGateConfig, require_config

Source = sms_messages.Source


@dataclass
class SendResult:
    status: Literal["queued", "failed"]
    gateway_message_id: str | None
    log_ids: list[int]
    error: str | None


def is_enabled() -> bool:
    """True once the owner has entered the SMS Gate credentials.

    The installer fills ``SMS_GATE_URL`` on managed hosts before a phone is
    connected, so the URL alone must not divert sending away from the legacy
    ``SMS_ENDPOINT`` or the module's custom gateway. With URL and credentials
    set, a missing passphrase or encryption key still fails closed in
    ``require_config``.
    """

    settings = get_settings()
    return all(
        (value or "").strip()
        for value in (settings.sms_gate_url, settings.sms_gate_username, settings.sms_gate_password)
    )


def _clean_numbers(phone_numbers: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for number in phone_numbers:
        value = str(number or "").strip()
        digits = phone_digits(value) if value else ""
        if not digits or digits in seen:
            continue
        seen.add(digits)
        cleaned.append(value)
    return cleaned


def _failure_text(exc: Exception) -> str:
    status_code = getattr(exc, "status_code", None)
    if status_code:
        return f"SMS Gate rejected the message (HTTP {status_code})"
    return "SMS Gate unreachable"


clean_numbers = _clean_numbers


async def send_message(
    *,
    phone_numbers: Sequence[str],
    text: str,
    source: Source,
    attachments: Sequence[OutboundAttachment] = (),
    ticket_id: int | None = None,
    ticket_reply_id: int | None = None,
    sent_by_user_id: int | None = None,
    client: SMSGateClient | None = None,
    existing_log_ids: Sequence[int] | None = None,
    note: str | None = None,
) -> SendResult:
    numbers = _clean_numbers(phone_numbers)
    if not numbers:
        raise ValueError("At least one phone number is required")
    config = require_config()
    client = client or SMSGateClient(config)

    log_ids: list[int] = []
    if existing_log_ids is not None and len(existing_log_ids) == len(numbers):
        log_ids.extend(int(log_id) for log_id in existing_log_ids)
    try:
        return await _send_and_log(
            numbers=numbers,
            text=text,
            source=source,
            attachments=attachments,
            ticket_id=ticket_id,
            ticket_reply_id=ticket_reply_id,
            sent_by_user_id=sent_by_user_id,
            config=config,
            client=client,
            log_ids=log_ids,
            note=note,
        )
    except Exception:
        for log_id in log_ids:
            try:
                await sms_messages.update_status(
                    log_id, status="failed", error="SMS send failed unexpectedly"
                )
            except Exception as mark_exc:
                # Best effort: the original send error is re-raised below.
                logger.warning(
                    "Could not mark SMS log row failed",
                    log_id=log_id,
                    error=type(mark_exc).__name__,
                )
        raise


async def _send_and_log(
    *,
    numbers: list[str],
    text: str,
    source: Source,
    attachments: Sequence[OutboundAttachment],
    ticket_id: int | None,
    ticket_reply_id: int | None,
    sent_by_user_id: int | None,
    config: SMSGateConfig,
    client: SMSGateClient,
    log_ids: list[int],
    note: str | None = None,
) -> SendResult:
    if log_ids:
        for log_id in log_ids:
            await sms_messages.set_media_count(log_id, len(attachments))
    else:
        for number in numbers:
            log_ids.append(
                await sms_messages.create_message(
                    direction="outbound",
                    phone_number=number,
                    body=text,
                    status="queued",
                    source=source,
                    media_count=len(attachments),
                    ticket_id=ticket_id,
                    ticket_reply_id=ticket_reply_id,
                    sent_by_user_id=sent_by_user_id,
                )
            )
    if note:
        for log_id in log_ids:
            await sms_messages.update_status(log_id, status="queued", error=note)

    event = await webhook_monitor.create_manual_event(
        name="module.sms-gateway.send" if source == "automation" else "sms-gate.send",
        target_url=f"{config.base_url}/api/3rdparty/v1/messages",
        payload={
            "recipients": len(numbers),
            "characters": len(text),
            "attachments": len(attachments),
            "encrypted": True,
        },
        headers={},
        max_attempts=1,
        backoff_seconds=0,
    )
    event_id = int(event["id"]) if event and event.get("id") is not None else None

    try:
        gateway_id = await client.send(numbers, text, attachments)
    except (SMSGateError, httpx.HTTPError) as exc:
        error = _failure_text(exc)
        for log_id in log_ids:
            await sms_messages.update_status(log_id, status="failed", error=error)
        if event_id is not None:
            await webhook_monitor.record_manual_failure(
                event_id,
                attempt_number=1,
                status="failed",
                error_message=error,
                response_status=getattr(exc, "status_code", None),
                response_body=None,
            )
        logger.warning(
            "SMS Gate send failed", recipients=[redact_number(n) for n in numbers], error=error
        )
        return SendResult("failed", None, log_ids, error)

    for log_id in log_ids:
        await sms_messages.update_status(
            log_id, status="queued", gateway_message_id=gateway_id
        )
    if event_id is not None:
        await webhook_monitor.record_manual_success(
            event_id, attempt_number=1, response_status=202, response_body=None
        )
    return SendResult("queued", gateway_id, log_ids, None)
