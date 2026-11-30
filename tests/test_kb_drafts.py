"""Knowledge base drafts written from resolved tickets."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import db
from app.features.knowledge_base import PACK
from app.services import kb_drafts

ROOT = Path(__file__).resolve().parents[1]
TICKET = {"id": 55, "ticket_number": "1055", "subject": "Outlook <b>keeps</b> asking", "description": "<p>Password prompt</p>",
          "company_id": 5}
REPLIES = [{"body": "<p>Cleared credential manager</p>", "is_internal": 1}, {"body": "Fixed now, thanks", "is_internal": 0}]
GOOD = json.dumps({"title": "Outlook keeps asking for a password", "summary": "Clear stored credentials.",
                   "symptoms": "Prompt <script>x</script>", "steps": ["Open Credential Manager", "Remove Office entries", ""]})


def test_route_registered():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert "/admin/tickets/{ticket_id:int}/kb-draft" in paths


def test_prompt_marks_ticket_text_untrusted():
    prompt = kb_drafts.build_draft_prompt(TICKET, REPLIES)
    assert "BEGIN_UNTRUSTED_RECORDS" in prompt and "Cleared credential manager" in prompt
    assert "<b>" not in prompt and "internal note on the ticket" in prompt and "reply-2" in prompt
    assert "passwords" in prompt.split("BEGIN_UNTRUSTED_RECORDS")[0]


def test_parse_and_render_escape_model_output():
    draft = kb_drafts.parse_draft("<think>hmm</think>```json\n" + GOOD + "\n```")
    assert draft["steps"] == ["Open Credential Manager", "Remove Office entries"]
    html = kb_drafts.article_html(draft, TICKET)
    assert "<script>" not in html and "&lt;script&gt;" not in html  # tags stripped, then escaped
    assert "<ol><li>Open Credential Manager</li>" in html and "ticket #1055" in html
    for bad in ("no json", "[1, 2]", "{broken", json.dumps({"title": "", "steps": []}),
                json.dumps({"title": "X", "steps": []})):
        with pytest.raises(kb_drafts.DraftError):
            kb_drafts.parse_draft(bad)
    slug = kb_drafts.slug_for("Outlook: keeps asking!")
    assert slug.startswith("outlook-keeps-asking-") and len(slug) == len("outlook-keeps-asking-") + 6


@pytest.mark.asyncio
async def test_draft_is_unpublished_and_remembered(monkeypatch):
    from app.repositories import tickets as tickets_repo
    from app.services import ai_consent
    from app.services import knowledge_base as kb_service

    monkeypatch.setattr(kb_drafts, "existing_draft", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(tickets_repo, "list_replies", AsyncMock(return_value=REPLIES))
    monkeypatch.setattr(kb_drafts, "_generate", AsyncMock(return_value=GOOD))
    create = AsyncMock(return_value={"id": 8, "slug": "outlook-abc123", "title": "Outlook keeps asking for a password"})
    monkeypatch.setattr(kb_service, "create_article", create)
    remember = AsyncMock()
    monkeypatch.setattr(kb_drafts, "_remember", remember)
    result = await kb_drafts.draft_from_ticket(TICKET, user_id=3)
    assert result == {"slug": "outlook-abc123", "title": "Outlook keeps asking for a password", "created": True}
    payload = create.await_args.args[0]
    assert payload["is_published"] is False and payload["permission_scope"] == "super_admin"
    assert payload["lifecycle_status"] == "draft"
    remember.assert_awaited_once_with(55, 8, 3)

    monkeypatch.setattr(kb_drafts, "existing_draft", AsyncMock(return_value={"slug": "s", "title": "t", "article_id": 8}))
    assert (await kb_drafts.draft_from_ticket(TICKET, user_id=3))["created"] is False

    monkeypatch.setattr(kb_drafts, "existing_draft", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=False))
    generate = AsyncMock()
    monkeypatch.setattr(kb_drafts, "_generate", generate)
    with pytest.raises(kb_drafts.DraftError):
        await kb_drafts.draft_from_ticket(TICKET, user_id=3)
    generate.assert_not_awaited()  # opted-out tickets never reach the model


@pytest.mark.asyncio
async def test_queries_bind_values(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "fetch_one", AsyncMock(side_effect=lambda sql, params=None: calls.append((sql, params))))
    monkeypatch.setattr(db, "execute", AsyncMock(side_effect=lambda sql, params=None: calls.append((sql, params))))
    await kb_drafts.existing_draft(1)
    await kb_drafts._remember(1, 2, 3)
    for sql, params in calls:
        assert sql.count("%s") == len(params)


def test_ticket_menu_offers_the_draft():
    source = (ROOT / "app/templates/admin/ticket_detail.html").read_text()
    assert '"/admin/tickets/" ~ ticket.id ~ "/kb-draft"' in source
    sql = (ROOT / "migrations/597_kb_ticket_drafts.sql").read_text()
    assert sql.startswith("-- phase: expand") and "UNIQUE (ticket_id)" in sql
