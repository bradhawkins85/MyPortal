"""Internal technician notes must never reach the search record customers can read."""

import asyncio
from unittest.mock import AsyncMock

from app.services import rag_index, rag_outbox, rag_permissions

TICKET = {"id": 42, "subject": "Printer offline", "description": "It broke.", "company_id": 3, "requester_id": 8}
REPLIES = [
    {"id": 1, "author_id": 8, "is_internal": 0, "body": "Still broken."},
    {"id": 2, "author_id": 1, "is_internal": 1, "body": "SECRET-NOTE customer is overdue"},
]
CUSTOMER = {"id": 8, "is_super_admin": False}
MEMBERSHIPS = [{"company_id": 3, "is_admin": True}]


def _index(monkeypatch, replies=REPLIES, ticket=TICKET):
    monkeypatch.setattr(rag_outbox.tickets_repo, "get_ticket", AsyncMock(return_value=ticket))
    monkeypatch.setattr(rag_outbox.tickets_repo, "list_replies", AsyncMock(return_value=[dict(r) for r in replies]))

    async def prepare(_source_type, item):
        return item

    monkeypatch.setattr(rag_outbox.ai_consent, "prepare_rag_source", prepare)
    documents = []

    async def index_document(document, *, source_updated_at=None, match_relationships=True):
        documents.append(document)
        return 1

    monkeypatch.setattr(rag_outbox.rag_index, "index_document", index_document)
    monkeypatch.setattr(rag_outbox.rag_repo, "deactivate_document", AsyncMock(return_value=0))
    monkeypatch.setattr(rag_outbox.rag_repo, "delete_documents_for_sources", AsyncMock(return_value=0))
    monkeypatch.setattr(rag_outbox.rag_repo, "list_source_ids", AsyncMock(return_value=[]))
    asyncio.run(rag_outbox.reindex_source("tickets", "42"))
    return documents


def test_background_indexing_keeps_internal_notes_from_customers(monkeypatch):
    documents = _index(monkeypatch)
    for document in documents:
        everything = document.text + str(document.metadata) + str(document.sections)
        if "SECRET-NOTE" in everything:
            assert not rag_permissions.can_access_candidate(
                {"permission_scope": document.permission_scope}, user=CUSTOMER, memberships=MEMBERSHIPS
            )
    ticket_document = next(d for d in documents if d.source_type == "tickets")
    assert "Still broken." in ticket_document.text
    assert "SECRET-NOTE" not in ticket_document.text + str(ticket_document.metadata)


def test_ticket_document_never_contains_an_internal_note_whoever_builds_it():
    document = rag_index.document_from_source("tickets", {**TICKET, "replies": REPLIES})
    assert "SECRET-NOTE" not in document.text + str(document.metadata) + str(document.sections)


def test_internal_notes_are_indexed_separately_for_super_admins(monkeypatch):
    documents = _index(monkeypatch)
    note = next(d for d in documents if d.source_type == "ticket_comments")
    assert note.source_id == "42:2"
    assert "SECRET-NOTE" in note.text
    assert note.permission_scope["visibility"] == "super_admin"


def test_notes_that_no_longer_exist_leave_the_index(monkeypatch):
    monkeypatch.setattr(rag_outbox.rag_repo, "list_source_ids", AsyncMock(return_value=["42:2", "42:9"]))
    removed = []

    async def delete(source_type, source_ids):
        removed.append((source_type, sorted(source_ids)))
        return len(source_ids)

    monkeypatch.setattr(rag_outbox.rag_repo, "deactivate_document", AsyncMock(return_value=1))
    monkeypatch.setattr(rag_outbox.rag_repo, "delete_documents_for_sources", delete)
    monkeypatch.setattr(rag_outbox.rag_index, "index_document", AsyncMock(return_value=1))
    ticket = {**TICKET, "replies": REPLIES}
    asyncio.run(rag_outbox._store_source("tickets", "42", ticket))
    assert removed == [("ticket_comments", ["42:9"])]

    removed.clear()
    asyncio.run(rag_outbox._store_source("tickets", "42", None))
    assert removed == [("ticket_comments", ["42:2", "42:9"])]


def test_ai_summary_written_from_internal_notes_is_not_stored_beside_the_ticket():
    document = rag_index.document_from_source(
        "tickets", {**TICKET, "ai_summary": "Overdue customer", "resolution_steps": "<p>Waive the fee</p>"}
    )
    assert "Overdue customer" not in str(document.metadata) + document.text
    assert "Waive the fee" not in str(document.metadata)


def _row(text):
    scope = '{"version": 1, "visibility": "company", "company_ids": [3], "user_ids": [], "required_any": []}'
    return {"source_type": "tickets", "source_id": "42", "company_id": 3,
            "permission_scope_json": scope, "chunk_text": text}


def test_records_indexed_before_the_fix_are_hidden_from_customers():
    from app.services import rag_retrieval

    rows = [_row("[Section: Reply 1] hello"), _row("[Section: Internal note 2 by A] SECRET-NOTE"),
            _row("[Section: Resolution steps] waive it")]

    def visible(staff):
        return [r["chunk_text"] for r in asyncio.run(rag_retrieval._authorise_rows(
            rows, user=CUSTOMER, memberships=MEMBERSHIPS, cache={}, staff=staff))]

    assert visible(False) == ["[Section: Reply 1] hello"]
    assert len(visible(True)) == 3


def _related(monkeypatch, user, *, ticket_company, target_company):
    from app.services import agent as agent_service

    scope = ('{"version": 1, "visibility": "company", "company_ids": [%d], "user_ids": [], "required_any": []}'
             % target_company)
    monkeypatch.setattr(agent_service.rag_index_repo, "get_document_by_source", AsyncMock(return_value={"id": 5}))
    monkeypatch.setattr(agent_service.rag_relationship_service, "load_evidence_for_document", AsyncMock(return_value=[{
        "source_type": "tickets", "source_id": "77", "title": "Other ticket", "target_company_id": target_company,
        "permission_scope_json": scope, "supporting_excerpt": "SECRET-NOTE quoted", "target_available": 1,
        "content": "[Section: Reply 1] visible text\n[Section: Internal note 2] SECRET-NOTE",
        "relevance_score": 0.9,
    }]))
    accessible = [42] if ticket_company == 3 else []
    return asyncio.run(agent_service._load_relationship_evidence(
        [42], accessible_ticket_ids=accessible, user=user, memberships=MEMBERSHIPS, staff=bool(user["is_super_admin"])))


def test_naming_another_companys_ticket_reveals_nothing(monkeypatch):
    assert _related(monkeypatch, CUSTOMER, ticket_company=99, target_company=3) == []


def test_related_records_of_another_company_are_withheld(monkeypatch):
    assert _related(monkeypatch, CUSTOMER, ticket_company=3, target_company=99) == []


def test_related_records_never_quote_internal_notes_to_customers(monkeypatch):
    evidence = _related(monkeypatch, CUSTOMER, ticket_company=3, target_company=3)
    assert "visible text" in evidence[0]["excerpt"]
    assert "SECRET-NOTE" not in str(evidence)
    staff = _related(monkeypatch, {"id": 1, "is_super_admin": True}, ticket_company=3, target_company=99)
    assert "SECRET-NOTE quoted" in staff[0]["excerpt"]


def test_customers_do_not_get_the_technician_ai_summary():
    from app.services import agent as agent_service

    ticket = {**TICKET, "ai_summary": "Overdue customer"}
    assert "Overdue customer" not in agent_service._explicit_ticket_excerpt(ticket, [], staff=False)
    assert "Overdue customer" in agent_service._explicit_ticket_excerpt(ticket, [], staff=True)


def _agent_sources(monkeypatch, user):
    from app.services import agent as agent_service

    ticket = {**TICKET, "status": "open", "priority": "normal", "ai_summary": "SECRET-NOTE overdue"}
    monkeypatch.setattr(agent_service.rag_retrieval, "retrieve_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_service.rag_retrieval, "is_staff", AsyncMock(return_value=user["is_super_admin"]))
    monkeypatch.setattr(agent_service.tickets_repo, "list_tickets_for_user", AsyncMock(return_value=[ticket]))
    monkeypatch.setattr(agent_service.modules_service, "trigger_module", AsyncMock(return_value={"status": "skipped"}))
    result = asyncio.run(agent_service.execute_agent_query(
        "printer trouble", user, active_company_id=3, memberships=MEMBERSHIPS, source_filters=["tickets"]))
    return result["sources"]["tickets"]


def test_agent_source_list_hides_the_technician_summary_from_customers(monkeypatch):
    tickets = _agent_sources(monkeypatch, CUSTOMER)
    assert tickets[0]["id"] == 42
    assert "SECRET-NOTE" not in str(tickets)
    assert "SECRET-NOTE" in str(_agent_sources(monkeypatch, {"id": 1, "is_super_admin": True}))
