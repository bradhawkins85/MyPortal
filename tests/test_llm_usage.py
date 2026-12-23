"""Tests for LLM usage tracking and the Administration > LLM Usage page."""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

import app.main as main_module
from app.core.config import Settings
from app.core.database import Database, db
from app.repositories import llm_usage as usage_repo
from app.services import llm_usage
from app.services import modules
from app.services import webhook_monitor as webhook_monitor_service

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "460_llm_usage_events.sql"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_extract_token_usage_reads_ollama_and_openai_payloads():
    assert llm_usage.extract_token_usage({"prompt_eval_count": 12, "eval_count": 30}) == (12, 30)
    assert llm_usage.extract_token_usage(
        {"usage": {"prompt_tokens": 5, "completion_tokens": 7}}
    ) == (5, 7)
    assert llm_usage.extract_token_usage(
        {"usage": {"input_tokens": 3, "output_tokens": 4}}
    ) == (3, 4)
    assert llm_usage.extract_token_usage({"usage": None}) is None
    assert llm_usage.extract_token_usage({"response": "hi"}) is None
    assert llm_usage.extract_token_usage("not json") is None


def test_feature_for_trigger_uses_caller_stack_and_module_slug():
    # Simulate trigger_module("ollama", ...) being called from
    # app.services.tickets.refresh_ticket_ai_summary.
    namespace = {"__name__": "app.services.tickets", "llm_usage": llm_usage}
    exec(
        "def refresh_ticket_ai_summary():\n"
        "    return llm_usage.feature_for_trigger('ollama', {'prompt': 'x'})\n",
        namespace,
    )
    assert namespace["refresh_ticket_ai_summary"]() == "ticket_ai_summary"

    assert llm_usage.feature_for_trigger("ai-rename-ticket", {}) == "ai_rename_ticket"
    assert llm_usage.feature_for_trigger("ollama", {"usage_feature": "custom"}) == "custom"
    assert llm_usage.feature_for_trigger("smtp", {}) is None
    assert llm_usage.feature_for_trigger("ollama", {}) == llm_usage.DIRECT_LLM_FEATURE


def test_current_feature_prefers_context_variable():
    assert llm_usage.current_feature() == llm_usage.DIRECT_LLM_FEATURE
    token = llm_usage.set_current_feature("agent")
    try:
        assert llm_usage.current_feature() == "agent"
    finally:
        llm_usage.reset_current_feature(token)
    assert llm_usage.current_feature() == llm_usage.DIRECT_LLM_FEATURE


def test_resolve_date_range_defaults_and_swaps():
    today = date(2026, 10, 6)
    assert llm_usage.resolve_date_range(None, None, today=today) == (date(2026, 9, 30), today)
    assert llm_usage.resolve_date_range("2026-10-05", "2026-10-01", today=today) == (
        date(2026, 10, 1),
        date(2026, 10, 5),
    )
    assert llm_usage.resolve_date_range("bad", "2026-10-03", today=today) == (
        date(2026, 9, 27),
        date(2026, 10, 3),
    )


def test_build_report_calculates_token_share_and_lists_unused_functions(monkeypatch):
    async def fake_summarise(start, end):
        return {
            "requests": 4, "input_tokens": 600, "output_tokens": 400,
            "failed_requests": 1, "estimated_requests": 0,
        }

    async def fake_by_feature(start, end):
        return [
            {"feature": "agent", "requests": 3, "input_tokens": 500, "output_tokens": 250,
             "models": ["llama3", "qwen"],
             "failed_requests": 0, "last_used_at": "2026-10-02 09:30:00"},
            {"feature": "legacy_caller", "requests": 1, "input_tokens": 100, "output_tokens": 150,
             "failed_requests": 1, "last_used_at": datetime(2026, 10, 1, 8, 0)},
        ]

    async def fake_by_model(start, end):
        return [{"provider": "ollama", "model": "llama3", "requests": 4,
                 "input_tokens": 600, "output_tokens": 400}]

    async def fake_by_day(start, end):
        return [{"day": "2026-10-02", "requests": 3, "input_tokens": 500, "output_tokens": 250}]

    monkeypatch.setattr(usage_repo, "summarise", fake_summarise)
    monkeypatch.setattr(usage_repo, "usage_by_feature", fake_by_feature)
    monkeypatch.setattr(usage_repo, "usage_by_model", fake_by_model)
    monkeypatch.setattr(usage_repo, "usage_by_day", fake_by_day)

    from app.services import llm_costs

    async def no_prices():
        return {}

    monkeypatch.setattr(llm_costs, "prices", no_prices)
    report = asyncio.run(llm_usage.build_report(date(2026, 10, 1), date(2026, 10, 3)))

    assert report["totals"]["total_tokens"] == 1000
    features = {row["feature"]: row for row in report["features"]}
    assert features["agent"]["share"] == 75.0
    assert features["agent"]["models"] == ["llama3", "qwen"]
    assert features["agent"]["label"] == "Sophia (search)"
    assert features["agent"]["last_used_at"] == "2026-10-02T09:30:00Z"
    assert features["legacy_caller"]["share"] == 25.0
    assert features["legacy_caller"]["last_used_at"] == "2026-10-01T08:00:00Z"
    assert features["legacy_caller"]["failed_webhooks_url"] == (
        "/admin/webhooks?llm_feature=legacy_caller&llm_start=2026-10-01&llm_end=2026-10-03"
    )
    assert features["agent"]["failed_webhooks_url"] is None
    # Every known LLM function is listed even with no usage in the range.
    assert set(llm_usage.FEATURES_BY_KEY) <= set(features)
    assert features["ticket_ai_summary"]["requests"] == 0
    assert features["ticket_ai_summary"]["models"] == []
    assert features["ticket_ai_summary"]["share"] == 0.0
    assert report["features"][0]["feature"] == "agent"
    assert report["models"][0]["share"] == 100.0
    assert [day["day"] for day in report["days"]] == ["2026-10-01", "2026-10-02", "2026-10-03"]
    assert report["days"][1]["input_tokens"] == 500
    assert report["days"][0]["requests"] == 0


@pytest.mark.parametrize(("module", "function", "expected"), [
    ("app.services.rmm_script_summary", "generate_summary", "rmm_script_summaries"),
    ("app.features.reporting.handlers", "_request_ai_query", "reporting_ai_query"),
    ("app.services.future_ai", "draft_reply", "app.services.future_ai.draft_reply"),
    ("app.services.modules", "_invoke_future_ai", "app.services.modules._invoke_future_ai"),
])
def test_new_and_detached_callers_keep_their_function(module, function, expected):
    namespace = {"__name__": module, "llm_usage": llm_usage}
    exec(
        f"def {function}():\n"
        "    return llm_usage.feature_for_trigger('ollama', {'usage_feature': 'other'})\n",
        namespace,
    )
    assert namespace[function]() == expected


def test_nested_background_worker_retains_enclosing_feature():
    namespace = {
        "__name__": "app.services.rag_relationships",
        "asyncio": asyncio, "llm_usage": llm_usage,
    }
    exec(
        "async def evaluate_next_batch():\n"
        "    async def _one():\n"
        "        return llm_usage.feature_for_trigger('ollama', {})\n"
        "    return await asyncio.create_task(_one())\n",
        namespace,
    )
    assert asyncio.run(namespace["evaluate_next_batch"]()) == "rag_relationships"


def test_record_usage_resolves_legacy_feature_instead_of_writing_other(monkeypatch):
    recorded = _capture_usage(monkeypatch)
    namespace = {"__name__": "app.services.future_ai", "llm_usage": llm_usage}
    exec(
        "async def draft_reply():\n"
        "    await llm_usage.record_usage(feature='other', provider='ollama', "
        "model='qwen', status='succeeded', usage=(10, 5))\n",
        namespace,
    )
    asyncio.run(namespace["draft_reply"]())
    assert recorded[0]["feature"] == "app.services.future_ai.draft_reply"


def test_report_keeps_historical_missing_callers_out_of_function_list(monkeypatch):
    async def totals(*args):
        return {"requests": 2, "input_tokens": 100, "output_tokens": 20,
                "failed_requests": 1, "estimated_requests": 0}

    async def features(*args):
        return [{"feature": "other", "requests": 2, "input_tokens": 100,
                 "output_tokens": 20, "failed_requests": 1, "last_used_at": None}]

    async def empty(*args):
        return []

    monkeypatch.setattr(usage_repo, "summarise", totals)
    monkeypatch.setattr(usage_repo, "usage_by_feature", features)
    monkeypatch.setattr(usage_repo, "usage_by_model", empty)
    monkeypatch.setattr(usage_repo, "usage_by_day", empty)
    from app.services import llm_costs

    async def no_prices():
        return {}

    monkeypatch.setattr(llm_costs, "prices", no_prices)
    report = asyncio.run(llm_usage.build_report(date(2026, 10, 1), date(2026, 10, 2)))
    assert all(row["feature"] != "other" and row["label"] != "Other" for row in report["features"])
    assert report["unattributed"]["total_tokens"] == report["totals"]["total_tokens"] == 120
    assert report["unattributed"]["failed_requests"] == 1


class _FakeResponse:
    def __init__(self, payload):
        self.status_code = 200
        self.text = json.dumps(payload)
        self.request = httpx.Request("POST", "http://example.com")

    def raise_for_status(self):
        return None


class _FakeClient:
    def __init__(self, response):
        self._response = response
        self.posts: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, json=None, headers=None):
        self.posts.append(json)
        return self._response


def _patch_webhook_monitor(monkeypatch):
    state = {"id": 9, "status": "pending", "attempt_count": 0}

    async def fake_create_event(**kwargs):
        return dict(state)

    async def fake_noop(*args, **kwargs):
        return None

    async def fake_mark_completed(event_id, *, attempt_number, response_status, response_body):
        state.update(status="succeeded", response_status=response_status, response_body=response_body)

    async def fake_get_event(event_id):
        return dict(state)

    monkeypatch.setattr(webhook_monitor_service, "create_manual_event", fake_create_event)
    monkeypatch.setattr(modules.webhook_repo, "record_attempt", fake_noop)
    monkeypatch.setattr(modules.webhook_repo, "mark_event_completed", fake_mark_completed)
    monkeypatch.setattr(modules.webhook_repo, "mark_event_failed", fake_noop)
    monkeypatch.setattr(modules.webhook_repo, "get_event", fake_get_event)


def _capture_usage(monkeypatch) -> list[dict]:
    recorded: list[dict] = []

    async def fake_record_event(**kwargs):
        recorded.append(kwargs)

    monkeypatch.setattr(usage_repo, "record_event", fake_record_event)
    return recorded


def test_invoke_ollama_records_reported_tokens_for_current_feature(monkeypatch):
    _patch_webhook_monitor(monkeypatch)
    recorded = _capture_usage(monkeypatch)
    client = _FakeClient(_FakeResponse({"response": "Done", "prompt_eval_count": 42, "eval_count": 7}))
    monkeypatch.setattr(modules.httpx, "AsyncClient", lambda *a, **kw: client)

    async def run():
        token = llm_usage.set_current_feature("ticket_ai_tags")
        try:
            return await modules._invoke_ollama(
                {"base_url": "http://127.0.0.1:11434", "model": "llama3"}, {"prompt": "Tag this"}
            )
        finally:
            llm_usage.reset_current_feature(token)

    result = asyncio.run(run())

    assert result["status"] == "succeeded"
    assert len(recorded) == 1
    event = recorded[0]
    assert event["feature"] == "ticket_ai_tags"
    assert event["provider"] == "ollama"
    assert event["model"] == "llama3"
    assert event["status"] == "succeeded"
    assert (event["input_tokens"], event["output_tokens"]) == (42, 7)
    assert event["tokens_estimated"] is False
    assert event["webhook_event_id"] == 9


def test_invoke_ollama_estimates_tokens_when_provider_omits_usage(monkeypatch):
    _patch_webhook_monitor(monkeypatch)
    recorded = _capture_usage(monkeypatch)
    client = _FakeClient(
        _FakeResponse({"choices": [{"message": {"content": "abcdefgh"}}]})
    )
    monkeypatch.setattr(modules.httpx, "AsyncClient", lambda *a, **kw: client)

    asyncio.run(
        modules._invoke_ollama(
            {"provider": "llamacpp", "base_url": "http://127.0.0.1:8080", "model": "qwen"},
            {"prompt": "x" * 40},
        )
    )

    assert recorded[0]["feature"] == llm_usage.DIRECT_LLM_FEATURE
    assert recorded[0]["tokens_estimated"] is True
    assert (recorded[0]["input_tokens"], recorded[0]["output_tokens"]) == (10, 2)


def test_trigger_module_attributes_ai_ticket_action(monkeypatch):
    seen: list[str] = []

    async def fake_handler(settings, payload, *, event_future=None):
        seen.append(llm_usage.current_feature())
        return {"status": "succeeded"}

    async def fake_get_module(slug):
        return {"slug": slug, "enabled": True, "settings": {}}

    async def fake_consent(slug, payload):
        return None

    monkeypatch.setattr(modules, "_invoke_ai_classify_ticket", fake_handler)
    monkeypatch.setattr(modules.module_repo, "get_module", fake_get_module)
    monkeypatch.setattr(modules, "_ai_consent_block", fake_consent)
    monkeypatch.setattr(modules, "_get_always_on_ticket_action_module", lambda slug: None)

    asyncio.run(modules.trigger_module("ai-classify-ticket", {"ticket_id": 1}, background=False))

    assert seen == ["ai_classify_ticket"]
    # The context variable does not leak into the caller after the module returns.
    assert llm_usage.current_feature() == llm_usage.DIRECT_LLM_FEATURE


def test_background_dispatch_keeps_distinct_callers_without_context_leaks(monkeypatch):
    from unittest.mock import AsyncMock

    seen = []

    async def handler(settings, payload, *, event_future=None):
        seen.append(llm_usage.current_feature())
        return {"status": "succeeded"}

    monkeypatch.setattr(modules, "_invoke_ollama", handler)
    monkeypatch.setattr(modules.module_repo, "get_module", AsyncMock(return_value={
        "slug": "ollama", "enabled": True, "settings": {},
    }))
    namespace = {"__name__": "app.services.future_ai", "modules": modules}
    exec(
        "async def draft_reply():\n"
        "    return await modules.trigger_module('ollama', {'prompt': 'reply'})\n"
        "async def suggest_title():\n"
        "    return await modules.trigger_module('ollama', {'prompt': 'title'})\n",
        namespace,
    )

    async def run():
        await asyncio.gather(namespace["draft_reply"](), namespace["suggest_title"]())
        assert llm_usage.current_feature() == llm_usage.DIRECT_LLM_FEATURE

    asyncio.run(run())
    assert sorted(seen) == ["app.services.future_ai.draft_reply", "app.services.future_ai.suggest_title"]


@pytest.mark.anyio
async def test_repository_aggregates_on_sqlite(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        test_db = Database()
        test_db._settings = Settings(
            SESSION_SECRET="test-secret", TOTP_ENCRYPTION_KEY="A" * 64,
            DB_HOST=None, DB_USER=None, DB_PASSWORD=None, DB_NAME=None,
        )
        test_db._use_sqlite = True
        db_path = Path(tmpdir) / "usage.db"
        test_db._get_sqlite_path = lambda: db_path
        await test_db.connect()
        try:
            sql = test_db._adapt_sql_for_sqlite(MIGRATION.read_text())
            for statement in test_db._split_sql_statements(sql):
                await test_db.execute(statement)
            monkeypatch.setattr(usage_repo, "db", test_db)

            for occurred_at, feature, model, status, tokens in (
                (datetime(2026, 10, 1, 9), "agent", "llama3", "succeeded", (100, 50)),
                (datetime(2026, 10, 1, 23, 59), "agent", "qwen", "failed", (0, 0)),
                (datetime(2026, 10, 2, 10), "ticket_ai_tags", None, "succeeded", (30, 20)),
                (datetime(2026, 10, 4, 0, 0), "agent", "outside-range", "succeeded", (999, 999)),
            ):
                await usage_repo.record_event(
                    occurred_at=occurred_at, feature=feature, provider="ollama",
                    model=model, status=status, input_tokens=tokens[0],
                    output_tokens=tokens[1], tokens_estimated=False,
                    duration_ms=10, webhook_event_id=None,
                )

            start, end = datetime(2026, 10, 1), datetime(2026, 10, 4)
            totals = await usage_repo.summarise(start, end)
            assert totals == {
                "requests": 3, "input_tokens": 130, "output_tokens": 70,
                "failed_requests": 1, "estimated_requests": 0,
            }
            by_feature = {row["feature"]: row for row in await usage_repo.usage_by_feature(start, end)}
            assert by_feature["agent"]["requests"] == 2
            assert by_feature["agent"]["models"] == ["llama3", "qwen"]
            assert by_feature["ticket_ai_tags"]["models"] == ["Not reported"]
            assert by_feature["ticket_ai_tags"]["input_tokens"] == 30
            days = await usage_repo.usage_by_day(start, end)
            assert [(row["day"], row["requests"]) for row in days] == [
                ("2026-10-01", 2), ("2026-10-02", 1),
            ]
            models = await usage_repo.usage_by_model(start, end)
            assert sum(row["requests"] for row in models) == 3
        finally:
            await test_db.disconnect()


@pytest.fixture
def page_client(monkeypatch):
    async def fake_async_none(*args, **kwargs):
        return None

    async def fake_require_super_admin_page(request):
        return {"id": 1, "email": "admin@example.com", "is_super_admin": True}, None

    monkeypatch.setattr(db, "connect", fake_async_none)
    monkeypatch.setattr(db, "disconnect", fake_async_none)
    monkeypatch.setattr(db, "run_migrations", fake_async_none)
    monkeypatch.setattr(main_module.scheduler_service, "start", fake_async_none)
    monkeypatch.setattr(main_module.scheduler_service, "stop", fake_async_none)
    monkeypatch.setattr(main_module, "_require_super_admin_page", fake_require_super_admin_page)

    async def fake_build_report(start_date, end_date):
        return {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "totals": {"requests": 2, "input_tokens": 1500, "output_tokens": 500,
                       "total_tokens": 2000, "failed_requests": 0, "estimated_requests": 1},
            "unattributed": {"requests": 1, "total_tokens": 25},
            "features": [
                {"feature": "agent", "label": "Sophia (search)", "description": "Agent chat.",
                 "models": ["llama3", "qwen"],
                 "requests": 2, "input_tokens": 1500, "output_tokens": 500, "total_tokens": 2000,
                 "failed_requests": 1, "failed_webhooks_url": "/admin/webhooks?llm_feature=agent&llm_start=2026-10-01&llm_end=2026-10-02", "share": 100.0, "last_used_at": "2026-10-02T09:30:00Z"},
                {"feature": "ticket_ai_tags", "label": "Ticket AI tags", "description": "Tags.",
                 "models": [],
                 "requests": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
                 "failed_requests": 0, "share": 0.0, "last_used_at": None},
            ],
            "models": [{"provider": "ollama", "model": "llama3", "requests": 2,
                        "input_tokens": 1500, "output_tokens": 500, "total_tokens": 2000,
                        "share": 100.0}],
            "days": [
                {"day": "2026-10-01", "requests": 0, "input_tokens": 0, "output_tokens": 0},
                {"day": "2026-10-02", "requests": 2, "input_tokens": 1500, "output_tokens": 500},
            ],
        }

    monkeypatch.setattr(llm_usage, "build_report", fake_build_report)

    from app.services import llm_costs

    async def no_prices():
        return {}

    async def no_budget():
        return {"monthly_limit": None, "currency": "USD", "alert_percent": 80, "pause_background": False,
                "month": "2026-10", "spent": 0.0, "projected": 0.0, "percent": None}

    monkeypatch.setattr(llm_costs, "prices", no_prices)
    monkeypatch.setattr(llm_costs, "budget_status", no_budget)

    async def fake_ai_settings():
        return {"provider": "ollama", "model": "llama3", "fast_model": "qwen-small"}

    async def fake_overrides():
        return {"agent": "reasoning"}

    from app.services import llm_routing

    monkeypatch.setattr(modules, "ollama_runtime_settings", fake_ai_settings)
    monkeypatch.setattr(llm_routing.tiers_repo, "list_overrides", fake_overrides)
    llm_routing.invalidate_cache()
    # Exercise the real page and template without unrelated navigation DB reads.
    environment = Environment(
        loader=ChoiceLoader([
            DictLoader({"base.html": "{% block header_title %}{% endblock %}{% block content %}{% endblock %}"}),
            FileSystemLoader(Path(__file__).resolve().parent.parent / "app/templates"),
        ]),
        autoescape=select_autoescape(),
    )

    async def render(template_name, request, user, *, extra):
        return HTMLResponse(environment.get_template(template_name).render(**extra))

    monkeypatch.setattr(main_module, "_render_template", render)
    page_app = FastAPI()
    page_app.add_api_route("/admin/llm-usage", main_module.admin_llm_usage_page)
    page_app.add_api_route("/admin/llm-usage/tiers", main_module.admin_llm_usage_set_tier, methods=["POST"])
    yield TestClient(page_app)
    llm_routing.invalidate_cache()


def test_llm_usage_page_renders_date_range_and_function_share(page_client):
    response = page_client.get("/admin/llm-usage?start=2026-10-01&end=2026-10-02")

    assert response.status_code == 200
    body = response.text
    assert 'name="start" value="2026-10-01"' in body
    assert 'name="end" value="2026-10-02"' in body
    assert "Sophia (search)" in body
    assert '>Model(s)</th>' in body
    assert 'data-value="llama3, qwen">llama3, qwen</td>' in body
    assert 'class="llmu-muted">Not in range</span>' in body
    assert "Ticket AI tags" in body
    assert "100.0%" in body
    assert "1,500" in body
    assert "estimated" in body

    assert 'href="/admin/webhooks?llm_feature=agent&amp;llm_start=2026-10-01&amp;llm_end=2026-10-02"' in body
    assert 'aria-label="View 1 failed webhook calls for Sophia (search)"' in body
    assert "historical requests (25 tokens) have no saved caller data" in body


def test_llm_usage_page_shows_model_routing_and_tier_choices(page_client):
    body = page_client.get("/admin/llm-usage?start=2026-10-01&end=2026-10-02").text

    assert ">Model routing</h2>" in body
    assert "<code>qwen-small</code>" in body
    assert "Uses the standard model" in body  # reasoning tier has no model of its own
    assert 'action="/admin/llm-usage/tiers"' in body
    for name in ("OLLAMA_MODEL", "OLLAMA_FAST_MODEL", "OLLAMA_REASONING_MODEL", "OLLAMA_IMAGE_MODEL", "OLLAMA_FALLBACK_MODEL"):
        assert f"<code>{name}</code>" in body
    assert '<option value="image"' in body
    assert '<input type="hidden" name="feature" value="agent">' in body
    assert '<input type="hidden" name="return_query" value="start=2026-10-01&amp;end=2026-10-02">' in body
    assert '<option value="reasoning" selected>Reasoning</option>' in body
    assert '<option value="standard">Standard (default)</option>' in body
    assert '<option value="fast" selected>Fast (default)</option>' in body
    assert "OLLAMA_FALLBACK_MODEL" in body


def test_llm_usage_tier_form_saves_and_audits(page_client, monkeypatch):
    from app.services import llm_routing

    saved: list[tuple] = []
    audits: list[dict] = []

    async def fake_set_tier(feature, tier, *, user_id):
        saved.append((feature, tier, user_id))

    async def fake_record(**kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(llm_routing, "set_tier", fake_set_tier)
    monkeypatch.setattr(main_module.audit_service, "record", fake_record)

    response = page_client.post(
        "/admin/llm-usage/tiers",
        data={"feature": "ticket_ai_summary", "tier": "Reasoning", "return_query": "start=2026-10-01&end=2026-10-02"},
        follow_redirects=False,
    )

    assert response.status_code in (302, 303)
    assert response.headers["location"].startswith("/admin/llm-usage?start=2026-10-01&end=2026-10-02#llmu-features-heading")
    assert saved == [("ticket_ai_summary", "reasoning", 1)]
    assert audits[0]["action"] == "llm_usage.tier.update"
    assert audits[0]["after"] == {"feature": "ticket_ai_summary", "tier": "reasoning"}


def test_llm_usage_tier_form_rejects_unknown_function_and_unsafe_return(page_client, monkeypatch):
    from app.services import llm_routing

    async def must_not_run(*args, **kwargs):
        raise AssertionError("must not save")

    monkeypatch.setattr(llm_routing, "set_tier", must_not_run)

    response = page_client.post(
        "/admin/llm-usage/tiers",
        data={"feature": "not_a_feature", "tier": "fast", "return_query": "//evil.example"},
        follow_redirects=False,
    )

    assert response.status_code in (302, 303)
    assert response.headers["location"].startswith("/admin/llm-usage#llmu-features-heading")


@pytest.mark.parametrize("service_name", ["rag_index"])
def test_direct_provider_failures_link_the_exact_webhook(monkeypatch, service_name):
    import importlib
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services import monitored_http

    service = importlib.import_module(f"app.services.{service_name}")
    recorded = _capture_usage(monkeypatch)
    monkeypatch.setattr(monitored_http.webhook_repo, "create_event", AsyncMock(return_value={"id": 73}))
    for method in ("mark_in_progress", "record_attempt", "mark_event_failed"):
        monkeypatch.setattr(monitored_http.webhook_repo, method, AsyncMock())

    def client(_client_class, **kwargs):
        return monitored_http.MonitoredAsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503, text="unavailable")),
            **kwargs,
        )

    monkeypatch.setattr(service, "monitored_client", client)
    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(
        rag_embedding_provider="ollama", rag_embedding_base_url="https://provider.test",
        rag_embedding_api_key="", rag_embedding_model="qwen", rag_embedding_dimensions=3,
        rag_embedding_timeout_seconds=1,
    ))
    request = service.embed_text("test input")
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(request)
    assert len(recorded) == 1
    assert recorded[0]["webhook_event_id"] == 73
    assert recorded[0]["status"] == "failed"
    assert recorded[0]["feature"] == "rag_embeddings"
