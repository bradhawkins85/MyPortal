"""SMS inbox: message list page, send, connection banner, detail and pictures.

Every route here is limited to the technician-ticket access gate. The router
has no module dependency so the history stays readable when the module is off.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from app.features.sms_gateway.ticket_replies import (
    NOT_CONFIGURED_MESSAGE,
    _iso_utc,
    _wants_json,
    require_admin_technician,
)
from app.repositories import phone_contacts, sms_message_attachments, sms_messages, ticket_attachments
from app.repositories.phone_contacts import MIN_NUMBER_DIGITS, phone_digits
from app.security.csrf import parse_csrf_form
from app.security.flash import flash_redirect
from app.security.sms_crypto import SMSCryptoNotConfigured
from app.services import modules as modules_service
from app.services.sms_gate import banner as banner_service
from app.services.sms_gate import inbox as inbox_service
from app.services.sms_gate import media as media_service
from app.services.sms_gate import sending, ticket_replies
from app.services.sms_gate.client import OutboundAttachment
from app.services.sms_gate.config import SMSGateNotConfigured

router = APIRouter()

PAGE_URL = "/admin/sms"
TEMPLATE = "admin/sms_inbox.html"
CONVERSATION_PAGE_SIZE = 50
CONTACT_SEARCH_SCAN = 25
MAX_QUERY_CHARS = 100
IMAGE_TYPES = ",".join(sorted(ticket_replies.IMAGE_MIME_TYPES))
MAX_PAGE = 10_000
MAX_ROW_ID = 2**31 - 1
HTTP_PAYLOAD_TOO_LARGE = 413
ERR_SEND_REJECTED = "The message could not be sent. Check the numbers, text and pictures and try again."
FORM_OVERHEAD_BYTES = 1_048_576
ERR_REQUEST_TOO_LARGE = "The upload is too large. Attach fewer or smaller pictures."
STATUS_LABELS: dict[str, tuple[str, str]] = {
    "received": ("Received", "info"),
    "queued": ("Sending", "info"),
    "sent": ("Sent", "neutral"),
    "delivered": ("Delivered", "success"),
    "failed": ("Failed", "danger"),
}
PREVIEW_CHARS = 120
_NUMBER_SPLIT = re.compile(r"[,;\r\n]+")
_SAFE_SEND_ERRORS: dict[str, str] = {
    message: message
    for message in (
        inbox_service.ERR_NO_NUMBERS,
        inbox_service.ERR_BAD_NUMBER,
        inbox_service.ERR_TOO_MANY_NUMBERS,
        inbox_service.ERR_EMPTY,
        inbox_service.ERR_TEXT_TOO_LONG,
        inbox_service.ERR_TOO_MANY_PICTURES,
        inbox_service.ERR_NOT_A_PICTURE,
        inbox_service.ERR_PICTURE_TOO_BIG,
        ticket_replies.TOO_LARGE_ERROR,
        ticket_replies.PICTURE_DROPPED_ERROR,
    )
}
PICTURE_EXTENSIONS: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/heic": "heic",
    "image/heif": "heif",
}
_NO_STORE = {"Cache-Control": "private, no-store", "Pragma": "no-cache"}


def _main():
    from app import main as main_module

    return main_module


@dataclass(frozen=True)
class InboxRow:
    id: int
    direction: str
    occurred_at: Any
    number: str | None
    contact_name: str | None
    preview: str
    media_count: int
    status: str
    status_label: str
    status_variant: str
    error: str | None
    ticket_id: int | None
    readable: bool


def build_row(message: Mapping[str, Any]) -> InboxRow:
    body = re.sub(r"[\r\n]+", " ", str(message.get("body") or ""))
    preview = body if len(body) <= PREVIEW_CHARS else body[:PREVIEW_CHARS] + "…"
    state = str(message.get("status") or "")
    label, variant = STATUS_LABELS.get(state, (state.capitalize() or "Unknown", "neutral"))
    return InboxRow(
        id=int(message["id"]),
        direction=str(message.get("direction") or ""),
        occurred_at=message.get("occurred_at"),
        number=message.get("phone_number"),
        contact_name=message.get("contact_name"),
        preview=preview,
        media_count=int(message.get("media_count") or 0),
        status=state,
        status_label=label,
        status_variant=variant,
        error=message.get("error"),
        ticket_id=message.get("ticket_id"),
        readable=not message.get("decrypt_error"),
    )


@dataclass(frozen=True)
class Conversation:
    """One row of the conversation list: a phone number and its newest message."""

    id: int
    fingerprint: str
    number: str | None
    name: str | None
    company_name: str | None
    initials: str
    last: InboxRow


@dataclass(frozen=True)
class ThreadMessage:
    row: InboxRow
    body: str
    media: list["SMSMediaModel"]
    pictures_missing: bool


def _initials(name: str | None) -> str:
    words = [word for word in re.split(r"\s+", (name or "").strip()) if word[:1].isalpha()]
    if not words:
        return ""
    if len(words) == 1:
        return words[0][:1].upper()
    return (words[0][:1] + words[-1][:1]).upper()


def build_conversation(
    message: Mapping[str, Any], contact: Mapping[str, Any] | None = None
) -> Conversation:
    row = build_row(message)
    number = row.number if row.readable else None
    name = (contact or {}).get("name") or (row.contact_name if row.readable else None)
    return Conversation(
        id=row.id,
        fingerprint=str(message.get("phone_fingerprint") or ""),
        number=number,
        name=name,
        company_name=(contact or {}).get("company_name"),
        initials=_initials(name),
        last=row,
    )


def _parse_filters(request: Request) -> dict[str, Any]:
    params = request.query_params
    try:
        page = int(params.get("page", "1"))
    except ValueError:
        page = 1
    try:
        conversation = int(params.get("c", "0"))
    except ValueError:
        conversation = 0
    return {
        "q": params.get("q", "").strip()[:MAX_QUERY_CHARS],
        "page": page if 1 <= page <= MAX_PAGE else 1,
        "conversation": conversation if 1 <= conversation <= MAX_ROW_ID else 0,
    }


async def _module_enabled() -> bool:
    module = await modules_service.get_module("sms-gateway")
    return bool(module and module.get("enabled"))


async def _can_send() -> bool:
    return await _module_enabled() and sending.is_enabled()


def _send_error_message(exc: inbox_service.InboxSendError) -> str:
    return _SAFE_SEND_ERRORS.get(str(exc), ERR_SEND_REJECTED)


def _search_is_number(query: str) -> bool:
    return not any(ch.isalpha() for ch in query) and len(phone_digits(query)) >= MIN_NUMBER_DIGITS


async def _search_fingerprints(query: str) -> tuple[list[str], bool]:
    """Fingerprints of conversations matching ``query`` and whether the name scan was capped.

    A number matches its conversation directly. A name matches MyPortal
    contacts with that name, and the names recorded on the latest
    ``CONVERSATION_SCAN_LIMIT`` conversations.
    """
    if _search_is_number(query):
        return sms_messages.fingerprints_for_numbers([query]), False
    contacts = await phone_contacts.search_sms_contacts(query, limit=CONTACT_SEARCH_SCAN)
    fingerprints = set(sms_messages.fingerprints_for_numbers([c["number"] for c in contacts]))
    scan = await sms_messages.list_conversations(page_size=sms_messages.CONVERSATION_SCAN_LIMIT)
    folded = query.casefold()
    for message in scan.rows:
        name = message.get("contact_name")
        if name and folded in name.casefold():
            fingerprints.add(str(message["phone_fingerprint"]))
    return sorted(fingerprints), scan.total > len(scan.rows)


async def _contacts_for(messages: list[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    numbers = [
        str(message["phone_number"])
        for message in messages
        if message.get("phone_number") and not message.get("decrypt_error")
    ]
    if not numbers:
        return {}
    return await phone_contacts.find_sms_contacts_by_phones(numbers)


async def _load_thread(conversation_id: int) -> tuple[Conversation | None, list[ThreadMessage]]:
    anchor = await sms_messages.get_message(conversation_id)
    if not anchor:
        return None, []
    messages = await sms_messages.list_thread(str(anchor["phone_fingerprint"]))
    newest = messages[-1] if messages else anchor
    contacts = await _contacts_for([newest])
    contact = contacts.get(str(newest.get("phone_number") or ""))
    head = build_conversation({**newest, "id": anchor["id"]}, contact)
    thread: list[ThreadMessage] = []
    for message in messages:
        row = build_row(message)
        media = await _detail_media(message) if row.media_count and row.readable else []
        thread.append(
            ThreadMessage(
                row=row,
                body=str(message.get("body") or "") if row.readable else "",
                media=media,
                pictures_missing=row.media_count > len(media),
            )
        )
    return head, thread


@router.get(PAGE_URL, include_in_schema=False)
async def sms_inbox_page(request: Request):
    user, redirect = await _main()._require_helpdesk_page(request)
    if redirect:
        return redirect
    filters = _parse_filters(request)
    conversations: list[Conversation] = []
    total = 0
    capped = False
    needs_keys = False
    active: Conversation | None = None
    thread: list[ThreadMessage] = []
    try:
        fingerprints = None
        if filters["q"]:
            fingerprints, capped = await _search_fingerprints(filters["q"])
        result = await sms_messages.list_conversations(
            fingerprints=fingerprints,
            page=filters["page"],
            page_size=CONVERSATION_PAGE_SIZE,
        )
        contacts = await _contacts_for(result.rows)
        conversations = [
            build_conversation(message, contacts.get(str(message.get("phone_number") or "")))
            for message in result.rows
        ]
        total = result.total
        selected = filters["conversation"] or (conversations[0].id if conversations else 0)
        if selected:
            active, thread = await _load_thread(selected)
    except SMSCryptoNotConfigured:
        needs_keys = True
    can_send = await _can_send()
    extra = {
        "conversations": conversations,
        "total": total,
        "page": filters["page"],
        "total_pages": max(1, math.ceil(total / CONVERSATION_PAGE_SIZE)),
        "filters": filters,
        "name_scan_capped": capped,
        "search_needs_keys": needs_keys,
        "active": active,
        "active_key": _conversation_key(active, conversations),
        "thread": thread,
        "thread_open": bool(filters["conversation"]),
        "thread_limit": sms_messages.THREAD_LIMIT,
        "banner": banner_service.initial_banner(),
        "compose_open": request.query_params.get("compose") == "1",
        "compose": {
            "can_send": can_send,
            "module_off": not await _module_enabled(),
            "max_chars": inbox_service.MAX_TEXT_CHARS,
            "max_pictures": inbox_service.MAX_PICTURES,
            "max_picture_mb": inbox_service.MAX_PICTURE_BYTES // (1024 * 1024),
            "image_types": IMAGE_TYPES,
            "max_recipients": inbox_service.MAX_RECIPIENTS,
        },
    }
    return await _main()._render_template(TEMPLATE, request, user, extra=extra)


def _conversation_key(active: Conversation | None, conversations: list[Conversation]) -> int:
    """The list row to highlight: the one for the open thread's number."""
    if active is None:
        return 0
    for conversation in conversations:
        if conversation.fingerprint and conversation.fingerprint == active.fingerprint:
            return conversation.id
    return active.id


async def _read_pictures(form: Any) -> list[OutboundAttachment]:
    uploads = [
        item
        for item in form.getlist("pictures")
        if isinstance(item, UploadFile) and item.filename
    ]
    if len(uploads) > inbox_service.MAX_PICTURES:
        raise inbox_service.InboxSendError(inbox_service.ERR_TOO_MANY_PICTURES)
    pictures: list[OutboundAttachment] = []
    for upload in uploads:
        data = await upload.read(inbox_service.MAX_PICTURE_BYTES + 1)
        if len(data) > inbox_service.MAX_PICTURE_BYTES:
            raise inbox_service.InboxSendError(inbox_service.ERR_PICTURE_TOO_BIG)
        pictures.append(
            OutboundAttachment(upload.filename or "picture", upload.content_type or "", data)
        )
    return pictures


def _form_text(form: Any, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def _max_request_bytes() -> int:
    return (
        inbox_service.MAX_PICTURES * inbox_service.MAX_PICTURE_BYTES + FORM_OVERHEAD_BYTES
    )


def _declared_length(request: Request) -> int:
    try:
        return int(request.headers.get("content-length", "0"))
    except ValueError:
        return 0


def _return_url(conversation: str) -> str:
    """The page to return to after sending: the open conversation, if valid."""
    try:
        value = int(conversation.strip())
    except ValueError:
        return PAGE_URL
    if not 1 <= value <= MAX_ROW_ID:
        return PAGE_URL
    return f"{PAGE_URL}?c={value}"


@router.post(PAGE_URL + "/send", include_in_schema=False)
async def send_sms_from_inbox(request: Request):
    user, redirect = await _main()._require_helpdesk_page(request)
    if redirect:
        return redirect
    json_mode = _wants_json(request)
    if _declared_length(request) > _max_request_bytes():
        if json_mode:
            return JSONResponse(
                {"detail": ERR_REQUEST_TOO_LARGE},
                status_code=HTTP_PAYLOAD_TOO_LARGE,
            )
        return flash_redirect(PAGE_URL, ERR_REQUEST_TOO_LARGE, "error")
    form = await parse_csrf_form(request)
    back = _return_url(_form_text(form, "conversation"))
    try:
        pictures = await _read_pictures(form)
        numbers = [part.strip() for part in _NUMBER_SPLIT.split(_form_text(form, "numbers"))]
        result = await inbox_service.send_inbox_message(
            numbers=[number for number in numbers if number],
            text=_form_text(form, "message"),
            pictures=pictures,
            sent_by_user_id=int(user["id"]) if user and user.get("id") is not None else None,
        )
    except SMSGateNotConfigured:
        if json_mode:
            return JSONResponse(
                {"status": "not_configured", "message": NOT_CONFIGURED_MESSAGE},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return flash_redirect(back, NOT_CONFIGURED_MESSAGE, "warning")
    except inbox_service.InboxSendError as exc:
        safe_message = _send_error_message(exc)
        if json_mode:
            return JSONResponse({"detail": safe_message}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
        return flash_redirect(back, safe_message, "error")

    if result.status == "queued":
        count = len(result.log_ids)
        if json_mode:
            first = result.log_ids[0] if result.log_ids else None
            return JSONResponse({"status": "queued", "count": count, "conversation_id": first})
        noun = "number" if count == 1 else "numbers"
        return flash_redirect(back, f"Sending your message to {count} {noun}.", "success")
    message = result.error or "unknown error"
    if json_mode:
        return JSONResponse({"status": "failed", "message": message})
    return flash_redirect(back, f"The message couldn't be sent: {message}", "error")


class SMSContactModel(BaseModel):
    staff_id: int
    name: str | None = None
    company_name: str | None = None
    number: str = Field(description="The contact's mobile number as saved in MyPortal.")


@router.get(
    "/api/sms/contacts",
    tags=["SMS Gate"],
    summary="Find MyPortal contacts to text",
    response_model=list[SMSContactModel],
    dependencies=[Depends(require_admin_technician)],
)
async def search_contacts(
    response: Response,
    q: str = Query("", max_length=MAX_QUERY_CHARS, description="Name, email, company or part of a mobile number."),
) -> list[SMSContactModel]:
    """Enabled staff contacts with a mobile number that match ``q``, for the New message *To* field."""
    response.headers.update(_NO_STORE)
    needle = q.strip()
    if len(needle) < 2:
        return []
    contacts = await phone_contacts.search_sms_contacts(needle)
    return [SMSContactModel(**contact) for contact in contacts if contact.get("number")]


class ConnectionBannerModel(BaseModel):
    state: Literal[
        "checking", "ok", "not_configured", "phone_offline", "unreachable", "attention", "unknown"
    ]
    message: str


class SMSMediaModel(BaseModel):
    id: int
    filename: str
    content_type: str
    url: str
    download_url: str = Field(default="", description="Same picture, sent as a file to save.")


class SMSMessageDetailModel(BaseModel):
    id: int
    direction: str
    status: str
    error: str | None = None
    number: str | None = Field(default=None, description="Full phone number; null when unreadable.")
    contact_name: str | None = None
    body: str | None = None
    occurred_at: str | None = Field(default=None, description="ISO-8601, UTC.")
    ticket_id: int | None = None
    readable: bool
    media: list[SMSMediaModel]
    pictures_missing: bool = Field(
        default=False, description="True when the message had pictures that were not kept."
    )


@router.get(
    "/api/sms/connection",
    tags=["SMS Gate"],
    summary="Connection state of the SMS Gate phone",
    response_model=ConnectionBannerModel,
    dependencies=[Depends(require_admin_technician)],
)
async def get_connection(response: Response) -> ConnectionBannerModel:
    """Report whether the phone is connected; the result is cached for 60 seconds."""
    response.headers.update(_NO_STORE)
    banner = await banner_service.connection_banner()
    return ConnectionBannerModel(state=banner.state, message=banner.message)


async def _detail_media(message: Mapping[str, Any]) -> list[SMSMediaModel]:
    message_id = int(message["id"])
    reply_id = message.get("ticket_reply_id")
    if reply_id and message.get("ticket_id"):
        ticket_id = int(message["ticket_id"])
        return [
            SMSMediaModel(
                id=int(item["id"]),
                filename=str(item.get("original_filename") or item.get("filename") or "Picture"),
                content_type=str(item.get("mime_type") or "application/octet-stream"),
                url=f"/api/tickets/{int(item['ticket_id'])}/attachments/{int(item['id'])}/download",
                download_url=f"/api/tickets/{int(item['ticket_id'])}/attachments/{int(item['id'])}/download",
            )
            for item in await ticket_attachments.list_reply_attachments(int(reply_id))
            if item.get("ticket_id") == ticket_id
        ]
    return [
        SMSMediaModel(
            id=int(item["id"]),
            filename=str(item.get("filename") or "Picture"),
            content_type=str(item.get("content_type") or "application/octet-stream"),
            url=f"/api/sms/messages/{message_id}/media/{int(item['id'])}",
            download_url=f"/api/sms/messages/{message_id}/media/{int(item['id'])}?download=1",
        )
        for item in await sms_message_attachments.list_for_message(message_id)
    ]


@router.get(
    "/api/sms/messages/{message_id}",
    tags=["SMS Gate"],
    summary="Show one SMS or MMS message",
    response_model=SMSMessageDetailModel,
    dependencies=[Depends(require_admin_technician)],
)
async def get_message_detail(message_id: int, response: Response) -> SMSMessageDetailModel:
    """Return the decrypted message and links to its pictures. Not cacheable."""
    if not 1 <= message_id <= MAX_ROW_ID:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    message = await sms_messages.get_message(message_id)
    if not message:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    response.headers.update(_NO_STORE)
    media = await _detail_media(message)
    return SMSMessageDetailModel(
        id=int(message["id"]),
        direction=str(message.get("direction") or ""),
        status=str(message.get("status") or ""),
        error=message.get("error"),
        number=message.get("phone_number"),
        contact_name=message.get("contact_name"),
        body=message.get("body"),
        occurred_at=_iso_utc(message.get("occurred_at")),
        ticket_id=message.get("ticket_id"),
        readable=not message.get("decrypt_error"),
        media=media,
        pictures_missing=int(message.get("media_count") or 0) > len(media),
    )


@router.get(
    "/api/sms/messages/{message_id}/media/{attachment_id}",
    tags=["SMS Gate"],
    summary="Download a picture sent from the SMS inbox",
    dependencies=[Depends(require_admin_technician)],
    response_class=Response,
    responses={200: {"content": {"image/*": {}}, "description": "The decrypted picture."}},
)
async def get_message_media(
    message_id: int,
    attachment_id: int,
    download: bool = Query(False, description="Send the picture as a file to save instead of showing it."),
) -> Response:
    """Return one stored picture, decrypted. Not cacheable."""
    if not (1 <= message_id <= MAX_ROW_ID and 1 <= attachment_id <= MAX_ROW_ID):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Picture not found")
    loaded = await media_service.load_picture(message_id, attachment_id)
    if loaded is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Picture not found")
    row, data = loaded
    stored_type = str(row.get("content_type") or "").strip().lower()
    safe = stored_type in ticket_replies.IMAGE_MIME_TYPES
    if safe and download:
        disposition = (
            f'attachment; filename="sms-picture-{message_id}-{attachment_id}'
            f'.{PICTURE_EXTENSIONS[stored_type]}"'
        )
    else:
        disposition = 'inline; filename="picture"' if safe else 'attachment; filename="picture"'
    return Response(
        content=data,
        media_type=stored_type if safe else "application/octet-stream",
        headers={
            **_NO_STORE,
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": disposition,
        },
    )
