import asyncio
from typing import Any

import pytest

from app.services import tickets as tickets_service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _stub_emit_ticket_updates(monkeypatch):
    async def fake_emit_event(*args, **kwargs):
        return None

    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", fake_emit_event)


def _install_ticket_fakes(monkeypatch, *, response: Any, prompts: list[str], updates: list[dict[str, Any]]):
    async def fake_get_ticket(ticket_id):
        return {
            "id": ticket_id,
            "subject": "Printer issue in main office",
            "description": "The level 2 printer shows a paper jam error.",
            "status": "open",
            "priority": "high",
            "category": "Hardware",
            "module_slug": "support",
            "requester_id": 7,
            "assigned_user_id": 12,
        }

    async def fake_list_replies(ticket_id, include_internal=True):
        return [
            {"id": 1, "author_id": 7, "body": "Still jammed after a restart.", "is_internal": False},
            {"id": 2, "author_id": 12, "body": "Replaced the fuser unit.", "is_internal": True},
        ]

    async def fake_get_user(user_id):
        return {"id": user_id, "email": f"user{user_id}@example.test"}

    async def fake_trigger(slug, payload, *, background=True, on_complete=None):
        assert slug == "ollama"
        prompts.append(payload["prompt"])
        result = {"status": "succeeded", "model": "llama3", "response": response}
        if on_complete:
            await on_complete(result)
        return result

    async def fake_update(ticket_id, **fields):
        updates.append(fields)

    async def fake_get_excluded_tags():
        return set()

    monkeypatch.setattr(tickets_service.tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_service.tickets_repo, "list_replies", fake_list_replies)
    monkeypatch.setattr(tickets_service.tickets_repo, "update_ticket", fake_update)
    monkeypatch.setattr(tickets_service.user_repo, "get_user_by_id", fake_get_user)
    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", fake_trigger)
    monkeypatch.setattr("app.services.tickets.get_all_excluded_tags", fake_get_excluded_tags)

    async def fake_get_preferred_tags():
        return ["printer", "vpn"]

    monkeypatch.setattr("app.services.tickets.get_preferred_tags", fake_get_preferred_tags)


@pytest.mark.anyio
async def test_refresh_ticket_ai_insights_stores_summary_and_tags_from_one_call(monkeypatch):
    prompts: list[str] = []
    updates: list[dict[str, Any]] = []
    _install_ticket_fakes(
        monkeypatch,
        response=(
            '```json\n{"summary": "Printer jam fixed by fuser swap.", '
            '"resolution": "Likely Resolved", "tags": ["Printer", "Paper Jam", "fuser"]}\n```'
        ),
        prompts=prompts,
        updates=updates,
    )

    await tickets_service.refresh_ticket_ai_insights(5)

    assert len(prompts) == 1
    assert '"tags"' in prompts[0] and '"summary"' in prompts[0]
    assert updates[0]["ai_summary_status"] == "queued"
    assert updates[0]["ai_tags_status"] == "queued"
    final = updates[-1]
    assert final["ai_summary"] == "Printer jam fixed by fuser swap."
    assert final["ai_resolution_state"] == "likely_resolved"
    assert final["ai_summary_status"] == "succeeded"
    assert final["ai_tags"] == ["printer", "paper-jam", "fuser"]
    assert final["ai_tags_status"] == "succeeded"
    assert final["ai_tags_model"] == "llama3"


@pytest.mark.anyio
async def test_insights_prompt_marks_only_customer_messages_as_tag_evidence(monkeypatch):
    prompts: list[str] = []
    _install_ticket_fakes(
        monkeypatch,
        response='{"summary": "s", "resolution": "Likely In Progress", "tags": []}',
        prompts=prompts,
        updates=[],
    )

    await tickets_service.refresh_ticket_ai_insights(5)

    prompt = prompts[0]
    assert "customer message by user7@example.test" in prompt
    assert "helpdesk internal note by user12@example.test" in prompt
    assert "never as tag evidence" in prompt


def test_insights_prompt_ends_with_preferred_tag_vocabulary():
    ticket = {"id": 5, "subject": "VPN drops", "description": "VPN disconnects hourly."}

    prompt = tickets_service._render_insights_prompt(ticket, [], {}, ["vpn", "printer"])
    without = tickets_service._render_insights_prompt(ticket, [], {})

    assert '"preferred_tags":["vpn","printer"]' in prompt
    assert prompt.index('"tag-vocabulary"') > prompt.index('"ticket:5"')
    assert "reuse those exact tags" in prompt
    assert "preferred_tags" not in without


@pytest.mark.anyio
async def test_refresh_ticket_ai_insights_marks_both_skipped_without_module(monkeypatch):
    updates: list[dict[str, Any]] = []
    _install_ticket_fakes(monkeypatch, response="{}", prompts=[], updates=updates)

    async def missing_module(*args, **kwargs):
        raise ValueError("module not configured")

    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", missing_module)

    await tickets_service.refresh_ticket_ai_insights(5)

    assert updates[-1]["ai_summary_status"] == "skipped"
    assert updates[-1]["ai_tags_status"] == "skipped"


@pytest.mark.anyio
async def test_schedule_ticket_ai_refresh_coalesces_bursts(monkeypatch):
    calls: list[int] = []

    async def fake_refresh(ticket_id):
        calls.append(ticket_id)

    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_insights", fake_refresh)

    for _ in range(5):
        tickets_service.schedule_ticket_ai_refresh(9, delay=0.05)
        await asyncio.sleep(0.01)
    tickets_service.schedule_ticket_ai_refresh(10, delay=0.05)

    await asyncio.sleep(0.2)

    assert sorted(calls) == [9, 10]
    assert 9 not in tickets_service._pending_ai_refreshes


@pytest.mark.anyio
async def test_schedule_ticket_ai_refresh_uses_configured_delay(monkeypatch):
    calls: list[int] = []

    async def fake_refresh(ticket_id):
        calls.append(ticket_id)

    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_insights", fake_refresh)
    monkeypatch.setattr(tickets_service, "_ai_refresh_debounce_seconds", lambda: 0.0)

    tickets_service.schedule_ticket_ai_refresh(11)
    await asyncio.sleep(0.05)

    assert calls == [11]


@pytest.mark.anyio
async def test_cancel_pending_ticket_ai_refresh_drops_scheduled_run(monkeypatch):
    calls: list[int] = []

    async def fake_refresh(ticket_id):
        calls.append(ticket_id)

    monkeypatch.setattr(tickets_service, "refresh_ticket_ai_insights", fake_refresh)

    tickets_service.schedule_ticket_ai_refresh(12, delay=0.05)
    tickets_service.cancel_pending_ticket_ai_refresh(12)
    await asyncio.sleep(0.1)

    assert calls == []


def test_schedule_ticket_ai_refresh_without_event_loop_is_noop():
    tickets_service.schedule_ticket_ai_refresh(13, delay=0)

    assert 13 not in tickets_service._pending_ai_refreshes


@pytest.mark.anyio
async def test_refresh_ticket_ai_insights_wait_runs_model_inline(monkeypatch):
    updates: list[dict[str, Any]] = []
    _install_ticket_fakes(
        monkeypatch,
        response='{"summary": "Inline", "resolution": "Likely In Progress", "tags": ["printer"]}',
        prompts=[],
        updates=updates,
    )
    backgrounds: list[bool] = []
    original = tickets_service.modules_service.trigger_module

    async def recording_trigger(slug, payload, *, background=True, on_complete=None):
        backgrounds.append(background)
        return await original(slug, payload, background=background, on_complete=on_complete)

    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", recording_trigger)

    status = await tickets_service.refresh_ticket_ai_insights(5, wait=True)

    assert backgrounds == [False]
    assert status == "succeeded"
    assert updates[-1]["ai_summary"] == "Inline"


@pytest.mark.anyio
async def test_superseded_insights_result_does_not_overwrite_newer_run(monkeypatch):
    updates: list[dict[str, Any]] = []
    _install_ticket_fakes(monkeypatch, response="{}", prompts=[], updates=updates)
    pending: list[tuple[Any, str]] = []

    async def deferred_trigger(slug, payload, *, background=True, on_complete=None):
        pending.append((on_complete, f"run{len(pending) + 1}"))
        return {"status": "pending"}

    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", deferred_trigger)
    emitted: list[dict[str, Any]] = []

    async def record_emit(*args, **kwargs):
        emitted.append(kwargs)

    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", record_emit)

    await tickets_service.refresh_ticket_ai_insights(21)
    await tickets_service.refresh_ticket_ai_insights(21)

    def result(summary: str) -> dict[str, Any]:
        return {
            "status": "succeeded",
            "model": "llama3",
            "response": {"summary": summary, "resolution": "Likely In Progress", "tags": ["printer"]},
        }

    newer_callback, _ = pending[1]
    older_callback, _ = pending[0]
    await newer_callback(result("Newer summary"))
    await older_callback(result("Older summary"))

    stored = [u["ai_summary"] for u in updates if u.get("ai_summary_status") == "succeeded"]
    assert stored == ["Newer summary"]
    assert len(emitted) == 1
    assert emitted[0]["update_source"] == tickets_service.AI_REFRESH_UPDATE_SOURCE


@pytest.mark.anyio
async def test_insights_result_superseded_by_tags_refresh_keeps_summary(monkeypatch):
    updates: list[dict[str, Any]] = []
    _install_ticket_fakes(monkeypatch, response="{}", prompts=[], updates=updates)
    callbacks: list[Any] = []

    async def deferred_trigger(slug, payload, *, background=True, on_complete=None):
        callbacks.append(on_complete)
        return {"status": "pending"}

    monkeypatch.setattr(tickets_service.modules_service, "trigger_module", deferred_trigger)

    await tickets_service.refresh_ticket_ai_insights(22)
    await tickets_service.refresh_ticket_ai_tags(22)
    await callbacks[0](
        {
            "status": "succeeded",
            "model": "llama3",
            "response": {"summary": "Kept", "resolution": "Likely In Progress", "tags": ["vpn"]},
        }
    )

    final = updates[-1]
    assert final["ai_summary"] == "Kept"
    assert "ai_tags" not in final
