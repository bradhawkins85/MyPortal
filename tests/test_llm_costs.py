"""What AI costs, the monthly budget and what happens when it is reached."""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import Database
from app.repositories import llm_usage as usage_repo
from app.services import llm_costs, llm_usage, notifications
from app.services import modules as modules_service

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 11, 10, 12, tzinfo=timezone.utc)
SCHEMA = [Path("migrations/664_llm_costs.sql").read_text()]
USAGE = Path("migrations/460_llm_usage_events.sql").read_text()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def database(monkeypatch):
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    adapt = Database()._adapt_sql_for_sqlite
    for _ in range(2):  # safe to run again
        connection.executescript(adapt(SCHEMA[0]))
    connection.executescript(adapt(USAGE))

    async def fetch_all(query, params=()):
        return [dict(r) for r in connection.execute(query, params).fetchall()]

    async def fetch_one(query, params=()):
        return next(iter(await fetch_all(query, params)), None)

    async def execute(query, params=()):
        connection.execute(query, params)

    async def execute_rowcount(query, params=()):
        return connection.execute(query, params).rowcount

    for name, function in (("fetch_all", fetch_all), ("fetch_one", fetch_one), ("execute", execute),
                           ("execute_rowcount", execute_rowcount)):
        monkeypatch.setattr(usage_repo.db, name, function)
    llm_costs.forget_cached_budget()
    yield connection
    llm_costs.forget_cached_budget()


async def _use(model, tokens_in, tokens_out, *, when=NOW, feature="agent", duration=1000, status="succeeded"):
    await usage_repo.record_event(
        occurred_at=when, feature=feature, provider="openai", model=model, status=status,
        input_tokens=tokens_in, output_tokens=tokens_out, tokens_estimated=False,
        duration_ms=duration, webhook_event_id=None,
    )


async def test_the_report_shows_cost_and_speed(database):
    await llm_costs.set_price("big", 2, 10, user_id=1)
    await _use("big", 1_000_000, 100_000, duration=1000)
    await _use("big", 0, 0, duration=3000)
    await _use("big", 0, 0, duration=90_000, status="failed")
    await _use("local", 500, 500, feature="ticket_ai_tags")

    report = await llm_usage.build_report(NOW.date(), NOW.date())
    models = {row["model"]: row for row in report["models"]}
    assert models["big"]["cost"] == 3.0
    assert models["big"]["average_ms"] == 2000 and models["big"]["slowest_ms"] == 3000  # answers only
    assert models["local"]["cost"] is None
    features = {row["feature"]: row for row in report["features"]}
    assert features["agent"]["cost"] == 3.0 and features["agent"]["average_ms"] == 2000
    assert features["ticket_ai_tags"]["cost"] is None
    assert report["totals"]["cost"] == 3.0
    assert report["unpriced_models"] == ["local"]


async def test_prices_can_be_changed_and_removed(database):
    await llm_costs.set_price("big", 2, 10, user_id=1)
    await llm_costs.set_price("big", 3, 15, user_id=1)
    assert await llm_costs.prices() == {"big": (3.0, 15.0)}
    await llm_costs.set_price("big", None, None, user_id=1)
    assert await llm_costs.prices() == {}
    with pytest.raises(ValueError):
        await llm_costs.set_price("big", -1, 2, user_id=1)


async def test_budget_counts_only_this_month(database):
    await llm_costs.set_price("big", 10, 0, user_id=1)
    await llm_costs.save_budget(monthly_limit=100, currency="aud", alert_percent=80, pause_background=False, user_id=1)
    await _use("big", 4_000_000, 0)
    await _use("big", 9_000_000, 0, when=datetime(2026, 10, 31, 23, 59))
    status = await llm_costs.budget_status(NOW)
    assert (status["spent"], status["percent"], status["currency"]) == (40.0, 40, "AUD")
    assert status["projected"] == pytest.approx(40 * 30 / 9.5, abs=0.01)


@pytest.mark.parametrize("values", [
    {"monthly_limit": -1}, {"currency": "dollars"}, {"alert_percent": 0}, {"alert_percent": 101},
])
async def test_budget_values_are_checked(database, values):
    good = {"monthly_limit": 100, "currency": "USD", "alert_percent": 80, "pause_background": False}
    with pytest.raises(ValueError):
        await llm_costs.save_budget(**{**good, **values}, user_id=1)


async def test_super_admins_hear_once_at_each_level(database, monkeypatch):
    sent = []

    async def notify(**kwargs):
        sent.append((kwargs["user_id"], kwargs["metadata"]["percent"]))

    monkeypatch.setattr(notifications, "emit_notification", notify)
    monkeypatch.setattr(llm_costs, "_super_admin_ids", AsyncMock(return_value=[1, 2]))
    await llm_costs.set_price("big", 10, 0, user_id=1)
    await llm_costs.save_budget(monthly_limit=100, currency="USD", alert_percent=80, pause_background=False, user_id=1)

    await _use("big", 7_000_000, 0)
    await llm_costs.check_budget(NOW)
    assert sent == []
    await _use("big", 1_500_000, 0)
    await llm_costs.check_budget(NOW)
    await llm_costs.check_budget(NOW)
    assert sent == [(1, 85), (2, 85)]
    await _use("big", 2_000_000, 0)
    await llm_costs.check_budget(NOW)
    assert sent[2:] == [(1, 105), (2, 105)]
    # A new month starts again.
    december = datetime(2026, 12, 2, tzinfo=timezone.utc)
    await _use("big", 9_000_000, 0, when=december)
    await llm_costs.check_budget(december)
    assert sent[4:] == [(1, 90), (2, 90)]


async def test_background_work_waits_when_the_budget_is_used_up(database, monkeypatch):
    monkeypatch.setattr(llm_costs, "_now", lambda: NOW)
    await llm_costs.set_price("big", 10, 0, user_id=1)
    await _use("big", 11_000_000, 0)
    await llm_costs.save_budget(monthly_limit=100, currency="USD", alert_percent=80, pause_background=False, user_id=1)
    assert not await llm_costs.background_paused()
    await llm_costs.save_budget(monthly_limit=100, currency="USD", alert_percent=80, pause_background=True, user_id=1)
    assert await llm_costs.background_paused()

    sent = []

    async def send(settings, payload, **_kwargs):
        sent.append(payload)
        return {"status": "succeeded", "response": "ok"}

    monkeypatch.setattr(modules_service, "_send_ai_request", send)
    result = await modules_service._invoke_ollama({"model": "big"}, {"prompt": "hi"})
    assert result["status"] == "skipped" and "budget" in result["reason"] and sent == []
    # People still get their answers.
    result = await modules_service._invoke_ollama({"model": "big"}, {"prompt": "hi", "interactive": True})
    assert result["status"] == "succeeded" and len(sent) == 1


async def test_a_database_fault_never_stops_ai(monkeypatch):
    llm_costs.forget_cached_budget()

    async def broken(*_args):
        raise RuntimeError("no database")

    monkeypatch.setattr(llm_costs.repo.db, "fetch_one", broken)
    assert not await llm_costs.background_paused()
    llm_costs.forget_cached_budget()


@pytest.fixture
def page(database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse
    from fastapi.testclient import TestClient
    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

    import app.main as main_module
    from app.services import llm_routing

    async def admin(_request):
        return {"id": 1, "is_super_admin": True}, None

    async def ai_settings():
        return {"provider": "ollama", "model": "big"}

    async def overrides():
        return {}

    environment = Environment(
        loader=ChoiceLoader([
            DictLoader({"base.html": "{% block header_title %}{% endblock %}{% block content %}{% endblock %}"}),
            FileSystemLoader("app/templates"),
        ]),
        autoescape=select_autoescape(),
    )

    async def render(name, request, user, *, extra):
        return HTMLResponse(environment.get_template(name).render(**extra))

    monkeypatch.setattr(main_module, "_require_super_admin_page", admin)
    monkeypatch.setattr(main_module, "_render_template", render)
    monkeypatch.setattr(main_module.audit_service, "record", AsyncMock())
    monkeypatch.setattr(modules_service, "ollama_runtime_settings", ai_settings)
    monkeypatch.setattr(llm_routing.tiers_repo, "list_overrides", overrides)
    monkeypatch.setattr(llm_costs, "_now", lambda: NOW)
    llm_routing.invalidate_cache()
    app = FastAPI()
    app.add_api_route("/admin/llm-usage", main_module.admin_llm_usage_page)
    app.add_api_route("/admin/llm-usage/costs", main_module.admin_llm_usage_set_costs, methods=["POST"])
    yield TestClient(app), main_module
    llm_routing.invalidate_cache()


async def test_the_page_saves_and_shows_prices_and_budget(page, database):
    client, main_module = page
    await _use("big", 1_000_000, 0)
    await _use("local", 10, 0)
    body = client.get("/admin/llm-usage?start=2026-11-10&end=2026-11-10").text
    assert "No budget set" in body and 'value="local"' in body
    assert 'id="llmu-costs-modal"' in body and "hidden" in body.split('id="llmu-costs-modal"')[1][:200]

    response = client.post("/admin/llm-usage/costs", follow_redirects=False, data={
        "monthly_limit": "10", "currency": "aud", "alert_percent": "75", "pause_background": "1",
        "price_model": ["big", "local", ""], "price_input": ["4", "", ""], "price_output": ["20", "", ""],
        "return_query": "start=2026-11-10&end=2026-11-10",
    })
    assert response.status_code in (302, 303)
    assert response.headers["location"].startswith("/admin/llm-usage?start=2026-11-10&end=2026-11-10#llmu-costs-heading")
    assert await llm_costs.prices() == {"big": (4.0, 20.0)}
    assert (await llm_costs.budget())["pause_background"] is True
    assert main_module.audit_service.record.await_args.kwargs["action"] == "llm_usage.costs.update"

    body = client.get("/admin/llm-usage?start=2026-11-10&end=2026-11-10").text
    assert "4.00 AUD of 10.00 AUD" in body and "40%" in body
    assert "1.0 s" in body


async def test_a_wrong_price_saves_nothing(page):
    client, _ = page
    response = client.post("/admin/llm-usage/costs", follow_redirects=False, data={
        "monthly_limit": "10", "currency": "AUD", "alert_percent": "75",
        "price_model": ["ok", "big"], "price_input": ["1", "lots"], "price_output": ["1", "2"],
    })
    assert response.status_code in (302, 303)
    assert await llm_costs.prices() == {}
    assert (await llm_costs.budget())["monthly_limit"] is None
