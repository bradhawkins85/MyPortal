"""Knowledge base drafts written from phone calls."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features.knowledge_base import PACK
from app.services import kb_drafts
from migration_schema import FakeDatabase

CALL = {"id": 12, "transcription": "Hello. The scanner says error 34. Set the time on it and it works.", "linked_ticket_id": None}
GOOD = json.dumps({"title": "Scanner shows error 34", "summary": "Set the time.", "symptoms": "Error 34", "steps": ["Set the time"]})


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def world(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr(kb_drafts, "db", database)
    monkeypatch.setattr("app.services.ai_consent.is_ai_allowed_for_call", AsyncMock(return_value=True))
    generate = AsyncMock(return_value=GOOD)
    monkeypatch.setattr(kb_drafts, "_generate", generate)

    async def create(payload, author_id=None):
        world.article = payload
        database.add("knowledge_base_articles", id=8, slug=payload["slug"], title=payload["title"])
        return {"id": 8, "slug": payload["slug"], "title": payload["title"]}

    world = SimpleNamespace(generate=generate, article=None)
    monkeypatch.setattr("app.services.knowledge_base.create_article", create)
    return world


@pytest.mark.anyio
async def test_a_call_becomes_one_unpublished_article(world):
    first = await kb_drafts.draft_from_call(CALL, user_id=3)
    assert first["created"] is True and world.article["is_published"] is False and world.article["permission_scope"] == "super_admin"
    assert "phone call" in world.article["content"] and "error 34" in world.generate.await_args.args[0]
    assert (await kb_drafts.draft_from_call(CALL, user_id=3))["created"] is False
    assert world.generate.await_count == 1


@pytest.mark.anyio
async def test_calls_without_text_or_consent_are_refused(world, monkeypatch):
    with pytest.raises(kb_drafts.DraftError, match="transcribed"):
        await kb_drafts.draft_from_call({**CALL, "transcription": " "}, user_id=3)
    monkeypatch.setattr("app.services.ai_consent.is_ai_allowed_for_call", AsyncMock(return_value=False))
    with pytest.raises(kb_drafts.DraftError):
        await kb_drafts.draft_from_call(CALL, user_id=3)
    world.generate.assert_not_awaited()


@pytest.mark.anyio
async def test_a_ticket_draft_reads_its_calls_but_not_people_who_opted_out(world, monkeypatch):
    replies = [{"id": 1, "author_id": 7, "body": "secret from Sam"}, {"id": 2, "author_id": 8, "body": "Tried a reset"}]
    monkeypatch.setattr("app.repositories.tickets.list_replies", AsyncMock(return_value=replies))
    monkeypatch.setattr("app.services.ai_consent.is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr("app.services.ai_consent.opted_out_user_ids", AsyncMock(return_value={7}))
    monkeypatch.setattr("app.repositories.call_recordings.list_ticket_call_recordings", AsyncMock(return_value=[CALL]))
    await kb_drafts.draft_from_ticket({"id": 5, "subject": "Scanner"}, user_id=3)
    prompt = world.generate.await_args.args[0]
    assert "Tried a reset" in prompt and "error 34" in prompt and "secret from Sam" not in prompt


def test_the_calls_page_offers_it():
    paths = {route.path for router in PACK.routers for route in router.routes}
    assert "/admin/call-recordings/{recording_id:int}/kb-draft" in paths
    template = open("app/templates/admin/call_recordings.html", encoding="utf-8").read()
    assert 'id="call-kb-draft-form"' in template
    script = open("app/static/js/call_recordings.js", encoding="utf-8").read()
    assert 'data-rec-action="draftArticle"' in script
