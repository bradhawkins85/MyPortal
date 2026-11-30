"""Offboarding requests can be raised on behalf of a staff member and linked to an
existing ticket that the offboarding workflow then reports to."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app import main
from app.features.staff import handlers
from app.services import staff_onboarding_workflows as workflow_service
from tests.test_staff_offboarding_request_routing import (
    STAFF_RECORD,
    _offboarding_request,
    _patch_offboarding_context,
)

MANAGER = {
    "id": 77,
    "company_id": 1,
    "first_name": "Morgan",
    "last_name": "Manager",
    "email": "morgan@example.com",
    "enabled": True,
    "is_ex_staff": False,
}


def _patch(monkeypatch, *, is_technician=True, ticket=None):
    update_mock = _patch_offboarding_context(monkeypatch)
    records = {44: dict(STAFF_RECORD), 77: dict(MANAGER)}
    monkeypatch.setattr(
        handlers.staff_repo,
        "get_staff_by_id",
        AsyncMock(side_effect=lambda staff_id: records.get(int(staff_id))),
    )
    monkeypatch.setattr(
        main, "_has_admin_technician_access", AsyncMock(return_value=is_technician)
    )
    monkeypatch.setattr(
        handlers.user_repo, "get_user_by_email", AsyncMock(return_value={"id": 501})
    )
    monkeypatch.setattr(
        handlers.tickets_repo,
        "get_ticket_by_number_or_id",
        AsyncMock(return_value=ticket),
    )
    return update_mock


def test_technician_can_request_offboarding_on_behalf_of_staff(monkeypatch):
    update_mock = _patch(monkeypatch)

    response = asyncio.run(
        handlers.request_staff_offboarding(
            44, _offboarding_request({"requestedOnBehalfOfStaffId": 77})
        )
    )

    assert response.status_code == 200
    kwargs = update_mock.await_args.kwargs
    assert kwargs["requested_by_user_id"] == 501
    assert kwargs["requested_by_name"] == "Morgan Manager"
    assert kwargs["requested_by_email"] == "morgan@example.com"
    notify = handlers.staff_onboarding_workflow_service.notify_staff_approval_requested
    assert notify.await_args.kwargs["requester_user_id"] == 501
    assert notify.await_args.kwargs["requester_name"] == "Morgan Manager"
    audit_metadata = handlers.audit_service.log_action.await_args.kwargs["metadata"]
    assert audit_metadata["requested_on_behalf_of_staff_id"] == 77
    # The technician who submitted stays the audit actor.
    assert handlers.audit_service.log_action.await_args.kwargs["user_id"] == 10


def test_offboarding_without_on_behalf_of_uses_submitter(monkeypatch):
    update_mock = _patch(monkeypatch)

    asyncio.run(handlers.request_staff_offboarding(44, _offboarding_request({})))

    assert update_mock.await_args.kwargs["requested_by_user_id"] == 10
    handlers.staff_repo.set_offboarding_ticket.assert_awaited_once_with(44, None)


def test_non_technician_cannot_request_on_behalf_of(monkeypatch):
    update_mock = _patch(monkeypatch, is_technician=False)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            handlers.request_staff_offboarding(
                44, _offboarding_request({"requestedOnBehalfOfStaffId": 77})
            )
        )

    assert exc.value.status_code == 403
    update_mock.assert_not_awaited()


def test_person_leaving_cannot_be_the_requester(monkeypatch):
    update_mock = _patch(monkeypatch)
    monkeypatch.setattr(
        handlers.staff_repo,
        "get_staff_by_id",
        AsyncMock(return_value={**STAFF_RECORD, "enabled": True}),
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            handlers.request_staff_offboarding(
                44, _offboarding_request({"requestedOnBehalfOfStaffId": 44})
            )
        )

    assert exc.value.status_code == 400
    update_mock.assert_not_awaited()


def test_offboarding_request_links_existing_ticket(monkeypatch):
    _patch(monkeypatch, ticket={"id": 900, "ticket_number": "1042", "company_id": 1})

    response = asyncio.run(
        handlers.request_staff_offboarding(44, _offboarding_request({"ticketId": "#1042"}))
    )

    assert response.status_code == 200
    handlers.tickets_repo.get_ticket_by_number_or_id.assert_awaited_once_with("1042")
    handlers.staff_repo.set_offboarding_ticket.assert_awaited_once_with(44, 900)
    audit_metadata = handlers.audit_service.log_action.await_args.kwargs["metadata"]
    assert audit_metadata["offboarding_ticket_id"] == 900


@pytest.mark.parametrize(
    "ticket", [None, {"id": 900, "ticket_number": "1042", "company_id": 2}]
)
def test_offboarding_rejects_unknown_or_other_company_ticket(monkeypatch, ticket):
    update_mock = _patch(monkeypatch, ticket=ticket)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            handlers.request_staff_offboarding(44, _offboarding_request({"ticketId": "1042"}))
        )

    assert exc.value.status_code == 400
    update_mock.assert_not_awaited()


def test_non_technician_cannot_link_ticket(monkeypatch):
    update_mock = _patch(
        monkeypatch,
        is_technician=False,
        ticket={"id": 900, "ticket_number": "1042", "company_id": 1},
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            handlers.request_staff_offboarding(44, _offboarding_request({"ticketId": "1042"}))
        )

    assert exc.value.status_code == 403
    update_mock.assert_not_awaited()


def test_create_ticket_step_reuses_linked_offboarding_ticket(monkeypatch):
    linked = {"id": 900, "ticket_number": "1042", "company_id": 1}
    monkeypatch.setattr(
        workflow_service.tickets_repo, "get_ticket", AsyncMock(return_value=linked)
    )
    create_ticket = AsyncMock(side_effect=AssertionError("must not open a new ticket"))
    monkeypatch.setattr(workflow_service.tickets_service, "create_ticket", create_ticket)

    result = asyncio.run(
        workflow_service._execute_policy_step(
            step={"type": "create_ticket", "subject": "Offboarding"},
            company_id=1,
            staff=dict(STAFF_RECORD),
            policy_config={},
            vars_map={"offboarding.ticket_id": 900},
        )
    )

    assert result == {
        "ticket_id": 900,
        "ticket_number": "1042",
        "reused_existing_ticket": True,
    }
    create_ticket.assert_not_awaited()


def test_offboarding_ticket_migration_adds_column():
    sql = Path("migrations/590_staff_offboarding_ticket.sql").read_text()
    assert "-- phase: expand" in sql
    assert "ADD COLUMN IF NOT EXISTS offboarding_ticket_id INT NULL" in sql


def test_offboarding_modal_matches_add_staff_editor():
    template = Path("app/templates/staff/index.html").read_text()
    start = template.index('id="staff-offboarding-modal"')
    modal = template[start : template.index("{% set staff_readonly", start)]
    assert 'data-stf-editor="offboard"' in modal
    assert 'id="offboarding-requested-on-behalf-of"' in modal
    assert 'id="offboarding-ticket-id"' in modal
    assert 'name="offboarding_type" value="Termination"' in modal
    assert "stf.preview_aside(" in modal
