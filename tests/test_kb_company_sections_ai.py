"""Sections meant for one company must not reach another through the AI features."""

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

from app.services import matrix_ai_waiting_assistant as chat_assistant
from app.services import rag_index, ticket_deflection
from app.services.knowledge_base_conditionals import shared_content

ARTICLE = {
    "id": 12, "slug": "vpn", "title": "VPN", "summary": None, "is_published": True,
    "content": "<h2>All</h2>Open the client<h2>Acme</h2>ACME-ONLY gateway",
    "sections": [
        {"heading": "All", "content": 'Open the client <kb-if company="Acme">ACME-ONLY code</kb-if>', "allowed_company_ids": []},
        {"heading": "Acme", "content": "ACME-ONLY gateway", "allowed_company_ids": [3]},
    ],
}


def test_search_index_holds_only_what_every_reader_may_see():
    document = rag_index.document_from_source("knowledge_base", {**ARTICLE, "article_permission_scope": "anonymous"})
    assert "Open the client" in document.text
    assert "ACME-ONLY" not in document.text + str(document.sections) + str(document.metadata)
    assert "Acme" not in document.metadata["section_labels"]


def test_an_article_without_sections_loses_only_its_conditional_blocks():
    assert shared_content({"content": 'Hello <kb-if company="Acme">ACME-ONLY</kb-if>there'}) == "Hello there"


def test_new_ticket_suggestion_does_not_quote_another_companys_section(monkeypatch):
    article = {**ARTICLE, "sections": list(reversed(ARTICLE["sections"]))}
    monkeypatch.setattr(ticket_deflection.kb_repo, "get_article_by_id", AsyncMock(return_value=article))
    suggestion = asyncio.run(ticket_deflection._kb_suggestion({"source_id": "12"}))
    assert "Open the client" in suggestion["summary"]
    assert "ACME-ONLY" not in suggestion["summary"]


def test_chat_assistant_never_sends_restricted_sections_to_the_model(monkeypatch):
    prompts = []

    async def generate(prompt, **_kwargs):
        prompts.append(prompt)
        return '{"keywords": [], "rankings": [], "relevant": true}'

    monkeypatch.setattr(chat_assistant, "_ollama_generate", generate)
    asyncio.run(chat_assistant._rank_articles("vpn", [ARTICLE]))
    asyncio.run(chat_assistant._summarise_article(ARTICLE))
    asyncio.run(chat_assistant._article_relevant("vpn", ARTICLE))
    assert len(prompts) == 3
    assert all("Open the client" in prompt and "ACME-ONLY" not in prompt for prompt in prompts)


def _migrated(restricted):
    connection = sqlite3.connect(":memory:")
    connection.executescript("""
        CREATE TABLE rag_documents (id INTEGER, source_type TEXT);
        CREATE TABLE rag_chunks (id INTEGER, document_id INTEGER, is_active INTEGER);
        CREATE TABLE knowledge_base_articles (id INTEGER, content TEXT);
        CREATE TABLE knowledge_base_sections (id INTEGER, content TEXT);
        CREATE TABLE knowledge_base_section_companies (section_id INTEGER, company_id INTEGER);
        CREATE TABLE rag_index_outbox (source_type TEXT, action TEXT, status TEXT, attempt_count INTEGER,
            priority INTEGER, available_at TEXT);
        INSERT INTO rag_documents VALUES (1, 'knowledge_base'), (2, 'tickets');
        INSERT INTO rag_chunks VALUES (1, 1, 1), (2, 2, 1);
        INSERT INTO rag_index_outbox VALUES ('knowledge_base', 'upsert', 'completed', 1, 1000, ''),
            ('tickets', 'upsert', 'completed', 1, 1000, '');
    """)
    if restricted:
        connection.execute("INSERT INTO knowledge_base_section_companies VALUES (1, 3)")
    sql = Path("migrations/660_rag_rebuild_restricted_articles.sql").read_text()
    for _ in range(2):
        connection.executescript(sql)
    chunks = [row[0] for row in connection.execute("SELECT id FROM rag_chunks WHERE is_active = 1")]
    queued = [row[0] for row in connection.execute("SELECT source_type FROM rag_index_outbox WHERE status = 'pending'")]
    return chunks, queued


def test_migration_hides_articles_until_rebuilt_only_where_restrictions_are_used():
    assert _migrated(restricted=True) == ([2], ["knowledge_base"])
    assert _migrated(restricted=False) == ([1, 2], ["knowledge_base"])
