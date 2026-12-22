"""Several documents are compared with the same ticket in one AI request."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import rag_relationships as rel

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def world(monkeypatch):
    """Documents, a queue and a model whose replies are set by each test."""

    documents = {1: {"id": 1, "source_type": "tickets", "source_id": "1", "company_id": 5, "title": "Printer",
                     "content": "printer offline", "content_hash": "h1", "permission_scope_json": "{}"}}
    for number in range(2, 8):
        documents[number] = {
            "id": number, "source_type": "knowledge_base", "source_id": str(number), "company_id": None,
            "title": f"Article {number}", "content": f"article text {number}", "content_hash": f"h{number}",
            "permission_scope_json": "{}",
        }
    state = SimpleNamespace(documents=documents, prompts=[], stored={}, completed=[], failed=[], current=set(),
                            reply=None, jobs=[])

    async def claim(limit):
        return [{"id": 100 + target, "source_document_id": 1, "target_document_id": target,
                 "claim_token": f"t{target}"} for target in state.jobs]

    async def trigger(slug, payload, **_kwargs):
        state.prompts.append(payload["prompt"])
        return state.reply(payload["prompt"])

    async def store(source, target, parsed, **_kwargs):
        state.stored[target] = parsed["relationship_type"]

    async def value(result):
        return result

    async def complete(queue_id, status, _token):
        state.completed.append((queue_id, status))
        return True

    async def fail(queue_id, *_args, **_kwargs):
        state.failed.append(queue_id)

    monkeypatch.setattr(rel, "_evaluator_retry_after", 0.0)
    monkeypatch.setattr(rel, "get_settings", lambda: SimpleNamespace(
        enable_background_relationships=True, rag_relationship_model="", rag_relationship_batch_size=20,
        rag_relationship_max_concurrent=1, rag_relationship_lease_seconds=300, rag_relationship_min_score=0.5,
        rag_relationship_max_context_tokens=2500, rag_relationship_max_output_tokens=1024,
        rag_relationship_pairs_per_request=3))
    monkeypatch.setattr(rel, "rag_available", lambda: True)
    monkeypatch.setattr(rel.modules_service, "get_module", lambda *a, **k: value({"enabled": True, "settings": {}}))
    monkeypatch.setattr(rel.modules_service, "trigger_module", trigger)
    repo = rel.rel_repo
    monkeypatch.setattr(repo, "matching_paused", lambda: value(False))
    monkeypatch.setattr(repo, "claim_jobs", claim)
    monkeypatch.setattr(repo, "get_document_with_content", lambda number: value(state.documents.get(number)))
    monkeypatch.setattr(repo, "get_document", lambda number: value(state.documents.get(number)))
    monkeypatch.setattr(repo, "relationship_current", lambda a, b: value(b in state.current))
    monkeypatch.setattr(repo, "heartbeat_queue_item", lambda *a: value(True))
    monkeypatch.setattr(repo, "store_relationship", store)
    monkeypatch.setattr(repo, "record_candidate_match", lambda *a: value(None))
    monkeypatch.setattr(repo, "complete_queue_item", complete)
    monkeypatch.setattr(repo, "fail_queue_item", fail)

    async def unchanged(source, target, parsed, *, min_score):
        return dict(parsed)

    monkeypatch.setattr(rel, "_learned_evaluation", unchanged)
    return state


def _ok(value):
    return {"status": "succeeded", "response": {"response": json.dumps(value)}}


def _result(document, relationship="SUPPORTING"):
    return {"document": document, "relationship": relationship, "score": 0.9, "confidence": 0.9, "reason": "r"}


async def test_documents_for_one_ticket_share_a_request(world):
    world.jobs = [2, 3, 4, 5]
    world.reply = lambda prompt: _ok(
        {"results": [_result("B1"), _result("B2", "DIRECT_MATCH"), _result("B3", "NOT_RELEVANT")]}
        if "Document B3" in prompt else _result("B"))
    assert await rel.evaluate_next_batch() == 4
    assert len(world.prompts) == 2  # three together, then the one left over
    assert world.stored == {2: "SUPPORTING", 3: "DIRECT_MATCH", 4: "NOT_RELEVANT", 5: "SUPPORTING"}
    assert all(f"article text {number}" in world.prompts[0] for number in (2, 3, 4))
    assert "RAG document relationships" in world.prompts[0]


async def test_customers_and_restricted_documents_are_never_mixed(world):
    world.jobs = [2, 3, 4, 5]
    world.documents[3]["company_id"] = 5
    world.documents[4]["permission_scope_json"] = '{"visibility": "super_admin"}'
    world.reply = lambda prompt: _ok({"results": [_result("B1"), _result("B2")]} if "Document B1" in prompt else _result("B"))
    assert await rel.evaluate_next_batch() == 4
    together = [prompt for prompt in world.prompts if "Document B1" in prompt]
    assert len(together) == 1
    assert "article text 2" in together[0] and "article text 5" in together[0]
    assert "article text 3" not in together[0] and "article text 4" not in together[0]


async def test_a_missing_or_broken_answer_is_asked_for_on_its_own(world):
    world.jobs = [2, 3, 4]
    world.reply = lambda prompt: _ok({"results": [_result("B1"), {"document": "B9"}]} if "Document B1" in prompt else _result("B"))
    assert await rel.evaluate_next_batch() == 3
    assert len(world.prompts) == 3 and set(world.stored) == {2, 3, 4}

    world.prompts.clear()
    world.reply = lambda prompt: (
        {"status": "succeeded", "response": "nonsense"} if "Document B1" in prompt else _ok(_result("B")))
    assert await rel.evaluate_next_batch() == 3
    assert len(world.prompts) == 4 and world.failed == []


async def test_finished_pairs_are_not_sent_again(world):
    world.jobs = [2, 3, 4]
    world.current = {3}
    world.reply = lambda prompt: _ok({"results": [_result("B1"), _result("B2")]})
    assert await rel.evaluate_next_batch() == 2
    assert "article text 3" not in world.prompts[0] and (103, "SKIPPED") in world.completed


async def test_the_whole_document_is_compared(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE rag_documents (id INTEGER PRIMARY KEY, is_active INTEGER);
        CREATE TABLE rag_chunks (id INTEGER PRIMARY KEY, document_id INTEGER, chunk_index INTEGER, chunk_text TEXT, is_active INTEGER);
        INSERT INTO rag_documents VALUES (1, 1);
        INSERT INTO rag_chunks (document_id, chunk_index, chunk_text, is_active) VALUES (1, 1, 'second', 1), (1, 0, 'first', 1), (1, 2, 'old', 0);
    """)

    async def fetch_all(query, params=()):
        # MySQL cuts GROUP_CONCAT off after 1,024 bytes.
        assert "GROUP_CONCAT" not in query
        return [dict(row) for row in connection.execute(query, params).fetchall()]

    async def fetch_one(query, params=()):
        return next(iter(await fetch_all(query, params)), None)

    monkeypatch.setattr(rel.rel_repo.db, "fetch_all", fetch_all)
    monkeypatch.setattr(rel.rel_repo.db, "fetch_one", fetch_one)
    document = await rel.rel_repo.get_document_with_content(1)
    assert document["content"] == "first\nsecond"
    assert await rel.rel_repo.get_document_with_content(9) is None
