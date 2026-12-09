"""Signed SMS Gate webhook: inbound SMS/MMS and outbound delivery status.

The Android SMS Gate app signs each webhook with
``X-Signature = hex(HMAC-SHA256(signing_key, raw_body + X-Timestamp))``.
Inbound messages are de-duplicated by gateway message id under a named lock
so a phone retry racing the first attempt is filed exactly once.  Nothing is
written until every attachment is in hand, so a failed fetch (502) leaves no
half-filed ticket and the phone can safely retry.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from app.api.dependencies.modules import require_module_enabled
from app.core.database import db
from app.core.logging import log_error, log_info, log_warning
from app.features.receive_sms.routes import InboundAttachment, InboundSMS, file_inbound_sms
from app.repositories import sms_messages
from app.repositories.phone_contacts import phone_digits
from app.security.sms_crypto import phone_fingerprint, redact_number
from app.services import modules as modules_service
from app.services.incoming_webhooks import current_context
from app.services.sms_gate import media as media_service
from app.services.sms_gate import ticket_replies
from app.services.sms_gate.client import OutboundAttachment, SMSGateClient
from app.services.sms_gate.config import SMSGateConfig, SMSGateNotConfigured, require_config

SIGNATURE_TOLERANCE_SECONDS = 300
_INBOUND_EVENTS = frozenset({"sms:received", "mms:downloaded"})
_STATUS_EVENTS: dict[str, Literal["sent", "delivered", "failed"]] = {
    "sms:sent": "sent",
    "sms:delivered": "delivered",
    "sms:failed": "failed",
}
# A late "sent" must not overwrite a final state reported earlier.
_FINAL_STATUSES = frozenset({"delivered", "failed"})

router = APIRouter(
    prefix="/api/integration-modules/sms-gate",
    tags=["SMS Gate"],
    dependencies=[Depends(require_module_enabled("sms-gateway"))],
)


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    webhookId: str | None = None
    event: str = Field(min_length=1)
    deviceId: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class _Attachment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    partId: int
    contentType: str | None = None
    name: str | None = None
    size: int | None = None
    data: str | None = None


class _InboundPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    messageId: str = Field(min_length=1, max_length=128)
    sender: str
    recipient: str | None = None
    simNumber: int | None = None
    message: str | None = None
    subject: str | None = None
    body: str | None = None
    attachments: list[_Attachment] = Field(default_factory=list)
    receivedAt: datetime


class _StatusPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    messageId: str = Field(min_length=1, max_length=128)
    sender: str | None = None
    recipient: str | None = Field(default=None, validation_alias=AliasChoices("recipient", "phoneNumber"))
    simNumber: int | None = None
    sentAt: datetime | None = None
    deliveredAt: datetime | None = None
    failedAt: datetime | None = None
    reason: str | None = None


def verify_signature(
    body: bytes,
    timestamp: str | None,
    signature: str | None,
    key: str,
    *,
    now: float | None = None,
) -> bool:
    """Check an SMS Gate signature and that its timestamp is within 300 s."""
    if not key or not timestamp or not signature:
        return False
    try:
        sent_at = int(timestamp.strip())
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - sent_at) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = hmac.new(key.encode("utf-8"), body + timestamp.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), signature.strip().lower().encode("utf-8"))


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse(model: type[BaseModel], data: Any) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid SMS Gate webhook payload",
        ) from None


def _inbound_text(event: str, payload: _InboundPayload) -> str:
    if event == "sms:received":
        return payload.message or ""
    parts = [(payload.subject or "").strip(), (payload.body or "").strip()]
    return "\n".join(part for part in parts if part)


async def _gather_attachments(
    config: SMSGateConfig, message_id: str, attachments: list[_Attachment]
) -> tuple[InboundAttachment, ...]:
    gathered: list[InboundAttachment] = []
    client: SMSGateClient | None = None
    for attachment in attachments:
        try:
            if attachment.data:
                data = base64.b64decode(attachment.data, validate=True)
            else:
                client = client or SMSGateClient(config)
                data = await client.get_inbox_attachment(message_id, attachment.partId)
        except (binascii.Error, ValueError) as exc:
            log_warning("Invalid SMS Gate attachment data", message_id=message_id, part_id=attachment.partId, error=type(exc).__name__)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Unable to read MMS attachment") from None
        except Exception as exc:
            log_warning("Failed to fetch SMS Gate attachment", message_id=message_id, part_id=attachment.partId, error=type(exc).__name__)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Unable to fetch MMS attachment") from None
        gathered.append(
            InboundAttachment(
                filename=(attachment.name or "").strip(),
                content_type=(attachment.contentType or "application/octet-stream").strip(),
                data=data,
            )
        )
    return tuple(gathered)


async def _receive_sms_enabled() -> bool:
    module = await modules_service.get_module("receive-sms")
    return bool(module and module.get("enabled"))


MAX_UNFILED_PICTURE_BYTES = 10_485_760


async def _collect_unfiled_pictures(
    config: SMSGateConfig, message_id: str, attachments: list[_Attachment]
) -> list[OutboundAttachment]:
    """Fetch the pictures of a message that is not filed to a ticket.

    Never raises: a picture that cannot be fetched, is too large or is not an
    allowed picture type is dropped (only ids and content types are logged),
    so the text message is always recorded.
    """
    pictures: list[OutboundAttachment] = []
    client: SMSGateClient | None = None
    for attachment in attachments:
        content_type = (attachment.contentType or "").split(";")[0].strip().lower()
        if content_type not in ticket_replies.IMAGE_MIME_TYPES:
            log_info("SMS Gate attachment not kept (not a picture type)", message_id=message_id, content_type=content_type[:64])
            continue
        try:
            if attachment.data:
                data = base64.b64decode(attachment.data, validate=True)
            else:
                client = client or SMSGateClient(config)
                data = await client.get_inbox_attachment(message_id, attachment.partId)
        except Exception as exc:
            log_warning("SMS Gate picture could not be fetched", message_id=message_id, part_id=attachment.partId, error=type(exc).__name__)
            continue
        if not data or len(data) > MAX_UNFILED_PICTURE_BYTES:
            log_info("SMS Gate picture not kept (empty or too large)", message_id=message_id, part_id=attachment.partId)
            continue
        pictures.append(
            OutboundAttachment(filename=(attachment.name or "").strip() or "picture", content_type=content_type, data=data)
        )
    return pictures


async def _store_unfiled_pictures(log_id: int, message_id: str, pictures: list[OutboundAttachment]) -> None:
    if not pictures:
        return
    try:
        await media_service.store_pictures([log_id], pictures)
    except Exception as exc:
        log_error("Failed to store SMS Gate pictures", message_id=message_id, log_id=log_id, error=type(exc).__name__)


async def _log_unfiled(payload: _InboundPayload, text: str, received_at: datetime, sender: str) -> int:
    """Write an encrypted inbound log row with no ticket (also the dedupe record)."""
    try:
        return await sms_messages.create_message(
            direction="inbound", phone_number=payload.sender, body=text, status="received",
            source="sms_gate", media_count=len(payload.attachments),
            gateway_message_id=payload.messageId, occurred_at=received_at,
        )
    except Exception as exc:
        log_error("Failed to log SMS Gate message", message_id=payload.messageId, from_number=sender, error=type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to record inbound SMS") from None


async def _handle_inbound(config: SMSGateConfig, event: str, raw_payload: dict[str, Any]) -> dict[str, Any]:
    payload: _InboundPayload = _parse(_InboundPayload, raw_payload)
    message_id = payload.messageId
    if not phone_digits(payload.sender):
        # Alphanumeric sender IDs can never be filed or stored (the log needs
        # digits). Answer 200 so the phone stops retrying; only 5xx retries.
        log_warning(
            "Rejected SMS Gate message without a sender number",
            message_id=message_id, event=event, from_number=redact_number(payload.sender),
        )
        return {"status": "rejected", "reason": "no_sender_number"}
    received_at = _utc(payload.receivedAt)
    text = _inbound_text(event, payload)
    sender = redact_number(payload.sender)

    async with db.acquire_lock(f"sms_gate_{message_id}"[:64], timeout=30) as acquired:
        if not acquired:
            log_warning("SMS Gate message lock busy", message_id=message_id, from_number=sender)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Message is being processed; retry later")
        if await sms_messages.find_by_gateway_message("inbound", message_id):
            log_info("Duplicate SMS Gate message ignored", message_id=message_id, from_number=sender)
            return {"status": "duplicate"}

        if not text.strip() and not payload.attachments:
            # Nothing to file, ever. Record it so retries dedupe, answer 200.
            await _log_unfiled(payload, text, received_at, sender)
            log_warning("Rejected empty SMS Gate message", message_id=message_id, event=event, from_number=sender)
            return {"status": "rejected", "reason": "empty"}

        if not await _receive_sms_enabled():
            # Receive SMS is off: keep an encrypted record, with any pictures
            # stored encrypted too. Picture problems never fail the webhook.
            pictures = await _collect_unfiled_pictures(config, message_id, payload.attachments)
            log_id = await _log_unfiled(payload, text, received_at, sender)
            await _store_unfiled_pictures(log_id, message_id, pictures)
            log_info("SMS Gate message logged without filing", message_id=message_id, from_number=sender)
            return {"status": "logged", "ticket_id": None}

        attachments = await _gather_attachments(config, message_id, payload.attachments)
        try:
            filed = await file_inbound_sms(
                InboundSMS(
                    from_number=payload.sender,
                    sender_name=None,
                    text=text,
                    received_at=received_at,
                    attachments=attachments,
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            log_error("Failed to process inbound SMS", message_id=message_id, from_number=sender, error=type(exc).__name__)
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process inbound SMS") from None
        try:
            await sms_messages.create_message(
                direction="inbound", phone_number=payload.sender, body=text, status="received",
                source="sms_gate", media_count=len(attachments), gateway_message_id=message_id,
                ticket_id=filed.ticket_id, ticket_reply_id=filed.reply_id, occurred_at=received_at,
            )
        except Exception as exc:
            # The ticket exists but the dedupe record does not; a retry may
            # file the message again (accepted, rare).
            log_error(
                "Failed to log filed SMS Gate message",
                message_id=message_id, ticket_id=filed.ticket_id, from_number=sender, error=type(exc).__name__,
            )
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to record inbound SMS") from None
    log_info("SMS Gate message filed", message_id=message_id, ticket_id=filed.ticket_id, action=filed.action, from_number=sender)
    return {"status": filed.action, "ticket_id": filed.ticket_id}


async def _handle_status(event: str, raw_payload: dict[str, Any]) -> dict[str, Any]:
    payload: _StatusPayload = _parse(_StatusPayload, raw_payload)
    new_status = _STATUS_EVENTS[event]
    updated_ids: list[int] = []
    monitor = current_context()
    if monitor is not None:
        monitor.name = "SMS Gate delivery receipt"
        monitor.redacted_request_details = {
            "event": event, "delivery_status": new_status, "sms_message_ids": updated_ids,
        }
    message_id = payload.messageId
    recipient = payload.recipient or ""
    rows: list[dict[str, Any]] = []
    if phone_digits(recipient):
        rows = await sms_messages.find_by_gateway_message("outbound", message_id, phone_fingerprint(recipient))
    if not rows:
        # The phone may report the number in another format (0400… vs
        # +61400…); fall back to the id alone when it is unambiguous.
        candidates = await sms_messages.find_by_gateway_message("outbound", message_id)
        if len(candidates) == 1:
            rows = candidates
    if not rows:
        log_info("SMS Gate status for unknown message ignored", message_id=message_id, event=event)
        return {"status": "ignored"}
    event_at = _utc({"sent": payload.sentAt, "delivered": payload.deliveredAt, "failed": payload.failedAt}[new_status])
    error = payload.reason if new_status == "failed" else None
    for row in rows:
        if new_status == "sent" and row.get("status") in _FINAL_STATUSES:
            continue
        row_id = int(row["id"])
        await sms_messages.update_status(row_id, status=new_status, error=error, at=event_at)
        updated_ids.append(row_id)
    log_info("SMS Gate delivery status recorded", message_id=message_id, status=new_status, rows=len(updated_ids), to_number=redact_number(recipient))
    return {"status": "updated", "updated": len(updated_ids)}


@router.post("/webhook", summary="Receive SMS Gate webhook events")
async def receive_sms_gate_webhook(request: Request) -> dict[str, Any]:
    """Accept a signed SMS Gate event (inbound SMS/MMS or delivery status)."""
    try:
        config = require_config()
    except SMSGateNotConfigured:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="SMS Gate is not configured") from None
    if not config.signing_key:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="SMS Gate is not configured")

    body = await request.body()
    if not verify_signature(
        body, request.headers.get("X-Timestamp"), request.headers.get("X-Signature"), config.signing_key
    ):
        log_warning("Rejected SMS Gate webhook with an invalid signature")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    try:
        envelope_data = await request.json()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid SMS Gate webhook payload"
        ) from None
    envelope: _Envelope = _parse(_Envelope, envelope_data)

    if envelope.event in _INBOUND_EVENTS:
        return await _handle_inbound(config, envelope.event, envelope.payload)
    if envelope.event in _STATUS_EVENTS:
        return await _handle_status(envelope.event, envelope.payload)
    return {"status": "ignored"}


__all__ = ["router", "verify_signature"]
