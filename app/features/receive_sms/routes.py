from __future__ import annotations

import base64
import mimetypes
import os
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.dependencies.api_keys import require_api_key
from app.api.dependencies.modules import require_module_enabled
from app.core.database import db
from app.core.logging import log_error, log_info, log_warning
from app.repositories import phone_contacts
from app.repositories import sms_messages
from app.repositories import tickets as tickets_repo
from app.security import sms_crypto
from app.security.sms_crypto import redact_number
from app.services import ai_consent
from app.services import ai_ticket_matching
from app.services import ticket_attachments
from app.services import ticket_sms
from app.services import tickets as tickets_service
from app.services.sanitization import sanitize_rich_text

router = APIRouter(prefix="/api/integration-modules/receive-sms", tags=["Receive SMS"], dependencies=[Depends(require_module_enabled("receive-sms"))])


class ReceiveSMSPayload(BaseModel):
    type: str = Field(..., description="Webhook type; must be SMSIn.")
    from_number: str = Field(..., alias="from", description="Sender phone number.")
    name: str | None = Field(default=None, description="Sender display name supplied by the phone.")
    message: str = Field(..., description="Base64 encoded SMS body.")
    date: str | None = Field(default=None, description="SMS sent date from the Android device. Defaults to current UTC date when omitted.")
    time: str | None = Field(default=None, description="SMS sent time from the Android device. Defaults to current UTC time when omitted.")


def _normalise_phone(value: str) -> str:
    return re.sub(r"\D+", "", (value or "").strip())


def _parse_sms_datetime(
    date_value: str | None,
    time_value: str | None,
    *,
    now: datetime | None = None,
) -> tuple[datetime, date]:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)

    raw_date = (date_value or "").strip()
    raw_time = (time_value or "").strip()
    if not raw_date and not raw_time:
        return current, current.date()

    if not raw_date:
        raw_date = current.date().isoformat()

    candidates = []
    if raw_time:
        candidates.extend([f"{raw_date} {raw_time}", f"{raw_date}T{raw_time}"])
    candidates.append(raw_date)
    formats = [
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
        "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y",
    ]
    for candidate in candidates:
        for fmt in formats:
            try:
                parsed = datetime.strptime(candidate, fmt)
            except ValueError:
                continue
            parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed, parsed.date()
    try:
        parsed = datetime.fromisoformat((f"{raw_date}T{raw_time}" if raw_time else raw_date).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
        return parsed, parsed.date()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid SMS date/time") from exc


def _decode_message(value: str) -> str:
    try:
        decoded = base64.b64decode(value, validate=True)
        return decoded.decode("utf-8")
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Message must be valid base64 encoded UTF-8") from exc


async def _find_contact(phone: str) -> dict[str, Any]:
    """Find the user or staff contact whose phone number matches the SMS sender.

    Numbers are compared on their digits alone (see
    :mod:`app.repositories.phone_contacts`), so ``+61400000000`` matches a
    contact saved as ``0400 000 000``. Users are checked before staff.
    """
    user = await phone_contacts.find_user_by_phone(phone)
    if user:
        return {"requester_id": int(user["id"]), "requester_staff_id": None, "company_id": user.get("company_id")}
    staff = await phone_contacts.find_staff_by_phone(phone)
    if staff:
        return {"requester_id": None, "requester_staff_id": int(staff["id"]), "company_id": staff.get("company_id")}
    return {"requester_id": None, "requester_staff_id": None, "company_id": None}


async def _link_ticket_to_contact(ticket: dict[str, Any], contact: dict[str, Any]) -> dict[str, Any]:
    """Fill in a ticket's missing requester and company from the SMS sender."""
    fields: dict[str, Any] = {}
    if not ticket.get("requester_id") and not ticket.get("requester_staff_id"):
        if contact.get("requester_id"):
            fields["requester_id"] = contact["requester_id"]
        elif contact.get("requester_staff_id"):
            fields["requester_staff_id"] = contact["requester_staff_id"]
    if not ticket.get("company_id") and contact.get("company_id"):
        fields["company_id"] = contact["company_id"]
    if not fields:
        return ticket
    return await tickets_repo.update_ticket(int(ticket["id"]), **fields) or ticket


async def _find_sms_ticket(normalised_phone: str, sms_day: date) -> dict[str, Any] | None:
    open_row = await db.fetch_one(
        """
        SELECT t.id FROM tickets t
        INNER JOIN sms_ticket_links l ON l.ticket_id = t.id
        WHERE l.from_number_normalized = %s
          AND LOWER(COALESCE(t.status, '')) NOT IN ('closed', 'resolved')
        ORDER BY t.updated_at DESC, t.id DESC LIMIT 1
        """,
        (normalised_phone,),
    )
    if open_row:
        return await tickets_repo.get_ticket(int(open_row["id"]))

    row = await db.fetch_one(
        """
        SELECT t.id FROM tickets t
        INNER JOIN sms_ticket_links l ON l.ticket_id = t.id
        WHERE l.from_number_normalized = %s AND l.sms_date = %s
        ORDER BY t.id DESC LIMIT 1
        """,
        (normalised_phone, sms_day),
    )
    if not row:
        return None
    return await tickets_repo.get_ticket(int(row["id"]))


def ai_sms_matching_enabled() -> bool:
    """Whether the AI may file an SMS into one of the sender's open tickets."""

    return (os.getenv("RECEIVE_SMS_AI_TICKET_MATCHING") or "true").strip().lower() not in {"0", "false", "no", "off"}


async def _ai_allowed_for_contact(contact: dict[str, Any]) -> bool:
    if contact.get("requester_id") and not await ai_consent.is_ai_allowed_for_user(contact["requester_id"]):
        return False
    if contact.get("requester_staff_id") and not await ai_consent.is_ai_allowed_for_staff(contact["requester_staff_id"]):
        return False
    return True


async def _ai_select_sms_ticket(
    message_text: str,
    normalised_phone: str,
    contact: dict[str, Any],
    sender_name: str | None,
) -> dict[str, Any] | None:
    """Let the AI pick which of the sender's open tickets the SMS belongs to.

    Returns ``None`` when AI matching does not apply (no open tickets, sender
    opted out, or the provider gave no usable answer) so the caller keeps the
    original per-sender threading. Otherwise returns ``{"ticket": ticket or
    None, "reason": str}`` where ``None`` means "start a new ticket".
    """

    if not ai_sms_matching_enabled():
        return None
    try:
        if not await _ai_allowed_for_contact(contact):
            return None
        candidates = await ai_ticket_matching.find_open_ticket_candidates(
            requester_id=contact.get("requester_id"),
            requester_staff_id=contact.get("requester_staff_id"),
            sms_phone_normalized=normalised_phone,
        )
        if not candidates:
            return None
        decision = await ai_ticket_matching.match_sms_to_ticket(
            message_text, candidates, sender_name=sender_name
        )
        if decision is None:
            return None
        ticket = None
        if decision.get("ticket_id"):
            ticket = await tickets_repo.get_ticket(int(decision["ticket_id"]))
        log_info(
            "AI matched inbound SMS",
            ticket_id=decision.get("ticket_id"),
            candidates=len(candidates),
        )
        return {"ticket": ticket, "reason": decision.get("reason") or ""}
    except Exception as exc:  # AI matching must never block SMS intake
        log_error("AI SMS ticket matching failed; using sender threading", error=type(exc).__name__)
        return None


async def _ensure_sms_link(ticket_id: int, from_number: str, normalised_phone: str, sms_day: date) -> None:
    existing = await db.fetch_one(
        "SELECT id FROM sms_ticket_links WHERE ticket_id = %s AND from_number_normalized = %s LIMIT 1",
        (ticket_id, normalised_phone),
    )
    if existing:
        return
    await db.execute(
        """
        INSERT INTO sms_ticket_links (ticket_id, from_number, from_number_normalized, sms_date, created_at, updated_at)
        VALUES (%s, %s, %s, %s, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))
        """,
        (ticket_id, from_number, normalised_phone, sms_day),
    )


def _has_contact(contact: dict[str, Any]) -> bool:
    return bool(contact.get("requester_id") or contact.get("requester_staff_id"))


async def _find_ticket_by_sms_contact(normalised_phone: str) -> dict[str, Any] | None:
    """The sender's open ticket, matched on the ticket's SMS contact numbers."""

    ticket_id = await ticket_sms.find_open_ticket_id_by_sms_contact(normalised_phone)
    if ticket_id is None:
        return None
    return await tickets_repo.get_ticket(ticket_id)


async def _ensure_sms_contact(ticket: dict[str, Any], normalised_phone: str) -> dict[str, Any]:
    """Add the sender to the ticket's SMS contact numbers when it is missing."""

    updated_contact = ticket_sms.add_number(ticket.get("sms_contact"), normalised_phone)
    if updated_contact is None:
        return ticket
    fields: dict[str, Any] = {"sms_contact": updated_contact}
    if not ticket.get("sms_contact"):
        fields["sms_enabled"] = 1
    return await tickets_repo.update_ticket(int(ticket["id"]), **fields) or ticket


async def _refresh_sms_ticket_ai(ticket_id: int) -> None:
    """Run the same AI enrichment pipeline used by standard ticket creation/reply flows."""

    tickets_service.schedule_ticket_ai_refresh(ticket_id)


@dataclass(frozen=True)
class InboundAttachment:
    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class InboundSMS:
    from_number: str
    sender_name: str | None
    text: str
    received_at: datetime
    attachments: tuple[InboundAttachment, ...] = ()


@dataclass
class FiledSMS:
    action: Literal["created", "appended", "reopened"]
    ticket_id: int
    reply_id: int | None
    sms_day: date
    ai_choice: dict[str, Any] | None


def _attachment_name(attachment: InboundAttachment, index: int) -> str:
    name = (attachment.filename or "").strip()
    if name:
        return name
    ext = mimetypes.guess_extension((attachment.content_type or "").split(";")[0].strip()) or ".bin"
    if ext == ".jpe":
        ext = ".jpg"
    return f"picture-{index}{ext}"


async def _save_attachments(ticket_id: int, message: InboundSMS, reply_id: int | None = None) -> None:
    for index, attachment in enumerate(message.attachments, start=1):
        try:
            await ticket_attachments.save_file_bytes(
                ticket_id,
                contents=attachment.data,
                original_filename=_attachment_name(attachment, index),
                mime_type=attachment.content_type,
                access_level="closed",
                uploaded_by_user_id=None,
                reply_id=reply_id,
            )
        except ValueError as exc:
            log_warning(
                "Skipped inbound SMS attachment",
                ticket_id=ticket_id,
                from_number=redact_number(message.from_number),
                error=type(exc).__name__,
            )
        except Exception as exc:  # the message is already filed; a retry would duplicate it
            log_error(
                "Failed to save inbound SMS attachment",
                ticket_id=ticket_id,
                from_number=redact_number(message.from_number),
                error=type(exc).__name__,
            )


async def file_inbound_sms(message: InboundSMS) -> FiledSMS:
    """File an inbound SMS/MMS into a ticket, serialised per sender."""

    normalised_phone = _normalise_phone(message.from_number)
    if not normalised_phone:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Sender phone number is required")
    sms_day = message.received_at.astimezone(timezone.utc).date()
    text = (message.text or "").strip()
    if text:
        body = sanitize_rich_text(text).html
    elif message.attachments:
        body = "Picture message"
        text = body
    else:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Message cannot be empty")
    message = replace(message, text=text)
    contact = await _find_contact(message.from_number)
    log_info(
        "Inbound SMS contact lookup",
        from_number=redact_number(message.from_number),
        requester_id=contact.get("requester_id"),
        requester_staff_id=contact.get("requester_staff_id"),
        company_id=contact.get("company_id"),
    )
    # Serialise messages from one sender so a burst of SMS cannot race into
    # several new tickets before the first one is saved.
    async with db.acquire_lock(f"receive_sms_{normalised_phone}"[:64], timeout=30):
        ai_choice: dict[str, Any] | None = None
        if _has_contact(contact):
            ai_choice = await _ai_select_sms_ticket(message.text, normalised_phone, contact, message.sender_name)
            if ai_choice is not None:
                ticket = ai_choice["ticket"]
            else:
                ticket = await _find_sms_ticket(normalised_phone, sms_day)
        else:
            # No MyPortal contact: thread on the ticket's SMS contact numbers so
            # every message from this number lands in the same open ticket.
            ticket = await _find_ticket_by_sms_contact(normalised_phone)
            if ticket is None:
                ticket = await _find_sms_ticket(normalised_phone, sms_day)
        action = "created"
        reply: dict[str, Any] | None = None
        try:
            if ticket:
                if str(ticket.get("status") or "").lower() in {"closed", "resolved"}:
                    reopened_status = await tickets_service.resolve_status_or_default("open")
                    ticket = await tickets_repo.set_ticket_status(int(ticket["id"]), reopened_status)
                    action = "reopened"
                else:
                    action = "appended"
                ticket = await _link_ticket_to_contact(ticket, contact)
                ticket = await _ensure_sms_contact(ticket, normalised_phone)
                author_id = ticket.get("requester_id")
                if author_id is None:
                    author_id = contact.get("requester_id")
                reply = await tickets_repo.create_reply(
                    ticket_id=int(ticket["id"]), author_id=author_id, body=body,
                    is_internal=False, external_reference=f"sms:{normalised_phone}:{message.received_at.isoformat()}", created_at=message.received_at,
                    author_display_name=(message.sender_name or message.from_number) if author_id is None else None,
                )
            else:
                status_value = await tickets_service.resolve_status_or_default(None)
                subject_name = (message.sender_name or message.from_number).strip()
                ticket = await tickets_service.create_ticket(
                    subject=f"SMS from {subject_name}", description=body,
                    requester_id=contact.get("requester_id"), requester_staff_id=contact.get("requester_staff_id"),
                    company_id=contact.get("company_id"), assigned_user_id=None, priority="normal", status=status_value,
                    category="SMS", module_slug="receive_sms", external_reference=f"sms:{normalised_phone}:{sms_day.isoformat()}",
                    trigger_automations=True, initial_reply_author_id=contact.get("requester_id"),
                    sms_contact=normalised_phone, sms_enabled=True,
                )
            ticket_id = int(ticket["id"])
            await _ensure_sms_link(ticket_id, message.from_number, normalised_phone, sms_day)
            if reply is not None and reply.get("id") is not None:
                linked_reply_id: int | None = int(reply["id"])
            else:
                # A created ticket records its first message as the initial public reply.
                try:
                    initial_replies = await tickets_repo.list_replies(ticket_id, include_internal=False)
                except Exception as exc:  # the ticket is filed; a retry would duplicate it
                    log_error("Failed to look up initial SMS reply", ticket_id=ticket_id, error=type(exc).__name__)
                    initial_replies = []
                earliest = [
                    item
                    for item in initial_replies
                    if item.get("id") is not None
                    and item.get("created_at") == initial_replies[0].get("created_at")
                ]
                # Lowest id among the earliest replies keeps the choice deterministic.
                linked_reply_id = min((int(item["id"]) for item in earliest), default=None)
            await _save_attachments(ticket_id, message, linked_reply_id)
            await _refresh_sms_ticket_ai(ticket_id)
            if reply is not None:
                await tickets_service.emit_ticket_replied_event(
                    ticket,
                    actor_type="requester",
                    reply=reply,
                )
                await tickets_service.emit_ticket_updated_event(
                    ticket,
                    actor_type="requester",
                    reply=reply,
                )
        except Exception as exc:
            log_error("Failed to process inbound SMS", error=type(exc).__name__, from_number=redact_number(message.from_number))
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process inbound SMS") from exc
        return FiledSMS(
            action=action,  # type: ignore[arg-type]
            ticket_id=ticket_id,
            reply_id=linked_reply_id,
            sms_day=sms_day,
            ai_choice=ai_choice,
        )


@router.post("/inbound", status_code=status.HTTP_201_CREATED)
async def receive_sms(payload: ReceiveSMSPayload, request: Request, api_key_record: dict = Depends(require_api_key)) -> dict[str, Any]:
    if payload.type != "SMSIn":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported SMS webhook type")
    message_text = _decode_message(payload.message).strip()
    if not message_text:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Decoded message cannot be empty")
    sms_at, _sms_day = _parse_sms_datetime(payload.date, payload.time)
    if not _normalise_phone(payload.from_number):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Sender phone number is required")

    filed = await file_inbound_sms(
        InboundSMS(
            from_number=payload.from_number,
            sender_name=payload.name,
            text=message_text,
            received_at=sms_at,
        )
    )
    await _log_tasker_message(payload, message_text, sms_at, filed)
    result: dict[str, Any] = {"status": filed.action, "ticket_id": filed.ticket_id, "sms_date": filed.sms_day.isoformat()}
    if filed.ai_choice is not None:
        result["ai_matched"] = filed.ai_choice["ticket"] is not None
    return result


async def _log_tasker_message(
    payload: ReceiveSMSPayload, text: str, received_at: datetime, filed: FiledSMS
) -> None:
    try:
        sms_crypto.ensure_configured()
    except sms_crypto.SMSCryptoNotConfigured:
        return
    try:
        await sms_messages.create_message(
            direction="inbound",
            phone_number=payload.from_number,
            body=text,
            status="received",
            source="tasker",
            contact_name=payload.name,
            ticket_id=filed.ticket_id,
            ticket_reply_id=filed.reply_id,
            occurred_at=received_at,
        )
    except Exception as exc:  # the ticket is already filed; never fail the request
        log_error(
            "Failed to log inbound Tasker SMS",
            error=type(exc).__name__,
            from_number=redact_number(payload.from_number),
        )
