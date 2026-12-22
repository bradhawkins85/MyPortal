from typing import Any

import pytest

from app.services import tickets as tickets_service
from app.services import tagging as tagging_service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _stub_emit_ticket_updates(monkeypatch):
    async def fake_emit_event(*args, **kwargs):
        return None

    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", fake_emit_event)


@pytest.mark.anyio
async def test_refresh_ticket_ai_tags_updates_tags(monkeypatch):
    updates: list[dict[str, Any]] = []

    async def fake_get_ticket(ticket_id):
        return {
            "id": ticket_id,
            "subject": "Printer issue in main office",
            "description": "The printer on level 2 shows a paper jam error after toner replacement.",
            "status": "open",
            "priority": "high",
            "category": "Hardware",
            "module_slug": "support",
            "requester_id": 7,
            "assigned_user_id": None,
        }

    async def fake_list_replies(ticket_id, include_internal=True):
        return [
            {
                "ticket_id": ticket_id,
                "author_id": 12,
                "body": "Technician removed jammed paper and reloaded tray.",
                "is_internal": False,
                "created_at": None,
            }
        ]

    async def fake_get_user(user_id):
        return {"id": user_id, "email": f"user{user_id}@example.test"}

    async def fake_trigger(slug, payload, *, background=True, on_complete=None):
        assert slug == "ollama"
        assert "Printer issue" in payload.get("prompt", "")
        result = {
            "status": "succeeded",
            "model": "llama3",
            "response": '{"tags": ["Printer", "Paper Jam"]}',
        }
        if on_complete:
            await on_complete(result)
        return result

    async def fake_update(ticket_id, **fields):
        updates.append(fields)

    async def fake_get_excluded_tags():
        return set()

    monkeypatch.setattr(tickets_service.tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_service.tickets_repo, "list_replies", fake_list_replies)
    monkeypatch.setattr(tickets_service.tickets_repo, "update_ticket", fake_update)
    monkeypatch.setattr(tickets_service.user_repo, "get_user_by_id", fake_get_user)
    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", fake_trigger)
    monkeypatch.setattr("app.services.tickets.get_all_excluded_tags", fake_get_excluded_tags)

    await tickets_service.refresh_ticket_ai_tags(5)

    assert len(updates) >= 2
    assert updates[0]["ai_tags_status"] == "queued"
    final_update = updates[-1]
    assert final_update["ai_tags_status"] == "succeeded"
    assert final_update["ai_tags_model"] == "llama3"
    assert final_update["ai_tags_updated_at"] is not None
    assert isinstance(final_update["ai_tags"], list)
    assert final_update["ai_tags"] == ["printer", "paper-jam"]
    assert "printer" in final_update["ai_tags"]
    assert "paper-jam" in final_update["ai_tags"]


@pytest.mark.anyio
async def test_refresh_ticket_ai_tags_handles_missing_module(monkeypatch):
    updates: list[dict[str, Any]] = []

    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "subject": "Issue", "description": "", "status": "open", "priority": "normal"}

    async def fake_list_replies(*args, **kwargs):
        return []

    async def fake_get_user(_):
        return None

    async def fake_update(ticket_id, **fields):
        updates.append(fields)

    async def fake_trigger(slug, payload, *, background=True, on_complete=None):
        raise ValueError("module not configured")

    monkeypatch.setattr(tickets_service.tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_service.tickets_repo, "list_replies", fake_list_replies)
    monkeypatch.setattr(tickets_service.tickets_repo, "update_ticket", fake_update)
    monkeypatch.setattr(tickets_service.user_repo, "get_user_by_id", fake_get_user)
    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", fake_trigger)

    await tickets_service.refresh_ticket_ai_tags(9)

    assert updates
    assert updates[-1]["ai_tags_status"] == "skipped"
    # The previous tags are kept, not blanked.
    assert "ai_tags" not in updates[-1]
    assert "ai_tags_model" not in updates[-1]


@pytest.mark.anyio
async def test_refresh_ticket_ai_tags_handles_errors(monkeypatch):
    updates: list[dict[str, Any]] = []

    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "subject": "Issue", "description": "", "status": "open", "priority": "normal"}

    async def fake_list_replies(*args, **kwargs):
        return []

    async def fake_get_user(_):
        return None

    async def fake_update(ticket_id, **fields):
        updates.append(fields)

    async def fake_trigger(slug, payload, *, background=True, on_complete=None):
        raise RuntimeError("network error")

    monkeypatch.setattr(tickets_service.tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_service.tickets_repo, "list_replies", fake_list_replies)
    monkeypatch.setattr(tickets_service.tickets_repo, "update_ticket", fake_update)
    monkeypatch.setattr(tickets_service.user_repo, "get_user_by_id", fake_get_user)
    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", fake_trigger)

    await tickets_service.refresh_ticket_ai_tags(11)

    assert updates
    assert updates[-1]["ai_tags_status"] == "error"
    # The previous tags are kept, not blanked.
    assert "ai_tags" not in updates[-1]
    assert "ai_tags_model" not in updates[-1]


def test_render_tags_prompt_ignores_signatures_and_reply_markers():
    ticket = {
        "id": 9,
        "subject": "Laptop encryption issue",
        "description": (
            "Encryption agent offline for host.\n"
            "Kind regards,\nSecurity Team\n"
            "This email and any attachments are confidential."
        ),
        "status": "open",
        "priority": "normal",
        "category": "Security",
        "module_slug": "helpdesk",
    }
    replies = [
        {
            "ticket_id": 9,
            "author_id": 3,
            "body": (
                "Agent reinstall scheduled.\n"
                "--- Reply ABOVE THIS LINE to add a comment ---\n"
                "Confidential communication."
            ),
            "is_internal": False,
            "created_at": None,
        }
    ]

    prompt = tickets_service._render_tags_prompt(ticket, replies, {})

    assert "Agent reinstall scheduled." in prompt
    assert "Encryption agent offline for host." in prompt
    assert "Reply ABOVE THIS LINE" not in prompt
    assert "confidential" not in prompt.lower()


def test_render_tags_prompt_discards_content_below_latest_reply_marker():
    ticket = {
        "id": 10,
        "subject": "Server disk space alert",
        "description": "Disk space critically low on server-12.",
        "status": "open",
        "priority": "urgent",
        "category": "Infrastructure",
        "module_slug": "operations",
    }
    replies = [
        {
            "ticket_id": 10,
            "author_id": 8,
            "body": (
                "Latest cleanup scheduled for tonight.\n"
                "--- Reply ABOVE THIS LINE to add a comment ---\n"
                "Archive rotation queued.\n"
                "> --- Reply ABOVE THIS LINE to add a comment ---\n"
                "> Historical note retained only in thread."
            ),
            "is_internal": False,
            "created_at": None,
        }
    ]

    prompt = tickets_service._render_tags_prompt(ticket, replies, {})

    assert "Latest cleanup scheduled for tonight." in prompt
    assert "Archive rotation queued." not in prompt
    assert "Historical note retained only in thread." not in prompt
    assert "Reply ABOVE THIS LINE" not in prompt


def test_external_reference_not_in_prompt():
    """Verify that external_reference values are not included in AI tag prompts."""
    ticket = {
        "id": 11,
        "subject": "Email delivery issue",
        "description": "Cannot send emails from Outlook",
        "status": "open",
        "priority": "normal",
        "category": "Email",
        "module_slug": "imap",
        "external_reference": "<message-id-12345@mail.example.com>",
    }
    replies = []

    prompt = tickets_service._render_tags_prompt(ticket, replies, {})

    # External reference should not appear in the prompt
    assert "message-id-12345" not in prompt
    assert "mail.example.com" not in prompt
    assert "<message-id-12345@mail.example.com>" not in prompt
    # But subject and description should be there
    assert "Email delivery issue" in prompt
    assert "Cannot send emails from Outlook" in prompt


@pytest.mark.anyio
async def test_external_reference_not_generated_as_tag(monkeypatch):
    """Verify that external_reference values cannot become AI tags."""
    updates: list[dict[str, Any]] = []

    async def fake_get_ticket(ticket_id):
        return {
            "id": ticket_id,
            "subject": "IMAP sync error",
            "description": "Email synchronization failing",
            "status": "open",
            "priority": "normal",
            "category": "Email",
            "module_slug": "imap",
            "external_reference": "<abc-xyz-123@example.com>",
        }

    async def fake_list_replies(ticket_id, include_internal=True):
        return [
            {
                "ticket_id": ticket_id,
                "author_id": 5,
                "body": "Investigating the issue with message ID abc-xyz-123",
                "is_internal": False,
                "created_at": None,
                "external_reference": "<reply-456@example.com>",
            }
        ]

    async def fake_get_user(user_id):
        return {"id": user_id, "email": f"user{user_id}@test.com"}

    async def fake_trigger(slug, payload, *, background=True, on_complete=None):
        # Simulate AI returning tags that include parts of the external reference
        result = {
            "status": "succeeded",
            "model": "llama3",
            "response": '{"tags": ["email", "imap", "sync", "abc-xyz-123", "example-com", "reply-456"]}',
        }
        if on_complete:
            await on_complete(result)
        return result

    async def fake_update(ticket_id, **fields):
        updates.append(fields)

    async def fake_get_excluded_tags():
        return set()

    monkeypatch.setattr(tickets_service.tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_service.tickets_repo, "list_replies", fake_list_replies)
    monkeypatch.setattr(tickets_service.tickets_repo, "update_ticket", fake_update)
    monkeypatch.setattr(tickets_service.user_repo, "get_user_by_id", fake_get_user)
    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", fake_trigger)
    monkeypatch.setattr("app.services.tickets.get_all_excluded_tags", fake_get_excluded_tags)

    await tickets_service.refresh_ticket_ai_tags(12)

    final_update = updates[-1]
    assert final_update["ai_tags_status"] == "succeeded"
    tags = final_update["ai_tags"]
    
    # Valid tags should be present
    assert "email" in tags
    assert "imap" in tags
    assert "sync" in tags
    
    # External reference values should NOT be in tags
    assert "abc-xyz-123" not in tags
    assert "example-com" not in tags
    assert "reply-456" not in tags


def test_render_tags_prompt_uses_customer_replies_only(monkeypatch):
    ticket = {
        "id": 13,
        "subject": "Email access issue",
        "description": "Customer cannot access mailbox.",
        "status": "open",
        "priority": "normal",
        "category": "Email",
        "module_slug": "helpdesk",
        "requester_id": 7,
    }
    replies = [
        {
            "ticket_id": 13,
            "author_id": 7,
            "body": "I get an MFA prompt loop when opening Outlook.",
            "is_internal": False,
            "created_at": None,
        },
        {
            "ticket_id": 13,
            "author_id": 3,
            "body": "Technician reset conditional access and cleared sessions.",
            "is_internal": False,
            "created_at": None,
        },
        {
            "ticket_id": 13,
            "author_id": None,
            "sender_matrix_id": "@supportbot:example.test",
            "body": "Thanks — your request has been received. A technician will be assigned shortly.",
            "is_internal": False,
            "created_at": None,
        },
        {
            "ticket_id": 13,
            "author_id": 3,
            "body": "Internal diagnostic note about Azure logs.",
            "is_internal": True,
            "created_at": None,
        },
    ]

    class Settings:
        matrix_bot_user_id = "@supportbot:example.test"

    monkeypatch.setattr(tickets_service, "get_settings", lambda: Settings())

    prompt = tickets_service._render_tags_prompt(ticket, replies, {})

    assert "Customer conversation highlights" in prompt
    assert "MFA prompt loop" in prompt
    assert "conditional access" not in prompt
    assert "request has been received" not in prompt
    assert "Internal diagnostic" not in prompt
