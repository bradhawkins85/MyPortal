from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, patch
import io
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from jinja2 import Environment
import pytest
from fastapi import status
from fastapi.responses import HTMLResponse
from starlette.requests import Request
from starlette.datastructures import FormData, UploadFile

from app import main
from app.core.local_time import register as register_local_time
from app.features.tickets import admin_routes
from app.services.tickets import TicketStatusDefinition


async def _dummy_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def _make_request(path: str = "/admin/tickets/1") -> Request:
    scope = {"type": "http", "method": "GET", "path": path, "headers": []}
    request = Request(scope, _dummy_receive)
    return request


def test_requester_phone_field_renders_mobile_and_company_on_separate_lines() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")

    assert "Mobile: {{ ticket_requester_phone_display }}" in template
    assert "Company: {{ ticket_company_phone_display }}" in template
    assert template.index("Mobile: {{ ticket_requester_phone_display }}") < template.index(
        "Company: {{ ticket_company_phone_display }}"
    )


def test_reply_form_keeps_assignment_errors_and_draft_visible() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    script = Path("app/static/js/ticket_detail.js").read_text(encoding="utf-8")

    assert 'data-ticket-reply-error' in template
    assert "{{ reply_body or '' }}" in template
    assert 'data-has-company=' in template
    assert 'data-has-requester=' in template
    assert "event.preventDefault();" in script
    assert "Set a Requester before sending a public reply." in script


def test_ai_reprocess_control_is_super_admin_only_and_handles_closed_tickets() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")

    assert "ticket.ai_summary_status or can_reprocess_ticket_ai" in template
    assert "{% if can_reprocess_ticket_ai %}" in template
    assert "{% set reprocess_tags_only = ticket_status == 'closed' %}" in template
    assert "Reprocess AI tags" in template


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio("asyncio")
async def test_render_ticket_detail_with_tactical_module_and_ai_tags(monkeypatch):
    """Test that settings.ai_tag_threshold works even when tactical module has settings dict."""
    request = _make_request("/admin/tickets/1")
    user = {"id": 1, "is_super_admin": True}

    ticket = {
        "id": 1,
        "subject": "Test ticket",
        "description": "Test description",
        "status": "open",
        "priority": "normal",
        "company_id": 1,
        "requester_id": 1,
        "assigned_user_id": 1,
        "ai_tags": ["networking", "router", "configuration"],
        "created_at": datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc),
    }

    # Mock modules including tacticalrmm with settings
    modules = [
        {
            "slug": "tacticalrmm",
            "name": "TacticalRMM",
            "enabled": True,
            "settings": {
                "base_url": "https://tactical.example.com",
                "api_key": "test-key",
            },
        }
    ]

    relevant_kb_articles = [
        {"id": 1, "title": "Router Configuration Guide"},
    ]

    class DummySanitized:
        def __init__(self, html: str):
            self.html = html
            self.text_content = html.strip()

    def fake_sanitize(value: str | None) -> DummySanitized:
        return DummySanitized(f"<p>{value or ''}</p>")

    statuses = [
        TicketStatusDefinition(tech_status="open", tech_label="Open", public_status="Open"),
    ]

    monkeypatch.setattr(main, "sanitize_rich_text", fake_sanitize)
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main.tickets_repo,
        "list_split_replies_for_original",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(main.tickets_repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.attachments_repo, "list_attachments", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_ticket_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main.user_repo,
        "get_user_by_id",
        AsyncMock(
            return_value={
                "id": 1,
                "email": "test@example.com",
                "mobile_phone": "0412 345 678",
            }
        ),
    )
    monkeypatch.setattr(
        main.company_repo,
        "get_company_by_id",
        AsyncMock(
            return_value={
                "id": 1,
                "name": "Test Company",
                "phone": "+61 2 9876 5432",
            }
        ),
    )
    monkeypatch.setattr(main.modules_service, "list_modules", AsyncMock(return_value=modules))
    monkeypatch.setattr(main.labour_types_service, "list_labour_types", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))
    monkeypatch.setattr(main.company_repo, "list_companies", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main.membership_repo,
        "list_users_with_permission",
        AsyncMock(return_value=[]),
    )
    requester_staff_options = [
        {
            "id": 2,
            "user_id": 2,
            "first_name": "Requester",
            "last_name": "Example",
            "email": "requester@example.com",
            "mobile_phone": "0412 345 678",
        }
    ]
    monkeypatch.setattr(
        main.staff_repo,
        "list_ticket_requester_options",
        AsyncMock(return_value=requester_staff_options),
    )
    monkeypatch.setattr(
        main.staff_repo,
        "list_enabled_staff_users",
        AsyncMock(
            return_value=[
                *requester_staff_options,
                {"staff_id": 7, "user_id": None, "email": "contractor@other.test"},
                {"staff_id": 8, "user_id": None, "email": "sync@example.onmicrosoft.com"},
            ]
        ),
    )
    monkeypatch.setattr(main.assets_repo, "list_company_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main.knowledge_base_repo,
        "find_relevant_articles_for_ticket",
        AsyncMock(return_value=relevant_kb_articles),
    )

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    # Use patch() for the two lazy-imported DB calls inside _render_ticket_detail
    with (
        patch(
            "app.repositories.call_recordings.list_ticket_call_recordings",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.service_status.find_relevant_services_for_ticket",
            new=AsyncMock(return_value=[]),
        ),
    ):
        response = await main._render_ticket_detail(request, user, ticket_id=1)

    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    assert captured["template"] == "admin/ticket_detail.html"

    # Verify that knowledge base search was called with the correct threshold
    main.knowledge_base_repo.find_relevant_articles_for_ticket.assert_awaited_once()
    call_args = main.knowledge_base_repo.find_relevant_articles_for_ticket.await_args
    assert call_args.kwargs["ticket_ai_tags"] == ["networking", "router", "configuration"]
    # Default ai_tag_threshold from Settings is 1
    assert call_args.kwargs["min_matching_tags"] == 1

    # Verify relevant articles were included in the response
    assert captured["extra"]["relevant_kb_articles"] == relevant_kb_articles
    # Verify tactical base URL was extracted correctly
    assert captured["extra"]["tacticalrmm_base_url"] == "https://tactical.example.com"
    assert captured["extra"]["ticket_mention_staff_options"] == [
        {"id": 2, "label": "Requester Example", "email": "requester@example.com"}
    ]
    # Requesters come from the company's domains; watchers can be anyone but .onmicrosoft.com.
    assert [option["email"] for option in captured["extra"]["ticket_requester_options"]] == ["requester@example.com"]
    assert [option["email"] for option in captured["extra"]["ticket_watcher_staff_options"]] == [
        "requester@example.com", "contractor@other.test",
    ]
    assert captured["extra"]["ticket_requester_phone_display"] == "0412 345 678"
    assert captured["extra"]["ticket_company_phone_display"] == "02 9876 5432"
    # No AI summary or AI steps on this ticket, so nothing to rate.
    assert captured["extra"]["ai_rating_ids"]["summary"] is None
    assert captured["extra"]["ai_rating_ids"]["resolution_steps"] is None


@pytest.mark.anyio("asyncio")
async def test_render_ticket_detail_includes_attachments(monkeypatch):
    """Ticket detail should include formatted attachments for the admin view."""
    request = _make_request("/admin/tickets/2")
    user = {"id": 1, "is_super_admin": True}

    ticket = {
        "id": 2,
        "subject": "Attachment ticket",
        "description": "Details",
        "status": "open",
        "priority": "normal",
        "company_id": 1,
        "requester_id": 1,
        "assigned_user_id": None,
        "created_at": datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc),
    }

    class DummySanitized:
        def __init__(self, html: str):
            self.html = html
            self.text_content = html.strip()

    def fake_sanitize(value: str | None) -> DummySanitized:
        return DummySanitized(f"<p>{value or ''}</p>")

    attachments = [
        {
            "id": 5,
            "ticket_id": 2,
            "filename": "secure.pdf",
            "original_filename": "report.pdf",
            "file_size": 2048,
            "access_level": "closed",
            "uploaded_at": datetime(2025, 1, 1, 13, 0, tzinfo=timezone.utc),
        }
    ]

    monkeypatch.setattr(main, "sanitize_rich_text", fake_sanitize)
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.attachments_repo, "list_attachments", AsyncMock(return_value=attachments))
    monkeypatch.setattr(main.tickets_repo, "list_ticket_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.user_repo, "get_user_by_id", AsyncMock(return_value={"id": 1, "email": "test@example.com"}))
    monkeypatch.setattr(main.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 1, "name": "Test Company"}))
    monkeypatch.setattr(main.modules_service, "list_modules", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.labour_types_service, "list_labour_types", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.company_repo, "list_companies", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.membership_repo, "list_users_with_permission", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.staff_repo, "list_ticket_requester_options", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.staff_repo, "list_enabled_staff_users", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.assets_repo, "list_company_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.knowledge_base_repo, "find_relevant_articles_for_ticket", AsyncMock(return_value=[]))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["template"] = template_name
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    with patch(
        "app.repositories.call_recordings.list_ticket_call_recordings",
        new=AsyncMock(return_value=[]),
    ):
        response = await main._render_ticket_detail(request, user, ticket_id=2)

    assert isinstance(response, HTMLResponse)
    assert response.status_code == status.HTTP_200_OK
    assert captured["template"] == "admin/ticket_detail.html"
    assert captured["extra"]["ticket_attachments"][0]["id"] == 5
    assert captured["extra"]["ticket_attachments"][0]["file_size"] == 2048
    assert captured["extra"]["ticket_attachments"][0]["uploaded_iso"].startswith("2025-01-01T13:00:00")


@pytest.mark.anyio("asyncio")
@pytest.mark.parametrize(
    "call_date",
    [
        datetime(2025, 1, 1, 11, 0, tzinfo=timezone.utc),
        # The call recordings repository returns naive UTC datetimes; mixing
        # them with aware reply timestamps must not break the timeline sort.
        datetime(2025, 1, 1, 11, 0),
    ],
    ids=["aware", "naive"],
)
async def test_render_ticket_detail_unifies_timeline_entries(monkeypatch, call_date):
    request = _make_request("/admin/tickets/3")
    user = {"id": 1, "is_super_admin": True, "email": "tech@example.com"}

    ticket = {
        "id": 3,
        "subject": "Timeline ticket",
        "description": "Details",
        "status": "open",
        "priority": "normal",
        "company_id": 1,
        "requester_id": 1,
        "assigned_user_id": 2,
        "created_at": datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc),
    }
    replies = [
        {
            "id": 10,
            "author_id": 2,
            "body": "Investigating",
            "is_internal": False,
            "is_billable": True,
            "minutes_spent": 15,
            "labour_type_id": None,
            "external_reference": None,
            "created_at": datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc),
        }
    ]
    recordings = [
        {
            "id": 99,
            "file_name": "call.mp3",
            "call_date": call_date,
            "duration_seconds": 90,
            "minutes_spent": 5,
            "is_billable": False,
            "labour_type_id": None,
            "transcription": "Call summary",
            "caller_number": "1000",
            "callee_number": "2000",
        }
    ]

    class DummySanitized:
        def __init__(self, html: str):
            self.html = html
            self.text_content = html.strip()

    def fake_sanitize(value: str | None) -> DummySanitized:
        return DummySanitized(f"<p>{value or ''}</p>")

    statuses = [
        TicketStatusDefinition(tech_status="open", tech_label="Open", public_status="Open"),
    ]

    monkeypatch.setattr(main, "sanitize_rich_text", fake_sanitize)
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(main.tickets_repo, "list_replies", AsyncMock(return_value=replies))
    monkeypatch.setattr(
        main.tickets_repo,
        "list_split_replies_for_original",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(main.tickets_repo, "list_watchers", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main.attachments_repo,
        "list_attachments",
        AsyncMock(
            return_value=[
                {"id": 8, "reply_id": 10, "original_filename": "b.pdf", "file_size": 3, "mime_type": "application/pdf"},
                {"id": 7, "reply_id": 10, "original_filename": "a.png", "file_size": 2, "mime_type": "image/png"},
                {"id": 6, "reply_id": None, "original_filename": "c.txt", "file_size": 1, "mime_type": "text/plain"},
            ]
        ),
    )
    monkeypatch.setattr(main.tickets_repo, "list_ticket_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_repo, "list_ticket_suggested_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main.user_repo,
        "get_user_by_id",
        AsyncMock(
            side_effect=[
                {"id": 1, "email": "requester@example.com"},
                {"id": 2, "email": "assigned@example.com", "booking_link_url": "https://cal.com/assigned"},
            ]
        ),
    )
    monkeypatch.setattr(main.company_repo, "get_company_by_id", AsyncMock(return_value={"id": 1, "name": "Test Company"}))
    monkeypatch.setattr(main.modules_service, "list_modules", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.labour_types_service, "list_labour_types", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.tickets_service, "list_status_definitions", AsyncMock(return_value=statuses))
    monkeypatch.setattr(main.company_repo, "list_companies", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.membership_repo, "list_users_with_permission", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.staff_repo, "list_ticket_requester_options", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.staff_repo, "list_enabled_staff_users", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.assets_repo, "list_company_assets", AsyncMock(return_value=[]))
    monkeypatch.setattr(main.knowledge_base_repo, "find_relevant_articles_for_ticket", AsyncMock(return_value=[]))

    captured: dict[str, Any] = {}

    async def fake_render_template(template_name, request_obj, user_obj, *, extra):
        captured["extra"] = extra
        return HTMLResponse("OK")

    monkeypatch.setattr(main, "_render_template", fake_render_template)

    with (
        patch(
            "app.repositories.call_recordings.list_ticket_call_recordings",
            new=AsyncMock(return_value=recordings),
        ),
        patch(
            "app.services.service_status.find_relevant_services_for_ticket",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.repositories.ticket_expenses.list_expenses",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.repositories.ticket_canned_responses.list_responses",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.ticket_shipment_tracking.get_watch_for_ticket",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.repositories.chat.get_room_by_ticket_id",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.slas.statuses_for_tickets",
            new=AsyncMock(return_value={3: {"state": "on_track", "label": "On track"}}),
        ),
    ):
        response = await main._render_ticket_detail(request, user, ticket_id=3)

    assert isinstance(response, HTMLResponse)
    timeline = captured["extra"]["ticket_timeline_entries"]
    assert [entry["type"] for entry in timeline] == ["call_recording", "reply"]
    assert timeline[0]["id"] == 99
    assert timeline[1]["id"] == 10
    assert [item["id"] for item in timeline[1]["attachments"]] == [7, 8]
    assert timeline[0]["call_date"] == datetime(2025, 1, 1, 11, 0, tzinfo=timezone.utc)


@pytest.mark.anyio("asyncio")
async def test_admin_reply_saves_attachments(monkeypatch):
    """Posting an admin reply should persist uploaded attachments."""

    class DummySanitized:
        def __init__(self, html: str):
            self.html = html
            self.text_content = html
            self.has_rich_content = True

    upload = UploadFile(filename="note.txt", file=io.BytesIO(b"hello"))
    form_data = FormData(
        [
            ("body", "<p>reply</p>"),
            ("attachments", upload),
        ]
    )

    class DummyRequest:
        def __init__(self) -> None:
            self.url = type("url", (), {"path": "/admin/tickets/3"})()

        async def form(self):
            return form_data

    request = DummyRequest()

    monkeypatch.setattr(
        main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None))
    )
    monkeypatch.setattr(main, "sanitize_rich_text", lambda value: DummySanitized(str(value or "")))
    monkeypatch.setattr(
        main.tickets_repo,
        "get_ticket",
        AsyncMock(return_value={"id": 3, "xero_invoice_number": None}),
    )
    monkeypatch.setattr(main.tickets_repo, "create_reply", AsyncMock(return_value=None))
    set_status_mock = AsyncMock(return_value={"id": 3, "status": "pending"})
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", set_status_mock)
    add_watcher_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(main.tickets_repo, "add_watcher", add_watcher_mock)
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_updated_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_replied_event", AsyncMock(return_value=None))

    save_mock = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(main.attachments_service, "save_uploaded_file", save_mock)

    response = await admin_routes.admin_create_ticket_reply(3, request)

    assert response.status_code == status.HTTP_303_SEE_OTHER
    assert "/admin/tickets/3" in response.headers.get("location", "")
    set_status_mock.assert_not_awaited()
    add_watcher_mock.assert_not_awaited()
    assert save_mock.await_count == 1
    called_args = save_mock.await_args.kwargs
    assert called_args["ticket_id"] == 3
    saved_file = called_args["file"]
    assert saved_file.filename == "note.txt"
    saved_file.file.seek(0)
    assert saved_file.file.read() == b"hello"


@pytest.mark.anyio("asyncio")
async def test_admin_update_ticket_details_persists_shipment_public_comments_flag(monkeypatch):
    form_data = FormData(
        [
            ("subject", "Shipment ticket"),
            ("status", "open"),
            ("priority", "normal"),
            ("shipmentTrackingUrl", "https://www.startrack.com.au/track/ABC123"),
            ("shipmentPollIntervalSeconds", "900"),
            ("shipmentPublicCommentsEnabled", "1"),
        ]
    )

    class DummyRequest:
        url = type("url", (), {"path": "/admin/tickets/12/details"})()

        async def form(self):
            return form_data

    monkeypatch.setattr(
        main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None))
    )
    monkeypatch.setattr(
        main.tickets_repo,
        "get_ticket",
        AsyncMock(
            return_value={
                "id": 12,
                "subject": "Shipment ticket",
                "priority": "normal",
                "status": "open",
                "company_id": None,
            }
        ),
    )
    monkeypatch.setattr(main.tickets_service, "validate_status_choice", AsyncMock(return_value="open"))
    monkeypatch.setattr(main.tickets_repo, "update_ticket", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_repo, "replace_ticket_assets", AsyncMock(return_value=None))
    upsert_watch_mock = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(admin_routes.shipment_watch_service, "upsert_watch", upsert_watch_mock)
    monkeypatch.setattr(main.tickets_service, "update_ticket_description", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_details_updated_event", AsyncMock(return_value=None))

    response = await admin_routes.admin_update_ticket_details(12, DummyRequest())

    assert response.status_code == status.HTTP_303_SEE_OTHER
    upsert_watch_mock.assert_awaited_once()
    assert upsert_watch_mock.await_args.kwargs["active"] is True
    assert upsert_watch_mock.await_args.kwargs["public_comments_enabled"] is True


def _details_request(fields):
    form_data = FormData(fields)

    class DummyRequest:
        url = type("url", (), {"path": "/admin/tickets/12/details"})()

        async def form(self):
            return form_data

    return DummyRequest()


def _patch_details_update(monkeypatch):
    monkeypatch.setattr(
        main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None))
    )
    monkeypatch.setattr(
        main.tickets_repo,
        "get_ticket",
        AsyncMock(return_value={"id": 12, "subject": "SMS", "priority": "normal", "status": "open", "company_id": None}),
    )
    monkeypatch.setattr(main.tickets_service, "validate_status_choice", AsyncMock(return_value="open"))
    update_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(main.tickets_repo, "update_ticket", update_mock)
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_repo, "replace_ticket_assets", AsyncMock(return_value=None))
    monkeypatch.setattr(admin_routes.shipment_watch_service, "set_watch_active", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_details_updated_event", AsyncMock(return_value=None))
    return update_mock


def _patch_stored_sms(monkeypatch, *, sms_contact, sms_enabled):
    monkeypatch.setattr(
        main.tickets_repo,
        "get_ticket",
        AsyncMock(
            return_value={
                "id": 12,
                "subject": "SMS",
                "priority": "normal",
                "status": "open",
                "company_id": None,
                "sms_contact": sms_contact,
                "sms_enabled": sms_enabled,
            }
        ),
    )


@pytest.mark.anyio("asyncio")
async def test_admin_update_ticket_details_new_sms_contact_enables_sms(monkeypatch):
    update_mock = _patch_details_update(monkeypatch)
    _patch_stored_sms(monkeypatch, sms_contact=None, sms_enabled=0)
    request = _details_request(
        [("subject", "SMS"), ("status", "open"), ("priority", "normal"), ("smsContact", "+61 400 000 000")]
    )

    response = await admin_routes.admin_update_ticket_details(12, request)

    assert response.status_code == status.HTTP_303_SEE_OTHER
    fields = update_mock.await_args.kwargs
    assert fields["sms_contact"] == "+61400000000"
    assert fields["sms_enabled"] == 1


@pytest.mark.anyio("asyncio")
async def test_admin_update_ticket_details_unchanged_contact_keeps_opt_out(monkeypatch):
    update_mock = _patch_details_update(monkeypatch)
    _patch_stored_sms(monkeypatch, sms_contact="+61400000000", sms_enabled=0)
    request = _details_request(
        [("subject", "SMS"), ("status", "open"), ("priority", "normal"), ("smsContact", "+61 400-000-000")]
    )

    await admin_routes.admin_update_ticket_details(12, request)

    fields = update_mock.await_args.kwargs
    assert fields["sms_contact"] == "+61400000000"
    assert "sms_enabled" not in fields


@pytest.mark.anyio("asyncio")
async def test_admin_update_ticket_details_ignores_legacy_sms_enabled_fields(monkeypatch):
    update_mock = _patch_details_update(monkeypatch)
    _patch_stored_sms(monkeypatch, sms_contact="+61400000000", sms_enabled=1)
    request = _details_request(
        [
            ("subject", "SMS"),
            ("status", "open"),
            ("priority", "normal"),
            ("smsContact", "+61400000000"),
            ("smsEnabledPresent", "1"),
        ]
    )

    await admin_routes.admin_update_ticket_details(12, request)

    assert "sms_enabled" not in update_mock.await_args.kwargs


@pytest.mark.anyio("asyncio")
async def test_admin_update_ticket_details_clearing_contact_leaves_sms_enabled(monkeypatch):
    update_mock = _patch_details_update(monkeypatch)
    _patch_stored_sms(monkeypatch, sms_contact="+61400000000", sms_enabled=1)
    request = _details_request(
        [("subject", "SMS"), ("status", "open"), ("priority", "normal"), ("smsContact", "")]
    )

    await admin_routes.admin_update_ticket_details(12, request)

    fields = update_mock.await_args.kwargs
    assert fields["sms_contact"] is None
    assert "sms_enabled" not in fields


@pytest.mark.anyio("asyncio")
async def test_admin_update_ticket_details_rejects_invalid_sms_contact(monkeypatch):
    update_mock = _patch_details_update(monkeypatch)
    render_mock = AsyncMock(return_value="rendered")
    monkeypatch.setattr(main, "_render_ticket_detail", render_mock)
    request = _details_request(
        [("subject", "SMS"), ("status", "open"), ("priority", "normal"), ("smsContact", "not a number")]
    )

    result = await admin_routes.admin_update_ticket_details(12, request)

    assert result == "rendered"
    assert "SMS contact" in render_mock.await_args.kwargs["error_message"]
    update_mock.assert_not_awaited()


@pytest.mark.anyio("asyncio")
async def test_admin_reply_uses_last_duplicate_reply_status(monkeypatch):
    """A selected split-button status should win over the primary default status."""

    class DummySanitized:
        html = "<p>reply</p>"
        text_content = "reply"
        has_rich_content = True

    form_data = FormData(
        [
            ("body", "<p>reply</p>"),
            ("replyStatus", "waiting_on_client"),
            ("replyStatus", "resolved"),
        ]
    )

    class DummyRequest:
        url = type("url", (), {"path": "/admin/tickets/8"})()

        async def form(self):
            return form_data

    monkeypatch.setattr(
        main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None))
    )
    monkeypatch.setattr(main, "sanitize_rich_text", lambda value: DummySanitized())
    monkeypatch.setattr(
        main.tickets_service,
        "list_status_definitions",
        AsyncMock(
            return_value=[
                TicketStatusDefinition(
                    tech_status="waiting_on_client",
                    tech_label="Waiting on client",
                    public_status="Waiting on client",
                    is_default=True,
                ),
                TicketStatusDefinition(
                    tech_status="resolved",
                    tech_label="Resolved",
                    public_status="Resolved",
                    is_default=False,
                ),
            ]
        ),
    )
    monkeypatch.setattr(main.tickets_repo, "get_ticket", AsyncMock(return_value={"id": 8, "xero_invoice_number": None}))
    monkeypatch.setattr(main.tickets_repo, "create_reply", AsyncMock(return_value={"id": 81}))
    set_status_mock = AsyncMock(return_value={"id": 8, "status": "resolved"})
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", set_status_mock)
    monkeypatch.setattr(main.tickets_repo, "add_watcher", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_updated_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_replied_event", AsyncMock(return_value=None))

    response = await admin_routes.admin_create_ticket_reply(8, DummyRequest())

    assert response.status_code == status.HTTP_303_SEE_OTHER
    assert set_status_mock.await_args.args == (8, "resolved")


@pytest.mark.anyio("asyncio")
async def test_admin_reply_without_selected_attachments_uses_plain_success_message(monkeypatch):
    """An empty file input should not be reported as a failed attachment upload."""

    class DummySanitized:
        def __init__(self, html: str):
            self.html = html
            self.text_content = html
            self.has_rich_content = True

    empty_upload = UploadFile(filename="", file=io.BytesIO(b""))
    form_data = FormData(
        [
            ("body", "<p>reply</p>"),
            ("attachments", empty_upload),
        ]
    )

    class DummyRequest:
        def __init__(self) -> None:
            self.url = type("url", (), {"path": "/admin/tickets/9"})()

        async def form(self):
            return form_data

    monkeypatch.setattr(
        main,
        "_require_helpdesk_page",
        AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None)),
    )
    monkeypatch.setattr(main, "sanitize_rich_text", lambda value: DummySanitized(str(value or "")))
    monkeypatch.setattr(
        main.tickets_repo,
        "get_ticket",
        AsyncMock(return_value={"id": 9, "xero_invoice_number": None}),
    )
    monkeypatch.setattr(main.tickets_repo, "create_reply", AsyncMock(return_value={"id": 91}))
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", AsyncMock(return_value={"id": 9, "status": "pending"}))
    monkeypatch.setattr(main.tickets_repo, "add_watcher", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_updated_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_replied_event", AsyncMock(return_value=None))

    save_mock = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(main.attachments_service, "save_uploaded_file", save_mock)

    response = await admin_routes.admin_create_ticket_reply(9, DummyRequest())

    assert response.status_code == status.HTTP_303_SEE_OTHER
    parsed = urlparse(response.headers.get("location", ""))
    message_values = [value for values in parse_qs(parsed.query).values() for value in values]
    message_values.extend(response.headers.getlist("set-cookie"))
    decoded_messages = [unquote(value) for value in message_values]
    assert any("Reply posted." in value for value in decoded_messages)
    assert not any("failed" in value.lower() for value in decoded_messages)
    save_mock.assert_not_awaited()


@pytest.mark.anyio("asyncio")
async def test_admin_reply_reports_failed_attachments(monkeypatch):
    """Failed attachment uploads should surface in the success message."""

    class DummySanitized:
        def __init__(self, html: str):
            self.html = html
            self.text_content = html
            self.has_rich_content = True

    upload = UploadFile(filename="note.txt", file=io.BytesIO(b"hello"))
    form_data = FormData(
        [
            ("body", "<p>reply</p>"),
            ("attachments", upload),
        ]
    )

    class DummyRequest:
        def __init__(self) -> None:
            self.url = type("url", (), {"path": "/admin/tickets/4"})()

        async def form(self):
            return form_data

    request = DummyRequest()

    monkeypatch.setattr(
        main, "_require_helpdesk_page", AsyncMock(return_value=({"id": 9, "is_super_admin": True}, None))
    )
    monkeypatch.setattr(main, "sanitize_rich_text", lambda value: DummySanitized(str(value or "")))
    monkeypatch.setattr(
        main.tickets_repo,
        "get_ticket",
        AsyncMock(return_value={"id": 4, "xero_invoice_number": None}),
    )
    monkeypatch.setattr(main.tickets_repo, "create_reply", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_repo, "set_ticket_status", AsyncMock(return_value={"id": 4, "status": "pending"}))
    monkeypatch.setattr(main.tickets_repo, "add_watcher", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "schedule_ticket_ai_refresh", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.tickets_service, "broadcast_ticket_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_updated_event", AsyncMock(return_value=None))
    monkeypatch.setattr(main.tickets_service, "emit_ticket_replied_event", AsyncMock(return_value=None))

    save_mock = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(main.attachments_service, "save_uploaded_file", save_mock)

    response = await admin_routes.admin_create_ticket_reply(4, request)

    assert response.status_code == status.HTTP_303_SEE_OTHER
    parsed = urlparse(response.headers.get("location", ""))
    message_values = [value for values in parse_qs(parsed.query).values() for value in values]
    message_values.extend(response.headers.getlist("set-cookie"))
    assert any("failed" in unquote(value).lower() for value in message_values)
    assert save_mock.await_count == 1


def test_ticket_reply_worklog_is_expanded_without_optional_caption() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")

    assert '<details class="ticket-reply-worklog" open>' in template
    assert "Optional worklog details" not in template
    assert "Optional working details" not in template


def test_ticket_detail_omits_action_centre() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")

    assert "Action centre" not in template
    assert "ticket-current-state" not in template


def test_external_customer_messages_are_not_labelled_as_automation() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")

    assert "reply.external_reference and not reply.author_id" not in template
    assert "reply.external_reference.startswith('shipment-watch:')" in template
    assert "reply.author_id != ticket.requester_id" in template
    assert 'data-message-kind="{{ reply_kind }}"' in template


def test_linked_asset_tactical_icon_hidden_when_module_disabled() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    script = Path("app/static/js/ticket_detail.js").read_text(encoding="utf-8")

    assert (
        "data-tactical-enabled=\"{{ 'true' if module_enabled.get('tacticalrmm', false) else 'false' }}\""
        in template
    )
    placeholder = template.index('title="Tactical RMM search is not configured"')
    branch = template.rindex("{%", 0, placeholder)
    assert template[branch:].startswith("{% elif module_enabled.get('tacticalrmm', false) %}")

    assert "const tacticalEnabled = linkedContainer.dataset.tacticalEnabled === 'true';" in script
    assert "} else if (tacticalEnabled) {" in script


def test_call_recording_entry_opens_transcription_modal_and_is_internal() -> None:
    template = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    script = Path("app/static/js/ticket_detail.js").read_text(encoding="utf-8")

    start = template.index("{% if timeline_entry.type == 'call_recording' %}")
    end = template.index("{% set reply = timeline_entry %}", start)
    entry = template[start:end]

    assert 'title="Call recordings and transcriptions are visible to staff only.">Internal</span>' in entry
    assert "data-call-transcript-open" in entry
    assert 'aria-controls="call-transcript-modal"' in entry
    assert '<script type="application/json" data-call-transcript-data>' in entry
    assert "|tojson" in entry
    assert "data-timeline-message-toggle" not in entry

    assert 'id="call-transcript-modal" role="dialog"' in template
    assert "data-call-transcript-content" in template
    assert "function initialiseCallTranscripts()" in script
    assert "initialiseCallTranscripts();" in script
    # The transcript is rendered as text nodes, never as HTML.
    body = script[script.index("function renderCallTranscriptLines"):script.index("function initialiseCallTranscripts")]
    assert "innerHTML" not in body


def test_ticket_watchers_render_as_removable_pills() -> None:
    source = Path("app/templates/admin/ticket_detail.html").read_text(encoding="utf-8")
    start = source.index('<div class="ticket-watchers" data-watchers-container>')
    end = source.index('<div class="ticket-watchers__add">', start)
    environment = Environment(autoescape=True)
    register_local_time(environment)
    template = environment.from_string(source[start:end])

    html = template.render(ticket_watchers=[
        {"user_id": 7, "email": None, "user": {"email": "staff@example.com"},
         "created_at": datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)},
        {"user_id": None, "email": "a&b@example.com", "user": None, "created_at": None},
    ])
    assert html.count('class="scf-tag ticket-watchers__pill"') == 2
    assert 'aria-label="Remove watcher staff@example.com"' in html
    assert 'data-utc-title="2026-01-02T03:04:00Z"' in html
    assert "a&amp;b@example.com" in html
    assert "data-watchers-empty hidden" in html

    empty = template.render(ticket_watchers=[])
    assert "data-watchers-empty >" in empty
    assert 'aria-label="Watchers" hidden' in empty
