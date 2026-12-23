"""Replying to someone else's ticket must look the same whatever state it is in."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.routes import tickets
from app.schemas.tickets import TicketReplyCreate


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _reply(monkeypatch, ticket, user_id):
    monkeypatch.setattr(
        tickets.tickets_repo, "get_merged_target_ticket_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(tickets.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(tickets, "_has_helpdesk_permission", AsyncMock(return_value=False))
    request = SimpleNamespace(state=SimpleNamespace(session=SimpleNamespace(user_id=user_id)))
    with pytest.raises(HTTPException) as exc:
        await tickets.add_reply(
            12, TicketReplyCreate(body="hi"), request, actor={"user": {"id": user_id}}
        )
    return exc.value.status_code


@pytest.mark.anyio
@pytest.mark.parametrize(
    "state",
    [
        {"company_id": 3, "xero_invoice_number": "INV-1"},
        {"company_id": None},
        {"company_id": 3},
    ],
)
async def test_other_peoples_tickets_are_always_not_found(monkeypatch, state):
    ticket = {"id": 12, "requester_id": 8, **state}
    assert await _reply(monkeypatch, ticket, user_id=7) == 404


@pytest.mark.anyio
async def test_the_requester_is_still_told_the_ticket_is_billed(monkeypatch):
    ticket = {"id": 12, "requester_id": 8, "company_id": 3, "xero_invoice_number": "INV-1"}
    assert await _reply(monkeypatch, ticket, user_id=8) == 400
