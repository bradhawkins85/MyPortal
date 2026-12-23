"""What the Agent reads for an index job, for an answer and for a ticket rescan."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import agent as agent_service
from app.services import rag_outbox

ADMIN = {"id": 1, "is_super_admin": True}
MEMBERSHIPS = [{"company_id": 3, "company_name": "Contoso", "is_admin": True}]


@pytest.fixture
def index_job(monkeypatch):
    indexed = AsyncMock(return_value=0)
    monkeypatch.setattr(agent_service.rag_index_service, "index_agent_sources", indexed)
    monkeypatch.setattr(agent_service.rag_retrieval, "retrieve_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_service.modules_service, "trigger_module", AsyncMock(return_value={"status": "skipped"}))
    monkeypatch.setattr(rag_outbox, "reconcile", AsyncMock(return_value={"queued": 9}))

    def run():
        asyncio.run(agent_service.execute_agent_query(
            "", ADMIN, memberships=MEMBERSHIPS, allow_empty_query=True, rag_index_job_id=5, cleanup_rag_index=True))
        return indexed.await_args.args[0]

    return run


def test_index_job_reads_every_asset(monkeypatch, index_job):
    assets = [{"id": number, "company_id": 3, "name": f"PC-{number}"} for number in range(1, 1501)]

    async def search(_query, *, limit, **_kwargs):
        return assets[:limit]

    monkeypatch.setattr(agent_service, "_search_asset_sources", search)
    assert len(index_job()["assets"]) == 1500


def test_index_job_leaves_tickets_and_articles_to_the_outbox(monkeypatch, index_job):
    """The job deletes entries it did not see, so it must not report a partial list."""
    monkeypatch.setattr(agent_service.tickets_repo, "list_tickets_for_user",
                        AsyncMock(return_value=[{"id": 42, "subject": "Printer"}]))
    sources = index_job()
    assert not {"tickets", "ticket_comments", "knowledge_base"} & set(sources)
    rag_outbox.reconcile.assert_awaited_once()
    agent_service.rag_retrieval.retrieve_candidates.assert_not_awaited()
    agent_service.modules_service.trigger_module.assert_not_awaited()


def test_index_job_does_not_report_an_unreadable_source_as_empty(monkeypatch, index_job):
    monkeypatch.setattr(agent_service, "_search_asset_sources", AsyncMock(side_effect=RuntimeError("database")))
    assert "assets" not in index_job()


CANDIDATE = {
    "source_type": "assets", "source_id": "7", "document_id": 70, "title": "PC-7",
    "excerpt": "[Section: Document] PC-7 Windows 11", "score": 0.9, "url": "/assets/7",
    "metadata": {"serial_number": "SER7", "operational_notes": "PRIVATE"}, "was_selected_by_rag": True,
}


def _ask(monkeypatch, candidates):
    collect = AsyncMock(return_value={"assets": [{"id": 9, "name": "Live match"}]})
    monkeypatch.setattr(agent_service, "_collect_portal_sources", collect)
    monkeypatch.setattr(agent_service.rag_retrieval, "retrieve_candidates", AsyncMock(return_value=candidates))
    monkeypatch.setattr(agent_service.modules_service, "trigger_module",
                        AsyncMock(return_value={"status": "succeeded", "response": {"response": "Fine"}}))
    result = asyncio.run(agent_service.execute_agent_query("Which PC runs Windows 11", ADMIN, memberships=MEMBERSHIPS))
    return result, collect


def test_answer_lists_its_evidence_without_searching_every_module(monkeypatch):
    result, collect = _ask(monkeypatch, [CANDIDATE])
    collect.assert_not_awaited()
    asset = result["sources"]["assets"][0]
    assert (asset["id"], asset["name"], asset["serial_number"]) == (7, "PC-7", "SER7")
    assert "PRIVATE" not in str(result["sources"])


def test_question_with_no_evidence_still_offers_plain_matches(monkeypatch):
    result, collect = _ask(monkeypatch, [])
    collect.assert_awaited_once()
    assert result["sources"]["assets"][0]["name"] == "Live match"


def test_article_evidence_links_to_its_slug_and_ticket_summary_is_the_passage():
    sources = agent_service._sources_from_candidates([
        {"source_type": "knowledge_base", "source_id": "12", "title": "VPN", "excerpt": "Steps", "metadata": {"slug": "vpn"}},
        {"source_type": "tickets", "source_id": "42", "title": "Printer", "excerpt": "Jammed",
         "metadata": {"status": "open", "summary": "written by AI for technicians"}},
    ])
    assert sources["knowledge_base"][0]["slug"] == "vpn"
    assert sources["tickets"][0]["summary"] == "Jammed"
    assert sources["tickets"][0]["status"] == "open"


def test_related_rescan_never_generates_an_answer(monkeypatch):
    from app.features.tickets import admin_routes

    monkeypatch.setattr(admin_routes, "_main", lambda: SimpleNamespace(
        _require_helpdesk_page=AsyncMock(return_value=(ADMIN, None))))
    monkeypatch.setattr(admin_routes.tickets_repo, "get_ticket",
                        AsyncMock(return_value={"id": 42, "subject": "Printer jammed", "company_id": 3}))
    monkeypatch.setattr(admin_routes.tickets_repo, "list_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(admin_routes.attachments_repo, "list_attachments", AsyncMock(return_value=[]))
    monkeypatch.setattr(admin_routes.ai_consent, "is_ai_allowed_for_ticket", AsyncMock(return_value=True))
    monkeypatch.setattr(admin_routes, "_ticket_rag_document_id", AsyncMock(return_value=None))
    monkeypatch.setattr(admin_routes, "_retrieve_related_rag_candidates", AsyncMock(return_value=[]))
    execute = AsyncMock(return_value={"sources": {}})
    matches = AsyncMock(return_value={"assets": [{"id": 7, "name": "Printer jammed often"}]})
    monkeypatch.setattr(admin_routes.agent_service, "execute_agent_query", execute)
    monkeypatch.setattr(admin_routes.agent_service, "search_portal_sources", matches, raising=False)
    response = asyncio.run(admin_routes.admin_rescan_ticket_related(42, SimpleNamespace(state=SimpleNamespace())))
    execute.assert_not_awaited()
    assert b"Printer jammed often" in response.body
    assert b'"generated_at":"' in response.body


def test_index_job_reads_all_staff_and_keeps_them_when_one_company_fails(monkeypatch, index_job):
    people = [{"id": n, "first_name": "P", "last_name": str(n)} for n in range(1, 701)]

    async def list_staff(_company_id, *, page_size=None):
        return people[:page_size]

    monkeypatch.setattr(agent_service.staff_repo, "list_staff", list_staff)
    monkeypatch.setattr(agent_service.staff_custom_fields_repo, "get_all_staff_field_values", AsyncMock(return_value={}))
    assert len(index_job()["staff"]) == 700
    monkeypatch.setattr(agent_service.staff_repo, "list_staff", AsyncMock(side_effect=RuntimeError("database")))
    assert "staff" not in index_job()


def test_best_practice_results_of_two_companies_do_not_share_an_index_entry(monkeypatch):
    monkeypatch.setattr(agent_service.m365_bp_repo, "list_results",
                        AsyncMock(return_value=[{"check_id": "mfa", "check_name": "MFA", "status": "fail"}]))
    rows = asyncio.run(agent_service._search_best_practice_sources(
        "", memberships=[], company_ids=[3, 4], is_super_admin=True))
    ids = {agent_service.rag_index_service.source_identity("best_practices", row) for row in rows}
    assert len(ids) == 2
    assert {row["check_id"] for row in rows} == {"mfa"}


def test_index_job_makes_products_findable_by_every_company_allowed_to_buy_them(monkeypatch, index_job):
    async def list_products(filters):
        assert filters.company_id is None
        return [{"id": 1, "name": "Router"}, {"id": 2, "name": "Switch"}, {"id": 3, "name": "Hidden"}]

    monkeypatch.setattr(agent_service.company_access, "list_accessible_companies", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_service.shop_repo, "list_products", list_products)
    monkeypatch.setattr(agent_service.shop_repo, "list_product_restrictions", AsyncMock(
        return_value=[{"product_id": 2, "company_id": 3}, {"product_id": 3, "company_id": 3}, {"product_id": 3, "company_id": 4}]))
    monkeypatch.setattr(agent_service, "_resolve_memberships", AsyncMock(
        return_value=[{"company_id": 3, "company_name": "A"}, {"company_id": 4, "company_name": "B"}]))
    products = {row["id"]: row for row in index_job()["products"]}
    assert set(products) == {1, 2}
    scope = agent_service.rag_index_service.document_from_source("products", products[1]).permission_scope
    assert scope["company_ids"] == []
    scope = agent_service.rag_index_service.document_from_source("products", products[2]).permission_scope
    assert scope["company_ids"] == [4]


def _jobs(monkeypatch, active=None):
    repo = agent_service.rag_index_repo
    monkeypatch.setattr(repo, "get_active_job", AsyncMock(return_value=active))
    monkeypatch.setattr(repo, "create_job", AsyncMock(return_value=8))
    monkeypatch.setattr(repo, "job_stop_requested", AsyncMock(return_value=False))
    monkeypatch.setattr(repo, "update_job", AsyncMock())
    monkeypatch.setattr(rag_outbox, "reconcile", AsyncMock(return_value={"queued": 9}))
    return repo


def test_nightly_refresh_indexes_portal_records_as_well_as_tickets(monkeypatch):
    repo = _jobs(monkeypatch)
    execute = AsyncMock(return_value={"sources": {"assets": [{}, {}]}, "queued": {"queued": 9}})
    monkeypatch.setattr(agent_service, "execute_agent_query", execute)
    result = asyncio.run(agent_service.run_scheduled_index())
    assert execute.await_args.kwargs["rag_index_job_id"] == 8
    assert result == {"job_id": 8, "status": "completed", "queued": 9}
    assert repo.update_job.await_args.kwargs["status"] == "completed"


def test_nightly_refresh_still_queues_tickets_while_another_job_runs(monkeypatch):
    repo = _jobs(monkeypatch, active={"id": 4, "status": "running"})
    result = asyncio.run(agent_service.run_scheduled_index())
    assert result == {"status": "skipped", "active_job_id": 4, "active_status": "running", "queued": 9}
    repo.create_job.assert_not_awaited()


def test_failed_index_run_is_recorded_and_reported(monkeypatch):
    repo = _jobs(monkeypatch)
    monkeypatch.setattr(agent_service, "execute_agent_query", AsyncMock(side_effect=RuntimeError("offline")))
    with pytest.raises(RuntimeError):
        asyncio.run(agent_service.run_scheduled_index())
    assert repo.update_job.await_args.kwargs["status"] == "failed"
