"""A staff workflow is told when the web request it waits for is given up on."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.services import staff_onboarding_workflows as workflows
from app.services import webhook_monitor

pytestmark = pytest.mark.anyio

EVENT = {
    "id": 5,
    "name": "Staff workflow request",
    "attempt_count": 0,
    "metadata": {
        "resume_source": webhook_monitor._STAFF_WORKFLOW_RESUME_SOURCE,
        "execution_id": 12,
        "step_name": "Tell payroll",
    },
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def reported(monkeypatch) -> AsyncMock:
    report = AsyncMock()
    monkeypatch.setattr(workflows, "report_webhook_delivery_failure", report)
    monkeypatch.setattr(webhook_monitor.webhook_repo, "record_attempt", AsyncMock())
    monkeypatch.setattr(webhook_monitor.webhook_repo, "mark_event_failed", AsyncMock())
    return report


async def test_stalled_request_is_reported(reported, monkeypatch):
    monkeypatch.setattr(
        webhook_monitor.webhook_repo, "list_stalled_events", AsyncMock(return_value=[EVENT])
    )
    assert await webhook_monitor.fail_stalled_events() == 1
    reported.assert_awaited_once_with(
        execution_id=12,
        step_name="Tell payroll",
        error_message="Webhook task timed out after 600 seconds",
    )


async def test_other_requests_are_not_reported(reported, monkeypatch):
    monkeypatch.setattr(
        webhook_monitor.webhook_repo,
        "list_stalled_events",
        AsyncMock(return_value=[{**EVENT, "metadata": {"resume_source": "something else"}}]),
    )
    assert await webhook_monitor.fail_stalled_events() == 1
    reported.assert_not_awaited()
