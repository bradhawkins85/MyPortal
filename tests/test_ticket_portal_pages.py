from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from fastapi.responses import HTMLResponse
from starlette.requests import Request

from app import main
from app.features.tickets import portal_routes
from app.services.tickets import TicketStatusDefinition


async def _dummy_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def _make_request(path: str = "/tickets", query_string: str = "") -> Request:
    scope = {"type": "http", "method": "GET", "path": path, "headers": [], "query_string": query_string.encode()}
    request = Request(scope, _dummy_receive)
    return request


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_portal_tickets_template_hides_priority_company_and_auto_applies_status():
    template = Path("app/templates/tickets/index.html").read_text()

    assert "Apply filters" not in template
    assert 'data-ticket-status-filter' in template
    assert "js/tickets_portal_list.js" in template
    script = Path("app/static/js/tickets_portal_list.js").read_text()
    assert "statusFilter.addEventListener('change'" in script
    assert 'data-column-key="priority"' not in template
    assert 'data-column-key="company"' not in template
    assert 'data-label="Priority"' not in template
    assert 'data-label="Company"' not in template
    assert 'data-column-key="requester"' in template
    assert 'data-label="Requestor"' in template
    assert 'colspan="{{ 5 + (ticket_custom_columns | default([]) | length) }}"' in template


def test_portal_ticket_detail_template_hides_priority():
    template = Path("app/templates/tickets/detail.html").read_text()

    assert "ticket.priority_label" not in template
    assert "<dt>Priority</dt>" not in template


@pytest.mark.anyio("asyncio")
async def test_render_portal_tickets_page_formats_results(monkeypatch):
    request = _make_request()
    request.state.active_company_id = 22
    user = {"id": 5, "company_id": 22}

    statuses = [
        TicketStatusDefinition(tech_status="open", tech_label="Open", public_status="Open"),
        TicketStatusDefinition(tech_status="closed", tech_label="Closed", public_status="Closed"),
    ]
    listed_tickets = [
        {
            "id": 41,
            "subject": "Printer offline",
            "status": "open",
            "priority": "high",
            "company_id": 22,
            "updated_at": datetime(2025, 1, 10, 9, 30, tzinfo=timezone.utc),
            "created_at": datetime(2025, 1, 9, 16, 45, tzinfo=timezone.utc),
        }
    ]

    monkeypatch.setattr(
        main.company_access,
        "list_accessible_companies",
        AsyncMock(return_value=[{"company_id": 22, "company_name": "Example"}]),
    )
    list_mock = AsyncMock(return_value=listed_tickets)
    count_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(main.tickets_repo, "list_tickets_for_user", list_mock)
    monkeypatch.setattr(main.tickets_repo, "count_tickets_for_user", count_mock)
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    response = await main._render_portal_tickets_page(
        request,
        user,
        status_filter="open",
        search_term=" printer ",
    )

    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    list_mock.assert_awaited_once()
    count_mock.assert_awaited_once()
    assert list_mock.await_args.kwargs["status"] == ["open"]
    assert count_mock.await_args.kwargs["status"] == ["open"]
    assert captured["template"] == "tickets/index.html"

    extra = captured["extra"]
    assert extra["tickets_total"] == 1
    assert extra["status_filter"] == "open"
    assert extra["search_term"] == "printer"
    assert extra["filters_active"] is True
    assert extra["tickets"] == [
        {
            "id": 41,
            "subject": "Printer offline",
            "status": "open",
            "status_label": "Open",
            "status_badge": "badge--warning",
            "priority_label": "High",
            "company_name": "Example",
            "company_id": 22,
            "requester_label": None,
            "updated_iso": "2025-01-10T09:30:00+00:00",
            "created_iso": "2025-01-09T16:45:00+00:00",
        }
    ]
    assert extra["status_summary"] == [
        {"slug": "open", "label": "Open", "count": 1},
    ]
    option_labels = {option["value"]: option["label"] for option in extra["status_options"]}
    assert option_labels == {"open": "Open", "closed": "Closed"}


@pytest.mark.anyio("asyncio")
async def test_render_portal_tickets_page_own_scope_ignores_legacy_helpdesk_mapping(monkeypatch):
    request = _make_request()
    request.state.active_company_id = 22
    request.state.active_membership = {"menu_permissions": {"menu.tickets": "read"}}
    user = {"id": 5, "company_id": 22, "is_super_admin": False}

    statuses = [TicketStatusDefinition(tech_status="open", tech_label="Open", public_status="Open")]
    listed_tickets = [
        {
            "id": 41,
            "subject": "Own ticket",
            "status": "open",
            "priority": "normal",
            "company_id": 22,
            "updated_at": datetime(2025, 1, 10, 9, 30, tzinfo=timezone.utc),
            "created_at": datetime(2025, 1, 9, 16, 45, tzinfo=timezone.utc),
        }
    ]

    monkeypatch.setattr(
        main.company_access,
        "list_accessible_companies",
        AsyncMock(return_value=[{"company_id": 22, "company_name": "Example"}]),
    )
    monkeypatch.setattr(main, "_is_helpdesk_technician", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "_has_admin_technician_access", AsyncMock(return_value=False))
    company_list_mock = AsyncMock(return_value=[])
    company_count_mock = AsyncMock(return_value=0)
    user_list_mock = AsyncMock(return_value=listed_tickets)
    user_count_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(main.tickets_repo, "list_tickets_in_companies", company_list_mock)
    monkeypatch.setattr(main.tickets_repo, "count_tickets_in_companies", company_count_mock)
    monkeypatch.setattr(main.tickets_repo, "list_tickets_for_user", user_list_mock)
    monkeypatch.setattr(main.tickets_repo, "count_tickets_for_user", user_count_mock)
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    await main._render_portal_tickets_page(request, user)

    user_list_mock.assert_awaited_once()
    user_count_mock.assert_awaited_once()
    company_list_mock.assert_not_awaited()
    company_count_mock.assert_not_awaited()
    assert user_list_mock.await_args.args == (5,)
    assert user_list_mock.await_args.kwargs["company_ids"] == [22]
    assert captured["extra"]["tickets"][0]["subject"] == "Own ticket"


@pytest.mark.anyio("asyncio")
async def test_render_portal_tickets_page_company_all_scope_includes_requestor(monkeypatch):
    request = _make_request()
    request.state.active_company_id = 22
    request.state.active_membership = {"menu_permissions": {"menu.tickets": "write"}}
    user = {"id": 5, "company_id": 22, "is_super_admin": False}

    statuses = [TicketStatusDefinition(tech_status="open", tech_label="Open", public_status="Open")]
    listed_tickets = [
        {
            "id": 42,
            "subject": "Shared company ticket",
            "status": "open",
            "priority": "normal",
            "company_id": 22,
            "requester_first_name": "Riley",
            "requester_last_name": "Stone",
            "requester_email": "riley@example.com",
            "updated_at": datetime(2025, 1, 11, 9, 30, tzinfo=timezone.utc),
            "created_at": datetime(2025, 1, 10, 16, 45, tzinfo=timezone.utc),
        }
    ]

    monkeypatch.setattr(
        main.company_access,
        "list_accessible_companies",
        AsyncMock(return_value=[{"company_id": 22, "company_name": "Example"}]),
    )
    monkeypatch.setattr(main, "_is_helpdesk_technician", AsyncMock(return_value=False))
    company_list_mock = AsyncMock(return_value=listed_tickets)
    company_count_mock = AsyncMock(return_value=1)
    user_list_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(main.tickets_repo, "list_tickets_in_companies", company_list_mock)
    monkeypatch.setattr(main.tickets_repo, "count_tickets_in_companies", company_count_mock)
    monkeypatch.setattr(main.tickets_repo, "list_tickets_for_user", user_list_mock)
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    await main._render_portal_tickets_page(request, user)

    company_list_mock.assert_awaited_once()
    company_count_mock.assert_awaited_once()
    user_list_mock.assert_not_awaited()
    assert company_list_mock.await_args.kwargs["company_ids"] == [22]
    assert captured["extra"]["tickets"][0]["requester_label"] == "Riley Stone"


@pytest.mark.anyio("asyncio")
async def test_render_portal_tickets_page_merges_duplicate_status_labels(monkeypatch):
    request = _make_request()
    user = {"id": 9, "company_id": 77}

    statuses = [
        TicketStatusDefinition(
            tech_status="waiting_on_client",
            tech_label="Waiting on client",
            public_status="Waiting on client",
        ),
        TicketStatusDefinition(
            tech_status="pending_client",
            tech_label="Pending client",
            public_status="Waiting on client",
        ),
        TicketStatusDefinition(
            tech_status="open",
            tech_label="Open",
            public_status="Open",
        ),
    ]

    listed_tickets = [
        {
            "id": 71,
            "subject": "Need more info",
            "status": "waiting_on_client",
            "priority": "normal",
            "company_id": 77,
            "updated_at": datetime(2025, 3, 10, 8, 15, tzinfo=timezone.utc),
            "created_at": datetime(2025, 3, 9, 11, 0, tzinfo=timezone.utc),
        },
        {
            "id": 72,
            "subject": "Customer replied",
            "status": "pending_client",
            "priority": "high",
            "company_id": 77,
            "updated_at": datetime(2025, 3, 10, 9, 0, tzinfo=timezone.utc),
            "created_at": datetime(2025, 3, 9, 12, 30, tzinfo=timezone.utc),
        },
    ]

    combined_value = "pending_client,waiting_on_client"

    monkeypatch.setattr(
        main.company_access,
        "list_accessible_companies",
        AsyncMock(return_value=[{"company_id": 77, "company_name": "Example"}]),
    )
    list_mock = AsyncMock(return_value=listed_tickets)
    count_mock = AsyncMock(return_value=2)
    monkeypatch.setattr(main.tickets_repo, "list_tickets_for_user", list_mock)
    monkeypatch.setattr(main.tickets_repo, "count_tickets_for_user", count_mock)
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    response = await main._render_portal_tickets_page(
        request,
        user,
        status_filter=combined_value,
    )

    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    list_mock.assert_awaited_once()
    count_mock.assert_awaited_once()
    assert list_mock.await_args.kwargs["status"] == [
        "pending_client",
        "waiting_on_client",
    ]
    assert count_mock.await_args.kwargs["status"] == [
        "pending_client",
        "waiting_on_client",
    ]

    extra = captured["extra"]
    assert extra["status_filter"] == combined_value
    assert extra["filters_active"] is True
    assert extra["status_summary"] == [
        {"slug": combined_value, "label": "Waiting on client", "count": 2}
    ]

    option_values = extra["status_options"]
    assert option_values == [
        {"value": "open", "label": "Open"},
        {"value": combined_value, "label": "Waiting on client"},
    ]


@pytest.mark.anyio("asyncio")
async def test_render_portal_ticket_detail_includes_replies(monkeypatch):
    request = _make_request("/tickets/41")
    user = {"id": 5, "is_super_admin": False}

    ticket = {
        "id": 41,
        "subject": "Printer offline",
        "description": "Needs toner",
        "status": "open",
        "priority": "high",
        "company_id": 22,
        "requester_id": 5,
        "assigned_user_id": 9,
        "created_at": datetime(2025, 1, 9, 16, 45, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 10, 9, 30, tzinfo=timezone.utc),
    }
    replies = [
        {
            "id": 101,
            "author_id": 9,
            "body": "Replaced toner",
            "minutes_spent": 15,
            "is_billable": True,
            "is_internal": False,
            "created_at": datetime(2025, 1, 10, 10, 0, tzinfo=timezone.utc),
        }
    ]

    class DummySanitized:
        def __init__(self, html: str, has_content: bool):
            self.html = html
            self.text_content = html
            self.has_rich_content = has_content

    def fake_sanitize(value: str | None) -> DummySanitized:
        text = (value or "").strip()
        if not text:
            return DummySanitized("", False)
        return DummySanitized(f"<p>{text}</p>", True)

    async def fake_get_user_by_id(identifier: int) -> dict[str, Any] | None:
        if identifier == 5:
            return {"id": 5, "first_name": "Pat", "last_name": "Requester", "email": "pat@example.com"}
        if identifier == 9:
            return {"id": 9, "first_name": "Taylor", "last_name": "Agent", "email": "agent@example.com"}
        return None

    monkeypatch.setattr(main, "sanitize_rich_text", fake_sanitize)
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", AsyncMock(return_value=replies))
    monkeypatch.setattr(main.tickets_repo, "is_ticket_watcher", AsyncMock())
    monkeypatch.setattr(main.tickets_service, "get_public_status_map", AsyncMock(return_value={"open": "Open"}))
    monkeypatch.setattr(
        main.tickets_service,
        "format_reply_time_summary",
        lambda minutes, is_billable, labour=None: f"{minutes} minutes" if minutes is not None else "",
    )
    monkeypatch.setattr(main, "_is_helpdesk_technician", AsyncMock(return_value=False))
    monkeypatch.setattr(main.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 22, "name": "Example"}))
    monkeypatch.setattr(main.user_repo, "get_user_by_id", AsyncMock(side_effect=fake_get_user_by_id))

    from app.repositories import call_recordings as call_recordings_repo
    monkeypatch.setattr(call_recordings_repo, "list_ticket_call_recordings", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_ticket_assets", AsyncMock(return_value=[]))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    response = await main._render_portal_ticket_detail(request, user, ticket_id=41)

    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    assert captured["template"] == "tickets/detail.html"

    extra = captured["extra"]
    ticket_payload = extra["ticket"]
    assert ticket_payload["status_badge"] == "badge--warning"
    assert ticket_payload["priority_label"] == "High"
    assert ticket_payload["description_html"] == "<p>Needs toner</p>"
    assert ticket_payload["description_has_content"] is True
    assert ticket_payload["requester_label"] == "Pat Requester"
    assert ticket_payload["assigned_label"] == "Taylor Agent"
    assert extra["can_reply"] is True
    assert extra["ticket_replies"] == [
        {
            "id": 101,
            "type": "reply",
            "author": {"id": 9, "first_name": "Taylor", "last_name": "Agent", "email": "agent@example.com"},
            "author_label": "Taylor Agent",
            "created_iso": "2025-01-10T10:00:00+00:00",
            "body_html": "<p>Replaced toner</p>",
            "has_content": True,
            "time_summary": "15 minutes",
            "is_internal": False,
            "labour_type_name": None,
            "labour_type_code": None,
            "external_reference": None,
            "email_tracking_id": None,
            "email_sent_at": None,
            "email_opened_at": None,
            "email_open_count": 0,
            "has_email_tracking": False,
            "is_email_opened": False,
            "recipient_count": 0,
            "is_split_hidden": False,
            "split_to_ticket_id": None,
            "split_to_ticket_number": None,
        }
    ]


def test_portal_reply_kind_classification():
    """_portal_reply_kind must mirror the admin timeline's reply kinds."""
    # Customer reply: authored by the requester.
    assert main._portal_reply_kind({"author_id": 5, "is_internal": False}, 5) == "customer"
    # Technician reply: authored by a staff member who is not the requester.
    assert main._portal_reply_kind({"author_id": 9, "is_internal": False}, 5) == "technician"
    # Internal note: staff-only, hidden from customers.
    assert main._portal_reply_kind({"author_id": 9, "is_internal": True}, 5) == "internal"
    # Public shipment-watch entry stays customer-visible.
    assert main._portal_reply_kind(
        {"author_id": None, "is_internal": False, "external_reference": "shipment-watch:fedex:abc123"},
        5,
    ) == "shipment"
    # Internal shipment-watch entry is hidden like any internal note.
    assert main._portal_reply_kind(
        {"author_id": None, "is_internal": True, "external_reference": "shipment-watch:fedex:abc123"},
        5,
    ) == "internal"
    # Generic automation entry.
    assert main._portal_reply_kind(
        {"author_id": 9, "is_internal": False, "external_reference": "automation:status-update"},
        5,
    ) == "automation"
    # AI troubleshooter notes are stored as internal, so they classify as internal.
    assert main._portal_reply_kind({"author_id": None, "is_internal": True}, 5) == "internal"
    # A plain public entry with no author is a customer message (matches admin view).
    assert main._portal_reply_kind({"author_id": None, "is_internal": False}, 5) == "customer"


@pytest.mark.anyio("asyncio")
@pytest.mark.parametrize(
    "has_helpdesk_access",
    [
        pytest.param(False, id="end-user"),
        pytest.param(True, id="technician"),
    ],
)
async def test_render_portal_ticket_detail_reply_visibility(monkeypatch, has_helpdesk_access):
    """The portal (non-admin) view always shows the customer conversation —
    customer + technician replies + public shipment — for every viewer.
    End users, technicians, and admins all see the same replies; internal
    notes, AI notes, and automation entries are hidden in the non-admin view."""
    request = _make_request("/tickets/41")
    user = {"id": 5, "is_super_admin": False}

    ticket = {
        "id": 41,
        "subject": "Printer offline",
        "description": "Needs toner",
        "status": "open",
        "priority": "high",
        "company_id": 22,
        "requester_id": 5,
        "assigned_user_id": 9,
        "created_at": datetime(2025, 1, 9, 16, 45, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 10, 9, 30, tzinfo=timezone.utc),
    }
    replies = [
        {"id": 201, "author_id": 5, "body": "Still no toner", "is_internal": False, "external_reference": None, "created_at": datetime(2025, 1, 10, 8, 0, tzinfo=timezone.utc)},
        {"id": 202, "author_id": 9, "body": "Replaced toner", "is_internal": False, "external_reference": None, "created_at": datetime(2025, 1, 10, 10, 0, tzinfo=timezone.utc)},
        {"id": 203, "author_id": 9, "body": "Escalated internally", "is_internal": True, "external_reference": None, "created_at": datetime(2025, 1, 10, 10, 5, tzinfo=timezone.utc)},
        {"id": 204, "author_id": None, "body": "Shipment in transit", "is_internal": False, "external_reference": "shipment-watch:fedex:abc123", "created_at": datetime(2025, 1, 10, 10, 6, tzinfo=timezone.utc)},
        {"id": 205, "author_id": None, "body": "Checking device", "is_internal": True, "external_reference": None, "created_at": datetime(2025, 1, 10, 10, 7, tzinfo=timezone.utc)},
        {"id": 206, "author_id": None, "body": "Shipment held for customs", "is_internal": True, "external_reference": "shipment-watch:fedex:xyz987", "created_at": datetime(2025, 1, 10, 10, 8, tzinfo=timezone.utc)},
    ]

    class DummySanitized:
        def __init__(self, html: str, has_content: bool):
            self.html = html
            self.text_content = html
            self.has_rich_content = has_content

    def fake_sanitize(value: str | None) -> DummySanitized:
        text = (value or "").strip()
        if not text:
            return DummySanitized("", False)
        return DummySanitized(f"<p>{text}</p>", True)

    async def fake_get_user_by_id(identifier: int) -> dict[str, Any] | None:
        if identifier == 5:
            return {"id": 5, "first_name": "Pat", "last_name": "Requester", "email": "pat@example.com"}
        if identifier == 9:
            return {"id": 9, "first_name": "Taylor", "last_name": "Agent", "email": "agent@example.com"}
        return None

    monkeypatch.setattr(main, "sanitize_rich_text", fake_sanitize)
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", AsyncMock(return_value=replies))
    monkeypatch.setattr(main.tickets_repo, "is_ticket_watcher", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_has_admin_technician_access", AsyncMock(return_value=has_helpdesk_access))
    monkeypatch.setattr(main.tickets_service, "get_public_status_map", AsyncMock(return_value={"open": "Open"}))
    monkeypatch.setattr(
        main.tickets_service,
        "format_reply_time_summary",
        lambda minutes, is_billable, labour=None: f"{minutes} minutes" if minutes is not None else "",
    )
    monkeypatch.setattr(main.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 22, "name": "Example"}))
    monkeypatch.setattr(main.user_repo, "get_user_by_id", AsyncMock(side_effect=fake_get_user_by_id))

    from app.repositories import call_recordings as call_recordings_repo
    recordings_mock = AsyncMock(
        return_value=[
            {
                "id": 77,
                "file_name": "call.wav",
                "call_date": datetime(2025, 1, 10, 9, 0, tzinfo=timezone.utc),
                "duration_seconds": 120,
                "transcription": "**Caller:** Internal only transcript",
            }
        ]
    )
    monkeypatch.setattr(call_recordings_repo, "list_ticket_call_recordings", recordings_mock)
    monkeypatch.setattr(main.tickets_repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_ticket_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.staff_repo, "list_enabled_staff_users", AsyncMock(return_value=[]))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    response = await main._render_portal_ticket_detail(request, user, ticket_id=41)

    # Call recordings and their transcriptions are internal notes and never
    # reach the customer-facing view.
    assert not any(
        entry.get("type") == "call_recording" for entry in captured["extra"]["ticket_replies"]
    )

    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    assert captured["template"] == "tickets/detail.html"

    rendered_reply_ids = {entry["id"] for entry in captured["extra"]["ticket_replies"] if entry.get("type") == "reply"}
    # The template receives only the customer-visible timeline, whether the
    # viewer is an end user or a technician.
    assert rendered_reply_ids == {201, 202, 204}


@pytest.mark.anyio("asyncio")
async def test_render_portal_ticket_detail_marks_multi_recipient_replies(monkeypatch):
    """When a reply has more than one recipient, recipient_count > 1 so the
    template renders the click-through trigger around the delivery badge.
    A single-recipient reply must keep recipient_count <= 1 so the badge
    stays as a static span (no UI regression for today's behaviour).
    """
    request = _make_request("/tickets/41")
    user = {"id": 5, "is_super_admin": False}

    ticket = {
        "id": 41,
        "subject": "Printer offline",
        "description": "",
        "status": "open",
        "priority": "normal",
        "company_id": 22,
        "requester_id": 5,
        "assigned_user_id": 9,
        "created_at": datetime(2025, 1, 9, 16, 45, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 10, 9, 30, tzinfo=timezone.utc),
    }
    replies = [
        {
            "id": 101,
            "author_id": 9,
            "body": "Single recipient",
            "minutes_spent": 0,
            "is_billable": False,
            "is_internal": False,
            "created_at": datetime(2025, 1, 10, 10, 0, tzinfo=timezone.utc),
            "email_tracking_id": "trk-1",
            "email_sent_at": datetime(2025, 1, 10, 10, 0, tzinfo=timezone.utc),
        },
        {
            "id": 102,
            "author_id": 9,
            "body": "Multi recipient",
            "minutes_spent": 0,
            "is_billable": False,
            "is_internal": False,
            "created_at": datetime(2025, 1, 10, 10, 5, tzinfo=timezone.utc),
            "email_tracking_id": "trk-2",
            "email_sent_at": datetime(2025, 1, 10, 10, 5, tzinfo=timezone.utc),
        },
    ]

    class DummySanitized:
        def __init__(self, html, has_content):
            self.html = html
            self.text_content = html
            self.has_rich_content = has_content

    def fake_sanitize(value):
        text = (value or "").strip()
        if not text:
            return DummySanitized("", False)
        return DummySanitized(f"<p>{text}</p>", True)

    async def fake_get_user_by_id(identifier):
        return {"id": identifier, "first_name": "User", "last_name": str(identifier), "email": f"{identifier}@example.com"}

    async def fake_get_recipient_count_map(reply_ids):
        # 101 → single recipient (badge stays static), 102 → 3 recipients (trigger).
        return {101: 1, 102: 3}

    from app.services import email_recipients as _email_recipients

    monkeypatch.setattr(main, "sanitize_rich_text", fake_sanitize)
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", AsyncMock(return_value=replies))
    monkeypatch.setattr(main.tickets_repo, "is_ticket_watcher", AsyncMock())
    monkeypatch.setattr(main.tickets_service, "get_public_status_map", AsyncMock(return_value={"open": "Open"}))
    monkeypatch.setattr(
        main.tickets_service,
        "format_reply_time_summary",
        lambda minutes, is_billable, labour=None: "",
    )
    monkeypatch.setattr(main, "_is_helpdesk_technician", AsyncMock(return_value=False))
    monkeypatch.setattr(main.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 22, "name": "Example"}))
    monkeypatch.setattr(main.user_repo, "get_user_by_id", AsyncMock(side_effect=fake_get_user_by_id))
    monkeypatch.setattr(_email_recipients, "get_recipient_count_map", fake_get_recipient_count_map)

    from app.repositories import call_recordings as call_recordings_repo
    monkeypatch.setattr(call_recordings_repo, "list_ticket_call_recordings", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_ticket_assets", AsyncMock(return_value=[]))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    await main._render_portal_ticket_detail(request, user, ticket_id=41)

    by_id = {entry["id"]: entry for entry in captured["extra"]["ticket_replies"]}
    assert by_id[101]["recipient_count"] == 1, "single-recipient reply keeps the static badge"
    assert by_id[102]["recipient_count"] == 3, "multi-recipient reply opts into the click trigger"


@pytest.mark.anyio("asyncio")
async def test_render_portal_ticket_detail_denies_unrelated_user(monkeypatch):
    request = _make_request("/tickets/41")
    user = {"id": 99, "is_super_admin": False}

    ticket = {
        "id": 41,
        "status": "open",
        "priority": "normal",
        "company_id": 22,
        "requester_id": 5,
        "assigned_user_id": None,
        "description": "",
        "created_at": datetime(2025, 1, 9, 16, 45, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 10, 9, 30, tzinfo=timezone.utc),
    }

    list_replies_mock = AsyncMock(return_value=[])

    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", list_replies_mock)
    monkeypatch.setattr(main.tickets_repo, "is_ticket_watcher", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_is_helpdesk_technician", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "_has_admin_technician_access", AsyncMock(return_value=False))

    with pytest.raises(main.HTTPException) as exc_info:
        await main._render_portal_ticket_detail(request, user, ticket_id=41)

    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
    list_replies_mock.assert_not_awaited()


@pytest.mark.anyio("asyncio")
async def test_portal_tickets_page_loads_default_view(monkeypatch):
    """Test that default view is automatically loaded when no filters are provided"""
    request = _make_request()
    request.state.active_company_id = 30
    user = {"id": 10, "company_id": 30}
    
    # Default view with status filter
    default_view = {
        "id": 1,
        "user_id": 10,
        "name": "Default",
        "filters": {
            "status": ["open", "pending"],
            "search": "urgent"
        },
        "is_default": True,
    }
    
    statuses = [
        TicketStatusDefinition(tech_status="open", tech_label="Open", public_status="Open"),
        TicketStatusDefinition(tech_status="pending", tech_label="Pending", public_status="Pending"),
        TicketStatusDefinition(tech_status="closed", tech_label="Closed", public_status="Closed"),
    ]
    
    listed_tickets = [
        {
            "id": 50,
            "subject": "Urgent issue",
            "status": "open",
            "priority": "high",
            "company_id": 30,
            "updated_at": datetime(2025, 1, 15, 10, 0, tzinfo=timezone.utc),
            "created_at": datetime(2025, 1, 14, 9, 0, tzinfo=timezone.utc),
        }
    ]
    
    monkeypatch.setattr(
        main.company_access,
        "list_accessible_companies",
        AsyncMock(return_value=[{"company_id": 30, "company_name": "Test Co"}]),
    )
    monkeypatch.setattr(main.tickets_repo, "list_tickets_for_user", AsyncMock(return_value=listed_tickets))
    monkeypatch.setattr(main.tickets_repo, "count_tickets_for_user", AsyncMock(return_value=1))
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))
    monkeypatch.setattr(
        portal_routes.ticket_views_repo,
        "get_default_view",
        AsyncMock(return_value=default_view),
    )
    
    async def fake_require_auth(request_obj, key, **kwargs):
        assert key == "menu.tickets"
        return user, None
    
    monkeypatch.setattr(main, "_require_menu_page_access", fake_require_auth)
    
    captured: dict[str, Any] = {}
    
    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")
    
    monkeypatch.setattr(main, "_render_template", fake_render_template)
    
    # Call the endpoint without any query parameters
    response = await portal_routes.portal_tickets_page(request)
    
    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    
    # Verify that the default view was loaded
    portal_routes.ticket_views_repo.get_default_view.assert_awaited_once_with(10)
    
    # Verify that filters from default view were applied
    extra = captured["extra"]
    assert extra["status_filter"] == "open,pending"
    assert extra["search_term"] == "urgent"
    assert extra["filters_active"] is True


@pytest.mark.anyio("asyncio")
async def test_portal_tickets_page_ignores_default_view_load_errors(monkeypatch):
    request = _make_request()
    request.state.active_company_id = 30
    user = {"id": 10, "company_id": 30}

    statuses = [
        TicketStatusDefinition(tech_status="open", tech_label="Open", public_status="Open"),
        TicketStatusDefinition(tech_status="closed", tech_label="Closed", public_status="Closed"),
    ]

    monkeypatch.setattr(
        main.company_access,
        "list_accessible_companies",
        AsyncMock(return_value=[{"company_id": 30, "company_name": "Test Co"}]),
    )
    monkeypatch.setattr(main.tickets_repo, "list_tickets_for_user", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "count_tickets_for_user", AsyncMock(return_value=0))
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))
    monkeypatch.setattr(
        portal_routes.ticket_views_repo,
        "get_default_view",
        AsyncMock(side_effect=RuntimeError("db unavailable")),
    )

    async def fake_require_auth(request_obj, key, **kwargs):
        assert key == "menu.tickets"
        return user, None

    monkeypatch.setattr(main, "_require_menu_page_access", fake_require_auth)

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    response = await portal_routes.portal_tickets_page(request)

    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    portal_routes.ticket_views_repo.get_default_view.assert_awaited_once_with(10)
    assert captured["template"] == "tickets/index.html"
    assert captured["extra"]["status_filter"] is None
    assert captured["extra"]["search_term"] == ""
    assert captured["extra"]["filters_active"] is False


async def _render_detail_for_company_user(monkeypatch, *, is_watcher: bool) -> dict[str, Any]:
    request = _make_request("/tickets/41")
    user = {"id": 77, "is_super_admin": False}
    ticket = {
        "id": 41,
        "subject": "Printer offline",
        "description": "",
        "status": "open",
        "priority": "normal",
        "company_id": 22,
        "requester_id": 5,
        "assigned_user_id": None,
        "created_at": datetime(2025, 1, 9, 16, 45, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 10, 9, 30, tzinfo=timezone.utc),
    }
    request.state.active_company_id = 22

    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "is_ticket_watcher", AsyncMock(return_value=is_watcher))
    monkeypatch.setattr(main, "_has_admin_technician_access", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_is_helpdesk_technician", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "_has_menu_page_access", AsyncMock(return_value=True))
    monkeypatch.setattr(main.company_access, "list_accessible_companies", AsyncMock(return_value=[{"company_id": 22}]))
    monkeypatch.setattr(main.tickets_service, "get_public_status_map", AsyncMock(return_value={"open": "Open"}))
    monkeypatch.setattr(main.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 22, "name": "Example"}))
    monkeypatch.setattr(main.user_repo, "get_user_by_id", AsyncMock(return_value=None))

    from app.repositories import call_recordings as call_recordings_repo
    monkeypatch.setattr(call_recordings_repo, "list_ticket_call_recordings", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_ticket_assets", AsyncMock(return_value=[]))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    response = await main._render_portal_ticket_detail(request, user, ticket_id=41)
    assert response.status_code == status.HTTP_200_OK
    return captured["extra"]


@pytest.mark.anyio("asyncio")
@pytest.mark.parametrize("is_watcher", [False, True])
async def test_render_portal_ticket_detail_company_user_can_reply(monkeypatch, is_watcher):
    """End users with company ticket access get the reply box (the POST allows them)."""
    extra = await _render_detail_for_company_user(monkeypatch, is_watcher=is_watcher)

    assert extra["can_reply"] is True
    assert extra["has_helpdesk_access"] is False
    assert extra["is_requester"] is False


def test_portal_ticket_detail_template_hides_technician_reply_controls_from_end_users():
    """Resolution-step flags, the status dropdown and resolution editor are technician-only."""
    template = Path("app/templates/tickets/detail.html").read_text()
    gate = "{% if has_helpdesk_access or is_super_admin %}"

    for marker in (
        'name="isResolutionStep"',
        'name="isNotResolutionStep"',
        "data-ticket-reply-status-input",
        "ticket-reply-submit__toggle",
    ):
        before = template[: template.index(marker)]
        assert before.rsplit("{% if", 1)[1].startswith(gate[len("{% if"):]), marker
        assert "{% else %}" not in before[before.rindex(gate):], marker

    resolution_card = template.index('id="resolution-steps"')
    assert "(has_helpdesk_access or is_super_admin) and ticket.status in ['resolved', 'closed']" in template[
        :resolution_card
    ].rsplit("{% if", 1)[1]


def test_portal_ticket_detail_template_omits_call_recordings() -> None:
    template = Path("app/templates/tickets/detail.html").read_text(encoding="utf-8")

    assert "call_recording" not in template
    assert "reply.transcription" not in template
