from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.dependencies.auth import require_super_admin
from app.api.dependencies.database import require_database
from app.core.config import get_settings
from app.core.logging import log_info
from app.repositories import scheduled_tasks as scheduled_tasks_repo
from app.repositories import webhook_events as webhook_events_repo
from app.repositories import webhook_deletion_rules as deletion_rules_repo
from app.schemas.scheduler import (
    ActivateTaskRequest,
    RunTaskResponse,
    ScheduledTaskCreate,
    ScheduledTaskResponse,
    ScheduledTaskPreviewResponse,
    ScheduledTaskRunResponse,
    ScheduledTaskCalendarEventResponse,
    ScheduledTaskUpdate,
    WebhookEventAttemptResponse,
    WebhookEventResponse,
    WebhookEventsBulkDeleteResponse,
    WebhookDeletionRuleInput,
    WebhookDeletionRuleResponse,
    WebhookRetentionInput,
)
from app.services import background as background_tasks
from app.services import cron_calendar, scheduled_task_preview, webhook_monitor
from app.services import webhook_deletion_rules as deletion_rules_service
from app.services import system_update_history
from app.services import system_updates as system_updates_service
from app.services.scheduler import scheduler_service

router = APIRouter(prefix="/scheduler", tags=["Scheduler"])


def _rule_data(payload: WebhookDeletionRuleInput) -> dict[str, Any]:
    data = payload.model_dump(by_alias=False)
    if data["execution_type"] == "scheduled":
        if not data.get("cron_expression"):
            raise HTTPException(status_code=422, detail="cronExpression is required for scheduled rules")
        data["next_run_at"] = deletion_rules_service.next_run(data["cron_expression"])
    else:
        data["cron_expression"] = None
        data["next_run_at"] = None
    return data


@router.get("/webhook-deletion-rules", response_model=list[WebhookDeletionRuleResponse])
async def list_webhook_deletion_rules(_: None = Depends(require_database), __: dict[str, Any] = Depends(require_super_admin)):
    return await deletion_rules_repo.list_rules()


@router.post("/webhook-deletion-rules", response_model=WebhookDeletionRuleResponse, status_code=201)
async def create_webhook_deletion_rule(payload: WebhookDeletionRuleInput, _: None = Depends(require_database), __: dict[str, Any] = Depends(require_super_admin)):
    rule = await deletion_rules_repo.create_rule(_rule_data(payload))
    log_info("Webhook deletion rule created", rule_id=rule.get("id"))
    return rule


@router.put("/webhook-deletion-rules/{rule_id}", response_model=WebhookDeletionRuleResponse)
async def update_webhook_deletion_rule(rule_id: int, payload: WebhookDeletionRuleInput, _: None = Depends(require_database), __: dict[str, Any] = Depends(require_super_admin)):
    if not await deletion_rules_repo.get_rule(rule_id):
        raise HTTPException(status_code=404, detail="Deletion rule not found")
    return await deletion_rules_repo.update_rule(rule_id, _rule_data(payload))


@router.delete("/webhook-deletion-rules/{rule_id}", status_code=204)
async def delete_webhook_deletion_rule(rule_id: int, _: None = Depends(require_database), __: dict[str, Any] = Depends(require_super_admin)) -> None:
    if not await deletion_rules_repo.get_rule(rule_id):
        raise HTTPException(status_code=404, detail="Deletion rule not found")
    await deletion_rules_repo.delete_rule(rule_id)


@router.get("/webhook-retention")
async def get_webhook_retention(_: None = Depends(require_database), __: dict[str, Any] = Depends(require_super_admin)):
    return await deletion_rules_repo.get_retention()


@router.put("/webhook-retention")
async def update_webhook_retention(payload: WebhookRetentionInput, _: None = Depends(require_database), __: dict[str, Any] = Depends(require_super_admin)):
    value = 0 if payload.retention_unit == "immediately" else payload.retention_value
    return await deletion_rules_repo.set_retention(
        enabled=payload.enabled,
        retention_value=value,
        retention_unit=payload.retention_unit,
    )


@router.get("/system-updates", response_model=list[dict[str, Any]])
async def list_system_updates(
    limit: int = Query(default=100, ge=1, le=200),
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> list[dict[str, Any]]:
    """List rolling system update executions (global administrators only)."""
    return system_update_history.list_updates(limit=limit)


@router.get("/system-updates/check", response_model=dict[str, Any])
async def check_system_update(
    response: Response,
    refresh: bool = False,
    __: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    """Report the installed version and whether a newer one is available."""
    response.headers["Cache-Control"] = "no-store"
    return await system_updates_service.check_for_update(refresh=refresh)


@router.post("/system-updates", response_model=dict[str, Any], status_code=status.HTTP_202_ACCEPTED)
async def request_system_update(
    _: None = Depends(require_database),
    current_user: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    """Queue an upgrade for the host coordinator (bare metal or Docker)."""
    result = await system_updates_service.request_update()
    log_info(
        "System update requested from API",
        user_id=current_user.get("id"), created=result["created"],
        update_id=(result["record"] or {}).get("id"),
    )
    if result["record"] is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result["message"])
    return result


@router.get("/system-updates/{update_id}", response_model=dict[str, Any])
async def get_system_update(
    update_id: str,
    response: Response,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    """Inspect the sanitized output and result of one system update."""
    response.headers["Cache-Control"] = "no-store"
    system_updates_service.expire_unclaimed_requests()
    try:
        return system_update_history.get(update_id)
    except (KeyError, ValueError):
        raise HTTPException(status_code=404, detail="System update not found")


@router.get("/tasks", response_model=list[ScheduledTaskResponse])
async def list_tasks(
    include_inactive: bool = False,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> list[ScheduledTaskResponse]:
    records = await scheduled_tasks_repo.list_tasks(include_inactive=include_inactive)
    return [ScheduledTaskResponse.model_validate(record) for record in records]


@router.post(
    "/tasks", response_model=ScheduledTaskResponse, status_code=status.HTTP_201_CREATED
)
async def create_task(
    payload: ScheduledTaskCreate,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> ScheduledTaskResponse:
    data = payload.model_dump(by_alias=False)
    raw_max_retries = data.get("max_retries")
    raw_retry_backoff = data.get("retry_backoff_seconds")
    created = await scheduled_tasks_repo.create_task(
        name=data["name"],
        command=data["command"],
        cron=data["cron"],
        company_id=data.get("company_id"),
        description=data.get("description"),
        active=data.get("active", True),
        max_retries=int(raw_max_retries if raw_max_retries is not None else 12),
        retry_backoff_seconds=int(
            raw_retry_backoff if raw_retry_backoff is not None else 300
        ),
        exclude_from_calendar=bool(data.get("exclude_from_calendar", False)),
    )
    await scheduler_service.refresh()
    return ScheduledTaskResponse.model_validate(created)


@router.get("/tasks/{task_id}", response_model=ScheduledTaskResponse)
async def get_task(
    task_id: int,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> ScheduledTaskResponse:
    task = await scheduled_tasks_repo.get_task(task_id)
    if not task:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        )
    return ScheduledTaskResponse.model_validate(task)


@router.put("/tasks/{task_id}", response_model=ScheduledTaskResponse)
async def update_task(
    task_id: int,
    payload: ScheduledTaskUpdate,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> ScheduledTaskResponse:
    existing = await scheduled_tasks_repo.get_task(task_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        )
    updates = payload.model_dump(exclude_unset=True, by_alias=False)
    merged = existing | {
        key: value for key, value in updates.items() if value is not None
    }
    raw_max_retries = merged.get("max_retries")
    raw_retry_backoff = merged.get("retry_backoff_seconds")
    updated = await scheduled_tasks_repo.update_task(
        task_id,
        name=merged["name"],
        command=merged["command"],
        cron=merged["cron"],
        company_id=merged.get("company_id"),
        description=merged.get("description"),
        active=bool(merged.get("active", True)),
        max_retries=int(raw_max_retries if raw_max_retries is not None else 12),
        retry_backoff_seconds=int(
            raw_retry_backoff if raw_retry_backoff is not None else 300
        ),
        exclude_from_calendar=bool(merged.get("exclude_from_calendar", False)),
    )
    await scheduler_service.refresh()
    return ScheduledTaskResponse.model_validate(updated)


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(
    task_id: int,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> None:
    existing = await scheduled_tasks_repo.get_task(task_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        )
    await scheduled_tasks_repo.delete_task(task_id)
    await scheduler_service.refresh()
    return None


@router.post("/tasks/{task_id}/activate", response_model=ScheduledTaskResponse)
async def activate_task(
    task_id: int,
    payload: ActivateTaskRequest,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> ScheduledTaskResponse:
    existing = await scheduled_tasks_repo.get_task(task_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        )
    updated = await scheduled_tasks_repo.set_task_active(task_id, payload.active)
    await scheduler_service.refresh()
    return ScheduledTaskResponse.model_validate(updated)


@router.get("/tasks/{task_id}/preview", response_model=ScheduledTaskPreviewResponse)
async def preview_task(
    task_id: int,
    response: Response,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> ScheduledTaskPreviewResponse:
    existing = await scheduled_tasks_repo.get_task(task_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        )
    response.headers["Cache-Control"] = "no-store"
    preview = await scheduled_task_preview.preview_task(existing)
    return ScheduledTaskPreviewResponse.model_validate(preview)


@router.post(
    "/tasks/{task_id}/run",
    response_model=RunTaskResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def run_task_now(
    task_id: int,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> RunTaskResponse:
    existing = await scheduled_tasks_repo.get_task(task_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        )
    # Long tasks (such as the Chocolatey app list refresh) outlast the reverse
    # proxy's timeout, so start the run and answer at once; its result is
    # recorded in the task's run history when it finishes.
    background_tasks.queue_background_task(
        lambda: scheduler_service.run_now(task_id),
        description=f"scheduled-task-run-{task_id}",
    )
    return RunTaskResponse()


@router.get("/tasks/{task_id}/runs", response_model=list[ScheduledTaskRunResponse])
async def list_task_runs(
    task_id: int,
    response: Response,
    limit: int = Query(default=20, ge=1, le=200),
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> list[ScheduledTaskRunResponse]:
    existing = await scheduled_tasks_repo.get_task(task_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Task not found"
        )
    response.headers["Cache-Control"] = "no-store"
    runs = await scheduled_tasks_repo.list_recent_runs(task_ids=[task_id], limit=limit)
    return [ScheduledTaskRunResponse.model_validate(run) for run in runs]


@router.get("/calendar", response_model=list[ScheduledTaskCalendarEventResponse])
async def list_calendar_events(
    start: datetime,
    end: datetime,
    include_inactive: bool = False,
    limit: int = Query(default=1000, ge=1, le=1000),
    group_repeating: bool = Query(
        default=False,
        description=(
            "Return one entry a day for tasks that run many times a day, for up to 31 days. "
            "`limit` does not apply."
        ),
    ),
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> list[ScheduledTaskCalendarEventResponse]:
    tasks = await scheduled_tasks_repo.list_calendar_tasks(
        include_inactive=include_inactive
    )
    settings = get_settings()
    if group_repeating:
        events = await asyncio.to_thread(
            cron_calendar.build_grouped_calendar_events,
            tasks,
            start=start,
            end=end,
            timezone_name=settings.default_timezone,
        )
    else:
        events = cron_calendar.build_calendar_events(
            tasks,
            start=start,
            end=end,
            limit=limit,
            timezone_name=settings.default_timezone,
        )
    return [
        ScheduledTaskCalendarEventResponse.model_validate(event) for event in events
    ]


@router.get("/webhooks", response_model=list[WebhookEventResponse])
async def list_webhook_events(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=200),
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> list[WebhookEventResponse]:
    events = await webhook_events_repo.list_events(status=status_filter, limit=limit)
    return [WebhookEventResponse.model_validate(event) for event in events]


@router.get(
    "/webhooks/{event_id}/attempts", response_model=list[WebhookEventAttemptResponse]
)
async def list_webhook_attempts(
    event_id: int,
    limit: int = Query(default=20, ge=1, le=200),
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> list[WebhookEventAttemptResponse]:
    event = await webhook_events_repo.get_event(event_id)
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Event not found"
        )
    attempts = await webhook_events_repo.list_attempts(event_id, limit=limit)
    return [WebhookEventAttemptResponse.model_validate(attempt) for attempt in attempts]


@router.post(
    "/webhooks/{event_id}/retry",
    response_model=WebhookEventResponse,
    responses={409: {"description": "The stored request was shortened or redacted and cannot be resent"}},
)
async def retry_webhook_event(
    event_id: int,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> WebhookEventResponse:
    try:
        event = await webhook_monitor.force_retry(event_id)
    except webhook_monitor.WebhookNotReplayableError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Event not found"
        )
    return WebhookEventResponse.model_validate(event)


@router.delete("/webhooks", response_model=WebhookEventsBulkDeleteResponse)
async def delete_webhook_events_by_status(
    status: Literal["failed", "succeeded"] = Query(
        ..., description="Delete webhook events with the provided status"
    ),
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> WebhookEventsBulkDeleteResponse:
    deleted = await webhook_events_repo.delete_events_by_status(status)
    log_info("Webhook events bulk deleted", status=status, count=deleted)
    return WebhookEventsBulkDeleteResponse(status=status, deleted=deleted)


@router.delete("/webhooks/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook_event(
    event_id: int,
    _: None = Depends(require_database),
    __: dict[str, Any] = Depends(require_super_admin),
) -> None:
    event = await webhook_events_repo.get_event(event_id)
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Event not found"
        )
    if str(event.get("status") or "").lower() == "in_progress":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Webhook is currently being delivered and cannot be deleted",
        )
    await webhook_events_repo.delete_event(event_id)
    log_info("Webhook event deleted", event_id=event_id)
    return None
