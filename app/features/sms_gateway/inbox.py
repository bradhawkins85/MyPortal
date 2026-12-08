"""SMS inbox: message list page, send, connection banner, detail and pictures.

Every route here is limited to the technician-ticket access gate. The router
has no module dependency so the history stays readable when the module is off.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Mapping

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from app.features.sms_gateway.ticket_replies import (
    NOT_CONFIGURED_MESSAGE,
    _iso_utc,
    _wants_json,
    require_admin_technician,
)
from app.repositories import sms_message_attachments, sms_messages, ticket_attachments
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
PAGE_SIZES = (25, 50, 100)
DEFAULT_PAGE_SIZE = 25
MAX_QUERY_CHARS = 100
IMAGE_TYPES = ",".join(sorted(ticket_replies.IMAGE_MIME_TYPES))
MAX_PAGE = 10_000
MAX_ROW_ID = 2**31 - 1
HTTP_PAYLOAD_TOO_LARGE = 413
ERR_SEND_REJECTED = "The message could not be sent. Check the numbers, text and pictures and try again."
FORM_OVERHEAD_BYTES = 1_048_576
ERR_REQUEST_TOO_LARGE = "The upload is too large. Attach fewer or smaller pictures."
RANGES: dict[str, timedelta] = {
    "24h": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
DIRECTIONS = ("inbound", "outbound")
STATUSES = ("received", "queued", "sent", "delivered", "failed")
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
_NO_STORE = {"Cache-Control": "private, no-store", "Pragma": "no-cache"}


def _main():
    from app import main as main_module

    return main_module


def _utcnow() -> datetime:
    """Current time as naive UTC (the database convention)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


def _parse_filters(request: Request) -> dict[str, Any]:
    params = request.query_params
    direction = params.get("direction", "")
    state = params.get("status", "")
    range_key = params.get("range", "")
    sort = params.get("sort", "")
    try:
        page = int(params.get("page", "1"))
    except ValueError:
        page = 1
    try:
        page_size = int(params.get("page_size", str(DEFAULT_PAGE_SIZE)))
    except ValueError:
        page_size = DEFAULT_PAGE_SIZE
    return {
        "q": params.get("q", "").strip()[:MAX_QUERY_CHARS],
        "direction": direction if direction in DIRECTIONS else "",
        "status": state if state in STATUSES else "",
        "range": range_key if range_key in RANGES else "any",
        "sort": sort if sort in sms_messages.SORTS else "newest",
        "page": page if 1 <= page <= MAX_PAGE else 1,
        "page_size": page_size if page_size in PAGE_SIZES else DEFAULT_PAGE_SIZE,
    }


async def _module_enabled() -> bool:
    module = await modules_service.get_module("sms-gateway")
    return bool(module and module.get("enabled"))


async def _can_send() -> bool:
    return await _module_enabled() and sending.is_enabled()


def _send_error_message(exc: inbox_service.InboxSendError) -> str:
    return _SAFE_SEND_ERRORS.get(str(exc), ERR_SEND_REJECTED)


@router.get(PAGE_URL, include_in_schema=False)
async def sms_inbox_page(request: Request):
    user, redirect = await _main()._require_helpdesk_page(request)
    if redirect:
        return redirect
    filters = _parse_filters(request)
    window = RANGES.get(filters["range"])
    repo_filters = sms_messages.MessageFilters(
        direction=filters["direction"] or None,
        status=filters["status"] or None,
        since=(_utcnow() - window) if window else None,
        query=filters["q"],
    )
    rows: list[InboxRow] = []
    total = 0
    capped = False
    needs_keys = False
    try:
        result = await sms_messages.list_messages(
            repo_filters,
            sort=filters["sort"],
            page=filters["page"],
            page_size=filters["page_size"],
        )
    except SMSCryptoNotConfigured:
        needs_keys = True
    else:
        rows = [build_row(message) for message in result.rows]
        total = result.total
        capped = result.name_scan_capped
    extra = {
        "rows": rows,
        "total": total,
        "page": filters["page"],
        "total_pages": max(1, math.ceil(total / filters["page_size"])),
        "page_size": filters["page_size"],
        "filters": filters,
        "name_scan_capped": capped,
        "search_needs_keys": needs_keys,
        "banner": banner_service.initial_banner(),
        "compose_open": request.query_params.get("compose") == "1",
        "compose": {
            "can_send": await _can_send(),
            "module_off": not await _module_enabled(),
            "max_chars": inbox_service.MAX_TEXT_CHARS,
            "max_pictures": inbox_service.MAX_PICTURES,
            "max_picture_mb": inbox_service.MAX_PICTURE_BYTES // (1024 * 1024),
            "image_types": IMAGE_TYPES,
            "max_recipients": inbox_service.MAX_RECIPIENTS,
        },
    }
    return await _main()._render_template(TEMPLATE, request, user, extra=extra)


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
        return flash_redirect(PAGE_URL, NOT_CONFIGURED_MESSAGE, "warning")
    except inbox_service.InboxSendError as exc:
        safe_message = _send_error_message(exc)
        if json_mode:
            return JSONResponse({"detail": safe_message}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
        return flash_redirect(PAGE_URL, safe_message, "error")

    if result.status == "queued":
        count = len(result.log_ids)
        if json_mode:
            return JSONResponse({"status": "queued", "count": count})
        noun = "number" if count == 1 else "numbers"
        return flash_redirect(PAGE_URL, f"Sending your message to {count} {noun}.", "success")
    message = result.error or "unknown error"
    if json_mode:
        return JSONResponse({"status": "failed", "message": message})
    return flash_redirect(PAGE_URL, f"The message couldn't be sent: {message}", "error")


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
async def get_message_media(message_id: int, attachment_id: int) -> Response:
    """Return one stored picture, decrypted. Not cacheable."""
    if not (1 <= message_id <= MAX_ROW_ID and 1 <= attachment_id <= MAX_ROW_ID):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Picture not found")
    loaded = await media_service.load_picture(message_id, attachment_id)
    if loaded is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Picture not found")
    row, data = loaded
    stored_type = str(row.get("content_type") or "").strip().lower()
    safe = stored_type in ticket_replies.IMAGE_MIME_TYPES
    return Response(
        content=data,
        media_type=stored_type if safe else "application/octet-stream",
        headers={
            **_NO_STORE,
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": ('inline; filename="picture"' if safe else 'attachment; filename="picture"'),
        },
    )
