"""The "Webhook delivered" automation trigger."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services import automation_dispatch, automations, webhook_monitor

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def queue(monkeypatch):
    """The webhook queue in memory, with a remote server whose answers are set per test."""

    class Queue:
        events: dict[int, dict] = {}
        answers: list[int] = []

    state = Queue()
    state.events, state.answers = {}, []

    async def create_event(**fields):
        event_id = len(state.events) + 1
        # Stored as JSON, like the database does.
        state.events[event_id] = json.loads(json.dumps({"id": event_id, "status": "pending", "attempt_count": 0, **fields}))
        return dict(state.events[event_id])

    async def get_event(event_id):
        return dict(state.events[event_id])

    async def completed(event_id, *, attempt_number, response_status, response_body):
        state.events[event_id].update(status="succeeded", attempt_count=attempt_number)

    async def failed(event_id, *, attempt_number, **_):
        state.events[event_id].update(status="failed", attempt_count=attempt_number)

    async def retry(event_id, *, attempt_number, **_):
        state.events[event_id].update(status="pending", attempt_count=attempt_number)

    async def due(limit=25):
        return [dict(event) for event in state.events.values() if event["status"] == "pending"]

    repo = webhook_monitor.webhook_repo
    for name, replacement in {
        "create_event": create_event, "get_event": get_event, "mark_event_completed": completed,
        "mark_event_failed": failed, "schedule_retry": retry, "list_due_events": due,
        "record_attempt": AsyncMock(), "mark_in_progress": AsyncMock(), "force_retry": AsyncMock(),
    }.items():
        monkeypatch.setattr(repo, name, replacement)
    monkeypatch.setattr(webhook_monitor, "_apply_event_deletion_rules", AsyncMock())

    def respond(request):
        return httpx.Response(state.answers.pop(0) if state.answers else 200, text="secret answer")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(webhook_monitor, "redirect_guard_hooks", lambda: {})
    monkeypatch.setattr(webhook_monitor.httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(respond), timeout=5))
    return state


@pytest.fixture
def sent(monkeypatch):
    seen = []

    async def handler(name, context):
        seen.append((name, context, automation_dispatch.automation_chain.get()))
        return []

    monkeypatch.setattr(automation_dispatch, "_event_handler", handler)
    return seen


async def _send(**fields):
    return await webhook_monitor.enqueue_event(**{
        "name": "shop-order", "target_url": "https://shop.example.test/hook?token=abc123",
        "payload": {"orderNumber": "ORD-7", "password": "hunter2"},
        "headers": {"x-api-key": "top-secret"}, **fields,
    })


async def test_a_delivered_webhook_sends_the_event(queue, sent):
    await _send()
    [(name, context, chain)] = sent
    assert name == "webhook.delivered" and chain == ()
    webhook = context["webhook"]
    assert (webhook["id"], webhook["name"], webhook["response_status"], webhook["attempts"]) == (1, "shop-order", 200, 1)
    assert webhook["payload"]["orderNumber"] == "ORD-7"
    assert webhook["target_url"].startswith("https://shop.example.test/hook")


async def test_the_event_never_carries_secrets(queue, sent):
    await _send()
    text = json.dumps(sent[0][1])
    for secret in ("top-secret", "hunter2", "abc123", "secret answer"):
        assert secret not in text


async def test_a_failed_delivery_waits_for_the_one_that_works(queue, sent):
    queue.answers = [500]
    await _send()
    assert sent == []
    await webhook_monitor.process_pending_events()
    [(_, context, _)] = sent
    assert context["webhook"]["attempts"] == 2


async def test_a_webhook_that_never_arrives_sends_nothing(queue, sent):
    queue.answers = [500]
    await _send(max_attempts=1)
    assert queue.events[1]["status"] == "failed" and sent == []


async def test_resending_a_logged_request_is_not_a_webhook_delivery(queue, sent):
    event = await webhook_monitor.create_manual_event(name="module.xero.sync", target_url="https://api.example.test/x")
    await webhook_monitor.force_retry(int(event["id"]))
    assert queue.events[1]["status"] == "succeeded" and sent == []


async def test_a_failing_automation_does_not_fail_or_resend_the_webhook(queue, monkeypatch):
    monkeypatch.setattr(automation_dispatch, "_event_handler", AsyncMock(side_effect=RuntimeError("database away")))
    await _send()
    assert queue.events[1]["status"] == "succeeded"
    assert webhook_monitor.webhook_repo.record_attempt.await_count == 1


@pytest.mark.parametrize("answers", [[], [200, 500]], ids=["first try", "retried later by the scheduler"])
async def test_an_automation_that_sends_webhooks_never_starts_itself(queue, monkeypatch, answers):
    """Its own webhook does not start it again, even when the scheduler delivers that webhook later."""

    runs = []

    async def action(automation, *, context=None, **_):
        runs.append(automation["id"])
        await _send(name="sent by the automation")

    monkeypatch.setattr(automation_dispatch, "_event_handler", automations.handle_event)
    monkeypatch.setattr(automations.automation_repo, "list_event_automations", AsyncMock(
        side_effect=lambda key: [{"id": 5, "name": "Notify", "trigger_filters": None}] if key == "webhook.delivered" else []
    ))
    monkeypatch.setattr(automations, "_execute_automation_inner", action)
    monkeypatch.setattr(automations, "_apply_business_hours_gate", AsyncMock(return_value=None))
    queue.answers = answers
    await _send()
    for _ in range(4):
        await asyncio.sleep(0.02)
        await webhook_monitor.process_pending_events()
    assert runs == [5]
    assert [event["status"] for event in queue.events.values()] == ["succeeded", "succeeded"]


async def test_a_waiting_staff_workflow_keeps_the_loop_guard(queue, sent, monkeypatch):
    """Steps after the pause know which automations led to them too."""

    from app.services import staff_onboarding_workflows

    chains = []

    async def resume(**_):
        chains.append(automation_dispatch.automation_chain.get())

    monkeypatch.setattr(staff_onboarding_workflows, "resume_paused_workflow_execution", resume)
    token = automation_dispatch.automation_chain.set((5,))
    try:
        await _send(attempt_immediately=False, metadata={"resume_source": "staff_workflow_http_post", "execution_id": 3})
    finally:
        automation_dispatch.automation_chain.reset(token)
    await webhook_monitor.process_pending_events()
    assert chains == [(5,)] and sent[0][2] == (5,)
    assert automation_dispatch.automation_chain.get() == ()


@pytest.mark.parametrize("held_by", ["a restart", "business hours"])
async def test_a_run_saved_for_later_keeps_the_loop_guard(monkeypatch, held_by):
    """An automation that waited still knows which automations led to it."""

    saved, chains = [], []
    record = {"id": 5, "name": "Notify", "status": "active", "trigger_filters": None}

    async def save(**fields):
        saved.append(json.loads(json.dumps({"id": 1, **fields}, default=str)))

    async def run(automation, *, context=None, **_):
        chains.append((automation_dispatch.automation_chain.get(), context))
        return {"status": "succeeded"}

    hours = automations.business_hours_repo
    monkeypatch.setattr(hours, "create_deferred_run", save)
    monkeypatch.setattr(hours, "list_stale_deferred_runs", AsyncMock(return_value=[]))
    monkeypatch.setattr(hours, "list_due_deferred_runs", AsyncMock(side_effect=lambda *a, **k: saved))
    monkeypatch.setattr(hours, "claim_deferred_run", AsyncMock(return_value=True))
    monkeypatch.setattr(hours, "finish_deferred_run", AsyncMock())
    monkeypatch.setattr(automations.automation_repo, "get_automation", AsyncMock(return_value=record))
    monkeypatch.setattr(automations.automation_repo, "list_event_automations", AsyncMock(
        side_effect=lambda key: [record] if key == "webhook.delivered" else []
    ))
    monkeypatch.setattr(automations, "_execute_automation", run)
    monkeypatch.setattr(automations, "_EVENT_BATCHES", set())  # other tests may have left some behind
    # Nothing starts by itself, as when MyPortal is stopping.
    monkeypatch.setattr(automations, "_schedule_background_execution", lambda coro, **_: coro.close())
    later = datetime.now(timezone.utc) + timedelta(hours=9)
    gate = {"action": "pause", "run_after": later} if held_by == "business hours" else None
    monkeypatch.setattr(automations.business_hours_service, "automation_gate", AsyncMock(return_value=gate))

    with automation_dispatch.continue_chain((8,)):
        await automations.handle_event("webhook.delivered", {"webhook": {"id": 3}})
    for batch in list(automations._EVENT_BATCHES):
        automations._EVENT_BATCHES.discard(batch)
        for automation in batch.waiting:
            await automations._save_unstarted_run(automation, batch)
    assert len(saved) == 1

    automations.business_hours_service.automation_gate.return_value = None
    assert await automations.process_deferred_runs() == 1
    assert chains == [((8,), {"webhook": {"id": 3}})]
