"""Find anything: one box that searches the whole portal."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.routes import portal_search as routes
from app.services import portal_search

ADMIN = {"id": 1, "is_super_admin": True}
CUSTOMER = {"id": 7, "is_super_admin": False}


def hit(kind, number, url, title="Title", **extra):
    return {"source_type": kind, "source_id": number, "url": url, "title": title, "excerpt": "Some <b>text</b>", "metadata": {}, **extra}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def world(monkeypatch):
    world = SimpleNamespace(
        everyone=AsyncMock(return_value=[{"id": 5, "ticket_number": "1005", "subject": "VPN <down>", "status": "open", "company_name": "Acme"}]),
        own=AsyncMock(return_value=[{"id": 6, "ticket_number": "1006", "subject": "My VPN", "status": "open"}]),
        meaning=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(portal_search.tickets_repo, "list_tickets", world.everyone)
    monkeypatch.setattr(portal_search.tickets_repo, "list_tickets_for_user", world.own)
    monkeypatch.setattr(portal_search.rag_retrieval, "retrieve_candidates", world.meaning)
    monkeypatch.setattr(portal_search.rag_retrieval, "is_staff", AsyncMock(side_effect=lambda user: bool(user["is_super_admin"])))
    monkeypatch.setattr(portal_search.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=True))
    monkeypatch.setattr(portal_search.modules_service, "llm_available", AsyncMock(return_value=True))
    return world


@pytest.mark.anyio
async def test_results_are_grouped_and_never_repeated(world):
    world.meaning.return_value = [
        hit("tickets", 5, "/admin/tickets/5", "VPN down"), hit("ticket_comments", 9, "/admin/tickets/5", "VPN down"),
        hit("knowledge_base", 2, "/knowledge-base/articles/vpn", "Fix the VPN"), hit("best_practices", 3, None),
    ]
    groups = await portal_search.find("vpn", ADMIN, memberships=[], active_company_id=None)
    assert [group["label"] for group in groups] == ["Tickets", "Knowledge Base"]
    assert [item["url"] for item in groups[0]["items"]] == ["/admin/tickets/5"]
    assert groups[0]["items"][0]["title"] == "#1005 VPN <down>" and groups[1]["items"][0]["detail"] == "Some text"
    assert world.meaning.await_args.kwargs["rerank"] is False


@pytest.mark.anyio
async def test_customers_only_get_their_own_tickets_and_pages_they_can_open(world):
    world.meaning.return_value = [hit("tickets", 6, "/admin/tickets/6")]
    groups = await portal_search.find("vpn", CUSTOMER, memberships=[], active_company_id=None)
    assert [item["url"] for item in groups[0]["items"]] == ["/tickets/6"]
    world.everyone.assert_not_awaited()
    assert "companies" not in world.meaning.await_args.kwargs["source_filters"]


@pytest.mark.anyio
@pytest.mark.parametrize("blocked", ["opted out", "ai off", "fails"])
async def test_word_search_still_works_without_the_index(world, monkeypatch, blocked):
    if blocked == "opted out":
        monkeypatch.setattr(portal_search.ai_consent, "is_ai_allowed_for_user", AsyncMock(return_value=False))
    elif blocked == "ai off":
        monkeypatch.setattr(portal_search.modules_service, "llm_available", AsyncMock(return_value=False))
    else:
        world.meaning.side_effect = RuntimeError("down")
    groups = await portal_search.find("vpn", ADMIN, memberships=[], active_company_id=None)
    assert groups[0]["items"][0]["url"] == "/admin/tickets/5"
    assert blocked == "fails" or not world.meaning.await_count


@pytest.mark.anyio
async def test_a_ticket_number_goes_first_but_only_for_people_who_may_open_it(world, monkeypatch):
    find = AsyncMock(return_value={"id": 44, "ticket_number": "1044", "subject": "Printer", "requester_id": 99})
    monkeypatch.setattr(portal_search.tickets_repo, "get_ticket_by_number_or_id", find)
    monkeypatch.setattr(portal_search.tickets_repo, "is_ticket_watcher", AsyncMock(return_value=False))

    async def urls(user):
        groups = await portal_search.find("#1044", user, memberships=[], active_company_id=None)
        return [item["url"] for item in groups[0]["items"]]

    assert await urls(ADMIN) == ["/admin/tickets/44", "/admin/tickets/5"]
    assert await urls(CUSTOMER) == ["/tickets/6"]
    monkeypatch.setattr(portal_search.tickets_repo, "is_ticket_watcher", AsyncMock(return_value=True))
    assert await urls(CUSTOMER) == ["/tickets/44", "/tickets/6"]


@pytest.mark.anyio
async def test_one_letter_searches_nothing(world):
    assert await portal_search.find(" v ", ADMIN, memberships=[], active_company_id=None) == []
    world.everyone.assert_not_awaited()


@pytest.mark.anyio
async def test_the_endpoint_uses_the_signed_in_person(world):
    request = SimpleNamespace(state=SimpleNamespace(available_companies=[], active_company_id=3))
    answer = await routes.quick_search(request, q="vpn", current_user=CUSTOMER)
    assert answer["groups"][0]["items"][0]["title"] == "#1006 My VPN"
    assert world.own.await_args.args[0] == 7


def test_every_page_offers_it_to_people_who_are_signed_in():
    base = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert "data-find-open" in base and 'include "partials/find_anything.html"' in base
    script = Path("app/static/js/find_anything.js").read_text(encoding="utf-8")
    assert "innerHTML" not in script and "ctrlKey" in script
