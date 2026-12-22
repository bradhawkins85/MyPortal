"""Query embedding, caching, reranking and follow-up questions in AI search."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import get_settings
from app.services import agent as agent_service
from app.services import rag_index, rag_retrieval

ADMIN = {"id": 1, "is_super_admin": True}


@pytest.fixture
def settings(monkeypatch):
    """Real settings with overrides, as every search module sees them."""

    def apply(**values):
        changed = get_settings().model_copy(update=values)
        for module in (rag_index, rag_retrieval, rag_index.rag_embedding_identity):
            monkeypatch.setattr(module, "get_settings", lambda: changed)
        return changed

    rag_index.clear_query_cache()
    return apply


class _Server:
    """Stands in for the HTTP client used to reach a model server."""

    def __init__(self, reply):
        self.reply, self.requests = reply, []

    def __call__(self, *_args, **_kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def post(self, url, *, json=None, headers=None):
        self.requests.append((url, json, headers))
        body = self.reply(url, json)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body, status_code=200)


def _vectors(_url, payload):
    texts = payload["input"] if isinstance(payload["input"], list) else [payload["input"]]
    return {"embeddings": [[1.0] + [0.0] * 14 + [len(text) / 100] for text in texts]}


def _embedding_server(monkeypatch, settings, **values):
    server = _Server(_vectors)
    monkeypatch.setattr(rag_index, "monitored_client", server)
    monkeypatch.setattr(rag_index.llm_usage, "record_usage", AsyncMock())
    settings(rag_embedding_provider="ollama", rag_embedding_model="nomic-embed-text", rag_embedding_dimensions=16, **values)
    return server


def _retrieve(monkeypatch, rows, query):
    async def chunks(*, embedding_model, source_types, limit):
        return rows if source_types == ["tickets"] else []

    monkeypatch.setattr(rag_retrieval.rag_repo, "list_active_chunks", chunks)
    monkeypatch.setattr(rag_retrieval, "can_access_current_candidate", AsyncMock(return_value=True))
    return asyncio.run(rag_retrieval.retrieve_candidates(
        query, ADMIN, memberships=[{"company_id": 7}], source_filters=["tickets"], min_score=0.0))


def _row(number, text):
    return {"chunk_id": number, "document_id": number, "source_type": "tickets", "source_id": str(number), "company_id": 7,
            "title": f"Ticket {number}", "chunk_text": text, "embedding_json": json.dumps([1.0] + [0.0] * 14 + [number / 10]),
            "metadata_json": "{}", "permission_scope_json": "{}"}


def test_embedding_model_receives_the_question_as_it_was_asked(monkeypatch, settings):
    server = _embedding_server(monkeypatch, settings, rag_embedding_query_prefix="search_query: ")
    _retrieve(monkeypatch, [_row(1, "printer")], "Why won't the printer in reception turn on?")
    assert server.requests[0][1]["input"] == "search_query: Why won't the printer in reception turn on?"


def test_word_matching_still_uses_the_expanded_terms(monkeypatch, settings):
    settings(rag_embedding_provider="lexical")
    assert rag_retrieval._embedding_query(rag_retrieval._profile_query("replace cmos")) == rag_retrieval._profile_query("replace cmos").expanded


def test_the_same_question_is_embedded_once(monkeypatch, settings):
    server = _embedding_server(monkeypatch, settings)
    for _ in range(3):
        _retrieve(monkeypatch, [_row(1, "printer")], "printer jam")
    assert len(server.requests) == 1


def _index(monkeypatch, known=None):
    monkeypatch.setattr(rag_index.rag_repo, "get_document_by_source", AsyncMock(return_value=None))
    monkeypatch.setattr(rag_index.rag_repo, "upsert_document", AsyncMock(return_value=5))
    stored = AsyncMock()
    monkeypatch.setattr(rag_index.rag_repo, "replace_chunks", stored)
    monkeypatch.setattr(rag_index.rag_relationships, "on_document_indexed", AsyncMock())
    sections = [(f"Reply {n}", f"message number {n}") for n in range(40)]
    asyncio.run(rag_index.index_document(rag_index.RagDocument(
        "tickets", "42", "Printer", "text", None, 7, {}, {}, sections)))
    return stored.await_args.args[1]


def test_indexing_embeds_passages_in_batches(monkeypatch, settings):
    server = _embedding_server(monkeypatch, settings, rag_embedding_document_prefix="search_document: ")
    chunks = _index(monkeypatch)
    assert len(chunks) == 40
    assert len(server.requests) == 3
    assert server.requests[0][1]["input"][0] == "search_document: [Section: Reply 0] message number 0"
    assert chunks[39]["chunk_text"] == "[Section: Reply 39] message number 39"


def test_a_rejected_batch_is_retried_passage_by_passage(monkeypatch, settings):
    server = _embedding_server(monkeypatch, settings)

    def reply(url, payload):
        if isinstance(payload["input"], list):
            raise ValueError("batches unsupported")
        return _vectors(url, payload)

    server.reply = reply
    assert len(_index(monkeypatch)) == 40


def test_document_prefix_makes_a_new_index_but_no_prefix_keeps_the_old_one(settings):
    def index_name(**values):
        settings(**values)
        return rag_index.embedding_model()

    plain = index_name()
    assert plain == index_name(rag_embedding_query_prefix="query: ")
    assert plain != index_name(rag_embedding_document_prefix="passage: ")


def test_repeated_searches_do_not_parse_every_passage_again(monkeypatch, settings):
    settings(rag_embedding_provider="lexical", rag_embedding_dimensions=16)
    rag_retrieval.clear_passage_cache()
    seen = []
    real = rag_retrieval.tokenise
    monkeypatch.setattr(rag_retrieval, "tokenise", lambda text: seen.append(text) or real(text))
    rows = [_row(n, f"printer jam {n}") for n in range(1, 30)]
    first = _retrieve(monkeypatch, rows, "printer jam")
    cost = len(seen)
    second = _retrieve(monkeypatch, rows, "printer jam")
    assert len(seen) - cost <= cost - 29
    assert [c["score"] for c in first] == [c["score"] for c in second]
    changed = [_row(1, "scanner toner")] + rows[1:]
    assert "scanner toner" in str(_retrieve(monkeypatch, changed, "scanner toner"))


def _rerank(monkeypatch, settings, reply, **values):
    server = _Server(reply)
    monkeypatch.setattr(rag_retrieval, "monitored_client", server)
    usage = AsyncMock()
    monkeypatch.setattr(rag_retrieval.llm_usage, "record_usage", usage)
    settings(rag_rerank_enabled=True, rag_rerank_model="bge-reranker", **values)
    items = [{"title": "A", "excerpt": "a"}, {"title": "B", "excerpt": "b"}]
    return asyncio.run(rag_retrieval._rerank("question", items)), server, usage


def test_dedicated_reranker_orders_passages_and_records_usage(monkeypatch, settings):
    result, server, usage = _rerank(
        monkeypatch, settings, lambda *_: {"results": [{"index": 1, "relevance_score": 3.1}, {"index": 0, "relevance_score": -2}]},
        rag_rerank_provider="rerank", rag_rerank_base_url="http://rank:9000/", rag_rerank_api_key="key")
    assert [item["title"] for item in result] == ["B", "A"]
    url, body, headers = server.requests[0]
    assert url == "http://rank:9000/v1/rerank"
    assert body == {"model": "bge-reranker", "query": "question", "documents": ["A\na", "B\nb"], "top_n": 2}
    assert headers["Authorization"] == "Bearer key"
    assert usage.await_args.kwargs["feature"] == "rag_rerank"
    assert usage.await_args.kwargs["status"] == "succeeded"


def test_unusable_reranker_answer_keeps_the_original_order(monkeypatch, settings):
    result, _server, usage = _rerank(monkeypatch, settings, lambda *_: {"results": "?"}, rag_rerank_provider="rerank")
    assert [item["title"] for item in result] == ["A", "B"]
    assert usage.await_args.kwargs["status"] == "failed"


def test_search_log_never_contains_the_question(monkeypatch, settings):
    settings(rag_embedding_provider="lexical", rag_embedding_dimensions=16)
    logged = []
    monkeypatch.setattr(rag_retrieval, "log_info", lambda message, **meta: logged.append((message, meta)))
    _retrieve(monkeypatch, [_row(1, "x")], "Reset password for Jane Citizen jane@example.com")
    assert logged
    assert "Jane" not in str(logged) and "jane@example.com" not in str(logged)


TURNS = [
    {"role": "user", "content": "How do I set up the VPN on a Mac?"},
    {"role": "agent", "content": "Install the client, then import the profile."},
]


def _follow_up(monkeypatch, query, turns=TURNS, text="How do I set up the VPN on Windows?"):
    invoke = AsyncMock(return_value={"text": text, "status": "succeeded" if text else "error"})
    monkeypatch.setattr(agent_service, "_invoke_agent_llm", invoke)
    return asyncio.run(agent_service.standalone_question(query, turns)), invoke


def test_follow_up_is_rewritten_to_stand_on_its_own(monkeypatch):
    question, invoke = _follow_up(monkeypatch, "And on Windows?")
    assert question == "How do I set up the VPN on Windows?"
    assert "Install the client" in invoke.await_args.args[1]


def test_first_question_is_never_rewritten(monkeypatch):
    question, invoke = _follow_up(monkeypatch, "And on Windows?", turns=[])
    assert question == "And on Windows?"
    invoke.assert_not_awaited()


def test_follow_up_falls_back_to_the_previous_question(monkeypatch):
    for bad in (None, "", "x" * 2000):
        question, _ = _follow_up(monkeypatch, "And on Windows?", text=bad)
        assert question == "How do I set up the VPN on a Mac? And on Windows?"


def test_reply_to_a_clarifying_question_keeps_the_original_words(monkeypatch):
    turns = [{"role": "user", "content": "printer"}, {"role": "agent", "content": "Which one?", "payload": {"needs_clarification": True}}]
    question, invoke = _follow_up(monkeypatch, "reception", turns=turns)
    assert question == "printer reception"
    invoke.assert_not_awaited()


def test_ticket_number_the_model_changes_is_not_trusted(monkeypatch):
    question, _ = _follow_up(monkeypatch, "What about #4312?", text="What is the status of ticket #9999?")
    assert "#4312" in question and "9999" not in question
