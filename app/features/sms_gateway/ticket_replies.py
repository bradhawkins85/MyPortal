"""Delivery status and Retry for SMS sent from technician ticket replies."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.dependencies.auth import get_current_user
from app.api.dependencies.modules import require_module_enabled
from app.repositories import tickets as tickets_repo
from app.security.csrf import parse_csrf_form
from app.security.flash import flash_redirect
from app.services.sms_gate import ticket_replies
from app.services.sms_gate.config import SMSGateNotConfigured

router = APIRouter(dependencies=[Depends(require_module_enabled("sms-gateway"))])

NOT_CONFIGURED_MESSAGE = "SMS Gate isn't set up."


def _main():
    from app import main as main_module

    return main_module


async def require_admin_technician(
    request: Request, current_user: dict = Depends(get_current_user)
) -> dict:
    """Same access as the technician ticket pages (not the portal's menu.tickets mapping)."""
    if not await _main()._has_admin_technician_access(current_user, request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    return current_user


class ReplySMSRecipientModel(BaseModel):
    phone_number: str = Field(description="Masked phone number (last three digits).")
    state: Literal["sending", "sent", "delivered", "failed"]
    error: str | None = None
    at: str | None = Field(default=None, description="Last status change (ISO-8601, UTC).")


class ReplySMSStatusModel(BaseModel):
    reply_id: int
    state: Literal["sending", "sent", "delivered", "failed"]
    label: str
    variant: Literal["info", "neutral", "success", "danger"]
    error: str | None = None
    can_retry: bool
    recipients: list[ReplySMSRecipientModel]


class TicketReplySMSStatusResponse(BaseModel):
    replies: list[ReplySMSStatusModel]


def _iso_utc(value: Any) -> str | None:
    if value is None:
        return None
    text = value.isoformat() if hasattr(value, "isoformat") else str(value)
    if getattr(value, "tzinfo", None) is None and hasattr(value, "isoformat"):
        text += "+00:00"
    return text


def _to_model(item: ticket_replies.ReplySMSStatus) -> ReplySMSStatusModel:
    return ReplySMSStatusModel(
        reply_id=item.reply_id,
        state=item.state,
        label=item.label,
        variant=item.variant,
        error=item.error,
        can_retry=item.can_retry,
        recipients=[
            ReplySMSRecipientModel(
                phone_number=recipient.masked_number,
                state=recipient.state,
                error=recipient.error,
                at=_iso_utc(recipient.at),
            )
            for recipient in item.recipients
        ],
    )


@router.get(
    "/api/tickets/{ticket_id}/sms-status",
    tags=["SMS Gate"],
    summary="SMS delivery status of a ticket's replies",
    response_model=TicketReplySMSStatusResponse,
    dependencies=[Depends(require_admin_technician)],
)
async def get_ticket_reply_sms_status(ticket_id: int) -> TicketReplySMSStatusResponse:
    """Return the SMS delivery state of every reply on the ticket that was sent by SMS."""
    if not await tickets_repo.get_ticket(ticket_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    statuses = await ticket_replies.reply_sms_statuses(ticket_id)
    return TicketReplySMSStatusResponse(
        replies=[_to_model(statuses[reply_id]) for reply_id in sorted(statuses)]
    )


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "").lower()


@router.post(
    "/admin/tickets/{ticket_id:int}/replies/{reply_id:int}/sms/retry",
    include_in_schema=False,
)
async def retry_ticket_reply_sms(ticket_id: int, reply_id: int, request: Request):
    user, redirect = await _main()._require_helpdesk_page(request)
    if redirect:
        return redirect
    await parse_csrf_form(request)
    reply = await tickets_repo.get_reply_by_id(reply_id)
    if not reply or reply.get("ticket_id") != ticket_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reply not found")

    return await _respond(request, ticket_id, reply_id, user)


async def _respond(request: Request, ticket_id: int, reply_id: int, user: dict[str, Any] | None):
    json_mode = _wants_json(request)
    back = f"/admin/tickets/{ticket_id}#reply-{reply_id}"
    try:
        outcome = await ticket_replies.retry_reply_sms(
            ticket_id=ticket_id,
            reply_id=reply_id,
            sent_by_user_id=int(user["id"]) if user and user.get("id") is not None else None,
        )
    except SMSGateNotConfigured:
        if json_mode:
            return JSONResponse(
                {"status": "not_configured", "message": NOT_CONFIGURED_MESSAGE},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return flash_redirect(back, NOT_CONFIGURED_MESSAGE, "warning")

    if outcome is ticket_replies.RetryOutcome.BUSY:
        result, message, variant = "busy", "Another retry is already in progress.", "info"
    elif outcome is ticket_replies.RetryOutcome.NOTHING_TO_RETRY:
        result, message, variant = "nothing_to_retry", "Nothing to retry.", "info"
    elif outcome.status == "queued":
        result, message, variant = "queued", "Sending the SMS again.", "success"
    else:
        result = "failed"
        message = f"The SMS failed again: {outcome.error or 'unknown error'}"
        variant = "error"
    if json_mode:
        return JSONResponse({"status": result, "message": message})
    return flash_redirect(back, message, variant)
