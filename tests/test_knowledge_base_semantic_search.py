"""Knowledge base search finds articles by meaning as well as by words."""

import json
from unittest.mock import AsyncMock

import pytest

from app.core.config import get_settings
from app.services import knowledge_base as kb
from app.services import rag_index, rag_retrieval

pytestmark = pytest.mark.anyio


def _article(number, title, content, **extra):
    return {"id": number, "slug": f"article-{number}", "title": title, "summary": "", "content": content, "sections": [],
            "is_published": True, "permission_scope": "anonymous", "ai_tags": [], **extra}


ARTICLES = [
    _article(1, "Wireless keeps dropping", "Forget the network and join it again."),
    _article(2, "Printer jam", "Open tray two. Printer printer printer."),
    _article(3, "Hidden wireless fix", "Secret", permission_scope="super_admin"),
]
VECTORS = {1: [1.0, 0.0], 2: [0.0, 1.0], 3: [1.0, 0.0]}


@pytest.fixture
def search(monkeypatch):
    settings = get_settings().model_copy(update={"rag_embedding_provider": "ollama", "rag_embedding_model": "m"})
    for module in (rag_index, rag_retrieval, rag_index.rag_embedding_identity, kb):
        monkeypatch.setattr(module, "get_settings", lambda: settings, raising=False)
    rag_retrieval.clear_passage_cache()
    rows = [{"chunk_id": a["id"], "document_id": a["id"], "source_type": "knowledge_base", "source_id": str(a["id"]),
             "title": a["title"], "chunk_text": a["content"], "embedding_json": json.dumps(VECTORS[a["id"]])} for a in ARTICLES]
    monkeypatch.setattr(kb.kb_repo, "list_articles", AsyncMock(return_value=ARTICLES))
    monkeypatch.setattr(kb.ai_learning, "lessons_or_empty", AsyncMock(return_value={}))
    monkeypatch.setattr(kb.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=True))
    monkeypatch.setattr(rag_retrieval.rag_repo, "list_active_chunks", AsyncMock(return_value=rows))
    monkeypatch.setattr(rag_retrieval.synonyms_repo, "list_groups", AsyncMock(return_value=[]))
    embed = AsyncMock(return_value=[1.0, 0.0])
    monkeypatch.setattr(rag_retrieval, "embed_query", embed)

    async def run(query="wi-fi disconnects", user_id=5, **kwargs):
        context = kb.ArticleAccessContext(user=None, user_id=user_id, is_super_admin=False, memberships={})
        result = await kb.search_articles(query, context, use_ollama=False, **kwargs)
        return [item["id"] for item in result["results"]]

    run.embed = embed
    return run


async def test_article_is_found_by_meaning_without_shared_words(search):
    assert await search() == [1]


async def test_word_matches_and_meaning_matches_are_combined(search):
    assert set(await search("printer")) == {1, 2}


async def test_visitors_without_an_account_use_word_matching_only(search):
    assert await search(user_id=None) == []
    search.embed.assert_not_awaited()


async def test_background_searches_can_ask_for_meaning(search):
    assert await search(user_id=None, semantic=True) == [1]


async def test_people_who_opted_out_of_ai_use_word_matching_only(search, monkeypatch):
    monkeypatch.setattr(kb.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=False))
    assert await search() == []
    search.embed.assert_not_awaited()


async def test_failed_embedding_server_still_returns_word_matches(search):
    search.embed.side_effect = RuntimeError("down")
    assert await search("printer") == [2]
