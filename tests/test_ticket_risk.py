"""The at-risk tickets queue."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import ticket_risk as risk

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
TICKET = {"id": 1, "ticket_number": "1001", "subject": "VPN down", "requester_id": 50, "priority": "high"}


def _reply(reply_id, author, hours_ago):
    return {"id": reply_id, "ticket_id": 1, "author_id": author, "body": "text", "created_at": NOW - timedelta(hours=hours_ago)}


def test_waiting_replies_reset_after_a_technician_reply():
    replies = [_reply(1, 50, 50), _reply(2, 7, 40), _reply(3, 50, 30), _reply(4, None, 26)]
    assert [r["id"] for r in risk.waiting_customer_replies(replies, TICKET)] == [3, 4]
    assert risk.waiting_customer_replies(replies + [_reply(5, 7, 1)], TICKET) == []


def test_score_combines_sla_waiting_and_mood():
    waiting = [_reply(3, 50, 30), _reply(4, 50, 26)]
    score, reasons = risk.score_ticket(TICKET, sla={"state": "breached"}, waiting=waiting, sentiment="angry", now=NOW)
    assert score == 50 + 20 + 15 + 40
    assert reasons == ["SLA breached", "2 customer replies waiting", "Waiting 1 day", "Customer sounds angry"]
    assert risk.score_ticket(TICKET, sla={"state": "on_track"}, waiting=[], sentiment=None, now=NOW) == (0, [])


@pytest.mark.anyio
async def test_build_queue_orders_worst_first_and_uses_current_mood_only(monkeypatch):
    from app.services import slas

    tickets = [dict(TICKET), {**TICKET, "id": 2, "subject": "Printer"}, {**TICKET, "id": 3, "subject": "Fine"}]
    replies = [_reply(10, 50, 3), {**_reply(20, 50, 30), "ticket_id": 2}, {**_reply(30, 7, 1), "ticket_id": 3}]
    monkeypatch.setattr(risk.risk_repo, "list_open_tickets", AsyncMock(return_value=tickets))
    monkeypatch.setattr(risk.risk_repo, "list_public_replies", AsyncMock(return_value=replies))
    monkeypatch.setattr(risk.risk_repo, "list_sentiment", AsyncMock(return_value={
        1: {"reply_id": 10, "sentiment": "frustrated", "reason": "Third time asking"},
        2: {"reply_id": 19, "sentiment": "angry", "reason": "old reply"},  # stale: a newer reply arrived
    }))
    monkeypatch.setattr(slas, "statuses_for_tickets", AsyncMock(return_value={2: {"state": "at_risk"}}))

    queue = await risk.build_queue(now=NOW)

    assert [item["id"] for item in queue] == [2, 1]
    assert queue[0]["score"] == 30 + 10 + 15 and queue[0]["sentiment"] is None and queue[0]["needs_sentiment"]
    assert queue[1]["sentiment"] == "frustrated" and queue[1]["needs_sentiment"] is False
    assert queue[1]["sentiment_reason"] == "Third time asking"


def test_parse_sentiment_only_accepts_known_moods():
    assert risk.parse_sentiment('{"sentiment": "Angry", "reason": "Shouting"}') == ("angry", "Shouting")
    with pytest.raises(ValueError):
        risk.parse_sentiment('{"sentiment": "furious", "reason": ""}')


@pytest.mark.anyio
async def test_check_sentiment_reads_latest_customer_reply_and_respects_opt_out(monkeypatch):
    from app.services import modules as modules_service

    saved, prompts = [], []

    async def trigger(slug, payload, *, background=True, on_complete=None):
        prompts.append(payload)
        return {"status": "succeeded", "response": {"response": json.dumps({"sentiment": "concerned", "reason": "Worried"})}}

    async def allowed(ticket):
        return ticket["id"] != 3

    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    monkeypatch.setattr(modules_service, "_ai_prompt_ticket_text", lambda value, limit: str(value)[:limit])
    monkeypatch.setattr(risk.tickets_repo, "get_ticket", AsyncMock(side_effect=lambda tid: {**TICKET, "id": tid}))
    monkeypatch.setattr(risk.ai_consent, "is_ai_allowed_for_ticket", allowed)
    monkeypatch.setattr(risk.risk_repo, "list_public_replies", AsyncMock(return_value=[_reply(10, 50, 1)]))
    monkeypatch.setattr(risk.risk_repo, "save_sentiment", AsyncMock(side_effect=lambda *a: saved.append(a)))

    queue = [{"id": 1, "needs_sentiment": True}, {"id": 2, "needs_sentiment": False}, {"id": 3, "needs_sentiment": True}]
    assert await risk.check_sentiment(queue) == 1
    assert saved == [(1, 10, "concerned", "Worried")]
    assert prompts[0]["usage_feature"] == "ticket_sentiment"


@pytest.mark.anyio
async def test_at_risk_page_renders(monkeypatch):
    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape
    from fastapi.responses import HTMLResponse

    from app.features.tickets import admin_routes

    environment = Environment(
        loader=ChoiceLoader([
            DictLoader({"base.html": "{% block header_actions %}{% endblock %}{% block content %}{% endblock %}"}),
            FileSystemLoader(Path(__file__).resolve().parent.parent / "app/templates"),
        ]),
        autoescape=select_autoescape(),
    )
    environment.globals["static_url"] = lambda path: path

    async def render(name, request, user, *, extra):
        return HTMLResponse(environment.get_template(name).render(**extra))

    async def require(_request):
        return {"id": 8}, None

    monkeypatch.setattr(admin_routes, "_main", lambda: SimpleNamespace(
        _require_helpdesk_page=require, _render_template=render))
    monkeypatch.setattr(risk, "build_queue", AsyncMock(return_value=[{
        **TICKET, "company_name": "Acme", "score": 85, "level": "danger", "reasons": ["SLA breached"],
        "sla": {"state": "breached"}, "waiting_since": NOW.isoformat(), "sentiment": "angry",
        "sentiment_reason": "Shouting", "needs_sentiment": False}]))

    html = (await admin_routes.admin_tickets_at_risk_page(SimpleNamespace())).body.decode()

    assert '<span class="status status--danger">85</span>' in html
    assert "#1001 VPN down" in html and "Shouting" in html
    assert 'action="/admin/tickets/at-risk/sentiment"' in html


def test_tickets_page_links_to_queue():
    assert 'href="/admin/tickets/at-risk"' in Path("app/templates/admin/tickets.html").read_text(encoding="utf-8")
