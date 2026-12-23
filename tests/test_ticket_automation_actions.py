"""Test ticket automation action modules."""
import json
from typing import Any

import pytest
from unittest.mock import AsyncMock, MagicMock

from app.services import modules


@pytest.fixture
def mock_webhook_monitor(monkeypatch):
    """Mock webhook_monitor.create_manual_event to return a valid event."""
    mock_event = {
        "id": 1,
        "status": "pending",
    }
    mock_create = AsyncMock(return_value=mock_event)
    monkeypatch.setattr("app.services.webhook_monitor.create_manual_event", mock_create)
    return mock_create


@pytest.fixture
def mock_record_success(monkeypatch):
    """Mock _record_success to return a success event."""
    async def fake_record_success(event_id, *, attempt_number, response_status, response_body):
        return {
            "id": event_id,
            "status": "succeeded",
            "response_status": response_status,
            "response_body": response_body,
        }
    monkeypatch.setattr("app.services.modules._record_success", fake_record_success)


@pytest.fixture
def mock_record_failure(monkeypatch):
    """Mock _record_failure to return a failure event."""
    async def fake_record_failure(event_id, *, attempt_number, status, error_message, response_status, response_body):
        return {
            "id": event_id,
            "status": status,
            "last_error": error_message,
        }
    monkeypatch.setattr("app.services.modules._record_failure", fake_record_failure)


@pytest.mark.asyncio
async def test_invoke_update_ticket_changes_status(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that update-ticket module can change ticket status."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service
    
    # Mock ticket exists
    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "status": "open", "priority": "normal"}
    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    
    # Mock update_ticket
    async def fake_update_ticket(ticket_id, **kwargs):
        return {"id": ticket_id, **kwargs}
    monkeypatch.setattr(tickets_repo, "update_ticket", fake_update_ticket)
    
    # Mock emit_ticket_updated_event
    mock_emit = AsyncMock()
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", mock_emit)
    
    # Call the handler
    result = await modules._invoke_update_ticket(
        {},
        {"ticket_id": 1, "status": "resolved"},
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert result["ticket_id"] == 1
    assert "status" in result["updated_fields"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload", "sent"), [({"assigned_user_id": 9}, [(4, 9)]), ({"priority": "high"}, [(4, None)])])
async def test_invoke_update_ticket_announces_the_new_assignee(monkeypatch, mock_webhook_monitor, mock_record_success, payload, sent):
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    seen = []
    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 1, "status": "open", "assigned_user_id": 4}))
    monkeypatch.setattr(tickets_repo, "update_ticket", AsyncMock())
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", AsyncMock())
    monkeypatch.setattr(tickets_service, "emit_ticket_assigned_event",
                        AsyncMock(side_effect=lambda *a, **k: seen.append((k["before"], k["after"]))))
    await modules._invoke_update_ticket({}, {"ticket_id": 1, **payload}, event_future=None)
    assert seen == sent


@pytest.mark.asyncio
async def test_invoke_update_ticket_normalises_status(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Status values are normalised to slug format for consistency."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "status": "open"}

    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)

    captured_updates: dict[str, Any] = {}

    async def fake_update_ticket(ticket_id, **kwargs):
        captured_updates.update(kwargs)
        return {"id": ticket_id, **kwargs}

    monkeypatch.setattr(tickets_repo, "update_ticket", fake_update_ticket)

    mock_emit = AsyncMock()
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", mock_emit)

    result = await modules._invoke_update_ticket(
        {},
        {"ticket_id": 7, "status": "Customer Replied"},
        event_future=None,
    )

    assert result["status"] == "succeeded"
    assert captured_updates.get("status") == "customer_replied"


@pytest.mark.asyncio
async def test_invoke_update_ticket_from_context(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that update-ticket module can get ticket_id from context."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service
    
    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "status": "open"}
    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    
    async def fake_update_ticket(ticket_id, **kwargs):
        return {"id": ticket_id, **kwargs}
    monkeypatch.setattr(tickets_repo, "update_ticket", fake_update_ticket)
    
    mock_emit = AsyncMock()
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", mock_emit)
    
    # Call with ticket_id in context
    result = await modules._invoke_update_ticket(
        {},
        {"context": {"ticket": {"id": 42}}, "priority": "high"},
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert result["ticket_id"] == 42


@pytest.mark.asyncio
async def test_invoke_update_ticket_no_fields_skips(monkeypatch, mock_webhook_monitor):
    """Test that update-ticket returns skipped when no fields provided."""
    from app.repositories import tickets as tickets_repo
    
    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "status": "open"}
    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    
    result = await modules._invoke_update_ticket(
        {},
        {"ticket_id": 1},  # No update fields
        event_future=None,
    )
    
    assert result["status"] == "skipped"
    assert "No update fields" in result["reason"]


@pytest.mark.asyncio
async def test_invoke_update_ticket_supports_extended_ticket_fields(
    monkeypatch, mock_webhook_monitor, mock_record_success
):
    """User-facing ticket fields are parsed and passed to the repository."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    monkeypatch.setattr(
        tickets_repo,
        "get_ticket",
        AsyncMock(return_value={"id": 12, "external_reference": "OLD"}),
    )
    update_mock = AsyncMock(return_value={"id": 12})
    monkeypatch.setattr(tickets_repo, "update_ticket", update_mock)
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", AsyncMock())

    result = await modules._invoke_update_ticket(
        {},
        {
            "ticket_id": 12,
            "external_reference": " PO-456 ",
            "review_date": "2026-09-15",
            "category": "Shipping",
        },
        event_future=None,
    )

    assert result["status"] == "succeeded"
    update_mock.assert_awaited_once_with(
        12,
        category="Shipping",
        external_reference="PO-456",
        review_date=modules.date(2026, 9, 15),
    )


@pytest.mark.asyncio
async def test_invoke_update_ticket_supports_shipment_fields(
    monkeypatch, mock_webhook_monitor, mock_record_success
):
    """Shipment URL and polling controls update the related shipment watch."""
    from app.repositories import tickets as tickets_repo
    from app.services import ticket_shipment_tracking, tickets as tickets_service

    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 31}))
    update_mock = AsyncMock()
    monkeypatch.setattr(tickets_repo, "update_ticket", update_mock)
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", AsyncMock())
    monkeypatch.setattr(ticket_shipment_tracking, "get_watch_for_ticket", AsyncMock(return_value=None))
    upsert_mock = AsyncMock(return_value={"ticket_id": 31})
    monkeypatch.setattr(ticket_shipment_tracking, "upsert_watch", upsert_mock)

    result = await modules._invoke_update_ticket(
        {},
        {
            "ticket_id": 31,
            "shipment_tracking_url": "https://auspost.com.au/track/ABC",
            "shipment_poll_interval_seconds": "1200",
            "shipment_monitoring_enabled": "true",
            "shipment_public_comments_enabled": False,
        },
        event_future=None,
    )

    assert result["status"] == "succeeded"
    update_mock.assert_not_awaited()
    upsert_mock.assert_awaited_once_with(
        ticket_id=31,
        tracking_url="https://auspost.com.au/track/ABC",
        poll_interval_seconds=1200,
        active=True,
        public_comments_enabled=False,
    )
    assert "shipment_poll_interval_seconds" in result["updated_fields"]


@pytest.mark.asyncio
async def test_invoke_update_ticket_ignores_disabled_shipment_defaults_without_url(
    monkeypatch, mock_webhook_monitor, mock_record_success
):
    """Default false shipment toggles without a URL must not fail the update."""
    from app.repositories import tickets as tickets_repo
    from app.services import ticket_shipment_tracking, tickets as tickets_service

    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 44, "status": "new"}))
    update_mock = AsyncMock()
    monkeypatch.setattr(tickets_repo, "update_ticket", update_mock)
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", AsyncMock())
    monkeypatch.setattr(ticket_shipment_tracking, "get_watch_for_ticket", AsyncMock(return_value=None))
    upsert_mock = AsyncMock()
    monkeypatch.setattr(ticket_shipment_tracking, "upsert_watch", upsert_mock)

    result = await modules._invoke_update_ticket(
        {},
        {
            "ticket_id": "44",
            "status": "open",
            "shipment_monitoring_enabled": False,
            "shipment_public_comments_enabled": False,
        },
        event_future=None,
    )

    assert result["status"] == "succeeded"
    update_mock.assert_awaited_once_with(44, status="open")
    upsert_mock.assert_not_awaited()
    assert result["updated_fields"] == ["status"]


@pytest.mark.asyncio
async def test_invoke_update_ticket_enabling_shipment_without_url_fails(
    monkeypatch, mock_webhook_monitor, mock_record_success, mock_record_failure
):
    """Switching monitoring on with no URL or existing watch is still an error."""
    from app.repositories import tickets as tickets_repo
    from app.services import ticket_shipment_tracking, tickets as tickets_service

    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 45}))
    monkeypatch.setattr(tickets_repo, "update_ticket", AsyncMock())
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", AsyncMock())
    monkeypatch.setattr(ticket_shipment_tracking, "get_watch_for_ticket", AsyncMock(return_value=None))
    upsert_mock = AsyncMock()
    monkeypatch.setattr(ticket_shipment_tracking, "upsert_watch", upsert_mock)

    result = await modules._invoke_update_ticket(
        {},
        {"ticket_id": 45, "shipment_monitoring_enabled": True},
        event_future=None,
    )

    assert result["status"] != "succeeded"
    upsert_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_invoke_update_ticket_missing_ticket_id():
    """Test that update-ticket raises error when ticket_id is missing."""
    with pytest.raises(ValueError, match="ticket_id is required"):
        await modules._invoke_update_ticket({}, {}, event_future=None)


@pytest.mark.asyncio
async def test_smart_attachment_removal_deletes_duplicate_files(monkeypatch, tmp_path):
    """Duplicate attachment files are removed from storage and the attachment list."""
    from app.repositories import tickets as tickets_repo
    from app.repositories import ticket_attachments as attachments_repo
    from app.services import ticket_attachments as attachments_service

    attachments = [
        {
            "id": 1,
            "ticket_id": 10,
            "filename": "first.png",
            "original_filename": "logo.png",
        },
        {
            "id": 2,
            "ticket_id": 10,
            "filename": "duplicate.png",
            "original_filename": "logo-copy.png",
        },
        {
            "id": 3,
            "ticket_id": 10,
            "filename": "unique.png",
            "original_filename": "diagram.png",
        },
    ]
    (tmp_path / "first.png").write_bytes(b"same-image-bytes")
    (tmp_path / "duplicate.png").write_bytes(b"same-image-bytes")
    (tmp_path / "unique.png").write_bytes(b"different-image-bytes")

    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 10}))
    monkeypatch.setattr(
        attachments_repo, "list_attachments", AsyncMock(return_value=attachments)
    )
    monkeypatch.setattr(
        attachments_service,
        "get_attachment_file_path",
        lambda filename: tmp_path / filename,
    )
    delete_mock = AsyncMock()
    monkeypatch.setattr(attachments_service, "delete_attachment_file", delete_mock)

    result = await modules._invoke_smart_attachment_removal(
        {},
        {"context": {"ticket": {"id": 10}}},
        event_future=None,
    )

    assert result["status"] == "succeeded"
    assert result["scanned"] == 3
    assert result["unique"] == 2
    assert result["duplicates_found"] == 1
    assert result["removed"] == 1
    delete_mock.assert_awaited_once_with(attachments[1])


@pytest.mark.asyncio
async def test_smart_attachment_removal_dry_run_preserves_duplicates(monkeypatch, tmp_path):
    """Dry runs report duplicates without deleting attachment files."""
    from app.repositories import tickets as tickets_repo
    from app.repositories import ticket_attachments as attachments_repo
    from app.services import ticket_attachments as attachments_service

    attachments = [
        {"id": 1, "ticket_id": 10, "filename": "a.png", "original_filename": "a.png"},
        {"id": 2, "ticket_id": 10, "filename": "b.png", "original_filename": "b.png"},
    ]
    (tmp_path / "a.png").write_bytes(b"signature")
    (tmp_path / "b.png").write_bytes(b"signature")

    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 10}))
    monkeypatch.setattr(
        attachments_repo, "list_attachments", AsyncMock(return_value=attachments)
    )
    monkeypatch.setattr(
        attachments_service,
        "get_attachment_file_path",
        lambda filename: tmp_path / filename,
    )
    delete_mock = AsyncMock()
    monkeypatch.setattr(attachments_service, "delete_attachment_file", delete_mock)

    result = await modules._invoke_smart_attachment_removal(
        {},
        {"ticket_id": 10, "hash_algorithm": "md5", "dry_run": True},
        event_future=None,
    )

    assert result["status"] == "succeeded"
    assert result["hash_algorithm"] == "md5"
    assert result["duplicates_found"] == 1
    assert result["removed"] == 0
    delete_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_smart_attachment_removal_hashes_canonical_svg_content(
    monkeypatch, tmp_path
):
    """SVG attachments with the same XML content are matched despite formatting."""
    from app.repositories import tickets as tickets_repo
    from app.repositories import ticket_attachments as attachments_repo
    from app.services import ticket_attachments as attachments_service

    attachments = [
        {
            "id": 9965,
            "ticket_id": 25063,
            "filename": "first.svg",
            "original_filename": "qr-code (1).svg",
            "mime_type": "image/svg+xml",
        },
        {
            "id": 9967,
            "ticket_id": 25063,
            "filename": "duplicate.svg",
            "original_filename": "qr-code (1).svg",
            "mime_type": "image/svg+xml",
        },
    ]
    (tmp_path / "first.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><rect height="10" width="10"></rect></svg>',
        encoding="utf-8",
    )
    (tmp_path / "duplicate.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg">\n'
        '  <rect height="10" width="10"></rect>\n'
        "</svg>\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(tickets_repo, "get_ticket", AsyncMock(return_value={"id": 25063}))
    monkeypatch.setattr(
        attachments_repo, "list_attachments", AsyncMock(return_value=attachments)
    )
    monkeypatch.setattr(
        attachments_service,
        "get_attachment_file_path",
        lambda filename: tmp_path / filename,
    )
    delete_mock = AsyncMock()
    monkeypatch.setattr(attachments_service, "delete_attachment_file", delete_mock)

    result = await modules._invoke_smart_attachment_removal(
        {},
        {"ticket_id": 25063},
        event_future=None,
    )

    assert result["status"] == "succeeded"
    assert result["unique"] == 1
    assert result["duplicates_found"] == 1
    assert result["duplicates"][0]["hash_type"] == "svg-c14n"
    delete_mock.assert_awaited_once_with(attachments[1])


@pytest.mark.asyncio
async def test_invoke_update_ticket_description(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that update-ticket-description module changes description."""
    from app.services import tickets as tickets_service
    
    mock_update = AsyncMock(return_value={"id": 1, "description": "New description"})
    monkeypatch.setattr(tickets_service, "update_ticket_description", mock_update)
    
    result = await modules._invoke_update_ticket_description(
        {},
        {"ticket_id": 1, "description": "New description"},
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert result["description_updated"] is True


@pytest.mark.asyncio
async def test_invoke_update_ticket_description_missing_description():
    """Test that update-ticket-description raises error when description is missing."""
    with pytest.raises(ValueError, match="description is required"):
        await modules._invoke_update_ticket_description(
            {},
            {"ticket_id": 1},  # No description
            event_future=None,
        )


@pytest.mark.asyncio
async def test_invoke_reprocess_ai_summary_and_tags(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that reprocess-ai module triggers both summary and tags refresh."""
    from app.services import tickets as tickets_service
    
    mock_insights = AsyncMock()
    mock_summary = AsyncMock()
    mock_tags = AsyncMock()
    mock_resolution = AsyncMock()
    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_insights", mock_insights)
    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_summary", mock_summary)
    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_tags", mock_tags)
    monkeypatch.setattr(tickets_service, "refresh_ticket_resolution_steps", mock_resolution)
    
    result = await modules._invoke_reprocess_ai(
        {},
        {"ticket_id": 1, "refresh_summary": True, "refresh_tags": True, "refresh_resolution": True},
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert "summary" in result["processed"]
    assert "tags" in result["processed"]
    assert "resolution_steps" in result["processed"]
    # Summary and tags share one combined model call.
    mock_insights.assert_called_once_with(1, wait=True)
    mock_summary.assert_not_called()
    mock_tags.assert_not_called()
    mock_resolution.assert_called_once_with(1)


@pytest.mark.asyncio
async def test_invoke_reprocess_ai_tags_do_not_implicitly_refresh_resolution(
    monkeypatch, mock_webhook_monitor, mock_record_success
):
    """Resolution steps are rebuilt only when their dedicated flag is set."""
    from app.services import tickets as tickets_service

    mock_tags = AsyncMock()
    mock_resolution = AsyncMock()
    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_tags", mock_tags)
    monkeypatch.setattr(tickets_service, "refresh_ticket_resolution_steps", mock_resolution)

    result = await modules._invoke_reprocess_ai(
        {},
        {"ticket_id": 1, "refresh_summary": False, "refresh_tags": True},
        event_future=None,
    )

    assert result["processed"] == ["tags"]
    mock_tags.assert_awaited_once_with(1, wait=True)
    mock_resolution.assert_not_awaited()
    assert mock_webhook_monitor.await_args.kwargs["payload"]["refresh_resolution"] is False


def test_reprocess_ai_schema_exposes_resolution_flag():
    schema = modules.get_action_payload_schema("reprocess-ai")

    assert schema is not None
    field_names = {field["name"] for field in schema["fields"]}
    assert "refresh_resolution" in field_names
    assert "refresh_resolution_steps" not in field_names


@pytest.mark.asyncio
async def test_invoke_reprocess_ai_summary_only(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that reprocess-ai can refresh only summary."""
    from app.services import tickets as tickets_service
    
    mock_summary = AsyncMock()
    mock_tags = AsyncMock()
    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_summary", mock_summary)
    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_tags", mock_tags)
    
    result = await modules._invoke_reprocess_ai(
        {},
        {"ticket_id": 1, "refresh_summary": True, "refresh_tags": False, "refresh_resolution": False},
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert result["processed"] == ["summary"]
    mock_summary.assert_called_once()
    mock_tags.assert_not_called()


@pytest.mark.asyncio
async def test_invoke_reprocess_ai_no_processing_skips(monkeypatch, mock_webhook_monitor):
    """Test that reprocess-ai returns skipped when both options are false."""
    result = await modules._invoke_reprocess_ai(
        {},
        {"ticket_id": 1, "refresh_summary": False, "refresh_tags": False, "refresh_resolution": False},
        event_future=None,
    )
    
    assert result["status"] == "skipped"
    assert "No AI processing" in result["reason"]


@pytest.mark.asyncio
async def test_invoke_add_ticket_reply_public(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that add-ticket-reply creates a public reply."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service
    
    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id}
    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    
    async def fake_create_reply(**kwargs):
        return {"id": 100, **kwargs}
    monkeypatch.setattr(tickets_repo, "create_reply", fake_create_reply)
    
    mock_emit = AsyncMock()
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", mock_emit)
    
    result = await modules._invoke_add_ticket_reply(
        {},
        {
            "ticket_id": 1,
            "body": "<p>Thank you for contacting us.</p>",
            "is_internal": False,
        },
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert result["reply_id"] == 100
    assert result["is_internal"] is False


@pytest.mark.asyncio
async def test_invoke_add_ticket_reply_internal_note(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that add-ticket-reply creates an internal note."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service
    
    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id}
    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    
    async def fake_create_reply(**kwargs):
        return {"id": 101, **kwargs}
    monkeypatch.setattr(tickets_repo, "create_reply", fake_create_reply)
    
    mock_emit = AsyncMock()
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", mock_emit)
    
    result = await modules._invoke_add_ticket_reply(
        {},
        {
            "ticket_id": 1,
            "body": "Internal investigation note",
            "is_internal": True,
        },
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert result["is_internal"] is True


@pytest.mark.asyncio
async def test_invoke_add_ticket_reply_with_time_tracking(monkeypatch, mock_webhook_monitor, mock_record_success):
    """Test that add-ticket-reply can include billable time."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service
    
    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id}
    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    
    captured_kwargs = {}
    async def fake_create_reply(**kwargs):
        captured_kwargs.update(kwargs)
        return {"id": 102, **kwargs}
    monkeypatch.setattr(tickets_repo, "create_reply", fake_create_reply)
    
    mock_emit = AsyncMock()
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", mock_emit)
    
    result = await modules._invoke_add_ticket_reply(
        {},
        {
            "ticket_id": 1,
            "body": "Completed troubleshooting session",
            "is_internal": False,
            "minutes_spent": 30,
            "is_billable": True,
        },
        event_future=None,
    )
    
    assert result["status"] == "succeeded"
    assert captured_kwargs["minutes_spent"] == 30
    assert captured_kwargs["is_billable"] is True


@pytest.mark.asyncio
async def test_invoke_add_ticket_reply_missing_body():
    """Test that add-ticket-reply raises error when body is missing."""
    with pytest.raises(ValueError, match="body is required"):
        await modules._invoke_add_ticket_reply(
            {},
            {"ticket_id": 1},  # No body
            event_future=None,
        )


@pytest.mark.asyncio
async def test_invoke_add_ticket_reply_empty_body():
    """Test that add-ticket-reply raises error when body is empty."""
    with pytest.raises(ValueError, match="body is required"):
        await modules._invoke_add_ticket_reply(
            {},
            {"ticket_id": 1, "body": "   "},
            event_future=None,
        )


@pytest.mark.asyncio
async def test_invoke_update_ticket_triggers_ticket_updated_automations(
    monkeypatch, mock_webhook_monitor, mock_record_success
):
    """Status changes made by an automation must reach 'Ticket updated' automations."""
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "status": "new"}

    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_repo, "update_ticket", AsyncMock())
    mock_emit = AsyncMock()
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", mock_emit)

    await modules._invoke_update_ticket({}, {"ticket_id": 5, "status": "rename_ticket"})

    mock_emit.assert_awaited_once()
    assert mock_emit.await_args.kwargs["actor_type"] == "automation"
    assert mock_emit.await_args.kwargs.get("trigger_automations", True) is True


@pytest.mark.asyncio
async def test_invoke_reprocess_ai_ignores_updates_from_ai_refresh(
    monkeypatch, mock_webhook_monitor, mock_record_success
):
    """Stored AI results fire tickets.updated; reprocessing them would loop."""
    from app.services import tickets as tickets_service

    mock_insights = AsyncMock()
    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_insights", mock_insights)

    result = await modules._invoke_reprocess_ai(
        {},
        {
            "context": {
                "ticket": {"id": 3},
                "ticket_update": {"source": tickets_service.AI_REFRESH_UPDATE_SOURCE},
            }
        },
        event_future=None,
    )

    assert result["status"] == "skipped"
    mock_insights.assert_not_called()
    mock_webhook_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_invoke_reprocess_ai_reports_model_failure(
    monkeypatch, mock_webhook_monitor, mock_record_success, mock_record_failure
):
    """A failed model call fails the action instead of reporting success."""
    from app.services import tickets as tickets_service

    monkeypatch.setattr(
        tickets_service, "refresh_ticket_ai_insights", AsyncMock(return_value="failed")
    )

    result = await modules._invoke_reprocess_ai({}, {"ticket_id": 4}, event_future=None)

    assert result["status"] == "error"
    assert result["last_error"] == "AI model request failed"
