"""Backup History API.

Two surfaces:

* ``POST /api/backup-status`` — public webhook called by external scripts
  (PowerShell, n8n, native backup apps, ...). Authenticated implicitly by
  the random ``job_id`` token — no user session is required, which is
  why the endpoint is exempted from CSRF in ``app.main``.
* ``/api/backup-jobs`` — super-admin CRUD for managing jobs.
* ``/api/backup-discovery`` — super-admin settings for jobs the RMM agent finds.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.dependencies.auth import require_super_admin
from app.repositories import companies as company_repo
from app.schemas.backup_jobs import (
    BackupDiscoverySettings,
    BackupJobCreate,
    BackupJobReplace,
    BackupJobResponse,
    BackupJobUpdate,
    BackupStatusReport,
    BackupStatusReportResponse,
    serialise_job,
)
from app.services import backup_jobs as backup_jobs_service
from app.services import audit as audit_service
from app.services import rmm_backups

router = APIRouter(tags=["Backup History"])


def _response(job: dict[str, Any]) -> BackupJobResponse:
    return serialise_job(job, source=rmm_backups.describe(job))


def _audit_job(job: dict[str, Any]) -> dict[str, Any]:
    """Return job configuration without its usable webhook credential."""

    return {
        key: value
        for key, value in job.items()
        if key not in {"job_id", "token", "job_token", "source"}
    }


# ---------------------------------------------------------------------------
# Public webhook
# ---------------------------------------------------------------------------


@router.post(
    "/api/backup-status",
    response_model=BackupStatusReportResponse,
    summary="Report the status of a backup job",
    description=(
        "Public webhook for backup scripts. The body must contain the "
        "unique randomly-generated `job_id` issued when the job was "
        "created in the admin UI, the `status` of the run "
        "(`pass`, `fail`, `warn`, or `unknown`; aliases such as `ok` / "
        "`error` are accepted), and an optional human-readable `message`."
    ),
)
async def report_backup_status(
    request: Request,
    payload: BackupStatusReport,
) -> BackupStatusReportResponse:
    source = request.client.host if request.client else None
    try:
        result = await backup_jobs_service.record_status(
            job_token=payload.job_id,
            status=payload.status,
            message=payload.message,
            source=source,
        )
    except LookupError as exc:
        # Do not leak whether the token exists vs. is inactive.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Backup job not found",
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Backup job is disabled",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    job = result["job"]
    event = result["event"]
    return BackupStatusReportResponse(
        job_id=int(job["id"]),
        company_id=int(job["company_id"]),
        name=str(job.get("name") or ""),
        event_date=event["event_date"],
        status=str(event.get("status") or backup_jobs_service.DEFAULT_STATUS),
        status_message=event.get("status_message"),
        reported_at=event.get("reported_at"),
    )


# ---------------------------------------------------------------------------
# Super-admin CRUD
# ---------------------------------------------------------------------------


async def _ensure_company(company_id: int) -> None:
    company = await company_repo.get_company_by_id(int(company_id))
    if not company:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Company not found",
        )


@router.get("/api/backup-jobs", response_model=list[BackupJobResponse])
async def list_backup_jobs(
    company_id: int | None = Query(None, gt=0),
    include_inactive: bool = Query(True),
    include_archived: bool = Query(False, description="Also list archived (historical) jobs."),
    _: dict[str, Any] = Depends(require_super_admin),
) -> list[BackupJobResponse]:
    jobs = await backup_jobs_service.list_jobs_with_latest(
        company_id=company_id, include_inactive=include_inactive, include_archived=include_archived
    )
    return [_response(job) for job in jobs]


@router.post(
    "/api/backup-jobs",
    response_model=BackupJobResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_backup_job(
    payload: BackupJobCreate,
    request: Request,
    user: dict[str, Any] = Depends(require_super_admin),
) -> BackupJobResponse:
    await _ensure_company(payload.company_id)
    try:
        job = await backup_jobs_service.create_job(
            company_id=payload.company_id,
            name=payload.name,
            description=payload.description,
            is_active=payload.is_active,
            created_by=int(user.get("id")) if user.get("id") else None,
            alert_no_success_days=payload.alert_no_success_days,
            alert_fail_days=payload.alert_fail_days,
            alert_unknown_days=payload.alert_unknown_days,
            pass_protection=payload.pass_protection,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    await audit_service.record_create(
        action="backup.job.create", request=request, user_id=int(user["id"]),
        entity_type="backup_job", entity_id=int(job["id"]), after=_audit_job(job),
    )
    return _response(job)


@router.put("/api/backup-jobs/{job_id}", response_model=BackupJobResponse)
async def update_backup_job(
    job_id: int,
    payload: BackupJobUpdate,
    request: Request,
    user: dict[str, Any] = Depends(require_super_admin),
) -> BackupJobResponse:
    existing = await backup_jobs_service.get_job(job_id)
    if payload.company_id is not None:
        await _ensure_company(payload.company_id)
    try:
        updated = await backup_jobs_service.update_job(
            job_id,
            name=payload.name,
            description=payload.description,
            company_id=payload.company_id,
            is_active=payload.is_active,
            alert_no_success_days=payload.alert_no_success_days,
            alert_fail_days=payload.alert_fail_days,
            alert_unknown_days=payload.alert_unknown_days,
            clear_alert_no_success_days=payload.alert_no_success_days is None
            and "alert_no_success_days" in payload.model_fields_set,
            clear_alert_fail_days=payload.alert_fail_days is None
            and "alert_fail_days" in payload.model_fields_set,
            clear_alert_unknown_days=payload.alert_unknown_days is None
            and "alert_unknown_days" in payload.model_fields_set,
            pass_protection=payload.pass_protection,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Backup job not found",
        )
    await audit_service.record(
        action="backup.job.update", request=request, user_id=int(user["id"]),
        entity_type="backup_job", entity_id=job_id,
        before=_audit_job(existing or {}), after=_audit_job(updated),
    )
    return _response(updated)


@router.post(
    "/api/backup-jobs/{job_id}/regenerate-token",
    response_model=BackupJobResponse,
)
async def regenerate_backup_job_token(
    job_id: int,
    request: Request,
    user: dict[str, Any] = Depends(require_super_admin),
) -> BackupJobResponse:
    updated = await backup_jobs_service.regenerate_token(job_id)
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Backup job not found",
        )
    await audit_service.record(
        action="backup.token.regenerate", request=request, user_id=int(user["id"]),
        entity_type="backup_job", entity_id=job_id,
        metadata={"credential_recorded": False},
    )
    return _response(updated)


async def _set_archived(job_id: int, archived: bool, request: Request, user: dict[str, Any]) -> BackupJobResponse:
    before = await backup_jobs_service.get_job(job_id)
    if not before:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup job not found")
    change = backup_jobs_service.archive_job if archived else backup_jobs_service.restore_job
    job = await change(job_id) or before
    await audit_service.record(
        action="backup_job.archive" if archived else "backup_job.restore", request=request, user_id=int(user["id"]),
        entity_type="backup_job", entity_id=job_id, before=_audit_job(before), after=_audit_job(job),
    )
    return _response(job)


@router.post(
    "/api/backup-jobs/{job_id}/archive",
    response_model=BackupJobResponse,
    summary="Archive a backup job",
    description="Hides the job, stops its alerts and keeps its history. List it again with `include_archived`.",
)
async def archive_backup_job(
    job_id: int, request: Request, user: dict[str, Any] = Depends(require_super_admin),
) -> BackupJobResponse:
    return await _set_archived(job_id, True, request, user)


@router.post(
    "/api/backup-jobs/{job_id}/restore",
    response_model=BackupJobResponse,
    summary="Restore an archived backup job",
    description="Shows the job again. It's monitored if it was when it was archived.",
)
async def restore_backup_job(
    job_id: int, request: Request, user: dict[str, Any] = Depends(require_super_admin),
) -> BackupJobResponse:
    return await _set_archived(job_id, False, request, user)


@router.delete(
    "/api/backup-jobs/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a backup job and its history",
    description="A job the RMM agent still finds on its server is added again, as a new job, by the next check.",
)
async def delete_backup_job(
    job_id: int,
    request: Request,
    user: dict[str, Any] = Depends(require_super_admin),
) -> None:
    existing = await backup_jobs_service.get_job(job_id)
    await backup_jobs_service.delete_job(job_id)
    if existing:
        await audit_service.record_delete(
            action="backup.job.delete", request=request, user_id=int(user["id"]),
            entity_type="backup_job", entity_id=job_id, before=_audit_job(existing),
        )


# ---------------------------------------------------------------------------
# Jobs found by the RMM agent
# ---------------------------------------------------------------------------


@router.post(
    "/api/backup-jobs/{job_id}/replace",
    response_model=BackupJobResponse,
    summary="Move a job the RMM agent found onto an existing one",
)
async def replace_backup_job(
    job_id: int,
    payload: BackupJobReplace,
    request: Request,
    user: dict[str, Any] = Depends(require_super_admin),
) -> BackupJobResponse:
    try:
        job = await rmm_backups.replace_existing(job_id, payload.existing_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    await audit_service.record(
        action="backup_job.replace", request=request, user_id=int(user["id"]),
        entity_type="backup_job", entity_id=job["id"],
        metadata={"company_id": job["company_id"], "name": job["name"], "found_job_id": job_id},
    )
    return _response(job)


@router.get(
    "/api/backup-discovery",
    response_model=BackupDiscoverySettings,
    summary="Settings for backup jobs the RMM agent finds",
)
async def get_backup_discovery(
    _: dict[str, Any] = Depends(require_super_admin),
) -> BackupDiscoverySettings:
    return BackupDiscoverySettings(**await rmm_backups.get_settings())


@router.put(
    "/api/backup-discovery",
    response_model=BackupDiscoverySettings,
    summary="Change the settings for backup jobs the RMM agent finds",
)
async def update_backup_discovery(
    payload: BackupDiscoverySettings,
    request: Request,
    user: dict[str, Any] = Depends(require_super_admin),
) -> BackupDiscoverySettings:
    before = await rmm_backups.get_settings()
    after = await rmm_backups.save_settings(
        enabled=payload.enabled, alert_no_success_days=payload.alert_no_success_days, user_id=int(user["id"]),
    )
    await audit_service.record(
        action="backup_discovery.configure", request=request, user_id=int(user["id"]),
        entity_type="backup_discovery", before=before, after=after,
    )
    return BackupDiscoverySettings(**after)
