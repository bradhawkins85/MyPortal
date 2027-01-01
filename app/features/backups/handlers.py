"""Backup admin handlers for the ``backups`` feature pack."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, status
from starlette.datastructures import FormData

from app.security.flash import flash_redirect


def _main():
    from app import main as main_module

    return main_module


def _backup_status_webhook_url(request: Request) -> str:
    from app.core.config import get_settings

    settings = get_settings()
    if settings.portal_url:
        base = str(settings.portal_url).rstrip("/")
    else:
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
        base = f"{scheme}://{request.url.netloc}"
    return f"{base}/api/backup-status"


def _current_company_id(request: Request, user: dict[str, Any]) -> int:
    """The company selected in the portal, which every backup history action is limited to."""
    try:
        return int(getattr(request.state, "active_company_id", None) or user.get("company_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No active company") from None


async def _current_company_job(request: Request, user: dict[str, Any], job_id: int) -> dict[str, Any] | None:
    """The job, or ``None`` when it doesn't exist or belongs to another company."""
    from app.services import backup_jobs as backup_jobs_service

    company_id = _current_company_id(request, user)
    job = await backup_jobs_service.get_job(job_id)
    return job if job and int(job["company_id"]) == company_id else None


def _show_historical(request: Request) -> bool:
    return request.query_params.get("historical") == "1"


def _extract_backup_job_form(form: FormData) -> dict[str, Any]:
    def _parse_alert_days(key: str) -> int | None:
        raw = (form.get(key) or "").strip()
        if not raw:
            return None
        try:
            val = int(raw)
            return val if val > 0 else None
        except (TypeError, ValueError):
            return None

    return {
        "name": (form.get("name") or "").strip(),
        "description": (form.get("description") or "").strip() or None,
        "is_active": form.get("is_active") in {"on", "true", "1", "yes"},
        "pass_protection": form.get("pass_protection") in {"on", "true", "1", "yes"},
        "alert_no_success_days": _parse_alert_days("alert_no_success_days"),
        "alert_fail_days": _parse_alert_days("alert_fail_days"),
        "alert_unknown_days": _parse_alert_days("alert_unknown_days"),
    }


async def admin_backup_jobs_page(request: Request):
    from app.services import backup_jobs as backup_jobs_service
    from app.services import rmm_backups

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect

    company_id = _current_company_id(request, user)
    status_filter = (request.query_params.get("status_filter") or "").strip().lower()
    historical = _show_historical(request)

    jobs = await backup_jobs_service.list_jobs_with_latest(
        company_id=company_id, include_inactive=True, include_archived=historical
    )
    # Jobs a found one can replace: those the RMM agent doesn't check.
    replaceable = [{"id": job["id"], "name": job["name"]} for job in jobs if not job.get("source") and not job.get("archived_at")]
    if status_filter and status_filter in backup_jobs_service.KNOWN_STATUSES:
        jobs = [job for job in jobs if job.get("today_status") == status_filter]
    jobs = [{**job, "found": rmm_backups.describe(job), "on_server": backup_jobs_service.on_server(job)} for job in jobs]

    summary = backup_jobs_service.summarise_jobs(jobs)

    job_id_param = request.query_params.get("jobId")
    editing_job: dict[str, Any] | None = None
    if job_id_param:
        try:
            editing_job = await _current_company_job(request, user, int(job_id_param))
        except (TypeError, ValueError):
            editing_job = None

    extra = {
        "title": "Backup history",
        "backup_jobs": jobs,
        "backup_jobs_summary": summary,
        "backup_status_definitions": backup_jobs_service.STATUS_DEFINITIONS,
        "backup_status_default": backup_jobs_service.DEFAULT_STATUS,
        "backup_status_filter": status_filter,
        "backup_historical": historical,
        "backup_editing_job": editing_job,
        "backup_status_url": _backup_status_webhook_url(request),
        "backup_replaceable": replaceable,
        "backup_discovery": await rmm_backups.get_settings(),
        "backup_discovery_max_days": rmm_backups.MAX_ALERT_DAYS,
    }
    return await _main()._render_template("admin/backup_jobs.html", request, user, extra=extra)


async def admin_backup_summary_page(request: Request):
    from app.repositories import companies as company_repo
    from app.services import backup_jobs as backup_jobs_service

    user, redirect = await _main()._require_menu_page_access(
        request,
        "menu.admin.backup_summary",
        detail="Backup summary access required",
    )
    if redirect:
        return redirect

    company_filter_raw = (request.query_params.get("company_id") or "").strip()
    status_filter = (request.query_params.get("status_filter") or "").strip().lower()
    historical = _show_historical(request)
    requested_company_filter: int | None = None
    if company_filter_raw:
        try:
            requested_company_filter = int(company_filter_raw)
        except ValueError:
            requested_company_filter = None

    is_super_admin = bool((user or {}).get("is_super_admin"))
    active_company_id = getattr(request.state, "active_company_id", None) or (user or {}).get("company_id")
    if is_super_admin:
        company_filter = requested_company_filter
    else:
        try:
            company_filter = int(active_company_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Active company required")

    jobs = await backup_jobs_service.list_jobs_with_latest(
        company_id=company_filter, include_inactive=True, include_archived=historical
    )
    if status_filter and status_filter in backup_jobs_service.KNOWN_STATUSES:
        jobs = [job for job in jobs if job.get("today_status") == status_filter]

    summary = backup_jobs_service.summarise_jobs(jobs)
    companies = await company_repo.list_companies()
    if not is_super_admin:
        scoped_companies = []
        for company in companies:
            try:
                company_id = int(company.get("id"))
            except (TypeError, ValueError):
                continue
            if company_id == company_filter:
                scoped_companies.append(company)
        companies = scoped_companies
    company_lookup = {
        int(company["id"]): company.get("name")
        for company in companies
        if company.get("id") is not None
    }

    history = await backup_jobs_service.build_history_grid(
        company_id=company_filter, days=14, include_inactive=True, include_archived=historical
    )

    extra = {
        "title": "Backup Summary",
        "backup_jobs": jobs,
        "backup_jobs_summary": summary,
        "backup_status_definitions": backup_jobs_service.STATUS_DEFINITIONS,
        "backup_status_default": backup_jobs_service.DEFAULT_STATUS,
        "backup_companies": companies,
        "backup_company_lookup": company_lookup,
        "backup_company_filter": company_filter,
        "backup_status_filter": status_filter,
        "backup_historical": historical,
        "backup_history": history,
    }
    return await _main()._render_template("admin/backup_summary.html", request, user, extra=extra)


async def admin_create_backup_job(request: Request):
    from app.services import audit as audit_service
    from app.services import backup_jobs as backup_jobs_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    company_id = _current_company_id(request, user)
    form = await request.form()
    payload = _extract_backup_job_form(form)
    try:
        job = await backup_jobs_service.create_job(
            company_id=company_id,
            name=payload["name"],
            description=payload["description"],
            is_active=payload["is_active"],
            created_by=int(user.get("id")) if user.get("id") else None,
            alert_no_success_days=payload["alert_no_success_days"],
            alert_fail_days=payload["alert_fail_days"],
            alert_unknown_days=payload["alert_unknown_days"],
            pass_protection=payload["pass_protection"],
        )
    except ValueError as exc:
        return flash_redirect("/admin/backup-jobs", str(exc), "error")
    await audit_service.log_action(
        action="backup_job.create",
        user_id=user.get("id"),
        entity_type="backup_job",
        entity_id=job["id"],
        metadata={"company_id": job["company_id"], "name": job["name"]},
        request=request,
    )
    return flash_redirect("/admin/backup-jobs", "Backup job created.", "success")


async def admin_update_backup_job(request: Request, job_id: int):
    from app.services import audit as audit_service
    from app.services import backup_jobs as backup_jobs_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await _current_company_job(request, user, job_id):
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    form = await request.form()
    payload = _extract_backup_job_form(form)
    try:
        updated = await backup_jobs_service.update_job(
            job_id,
            name=payload["name"],
            description=payload["description"],
            is_active=payload["is_active"],
            alert_no_success_days=payload["alert_no_success_days"],
            alert_fail_days=payload["alert_fail_days"],
            alert_unknown_days=payload["alert_unknown_days"],
            clear_alert_no_success_days=payload["alert_no_success_days"] is None,
            clear_alert_fail_days=payload["alert_fail_days"] is None,
            clear_alert_unknown_days=payload["alert_unknown_days"] is None,
            pass_protection=payload["pass_protection"],
        )
    except ValueError as exc:
        return flash_redirect(f"/admin/backup-jobs?jobId={int(job_id)}", str(exc), "error")
    if not updated:
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    await audit_service.log_action(
        action="backup_job.update",
        user_id=user.get("id"),
        entity_type="backup_job",
        entity_id=job_id,
        metadata={
            "company_id": updated["company_id"],
            "name": updated["name"],
            "is_active": updated["is_active"],
        },
        request=request,
    )
    return flash_redirect("/admin/backup-jobs", "Backup job updated.", "success")


async def admin_delete_backup_job(request: Request, job_id: int):
    from app.services import audit as audit_service
    from app.services import backup_jobs as backup_jobs_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    job = await _current_company_job(request, user, job_id)
    if not job:
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    await backup_jobs_service.delete_job(job_id)
    await audit_service.log_action(
        action="backup_job.delete",
        user_id=user.get("id"),
        entity_type="backup_job",
        entity_id=job_id,
        metadata={"company_id": job["company_id"], "name": job["name"]},
        request=request,
    )
    message = f"{job['name']} is deleted."
    if backup_jobs_service.on_server(job):
        message += " If the next check still finds it, it's added again as a new job."
    return flash_redirect(await _list_url(request), message, "success")


async def _list_url(request: Request) -> str:
    """Back to the list as it was, with or without historical jobs."""
    historical = (await request.form()).get("historical") == "1"
    return "/admin/backup-jobs?historical=1" if historical else "/admin/backup-jobs"


async def admin_archive_backup_job(request: Request, job_id: int):
    from app.services import audit as audit_service
    from app.services import backup_jobs as backup_jobs_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    archive = (await request.form()).get("archived") == "1"
    before = await _current_company_job(request, user, job_id)
    if not before:
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    if archive:
        after = await backup_jobs_service.archive_job(job_id)
    else:
        after = await backup_jobs_service.restore_job(job_id)
    active = bool(after and after["is_active"])
    await audit_service.record(
        action="backup_job.archive" if archive else "backup_job.restore",
        request=request,
        user_id=user.get("id"),
        entity_type="backup_job",
        entity_id=job_id,
        before={"archived": bool(before.get("archived_at")), "is_active": before["is_active"]},
        after={"archived": archive, "is_active": active},
        metadata={"company_id": before["company_id"], "name": before["name"]},
    )
    if archive:
        message = f"{before['name']} is archived. It won't raise tickets. Tick Show historical to see it."
    elif active:
        message = f"{before['name']} is restored and monitored again."
    else:
        message = f"{before['name']} is restored. It's disabled, as it was before."
    return flash_redirect(await _list_url(request), message, "success")


async def admin_regenerate_backup_job_token(request: Request, job_id: int):
    from app.services import audit as audit_service
    from app.services import backup_jobs as backup_jobs_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await _current_company_job(request, user, job_id):
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    updated = await backup_jobs_service.regenerate_token(job_id)
    if not updated:
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    await audit_service.log_action(
        action="backup_job.regenerate_token",
        user_id=user.get("id"),
        entity_type="backup_job",
        entity_id=job_id,
        request=request,
    )
    return flash_redirect(f"/admin/backup-jobs?jobId={int(job_id)}", "Token regenerated.", "success")


async def admin_set_backup_job_active(request: Request, job_id: int):
    from app.services import audit as audit_service
    from app.services import backup_jobs as backup_jobs_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    active = (await request.form()).get("active") == "1"
    before = await _current_company_job(request, user, job_id)
    if not before:
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    try:
        await backup_jobs_service.update_job(job_id, is_active=active)
    except ValueError as exc:
        return flash_redirect("/admin/backup-jobs", str(exc), "error")
    await audit_service.record(
        action="backup_job.enable" if active else "backup_job.disable",
        request=request,
        user_id=user.get("id"),
        entity_type="backup_job",
        entity_id=job_id,
        before={"is_active": before["is_active"]},
        after={"is_active": active},
        metadata={"company_id": before["company_id"], "name": before["name"]},
    )
    message = (
        f"{before['name']} is monitored again." if active
        else f"{before['name']} is disabled. Its history is kept, and it won't raise tickets."
    )
    return flash_redirect("/admin/backup-jobs", message, "success")


async def admin_replace_backup_job(request: Request, job_id: int):
    from app.services import audit as audit_service
    from app.services import rmm_backups

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    if not await _current_company_job(request, user, job_id):
        return flash_redirect("/admin/backup-jobs", "Backup job not found.", "error")
    raw = str((await request.form()).get("existing_id") or "")
    if not raw.isdecimal():
        return flash_redirect("/admin/backup-jobs", "Choose the job to replace.", "error")
    try:
        job = await rmm_backups.replace_existing(job_id, int(raw))
    except (LookupError, ValueError) as exc:
        return flash_redirect("/admin/backup-jobs", f"{exc}.", "error")
    await audit_service.record(
        action="backup_job.replace",
        request=request,
        user_id=user.get("id"),
        entity_type="backup_job",
        entity_id=job["id"],
        metadata={"company_id": job["company_id"], "name": job["name"], "found_job_id": job_id},
    )
    return flash_redirect(
        "/admin/backup-jobs", f"{job['name']} is now checked by the RMM agent. You can remove its script.", "success"
    )


async def admin_save_backup_discovery(request: Request):
    from app.services import audit as audit_service
    from app.services import rmm_backups

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    days = str(form.get("alert_no_success_days") or "").strip()
    before = await rmm_backups.get_settings()
    try:
        after = await rmm_backups.save_settings(
            enabled=form.get("enabled") == "1",
            alert_no_success_days=(int(days) if days.isdecimal() else 0) if days else None,
            user_id=user.get("id"),
        )
    except ValueError as exc:
        return flash_redirect("/admin/backup-jobs", f"{exc}.", "error")
    await audit_service.record(
        action="backup_discovery.configure",
        request=request,
        user_id=user.get("id"),
        entity_type="backup_discovery",
        before=before,
        after=after,
    )
    message = (
        "Automatic backup checks are on. Connected servers are checked every hour." if after["enabled"]
        else "Automatic backup checks are off. The jobs already found stay in the list."
    )
    return flash_redirect("/admin/backup-jobs", message, "success")
