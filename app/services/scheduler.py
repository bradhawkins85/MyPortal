from __future__ import annotations

import asyncio
import functools
import inspect
import json
import os
import re
from contextlib import suppress
from asyncio.subprocess import PIPE
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from app.services.cron_expression import parse as parse_cron_expression

from app.core import module_capabilities
from app.core.config import get_settings
from app.core.database import db
from app.core.logging import log_error, log_info
from app.repositories import scheduled_tasks as scheduled_tasks_repo
from app.repositories import m365 as m365_repo
from app.services import asset_importer
from app.services import automations as automations_service
from app.services import chocolatey_catalog as chocolatey_catalog_service
from app.services import company_id_lookup
from app.services import imap as imap_service
from app.services import invoice_generator as invoice_generator_service
from app.services import m365 as m365_service
from app.services import mac_vendors as mac_vendors_service
from app.services import modules as modules_service
from app.services import products as products_service
from app.services import staff_importer
from app.services import (
    staff_onboarding_workflows as staff_onboarding_workflows_service,
)
from app.services import subscription_price_changes
from app.services import subscription_renewals
from app.services import tickets as tickets_service
from app.services import tray_installer as tray_installer_service
from app.services import unbill_time_entries as unbill_time_entries_service
from app.services import value_templates
from app.services import webhook_monitor
from app.services import system_update_history
from app.services.deployment_plan import build_deployment_plan
from app.services.component_availability import get_component_availability, rag_available
from app.services import xero as xero_service
from app.services import service_status as service_status_service
from app.services import ticket_shipment_tracking as shipment_watch_service
from app.services import backup_jobs as backup_jobs_service
from app.repositories import rag_index as rag_index_repo
from app.repositories import rag_relationships as rag_relationship_repo
from app.repositories import integration_modules as module_repo
from app.repositories import websites as websites_repo
from app.repositories import audit_logs as audit_logs_repo
from app.repositories import dmarc as dmarc_repo

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SYSTEM_UPDATE_LOCK = asyncio.Lock()
_OUTPUT_PREVIEW_LIMIT = 2000
_SYSTEM_UPDATE_FLAG_PATH = _PROJECT_ROOT / "var" / "state" / "system_update.flag"
_DOCKER_SYSTEM_UPDATE_MESSAGE = (
    "This installation runs in Docker and is upgraded from GitHub releases. "
    "Run 'sudo myportal-docker upgrade' on the Docker host, or enable automatic "
    "upgrades with 'sudo myportal-docker auto-upgrade on'."
)
_SYSTEM_UPDATE_NOT_AVAILABLE_MESSAGE = (
    "No GitHub update available; upgrade was not scheduled."
)
_DEFAULT_UPGRADE_MODE = "graceful"
_VALID_UPGRADE_MODES = {"graceful", "rolling", "restart"}
COMMANDS_BY_MODULE = module_capabilities.COMMANDS_BY_MODULE
# Flag file that ``scripts/upgrade.sh`` writes when it pulls a
# feature-pack-only diff.  The scheduler polls it on a short interval
# and reloads each listed slug in-process so the running app picks up
# the new on-disk code without a service restart.  See
# ``docs/wiki/developer/Feature Packs.md``.
_FEATURE_PACK_RELOAD_FLAG_PATH = (
    _PROJECT_ROOT / "var" / "state" / "feature_pack_reload.flag"
)
_FEATURE_PACK_RELOAD_RESULT_PATH = (
    _PROJECT_ROOT / "var" / "state" / "feature_pack_reload.result"
)
_FEATURE_PACK_RELOAD_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,160}\Z")
_DEFAULT_CONTROL_CHECKOUTS = ("/opt/myportal", "/opt/myportal/control")
_GIT_REVISION_RE = re.compile(r"[0-9a-f]{40,64}\Z")


def _release_revision() -> str | None:
    """Return the revision of an immutable release, or ``None`` for a checkout."""

    if (_PROJECT_ROOT / ".git").exists():
        return None
    try:
        value = (_PROJECT_ROOT / "version.txt").read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if not _GIT_REVISION_RE.fullmatch(value):
        # scripts/upgrade.sh names each release directory after its revision.
        name = _PROJECT_ROOT.resolve().name
        value = name if _GIT_REVISION_RE.fullmatch(name) else ""
    if not value:
        return None
    return _published_revision(value) or value


def _published_revision(release_revision: str) -> str | None:
    """Return the revision published into a running release without a restart.

    Template, static, feature-pack and additive-migration upgrades update the
    serving workers in place, so their release directory and ``version.txt``
    still name the revision they started from. scripts/upgrade.sh records the
    newer revision, and the releases whose workers carry it, in
    ``var/state/published_revision``.
    """

    try:
        text = (_PROJECT_ROOT / "var" / "state" / "published_revision").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            fields[key.strip()] = value.strip()
    revision = fields.get("revision", "")
    if not _GIT_REVISION_RE.fullmatch(revision):
        return None
    if release_revision not in fields.get("bases", "").split():
        return None
    return revision


def _git_context() -> tuple[Path, list[str]]:
    """Return the directory and options for Git queries about this deployment.

    A development checkout is queried directly. Immutable releases carry no
    ``.git`` directory, so they query the root-owned control checkout named by
    ``MYPORTAL_CONTROL_CHECKOUT`` (read-only; safe.directory is scoped to this
    one command because the service account does not own that checkout).
    """

    if (_PROJECT_ROOT / ".git").exists():
        return _PROJECT_ROOT, []
    configured = os.getenv("MYPORTAL_CONTROL_CHECKOUT", "").strip()
    # Older installations predate the setting; they were cloned into
    # /opt/myportal, and the installation guide now uses /opt/myportal/control.
    for control in (configured, *_DEFAULT_CONTROL_CHECKOUTS):
        if control and (Path(control) / ".git").exists():
            return Path(control), ["-c", f"safe.directory={control}"]
    return _PROJECT_ROOT, []
_FEATURE_PACK_SLUG_RE = re.compile(r"[a-z][a-z0-9_]*\Z")

# Directory prefix used to detect changes that are isolated to a single
# feature pack (see ``app/core/features.py``).  When every file in a
# ``system_update`` diff lives under ``app/features/<slug>/`` and each
# touched pack is currently loaded, the update is applied via the
# in-process feature-pack reload API instead of restarting the whole
# application.  The ``PACK.version`` literal is read for logging only —
# it is no longer a gate, so forgetting to bump it does not block
# hot-reload.
_FEATURE_PACKS_DIR_PREFIX = "app/features/"

# Matches ``version="1.2.3"`` / ``version='1.2.3'`` in a feature pack's
# ``__init__.py`` ``PACK = FeaturePack(...)`` declaration.  Captured
# for diagnostic logging on hot-reload; packs that compute ``version``
# dynamically simply get an empty match and fall through to the normal
# full-restart upgrade path.
_PACK_VERSION_RE = re.compile(r"""version\s*=\s*['"]([^'"]+)['"]""")


# Mapping of module slug -> set of scheduled task commands that require that module.
# Used to filter available commands in the UI and to disable tasks when a module is disabled.
def _normalise_upgrade_mode(value: str | None) -> str:
    if not value:
        return _DEFAULT_UPGRADE_MODE
    mode = value.strip().lower()
    return mode if mode in _VALID_UPGRADE_MODES else _DEFAULT_UPGRADE_MODE


def _truncate_output(payload: str | bytes | None) -> str | None:
    if payload is None:
        return None
    if isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    else:
        text = payload
    text = text.strip()
    if not text:
        return None
    if len(text) <= _OUTPUT_PREVIEW_LIMIT:
        return text
    return text[: _OUTPUT_PREVIEW_LIMIT - 1] + "\u2026"


def _normalise_cron_day_field(day_field: str) -> str:
    parts = [part.strip() for part in day_field.split(",")]
    normalised_parts = ["last" if part.upper() == "L" else part for part in parts]
    return ",".join(normalised_parts)


def _is_rag_command(command: object) -> bool:
    """Return True for scheduled commands owned by the RAG feature pack."""

    return str(command or "").startswith("rag_")


def _slot_gated(func: Any) -> Any:
    """Wrap a job so it does nothing on the blue/green standby slot.

    Coroutine functions stay coroutines and plain functions stay plain, so
    APScheduler keeps running sync jobs in its executor instead of on the loop.
    """
    if getattr(func, "_slot_gated", False) or not callable(func):
        return func
    from app.services import deployment_slot

    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def gated_async(*args: Any, **kwargs: Any) -> Any:
            if not deployment_slot.is_serving_slot():
                return None
            return await func(*args, **kwargs)

        gated_async._slot_gated = True  # type: ignore[attr-defined]
        return gated_async

    @functools.wraps(func)
    def gated(*args: Any, **kwargs: Any) -> Any:
        if not deployment_slot.is_serving_slot():
            return None
        return func(*args, **kwargs)

    gated._slot_gated = True  # type: ignore[attr-defined]
    return gated


_MISFIRE_GRACE_SECONDS = 3600


class _SlotGatedScheduler(AsyncIOScheduler):
    """Scheduler whose jobs only run on the slot nginx routes traffic to.

    After a blue/green cutover the previous slot stays up for rollback on the
    old release; without this gate its jobs keep running stale code.
    """

    def add_job(self, func: Any, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        return super().add_job(_slot_gated(func), *args, **kwargs)


class SchedulerService:
    def __init__(self) -> None:
        settings = get_settings()
        # Without a grace time, a job whose start is over a second late (a busy
        # moment is enough) is skipped until its next turn: a day for a daily one.
        self._scheduler = _SlotGatedScheduler(
            timezone=settings.default_timezone,
            job_defaults={
                "coalesce": True,
                "misfire_grace_time": _MISFIRE_GRACE_SECONDS,
            },
        )
        self._started = False
        self._refresh_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._started:
            return
        self._scheduler.start()
        self._started = True
        automations_service.accept_automation_runs()
        from app.services.website_check_worker import website_check_worker
        self._scheduler.add_job(
            website_check_worker.run_once, "interval",
            seconds=get_settings().website_check_poll_seconds,
            id="website-check-worker", max_instances=1, coalesce=True,
            next_run_time=datetime.now(timezone.utc), replace_existing=True,
        )
        self._register_spam_purge_job()
        self._register_wol_job()
        await self._ensure_monitoring_jobs()
        self._start_refresh_task()
        log_info("Scheduler started")

    async def stop(self) -> None:
        if not self._started:
            return
        await self._await_refresh_task()
        self._scheduler.pause()
        await automations_service.stop_running_automations()
        self._scheduler.shutdown(wait=True)
        await staff_onboarding_workflows_service.stop_active_runs()
        self._started = False
        log_info("Scheduler stopped")

    def _register_spam_purge_job(self) -> None:
        """Register the in-app M365 spam purge poller.

        Polls ``m365_spam_purge.process_queued()`` on a fixed interval so
        that queued search/purge requests are handled without requiring a
        separate cron or CLI worker process.  The ``singleton_run`` lease
        ensures that only one blue/green instance processes the queue at a
        time, preventing duplicate SCC calls.

        Disable by setting ``M365_SPAM_PURGE_POLL_SECONDS=0`` in the
        environment (falls back to an external cron job if needed).
        """
        settings = get_settings()
        poll_seconds = settings.m365_spam_purge_poll_seconds
        if poll_seconds <= 0:
            log_info("M365 spam purge in-app poller disabled")
            return

        from app.services.singleton_jobs import singleton_run

        @singleton_run("m365_spam_purge", ttl_seconds=max(poll_seconds * 10, 120))
        async def _poll_spam_purge() -> None:
            from app.services import m365_spam_purge as purge_service

            try:
                processed = await purge_service.process_queued()
                if processed:
                    log_info("M365 spam purge: processed queued requests", count=processed)
            except Exception as exc:
                log_error("M365 spam purge poller error", error=str(exc))

        self._scheduler.add_job(
            _poll_spam_purge,
            "interval",
            seconds=poll_seconds,
            id="m365-spam-purge-worker",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc),
            replace_existing=True,
        )
        log_info("M365 spam purge in-app poller registered", interval_seconds=poll_seconds)

    def _register_wol_job(self) -> None:
        """Register the Wake-on-LAN outcome checker.

        Polls ``wol.check_pending_attempts()`` on a short interval so a WoL
        attempt's pending/awaiting state is resolved (awake / timeout) without
        a separate worker. The ``singleton_run`` lease keeps one blue/green
        instance processing at a time.
        """

        from app.services.singleton_jobs import singleton_run

        @singleton_run("wol_outcome_check", ttl_seconds=60)
        async def _check_wol() -> None:
            from app.services import wol as wol_service

            try:
                resolved = await wol_service.check_pending_attempts()
                if resolved:
                    log_info("WoL outcome checker: resolved attempts", count=resolved)
            except Exception as exc:  # noqa: BLE001 - keep the poller alive
                log_error("WoL outcome checker error", error=str(exc))

        self._scheduler.add_job(
            _check_wol,
            "interval",
            seconds=20,
            id="wol-outcome-checker",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc),
            replace_existing=True,
        )
        log_info("WoL outcome checker registered", interval_seconds=20)

    async def refresh(self) -> None:
        if not self._started:
            return
        tasks = await scheduled_tasks_repo.list_active_tasks()
        module_rows = {
            str(row.get("slug") or ""): row for row in await module_repo.list_modules()
        }
        availability = get_component_availability()
        registered = 0
        rag_enabled = rag_available()
        # Only once everything is loaded: a task due while waiting on the
        # database would otherwise be missed.
        for job in list(self._scheduler.get_jobs()):
            if job.id and job.id.startswith("scheduled-task-"):
                job.remove()
        for task in tasks:
            if not rag_enabled and _is_rag_command(task.get("command")):
                continue
            owners = module_capabilities.modules_for_command(str(task.get("command") or ""))
            # Shared commands remain usable while at least one owner is both
            # deployment-available and operationally enabled.
            if owners and not any(
                availability.module_enabled(module_rows.get(owner, {"slug": owner}))
                for owner in owners
            ):
                continue
            trigger = self._build_trigger(task)
            if not trigger:
                continue
            self._scheduler.add_job(
                self._run_task,
                trigger=trigger,
                args=[task],
                id=f"scheduled-task-{task['id']}",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            registered += 1
        log_info("Scheduler tasks loaded", count=registered)
        await self._ensure_monitoring_jobs()

    def _track_refresh_task(self, task: asyncio.Task[None]) -> None:
        self._refresh_task = task
        task.add_done_callback(self._handle_refresh_completion)

    def _handle_refresh_completion(self, task: asyncio.Task[None]) -> None:
        try:
            task.result()
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Scheduler refresh failed", error=str(exc))
        finally:
            if self._refresh_task is task:
                self._refresh_task = None

    def _start_refresh_task(self) -> None:
        task = asyncio.create_task(self.refresh())
        self._track_refresh_task(task)

    async def _await_refresh_task(self) -> None:
        task = self._refresh_task
        self._refresh_task = None
        if not task:
            return
        try:
            await task
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Scheduler refresh failed during shutdown", error=str(exc))

    async def _ensure_monitoring_jobs(self) -> None:
        if not self._started:
            return
        if not self._scheduler.get_job("webhook-monitor"):
            self._scheduler.add_job(
                self._run_webhook_monitor,
                "interval",
                seconds=60,
                id="webhook-monitor",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("rustdesk-conversion"):
            self._scheduler.add_job(
                self._run_rustdesk_conversion,
                "interval",
                minutes=5,
                id="rustdesk-conversion",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("webhook-cleanup"):
            self._scheduler.add_job(
                self._run_webhook_cleanup,
                "interval",
                hours=1,
                id="webhook-cleanup",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("erasure-ledger-reconcile"):
            from app.services import erasure_ledger

            self._scheduler.add_job(
                self._run_erasure_ledger_reconcile,
                "interval",
                seconds=erasure_ledger.RECONCILE_INTERVAL_SECONDS,
                id="erasure-ledger-reconcile",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("marketing-campaign-runner"):
            self._scheduler.add_job(
                self._run_marketing_campaign_runner,
                "interval",
                seconds=60,
                id="marketing-campaign-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("automation-runner"):
            self._scheduler.add_job(
                self._run_automation_runner,
                "interval",
                seconds=60,
                id="automation-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("staff-workflow-due-runner"):
            self._scheduler.add_job(
                self._run_staff_workflow_due_runner,
                "interval",
                seconds=60,
                id="staff-workflow-due-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("staff-workflow-license-resume-runner"):
            self._scheduler.add_job(
                self._run_staff_workflow_license_resume_runner,
                "interval",
                seconds=60,
                id="staff-workflow-license-resume-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("staff-workflow-recovery-runner"):
            self._scheduler.add_job(
                self._run_staff_workflow_recovery_runner,
                "interval",
                seconds=60,
                id="staff-workflow-recovery-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("staff-workflow-escalation-runner"):
            self._scheduler.add_job(
                self._run_staff_workflow_escalation_runner,
                "interval",
                minutes=15,
                id="staff-workflow-escalation-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("staff-workflow-script-runner"):
            self._scheduler.add_job(
                self._run_staff_workflow_script_runner,
                "interval",
                seconds=30,
                id="staff-workflow-script-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("staff-workflow-suspension-runner"):
            self._scheduler.add_job(
                self._run_staff_workflow_suspension_runner,
                "interval",
                seconds=60,
                id="staff-workflow-suspension-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("service-status-ai-lookup"):
            self._scheduler.add_job(
                self._run_service_status_ai_lookup,
                "interval",
                seconds=60,
                id="service-status-ai-lookup",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("ticket-shipment-watch-runner"):
            self._scheduler.add_job(
                self._run_ticket_shipment_watch_runner,
                "interval",
                seconds=60,
                id="ticket-shipment-watch-runner",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Run M365 credential renewal check daily at 03:00
        if not self._scheduler.get_job("m365-credential-renewal"):
            self._scheduler.add_job(
                self._run_m365_credential_renewal,
                CronTrigger(hour=3, minute=0, timezone=self._scheduler.timezone),
                id="m365-credential-renewal",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Check Microsoft 365 policy standards every four hours, alerting on
        # drift and applying remediate-mode standards.
        if not self._scheduler.get_job("m365-standards-run"):
            self._scheduler.add_job(
                self._run_m365_standards,
                "interval",
                hours=4,
                id="m365-standards-run",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Daily Huntress snapshot sync (04:00 store-local). Pulls EDR / ITDR /
        # SAT / SIEM / SOC stats for every company linked to a Huntress org.
        if not self._scheduler.get_job("huntress-daily-sync"):
            self._scheduler.add_job(
                self._run_huntress_daily_sync,
                CronTrigger(hour=4, minute=0, timezone=self._scheduler.timezone),
                id="huntress-daily-sync",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Daily asset warranty lookup (05:15 store-local). Only assets not
        # checked within WARRANTY_LOOKUP_REFRESH_DAYS are sent to vendors.
        if not self._scheduler.get_job("asset-warranty-lookup"):
            self._scheduler.add_job(
                self._run_asset_warranty_lookup,
                CronTrigger(hour=5, minute=15, timezone=self._scheduler.timezone),
                id="asset-warranty-lookup",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Daily CPU age refresh (05:45 store-local): registers new processor
        # models and recalculates each asset's approximate age from the
        # launch dates recorded on Assets -> CPU launch dates.
        if not self._scheduler.get_job("asset-cpu-age-lookup"):
            self._scheduler.add_job(
                self._run_cpu_release_lookup,
                CronTrigger(hour=5, minute=45, timezone=self._scheduler.timezone),
                id="asset-cpu-age-lookup",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Seed an "unknown" event for every active backup job each morning so
        # missing reports remain visible. Runs at 00:05 store-local time.
        if not self._scheduler.get_job("backup-history-seed"):
            self._scheduler.add_job(
                self._run_backup_history_seed,
                CronTrigger(hour=0, minute=5, timezone=self._scheduler.timezone),
                id="backup-history-seed",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Check backup job alert thresholds and create tickets when exceeded.
        # Runs at midnight store-local time (after the seed task at 00:05).
        if not self._scheduler.get_job("backup-alert-check"):
            self._scheduler.add_job(
                self._run_backup_alert_check,
                CronTrigger(hour=0, minute=15, timezone=self._scheduler.timezone),
                id="backup-alert-check",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Reconcile Solidtime state on a configurable interval. The reconciler
        # is a no-op when the integration module is disabled or unconfigured.
        if not self._scheduler.get_job("solidtime-reconcile"):
            from app.services import solidtime as solidtime_service

            solidtime_interval_minutes = (
                await solidtime_service.get_reconcile_interval_minutes()
            )
            self._scheduler.add_job(
                self._run_solidtime_reconcile,
                "interval",
                minutes=solidtime_interval_minutes,
                id="solidtime-reconcile",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Poll the feature-pack reload flag written by scripts/upgrade.sh
        # when it pulls a pack-only diff. Reloads the listed packs
        # in-process so the running app picks up the new code without
        # restarting. See ``_consume_feature_pack_reload_flag``.
        if not self._scheduler.get_job("feature-pack-reload-flag"):
            self._scheduler.add_job(
                self._consume_feature_pack_reload_flag,
                "interval",
                seconds=30,
                id="feature-pack-reload-flag",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Prune audit log rows older than AUDIT_RETENTION_DAYS. Runs daily at
        # 02:00 store-local time. Disabled (no-op) when AUDIT_RETENTION_DAYS=0.
        if not self._scheduler.get_job("audit-log-prune"):
            self._scheduler.add_job(
                self._run_audit_log_prune,
                CronTrigger(hour=2, minute=0, timezone=self._scheduler.timezone),
                id="audit-log-prune",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Prune automation event checks (why an automation did or did not run)
        # older than 30 days. Daily at 02:20.
        if not self._scheduler.get_job("automation-event-checks-prune"):
            self._scheduler.add_job(
                self._run_automation_event_checks_prune,
                CronTrigger(hour=2, minute=20, timezone=self._scheduler.timezone),
                id="automation-event-checks-prune",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Prune RMM event log entries older than EVENT_LOG_RETENTION_DAYS from
        # the separate event log database, and move older entries' messages
        # into shared storage. Daily at 03:30; a no-op when that database is
        # not configured.
        if not self._scheduler.get_job("rmm-event-log-prune"):
            self._scheduler.add_job(
                self._run_event_log_prune,
                CronTrigger(hour=3, minute=30, timezone=self._scheduler.timezone),
                id="rmm-event-log-prune",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Remove asset power & sign-in sessions older than
        # ASSET_POWER_HISTORY_RETENTION_DAYS. No-op when it is 0 (keep forever).
        if not self._scheduler.get_job("asset-power-history-prune"):
            self._scheduler.add_job(
                self._run_asset_power_history_prune,
                CronTrigger(hour=3, minute=50, timezone=self._scheduler.timezone),
                id="asset-power-history-prune",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Prune RMM device stats older than STATS_RETENTION_DAYS from the
        # separate stats database. Daily at 03:45; a no-op when that database
        # is not configured or the setting is 0.
        if not self._scheduler.get_job("rmm-stats-prune"):
            self._scheduler.add_job(
                self._run_stats_prune,
                CronTrigger(hour=3, minute=45, timezone=self._scheduler.timezone),
                id="rmm-stats-prune",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        # Prune DMARC aggregate (RUA) and forensic (RUF) report rows older than
        # DMARC_RETENTION_DAYS. Runs daily at 04:15 store-local time. No-op when
        # DMARC_RETENTION_DAYS<=0. Mirrors the audit-log prune job above.
        # Rebuild AI text lessons from technicians' 👎 reasons and prune stored
        # AI output for deleted tickets. Daily at 03:20 store-local time.
        if not self._scheduler.get_job("ai-feedback-lessons"):
            self._scheduler.add_job(
                self._run_ai_feedback_lessons,
                CronTrigger(hour=3, minute=20, timezone=self._scheduler.timezone),
                id="ai-feedback-lessons",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        if not self._scheduler.get_job("dmarc-report-prune"):
            self._scheduler.add_job(
                self._run_dmarc_report_prune,
                CronTrigger(hour=4, minute=15, timezone=self._scheduler.timezone),
                id="dmarc-report-prune",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )

    async def _run_event_log_prune(self) -> None:
        """Prune old RMM event log entries, and compact ones stored before
        message de-duplication, on one worker at a time."""
        from app.services import rmm_event_logs

        async with db.acquire_lock("rmm_event_log_prune", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("RMM event log prune already running on another worker, skipping")
                return
            try:
                await rmm_event_logs.prune()
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("RMM event log prune failed", error=str(exc))

    async def _run_stats_prune(self) -> None:
        """Prune old RMM device stats on one worker at a time."""
        from app.services import rmm_checks

        if get_settings().stats_retention_days <= 0:
            return
        async with db.acquire_lock("rmm_stats_prune", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("RMM stats prune already running on another worker, skipping")
                return
            try:
                await rmm_checks.prune_stats()
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("RMM stats prune failed", error=str(exc))

    async def _run_asset_power_history_prune(self) -> None:
        """Prune old asset power & sign-in history on one worker at a time."""
        from app.repositories import asset_power as asset_power_repo

        if asset_power_repo.retention_days() <= 0:
            return
        async with db.acquire_lock("asset_power_history_prune", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("Asset power history prune already running on another worker, skipping")
                return
            try:
                removed = await asset_power_repo.prune()
                if removed:
                    log_info("Asset power history prune completed", removed=removed)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Asset power history prune failed", error=str(exc))

    async def _run_audit_log_prune(self) -> None:
        """Prune expired audit log rows with distributed lock.

        Calls ``audit_logs_repo.prune_audit_logs`` using the configured
        ``AUDIT_RETENTION_DAYS``. When the setting is 0, pruning is a no-op.
        """
        settings = get_settings()
        if settings.audit_retention_days == 0:
            return
        async with db.acquire_lock("audit_log_prune", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("Audit log prune already running on another worker, skipping")
                return
            try:
                removed = await audit_logs_repo.prune_audit_logs(
                    retention_days=settings.audit_retention_days,
                )
                if removed:
                    log_info(
                        "Audit log prune completed",
                        removed=removed,
                        retention_days=settings.audit_retention_days,
                    )
            except Exception as exc:
                log_error("Audit log prune failed", error=str(exc))

    async def _run_automation_event_checks_prune(self) -> None:
        """Drop automation event checks older than the retention window."""
        from app.repositories import automations as automation_repo

        async with db.acquire_lock("automation_event_checks_prune", timeout=1) as lock_acquired:
            if not lock_acquired:
                return
            try:
                await automation_repo.prune_event_checks(
                    datetime.now(timezone.utc)
                    - timedelta(days=automation_repo.EVENT_CHECK_RETENTION_DAYS)
                )
            except Exception as exc:
                log_error("Automation event checks prune failed", error=str(exc))

    async def _run_ai_feedback_lessons(self) -> None:
        """Rebuild AI text lessons on one worker at a time."""
        from app.services import ai_text_learning

        async with db.acquire_lock("ai_feedback_lessons", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("AI feedback lessons already running on another worker, skipping")
                return
            try:
                count = await ai_text_learning.refresh_lessons()
                log_info("AI feedback lessons rebuilt", active_lessons=count)
            except Exception as exc:  # pragma: no cover - defensive
                log_error("AI feedback lessons rebuild failed", error=str(exc))

    async def _run_dmarc_report_prune(self) -> None:
        """Prune expired DMARC report rows with a distributed lock.

        Daily job that removes rows from ``dmarc_forensic_reports`` and
        ``dmarc_reports`` older than ``DMARC_RETENTION_DAYS``.  Mirrors
        ``_run_audit_log_prune`` so a single worker runs the prune across a
        multi-process deployment.
        """
        settings = get_settings()
        if settings.dmarc_retention_days <= 0:
            return
        async with db.acquire_lock("dmarc_report_prune", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("DMARC report prune already running on another worker, skipping")
                return
            try:
                removed = await dmarc_repo.prune_reports(
                    retention_days=settings.dmarc_retention_days
                )
                if removed:
                    log_info(
                        "DMARC report prune completed",
                        removed=removed,
                        retention_days=settings.dmarc_retention_days,
                    )
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("DMARC report prune failed", error=str(exc))

    async def _run_webhook_monitor(self) -> None:
        """Run webhook monitoring with distributed lock to prevent duplicate execution."""
        async with db.acquire_lock("webhook_monitor", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("Webhook monitor already running on another worker, skipping")
                return
            await webhook_monitor.fail_stalled_events(timeout_seconds=600)
            await webhook_monitor.process_pending_events()

    async def _run_rustdesk_conversion(self) -> None:
        """Move RustDesk installs under Chocolatey, retrying failed devices with backoff."""
        async with db.acquire_lock("rustdesk_conversion", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("RustDesk conversion already running on another worker, skipping")
                return
            from app.services import rmm_rustdesk_conversion

            try:
                await rmm_rustdesk_conversion.process()
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("RustDesk conversion pass failed", error=str(exc))

    async def _run_webhook_cleanup(self) -> None:
        """Run webhook cleanup with distributed lock to prevent duplicate execution."""
        async with db.acquire_lock("webhook_cleanup", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info("Webhook cleanup already running on another worker, skipping")
                return
            from app.services import webhook_deletion_rules

            await webhook_deletion_rules.run_scheduled_rules()

    async def _run_automation_runner(self) -> None:
        """Run automation processing with distributed lock to prevent duplicate execution."""
        async with db.acquire_lock("automation_runner", timeout=1) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Automation runner already running on another worker, skipping"
                )
                return
            await automations_service.process_due_automations()

    async def _run_marketing_campaign_runner(self) -> None:
        """Send queued marketing campaign emails that are inside business hours."""
        async with db.acquire_lock("marketing_campaign_runner", timeout=1) as lock_acquired:
            if not lock_acquired:
                return
            from app.services import marketing_campaigns as marketing_campaigns_service

            result = await marketing_campaigns_service.process_due_sends()
            if any(result.values()):
                log_info("Marketing campaign runner processed recipients", **result)

    async def _run_erasure_ledger_reconcile(self) -> None:
        """Re-apply anonymisations undone by a database restored while running."""
        from app.services import erasure_ledger

        try:
            await erasure_ledger.reconcile(reason="scheduled")
        except Exception as exc:
            log_error("Erasure ledger check failed", error=type(exc).__name__)

    async def _run_staff_workflow_due_runner(self) -> None:
        """Run due approved staff workflow executions with distributed lock."""
        async with db.acquire_lock(
            "staff_workflow_due_runner", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Staff workflow due runner already running on another worker, skipping"
                )
                return
            result = (
                await staff_onboarding_workflows_service.process_due_approved_executions()
            )
            if result.get("processed", 0) or result.get("skipped", 0):
                log_info("Staff workflow due runner processed executions", **result)

    async def _run_staff_workflow_license_resume_runner(self) -> None:
        """Resume paused license-exhausted workflows when capacity becomes available."""
        async with db.acquire_lock(
            "staff_workflow_license_resume_runner", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Staff workflow license resume runner already running on another worker, skipping"
                )
                return
            result = (
                await staff_onboarding_workflows_service.process_paused_license_executions()
            )
            if result.get("resumed", 0) or result.get("skipped", 0):
                log_info(
                    "Staff workflow license resume runner processed executions",
                    **result,
                )

    async def _run_staff_workflow_recovery_runner(self) -> None:
        """Carry on workflows a restart or deployment cut off part-way through."""
        async with db.acquire_lock(
            "staff_workflow_recovery_runner", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                return
            result = (
                await staff_onboarding_workflows_service.recover_interrupted_executions()
            )
            if result.get("resumed", 0) or result.get("skipped", 0):
                log_info("Staff workflow recovery runner processed executions", **result)

    async def _run_staff_workflow_escalation_runner(self) -> None:
        """Raise tickets for approvals and external waits past their time limit."""
        async with db.acquire_lock(
            "staff_workflow_escalation_runner", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                return
            result = await staff_onboarding_workflows_service.escalate_overdue_workflows()
            if result.get("escalated", 0) or result.get("failed", 0):
                log_info("Staff workflow escalation runner raised tickets", **result)

    async def _run_staff_workflow_script_runner(self) -> None:
        """Resume workflows whose Run Script step has finished, retries or timed out."""
        async with db.acquire_lock(
            "staff_workflow_script_runner", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                return
            result = (
                await staff_onboarding_workflows_service.process_waiting_script_steps()
            )
            if result.get("resumed", 0) or result.get("skipped", 0):
                log_info("Staff workflow script runner processed executions", **result)

    async def _run_staff_workflow_suspension_runner(self) -> None:
        """Resume workflows whose Suspend Until step has reached its time."""
        async with db.acquire_lock(
            "staff_workflow_suspension_runner", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                return
            result = (
                await staff_onboarding_workflows_service.process_due_suspended_steps()
            )
            if result.get("resumed", 0) or result.get("skipped", 0):
                log_info("Staff workflow suspension runner processed executions", **result)

    async def _run_service_status_ai_lookup(self) -> None:
        """Run AI lookups for service status monitors with distributed lock."""
        async with db.acquire_lock(
            "service_status_ai_lookup", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Service status AI lookup already running on another worker, skipping"
                )
                return
            try:
                result = await service_status_service.run_ai_lookup_for_all_services()
                if result.get("checked", 0) or result.get("errors", 0):
                    log_info("Service status AI lookup completed", **result)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Service status AI lookup failed", error=str(exc))

    async def _run_ticket_shipment_watch_runner(self) -> None:
        """Poll due ticket shipment watches with distributed lock."""
        async with db.acquire_lock(
            "ticket_shipment_watch_runner", timeout=1
        ) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Ticket shipment watch runner already running on another worker, skipping"
                )
                return
            try:
                result = await shipment_watch_service.process_due_shipment_watches()
                if result.get("checked", 0) or result.get("errors", 0):
                    log_info("Ticket shipment watch runner completed", **result)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Ticket shipment watch runner failed", error=str(exc))

    async def _run_subscription_renewals(self) -> None:
        """Run subscription renewal reminders and invoicing with a distributed lock."""
        async with db.acquire_lock("subscription_renewals", timeout=5) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Subscription renewals already running on another worker, skipping"
                )
                return

            settings = get_settings()
            try:
                today = datetime.now(
                    ZoneInfo(str(settings.default_timezone or "UTC"))
                ).date()
            except Exception:  # pragma: no cover - defensive fallback
                today = datetime.now(timezone.utc).date()
            log_info("Starting subscription renewal processing", date=today)

            try:
                result = await subscription_renewals.create_renewal_invoices_for_date(
                    today
                )
                log_info("Subscription renewal processing completed", **result)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error(
                    "Subscription renewal processing failed",
                    date=today,
                    error=str(exc),
                )

    async def _run_m365_credential_renewal(self) -> None:
        """Renew expiring Microsoft 365 client secrets with distributed lock."""
        async with db.acquire_lock(
            "m365_credential_renewal", timeout=5
        ) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "M365 credential renewal already running on another worker, skipping"
                )
                return

            log_info("Starting M365 client secret renewal check")
            try:
                result = await m365_service.renew_expiring_client_secrets()
                log_info("M365 client secret renewal check completed", **result)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("M365 client secret renewal check failed", error=str(exc))

    async def _run_m365_standards(self) -> None:
        """Run Microsoft 365 policy standards with a distributed lock."""
        from app.services import m365_policies as m365_policies_service

        try:
            await m365_policies_service.run_standards_locked()
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("M365 standards run failed", error=str(exc))

    async def _run_huntress_daily_sync(self) -> None:
        """Refresh Huntress snapshots for every linked company."""
        async with db.acquire_lock("huntress_daily_sync", timeout=5) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Huntress daily sync already running on another worker, skipping"
                )
                return
            from app.services import huntress as huntress_service

            try:
                if not await huntress_service.is_module_enabled():
                    log_info("Huntress module disabled; skipping daily sync")
                    return
                result = await huntress_service.refresh_all_companies()
                log_info(
                    "Huntress daily sync completed",
                    status=result.get("status"),
                    refreshed=result.get("refreshed"),
                    skipped=result.get("skipped"),
                    failed=result.get("failed"),
                )
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Huntress daily sync failed", error=str(exc))

    async def _run_asset_warranty_lookup(self) -> None:
        """Look up vendor warranty dates for assets that are due a check."""
        async with db.acquire_lock("asset_warranty_lookup", timeout=5) as lock_acquired:
            if not lock_acquired:
                log_info("Asset warranty lookup already running on another worker, skipping")
                return
            from app.services import warranty_lookup

            try:
                await warranty_lookup.refresh_due_assets()
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Asset warranty lookup failed", error=str(exc))

    async def _run_cpu_release_lookup(self) -> None:
        """Register new processor models and refresh each asset's approximate age."""
        async with db.acquire_lock("cpu_release_lookup", timeout=5) as lock_acquired:
            if not lock_acquired:
                log_info("CPU age refresh already running on another worker, skipping")
                return
            from app.services import cpu_release_dates

            try:
                await cpu_release_dates.refresh()
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("CPU age refresh failed", error=str(exc))

    async def _run_backup_history_seed(self) -> None:
        """Seed daily 'unknown' backup events with distributed lock."""
        async with db.acquire_lock("backup_history_seed", timeout=5) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Backup history seed already running on another worker, skipping"
                )
                return
            try:
                inserted = await backup_jobs_service.seed_unknown_events_for_date()
                log_info("Backup history seed completed", inserted=inserted)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Backup history seed failed", error=str(exc))

    async def _run_backup_alert_check(self) -> None:
        """Check backup alert thresholds and create tickets with distributed lock."""
        async with db.acquire_lock("backup_alert_check", timeout=5) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Backup alert check already running on another worker, skipping"
                )
                return
            try:
                result = await backup_jobs_service.check_backup_alerts()
                log_info("Backup alert check completed", **result)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Backup alert check failed", error=str(exc))

    async def _run_solidtime_reconcile(self) -> None:
        """Pull Solidtime project / time entry updates with a distributed lock."""
        async with db.acquire_lock("solidtime_reconcile", timeout=5) as lock_acquired:
            if not lock_acquired:
                log_info(
                    "Solidtime reconcile already running on another worker, skipping"
                )
                return
            from app.services import solidtime as solidtime_service

            try:
                if not await solidtime_service.is_module_enabled():
                    return
                result = await solidtime_service.reconcile_once()
                log_info(
                    "Solidtime reconcile completed",
                    status=result.get("status"),
                    projects_pulled=result.get("projects_pulled"),
                    time_entries_pulled=result.get("time_entries_pulled"),
                    errors=result.get("errors"),
                )
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Solidtime reconcile failed", error=str(exc))

    def _build_trigger(self, task: dict[str, Any]) -> CronTrigger | None:
        try:
            minute, hour, day, month, day_of_week, year = parse_cron_expression(
                str(task["cron"])
            )
            return CronTrigger(
                minute=minute,
                hour=hour,
                day=_normalise_cron_day_field(day),
                month=month,
                day_of_week=day_of_week,
                year=year,
                timezone=self._scheduler.timezone,
            )
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error(
                "Failed to parse cron expression",
                task_id=task.get("id"),
                cron=task.get("cron"),
                error=str(exc),
            )
            return None

    async def _run_task(
        self, task: dict[str, Any], *, force_restart: bool = False
    ) -> None:
        task_id = task.get("id")
        command = task.get("command")

        if task_id is None:
            log_error("Scheduled task missing identifier", command=command)
            return

        # Use a distributed lock to ensure only one worker executes this task
        lock_name = f"scheduled_task_{task_id}"

        async with db.acquire_lock(lock_name, timeout=1) as lock_acquired:
            if not lock_acquired:
                # Another worker is already executing this task, skip silently
                return

            if _is_rag_command(command) and not rag_available():
                now = datetime.now(timezone.utc)
                await scheduled_tasks_repo.record_task_run(
                    int(task_id),
                    status="skipped",
                    started_at=now,
                    finished_at=now,
                    duration_ms=0,
                    details="RAG feature pack is disabled",
                )
                return

            # Admission is deliberately inside the execution lock.  A module
            # can be toggled after scheduler refresh but must never race into
            # dispatch.
            for module_slug in module_capabilities.modules_for_command(
                str(command or "")
            ):
                module = await module_repo.get_module(module_slug)
                if not module or not module.get("enabled"):
                    now = datetime.now(timezone.utc)
                    await scheduled_tasks_repo.record_task_run(
                        int(task_id),
                        status="skipped",
                        started_at=now,
                        finished_at=now,
                        duration_ms=0,
                        details=f"Module '{module_slug}' is disabled",
                    )
                    log_info(
                        "Scheduled task skipped: module disabled",
                        task_id=task_id,
                        command=command,
                        module=module_slug,
                    )
                    return

            if not force_restart:
                debounce_cutoff = datetime.now(timezone.utc) - timedelta(seconds=55)
                try:
                    recently_ran = await scheduled_tasks_repo.has_run_since(
                        int(task_id), debounce_cutoff
                    )
                except Exception as exc:  # pragma: no cover - keep scheduler resilient
                    recently_ran = False
                    log_error(
                        "Scheduled task duplicate-run check failed",
                        task_id=task_id,
                        command=command,
                        error=str(exc),
                    )
                if recently_ran:
                    log_info(
                        "Skipping duplicate scheduled task fire",
                        task_id=task_id,
                        command=command,
                    )
                    return

            log_info("Running scheduled task", task_id=task_id, command=command)
            started_at = datetime.now(timezone.utc)
            status = "succeeded"
            details: str | None = None

            try:
                if command == "update_mac_vendors":
                    details = json.dumps(
                        await mac_vendors_service.update_mac_vendors(), default=str
                    )
                elif command == "update_chocolatey_catalog":
                    details = json.dumps(
                        await chocolatey_catalog_service.refresh(), default=str
                    )
                elif command == "sync_staff":
                    company_id = task.get("company_id")
                    if company_id:
                        await staff_importer.import_contacts_for_company(
                            int(company_id)
                        )
                elif command == "sync_assets":
                    company_id = task.get("company_id")
                    if company_id:
                        await asset_importer.import_assets_for_company(int(company_id))
                elif command == "sync_tactical_assets":
                    company_id = task.get("company_id")
                    if company_id:
                        processed = (
                            await asset_importer.import_tactical_assets_for_company(
                                int(company_id)
                            )
                        )
                        details = json.dumps(
                            {"company_id": int(company_id), "processed": processed},
                            default=str,
                        )
                    else:
                        summary = await asset_importer.import_all_tactical_assets()
                        details = json.dumps(summary, default=str)
                elif command == "push_tactical_companies":
                    summary = await modules_service.push_companies_to_tacticalrmm()
                    details = json.dumps(summary, default=str)
                elif command == "pull_tactical_companies":
                    summary = await modules_service.pull_companies_from_tacticalrmm()
                    details = json.dumps(summary, default=str)
                elif command in {"sync_o365", "sync_m365_data"}:
                    company_id = task.get("company_id")
                    if company_id:
                        company_id_int = int(company_id)
                        licenses_sync_error: str | None = None
                        staff_summary = None
                        staff_sync_error: str | None = None
                        mailboxes_synced = 0
                        mailbox_sync_error: str | None = None
                        try:
                            await m365_service.sync_company_licenses(company_id_int)
                        except Exception as exc:  # noqa: BLE001
                            licenses_sync_error = str(exc)
                        try:
                            staff_summary = (
                                await staff_importer.import_m365_contacts_for_company(
                                    company_id_int
                                )
                            )
                        except Exception as exc:  # noqa: BLE001
                            staff_sync_error = str(exc)
                        try:
                            mailboxes_synced = await m365_service.sync_mailboxes(
                                company_id_int
                            )
                        except Exception as exc:  # noqa: BLE001
                            mailbox_sync_error = str(exc)
                        details = json.dumps(
                            {
                                "company_id": company_id_int,
                                "licenses_synced": licenses_sync_error is None,
                                "licenses_sync_error": licenses_sync_error,
                                "staff": (
                                    {
                                        "created": staff_summary.created,
                                        "updated": staff_summary.updated,
                                        "skipped": staff_summary.skipped,
                                        "removed": staff_summary.removed,
                                        "total": staff_summary.total,
                                    }
                                    if staff_summary is not None
                                    else None
                                ),
                                "staff_sync_error": staff_sync_error,
                                "mailboxes_synced": mailboxes_synced,
                                "mailbox_sync_error": mailbox_sync_error,
                            },
                            default=str,
                        )
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "sync_m365_licenses":
                    company_id = task.get("company_id")
                    if company_id:
                        company_id_int = int(company_id)
                        try:
                            await m365_service.sync_company_licenses(company_id_int)
                            details = json.dumps(
                                {"company_id": company_id_int, "licenses_synced": True},
                                default=str,
                            )
                        except Exception as exc:  # noqa: BLE001
                            status = "failed"
                            details = json.dumps(
                                {
                                    "company_id": company_id_int,
                                    "licenses_synced": False,
                                    "error": str(exc)
                                    or f"{type(exc).__name__} (no details)",
                                },
                                default=str,
                            )
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "sync_m365_contacts":
                    company_id = task.get("company_id")
                    if company_id:
                        company_id_int = int(company_id)
                        try:
                            staff_summary = (
                                await staff_importer.import_m365_contacts_for_company(
                                    company_id_int
                                )
                            )
                            details = json.dumps(
                                {
                                    "company_id": company_id_int,
                                    "staff": (
                                        {
                                            "created": staff_summary.created,
                                            "updated": staff_summary.updated,
                                            "skipped": staff_summary.skipped,
                                            "removed": staff_summary.removed,
                                            "total": staff_summary.total,
                                        }
                                        if staff_summary is not None
                                        else None
                                    ),
                                },
                                default=str,
                            )
                        except Exception as exc:  # noqa: BLE001
                            status = "failed"
                            details = json.dumps(
                                {
                                    "company_id": company_id_int,
                                    "staff_sync_error": str(exc)
                                    or f"{type(exc).__name__} (no details)",
                                },
                                default=str,
                            )
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "sync_m365_mailboxes":
                    company_id = task.get("company_id")
                    if company_id:
                        company_id_int = int(company_id)
                        try:
                            mailboxes_synced = await m365_service.sync_mailboxes(
                                company_id_int
                            )
                            details = json.dumps(
                                {
                                    "company_id": company_id_int,
                                    "mailboxes_synced": mailboxes_synced,
                                },
                                default=str,
                            )
                        except Exception as exc:  # noqa: BLE001
                            status = "failed"
                            error_msg = str(exc) or f"{type(exc).__name__} (no details)"
                            details = json.dumps(
                                {
                                    "company_id": company_id_int,
                                    "mailboxes_synced": 0,
                                    "error": error_msg,
                                },
                                default=str,
                            )
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "sync_m365_email_domains":
                    company_id = task.get("company_id")
                    if company_id:
                        result = await m365_service.sync_email_domains(int(company_id))
                        details = json.dumps(result, default=str)
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "sync_to_xero":
                    company_id = task.get("company_id")
                    if company_id:
                        result = await xero_service.sync_company(int(company_id))
                        if result:
                            details = json.dumps(result, default=str)
                            result_status = (
                                str(
                                    result.get("status")
                                    or result.get("event_status")
                                    or ""
                                )
                                .strip()
                                .lower()
                            )
                            if result_status in {"failed", "error", "partial"}:
                                status = "failed"
                            elif result_status == "skipped":
                                status = "skipped"
                        else:
                            details = None
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "sync_to_xero_auto_send":
                    company_id = task.get("company_id")
                    if company_id:
                        result = await xero_service.sync_company(
                            int(company_id), auto_send=True
                        )
                        if result:
                            details = json.dumps(result, default=str)
                            result_status = (
                                str(
                                    result.get("status")
                                    or result.get("event_status")
                                    or ""
                                )
                                .strip()
                                .lower()
                            )
                            if result_status in {"failed", "error", "partial"}:
                                status = "failed"
                            elif result_status == "skipped":
                                status = "skipped"
                        else:
                            details = None
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "generate_invoice":
                    company_id = task.get("company_id")
                    if company_id:
                        result = await invoice_generator_service.generate_invoice(
                            int(company_id)
                        )
                        if result:
                            details = json.dumps(result, default=str)
                            result_status = (
                                str(result.get("status") or "").strip().lower()
                            )
                            if result_status in {"failed", "error"}:
                                status = "failed"
                            elif result_status == "skipped":
                                status = "skipped"
                        else:
                            details = None
                    else:
                        status = "skipped"
                        details = "Company context required"
                elif command == "process_subscription_renewals":
                    if task.get("company_id") is not None:
                        status = "skipped"
                        details = "This task must target all companies"
                    else:
                        settings = get_settings()
                        try:
                            target_date = datetime.now(
                                ZoneInfo(str(settings.default_timezone or "UTC"))
                            ).date()
                        except Exception:  # pragma: no cover - defensive fallback
                            target_date = datetime.now(timezone.utc).date()
                        result = await subscription_renewals.create_renewal_invoices_for_date(
                            target_date
                        )
                        details = json.dumps(result, default=str)
                elif command == "unbill_time_entries":
                    company_id = task.get("company_id")
                    result = await unbill_time_entries_service.unbill_time_entries(
                        int(company_id) if company_id else None
                    )
                    if result:
                        details = json.dumps(result, default=str)
                        result_status = str(result.get("status") or "").strip().lower()
                        if result_status == "skipped":
                            status = "skipped"
                elif command == "refresh_company_ids":
                    company_id = task.get("company_id")
                    if company_id:
                        result = await company_id_lookup.lookup_missing_company_ids(
                            int(company_id)
                        )
                        details = json.dumps(result, default=str) if result else None
                    else:
                        result = (
                            await company_id_lookup.refresh_all_missing_company_ids()
                        )
                        details = json.dumps(result, default=str) if result else None
                elif command == "lookup_asset_warranties":
                    from app.services import warranty_lookup

                    company_id = task.get("company_id")
                    result = await warranty_lookup.refresh_due_assets(
                        int(company_id) if company_id else None
                    )
                    details = json.dumps(result, default=str)
                    if result.get("status") == "skipped":
                        status = "skipped"
                elif command == "lookup_cpu_release_dates":
                    from app.services import cpu_release_dates

                    result = await cpu_release_dates.refresh()
                    details = json.dumps(result, default=str)
                    if result.get("status") == "skipped":
                        status = "skipped"
                elif command == "sync_huntress":
                    from app.services import huntress as huntress_service
                    from app.repositories import companies as company_repo

                    company_id = task.get("company_id")
                    if company_id:
                        company = await company_repo.get_company_by_id(int(company_id))
                        if not company:
                            status = "skipped"
                            details = "Company not found"
                        elif not company.get("huntress_organization_id"):
                            status = "skipped"
                            details = "Company is not linked to a Huntress organisation"
                        else:
                            try:
                                result = await huntress_service.refresh_company(company)
                                details = (
                                    json.dumps(result, default=str) if result else None
                                )
                                result_status = str(result.get("status") or "").lower()
                                if result_status == "failed":
                                    status = "failed"
                                elif result_status == "skipped":
                                    status = "skipped"
                            except huntress_service.HuntressConfigurationError as exc:
                                status = "skipped"
                                details = str(exc)
                    else:
                        try:
                            result = await huntress_service.refresh_all_companies()
                            details = (
                                json.dumps(result, default=str) if result else None
                            )
                            result_status = str(result.get("status") or "").lower()
                            if result_status == "skipped":
                                status = "skipped"
                            elif result.get("failed"):
                                # Whole-run is "ok" but individual companies failed; keep ok status
                                pass
                        except huntress_service.HuntressConfigurationError as exc:
                            status = "skipped"
                            details = str(exc)
                elif command == "update_products":
                    await products_service.update_products_from_feed()
                elif command == "update_stock_feed":
                    await products_service.update_stock_feed()
                elif command == "system_update":
                    if force_restart:
                        output = await self.run_system_update(force_restart=True)
                    else:
                        output = await self.run_system_update(scheduled=True)
                    if output:
                        details = output
                    if output == _SYSTEM_UPDATE_NOT_AVAILABLE_MESSAGE:
                        status = "skipped"
                elif command == "update_tray_icon_installer":
                    settings = get_settings()
                    refresh_errors = {}
                    try:
                        updated_assets = await tray_installer_service.fetch_latest_tray_installers(
                            repo=settings.github_tray_msi_repo,
                            github_token=settings.github_token,
                        )
                    except Exception as exc:  # noqa: BLE001 - still refresh RMM builds
                        log_error("Failed to refresh the tray installers", error=str(exc))
                        updated_assets = {}
                        refresh_errors["assets"] = str(exc)
                    # The RMM agent the tray app installs ships in the same releases.
                    from app.services import rmm_agent_deploy

                    try:
                        updated_agent = await rmm_agent_deploy.fetch_latest_agent(
                            repo=settings.github_tray_msi_repo,
                            github_token=settings.github_token,
                        )
                    except Exception as exc:  # noqa: BLE001 - preserve tray download results
                        log_error("Failed to refresh the RMM agent builds", error=str(exc))
                        updated_agent = {}
                        refresh_errors["rmm_agent"] = str(exc)
                    if refresh_errors:
                        status = "failed"
                    details = json.dumps(
                        {
                            "repo": settings.github_tray_msi_repo,
                            "assets": updated_assets,
                            "rmm_agent": updated_agent,
                            "updated": any(updated_assets.values()) or any(updated_agent.values()),
                            **({"errors": refresh_errors} if refresh_errors else {}),
                        },
                        default=str,
                    )
                elif command == "rag_index_start":
                    active = await rag_index_repo.get_active_job()
                    if active:
                        status = "skipped"
                        details = json.dumps(
                            {
                                "active_job_id": active.get("id"),
                                "active_status": active.get("status"),
                            },
                            default=str,
                        )
                    else:
                        job_id = await rag_index_repo.create_job(source_type="all")
                        await rag_index_repo.update_job(
                            job_id,
                            status="running",
                            message="Indexing started by scheduled task.",
                            started=True,
                        )
                        try:
                            from app.services import agent as agent_service

                            await agent_service.execute_agent_query(
                                "",
                                {"id": 0, "is_super_admin": True},
                                allow_empty_query=True,
                                rag_index_job_id=job_id,
                                cleanup_rag_index=True,
                            )
                            final_status = (
                                "cancelled"
                                if await rag_index_repo.job_stop_requested(job_id)
                                else "completed"
                            )
                            final_message = (
                                "Indexing stopped by a scheduled/admin stop request."
                                if final_status == "cancelled"
                                else "Indexing completed by scheduled task."
                            )
                            await rag_index_repo.update_job(
                                job_id,
                                status=final_status,
                                message=final_message,
                                finished=True,
                            )
                            details = json.dumps(
                                {"job_id": job_id, "status": final_status}, default=str
                            )
                        except Exception as exc:
                            await rag_index_repo.update_job(
                                job_id, status="failed", message=str(exc), finished=True
                            )
                            raise
                elif command == "rag_index_incremental":
                    from app.services import rag_outbox
                    details = json.dumps(await rag_outbox.process_pending(), default=str)
                elif command == "rag_index_reconcile":
                    from app.services import rag_outbox
                    details = json.dumps(await rag_outbox.reconcile(), default=str)
                elif command == "rag_index_stop":
                    stopped = await rag_index_repo.request_all_active_job_stops()
                    details = json.dumps({"stop_requests": stopped}, default=str)
                elif command == "rag_matching_pause":
                    await rag_relationship_repo.set_matching_paused(True)
                    details = json.dumps({"paused": True}, default=str)
                elif command == "rag_matching_resume":
                    await rag_relationship_repo.set_matching_paused(False)
                    details = json.dumps({"paused": False}, default=str)
                elif command == "rag_cleanup_stale_matches":
                    result = (
                        await rag_relationship_repo.cleanup_stale_matches_and_decisions()
                    )
                    details = json.dumps(result, default=str)
                elif command == "create_scheduled_ticket":
                    # Parse JSON payload from task description
                    task_description = task.get("description") or ""
                    try:
                        payload = (
                            json.loads(task_description) if task_description else {}
                        )
                    except json.JSONDecodeError as exc:
                        status = "failed"
                        details = f"Invalid JSON payload: {str(exc)}"
                        log_error(
                            "Invalid JSON in scheduled ticket creation",
                            task_id=task_id,
                            error=str(exc),
                        )
                    else:
                        company_id = task.get("company_id")
                        render_context: dict[str, Any] = {
                            "schedule": {
                                "task_id": task_id,
                                "task_name": task.get("name"),
                                "command": command,
                            }
                        }
                        if company_id:
                            render_context["company_id"] = company_id
                            render_context["company"] = {"id": company_id}

                        # Render template variables in the payload. Scheduled ticket
                        # payloads include the task company in context so saved
                        # report variables such as {{ report.slug.list }} can
                        # safely use {{current.company}} placeholders.
                        payload = await value_templates.render_value_async(
                            payload, context=render_context
                        )

                        # Extract ticket fields from payload
                        subject = payload.get("subject", "")
                        if not subject:
                            status = "failed"
                            details = "Missing required field: subject"
                        else:
                            try:
                                company_id = task.get("company_id")
                                ticket = await tickets_service.create_ticket(
                                    subject=str(subject),
                                    description=payload.get("description"),
                                    company_id=int(company_id) if company_id else None,
                                    requester_id=(
                                        int(payload.get("requester_id"))
                                        if payload.get("requester_id")
                                        else None
                                    ),
                                    assigned_user_id=(
                                        int(payload.get("assigned_user_id"))
                                        if payload.get("assigned_user_id")
                                        else None
                                    ),
                                    priority=str(payload.get("priority", "normal")),
                                    status=(
                                        str(payload.get("status"))
                                        if payload.get("status")
                                        else None
                                    ),
                                    category=(
                                        str(payload.get("category"))
                                        if payload.get("category")
                                        else None
                                    ),
                                    module_slug=(
                                        str(payload.get("module_slug"))
                                        if payload.get("module_slug")
                                        else None
                                    ),
                                    external_reference=(
                                        str(payload.get("external_reference"))
                                        if payload.get("external_reference")
                                        else None
                                    ),
                                    trigger_automations=False,  # Prevent automation loops
                                )
                                ticket_id = ticket.get("id") if ticket else None
                                ticket_number = ticket.get("number") if ticket else None
                                details = json.dumps(
                                    {
                                        "ticket_id": ticket_id,
                                        "ticket_number": ticket_number,
                                        "subject": subject,
                                    },
                                    default=str,
                                )
                                log_info(
                                    "Scheduled ticket created",
                                    task_id=task_id,
                                    ticket_id=ticket_id,
                                    ticket_number=ticket_number,
                                )
                            except Exception as ticket_exc:
                                status = "failed"
                                details = f"Ticket creation failed: {str(ticket_exc)}"
                                log_error(
                                    "Failed to create scheduled ticket",
                                    task_id=task_id,
                                    error=str(ticket_exc),
                                )
                elif isinstance(command, str) and command.startswith("imap_sync:"):
                    try:
                        account_id = int(command.split(":", 1)[1])
                    except (IndexError, ValueError):
                        status = "skipped"
                        details = "Invalid IMAP account reference"
                        log_error(
                            "Invalid IMAP sync command",
                            task_id=task_id,
                            command=command,
                        )
                    else:
                        result = await imap_service.sync_account(account_id)
                        details = json.dumps(result, default=str) if result else None
                elif isinstance(command, str) and command.startswith("m365_mail_sync:"):
                    try:
                        account_id = int(command.split(":", 1)[1])
                    except (IndexError, ValueError):
                        status = "skipped"
                        details = "Invalid M365 mail account reference"
                        log_error(
                            "Invalid M365 mail sync command",
                            task_id=task_id,
                            command=command,
                        )
                    else:
                        from app.services import m365_mail as m365_mail_service

                        result = await m365_mail_service.sync_account(account_id)
                        details = json.dumps(result, default=str) if result else None
                elif command == "send_price_change_notifications":
                    result = (
                        await subscription_price_changes.send_price_change_notifications()
                    )
                    details = json.dumps(result, default=str)
                    log_info("Price change notifications sent", **result)
                elif command == "apply_scheduled_price_changes":
                    result = (
                        await subscription_price_changes.apply_scheduled_price_changes()
                    )
                    details = json.dumps(result, default=str)
                    log_info("Scheduled price changes applied", **result)
                elif command == "sync_recordings":
                    from app.services import call_recordings as call_recordings_service
                    from app.services import modules as modules_service

                    # Get recordings path from module settings
                    module = await modules_service.get_module(
                        "call-recordings", redact=False
                    )
                    if module and module.get("settings"):
                        recordings_path = module["settings"].get("recordings_path")
                        phone_system_type = module["settings"].get("phone_system_type")
                        if recordings_path:
                            result = await call_recordings_service.sync_recordings_from_filesystem(
                                recordings_path,
                                phone_system_type=phone_system_type,
                                trusted_base=recordings_path,
                            )
                            details = json.dumps(result, default=str)
                            log_info("Call recordings synced", **result)
                        else:
                            status = "skipped"
                            details = "No recordings path configured in call-recordings module"
                            log_info("Call recordings sync skipped", reason=details)
                    else:
                        status = "skipped"
                        details = "Call recordings module not configured"
                        log_info("Call recordings sync skipped", reason=details)
                elif command == "queue_transcriptions":
                    from app.services import call_recordings as call_recordings_service

                    result = (
                        await call_recordings_service.queue_pending_transcriptions()
                    )
                    details = json.dumps(result, default=str)
                    log_info("Transcriptions queued", **result)
                elif command == "process_transcription":
                    from app.services import call_recordings as call_recordings_service

                    result = (
                        await call_recordings_service.process_queued_transcriptions()
                    )
                    details = json.dumps(result, default=str)
                    if result.get("status") == "error":
                        status = "failed"
                    log_info("Transcription processed", **result)
                elif command == "sync_unifi_talk_recordings":
                    result = await modules_service.trigger_module(
                        "unifi-talk", {}, background=False
                    )
                    details = json.dumps(result, default=str)
                    module_status = str(result.get("status") or "").lower()
                    if module_status == "error":
                        status = "failed"
                    elif module_status == "skipped":
                        status = "skipped"
                    log_info("Unifi Talk recordings sync completed", **result)
                elif command == "sync_unifi_talk_contacts":
                    from app.services import unifi_talk_contact_sync

                    result = await unifi_talk_contact_sync.run_sync()
                    details = json.dumps(result, default=str)
                    if result.get("status") in {"skipped", "busy"}:
                        status = "skipped"
                    elif result.get("errors"):
                        status = "failed"
                    log_info("Unifi Talk contact sync completed", status=result.get("status"))
                elif command == "bcp_notify_upcoming_training":
                    # Notify about upcoming BCP training sessions
                    from app.repositories import bcp as bcp_repo
                    from app.repositories import notifications as notifications_repo

                    # Get training items in the next 7 days (configurable via task description)
                    task_description = task.get("description") or ""
                    try:
                        config = (
                            json.loads(task_description) if task_description else {}
                        )
                        days_ahead = config.get("days_ahead", 7)
                    except json.JSONDecodeError:
                        days_ahead = 7

                    upcoming = await bcp_repo.get_upcoming_training_items(
                        days_ahead=days_ahead
                    )

                    if upcoming:
                        for item in upcoming:
                            plan = item.get("plan", {})
                            plan_id = plan.get("id")

                            if plan_id:
                                # Get distribution list for the plan
                                await bcp_repo.list_distribution_list(plan_id)

                                # Create notification for each distribution list member
                                message = f"Upcoming BCP training scheduled for {item['training_date'].strftime('%Y-%m-%d %H:%M')}"
                                if item.get("training_type"):
                                    message += f" - {item['training_type']}"

                                # Create notification for all users (could be refined to specific users)
                                await notifications_repo.create_notification(
                                    event_type="bcp_training_reminder",
                                    message=message,
                                    user_id=None,  # Broadcast to all users
                                    metadata={
                                        "plan_id": plan_id,
                                        "plan_title": plan.get("title"),
                                        "training_id": item["id"],
                                        "training_date": item[
                                            "training_date"
                                        ].isoformat(),
                                        "training_type": item.get("training_type"),
                                    },
                                )

                        details = json.dumps(
                            {
                                "upcoming_training_count": len(upcoming),
                                "days_ahead": days_ahead,
                            },
                            default=str,
                        )
                        log_info("BCP training reminders sent", count=len(upcoming))
                    else:
                        status = "skipped"
                        details = f"No upcoming training in next {days_ahead} days"
                        log_info(
                            "No upcoming BCP training to notify", days_ahead=days_ahead
                        )
                elif command == "bcp_notify_upcoming_review":
                    # Notify about upcoming BCP plan reviews
                    from app.repositories import bcp as bcp_repo
                    from app.repositories import notifications as notifications_repo

                    # Get review items in the next 7 days (configurable via task description)
                    task_description = task.get("description") or ""
                    try:
                        config = (
                            json.loads(task_description) if task_description else {}
                        )
                        days_ahead = config.get("days_ahead", 7)
                    except json.JSONDecodeError:
                        days_ahead = 7

                    upcoming = await bcp_repo.get_upcoming_review_items(
                        days_ahead=days_ahead
                    )

                    if upcoming:
                        for item in upcoming:
                            plan = item.get("plan", {})
                            plan_id = plan.get("id")

                            if plan_id:
                                # Create notification
                                message = f"Upcoming BCP plan review scheduled for {item['review_date'].strftime('%Y-%m-%d %H:%M')}"
                                if item.get("reason"):
                                    message += f" - {item['reason']}"

                                # Create notification for all users (could be refined to specific users)
                                await notifications_repo.create_notification(
                                    event_type="bcp_review_reminder",
                                    message=message,
                                    user_id=None,  # Broadcast to all users
                                    metadata={
                                        "plan_id": plan_id,
                                        "plan_title": plan.get("title"),
                                        "review_id": item["id"],
                                        "review_date": item["review_date"].isoformat(),
                                        "reason": item.get("reason"),
                                    },
                                )

                        details = json.dumps(
                            {
                                "upcoming_review_count": len(upcoming),
                                "days_ahead": days_ahead,
                            },
                            default=str,
                        )
                        log_info("BCP review reminders sent", count=len(upcoming))
                    else:
                        status = "skipped"
                        details = f"No upcoming reviews in next {days_ahead} days"
                        log_info(
                            "No upcoming BCP reviews to notify", days_ahead=days_ahead
                        )
                elif command == "refresh_m365_consent_status":
                    company_id = task.get("company_id")
                    if company_id:
                        company_id_int = int(company_id)
                        try:
                            results = (
                                await m365_service.check_enterprise_app_permissions(
                                    company_id_int
                                )
                            )
                            all_ok = bool(results) and all(
                                app.get("all_ok") for app in results
                            )
                            details = json.dumps(
                                {
                                    "company_id": company_id_int,
                                    "all_ok": all_ok,
                                    "apps_checked": len(results),
                                },
                                default=str,
                            )
                        except Exception as exc:  # noqa: BLE001
                            status = "failed"
                            details = json.dumps(
                                {
                                    "company_id": company_id_int,
                                    "error": str(exc)
                                    or f"{exc.__class__.__name__} (no details)",
                                },
                                default=str,
                            )
                    else:
                        provisioned_ids = await m365_repo.list_provisioned_company_ids()
                        if not provisioned_ids:
                            status = "skipped"
                            details = "No provisioned M365 companies found"
                        else:
                            company_results: list[dict[str, Any]] = []
                            any_failed = False
                            for cid in provisioned_ids:
                                try:
                                    cid_results = await m365_service.check_enterprise_app_permissions(
                                        cid
                                    )
                                    cid_all_ok = bool(cid_results) and all(
                                        app.get("all_ok", False) for app in cid_results
                                    )
                                    company_results.append(
                                        {
                                            "company_id": cid,
                                            "all_ok": cid_all_ok,
                                            "apps_checked": len(cid_results),
                                        }
                                    )
                                except Exception as exc:  # noqa: BLE001
                                    any_failed = True
                                    company_results.append(
                                        {
                                            "company_id": cid,
                                            "error": str(exc)
                                            or f"{exc.__class__.__name__} (no details)",
                                        }
                                    )
                            if any_failed:
                                status = "failed"
                            details = json.dumps(
                                {
                                    "companies_checked": len(provisioned_ids),
                                    "results": company_results,
                                },
                                default=str,
                            )
                elif command in {"refresh_website_checks", "refresh_dns_records"}:
                    company_id = task.get("company_id")
                    due_window = started_at.astimezone(timezone.utc).strftime("%Y%m%d%H%M")
                    counts = await websites_repo.enqueue_scheduled_scope(
                        command=str(command),
                        company_id=int(company_id) if company_id is not None else None,
                        task_id=int(task_id),
                        due_window=due_window,
                    )
                    details = json.dumps({
                        "scope": "all_companies" if company_id is None else "company",
                        "company_id": int(company_id) if company_id is not None else None,
                        **counts,
                    })
                else:
                    status = "skipped"
                    details = "No handler registered for command"
                    log_info(
                        "Scheduled task has no handler",
                        task_id=task_id,
                        command=command,
                    )
            except Exception as exc:  # pragma: no cover - defensive logging
                status = "failed"
                details = str(exc)
                log_error(
                    "Scheduled task failed",
                    task_id=task_id,
                    command=command,
                    error=str(exc),
                )
            finally:
                finished_at = datetime.now(timezone.utc)
                duration_ms = int((finished_at - started_at).total_seconds() * 1000)
                await scheduled_tasks_repo.record_task_run(
                    int(task_id),
                    status=status,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=duration_ms,
                    details=details,
                )

    async def run_now(self, task_id: int) -> None:
        task = await scheduled_tasks_repo.get_task(task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")
        await self._run_task(task, force_restart=True)

    async def run_system_update(
        self, *, force_restart: bool = False, scheduled: bool = False,
        source: str | None = None,
    ) -> str | None:
        """Public helper to execute the system update script.

        This wraps the private implementation so that other parts of the
        application can reuse the same update mechanism used by scheduled
        tasks.  ``source="web"`` is an administrator's "Update now" request,
        which follows the scheduled rolling workflow so it is tracked in the
        update history instead of being hot-reloaded or forcing a restart.
        """
        return await self._run_system_update(
            force_restart=force_restart, scheduled=scheduled, source=source
        )

    async def _run_system_update(
        self, *, force_restart: bool = False, scheduled: bool = False,
        source: str | None = None,
    ) -> str | None:
        tracked = scheduled or source == "web"
        if os.getenv("MYPORTAL_DEPLOYMENT", "").strip().lower() == "docker":
            # Containers carry no Git checkout; releases are applied by
            # scripts/myportal-docker.sh on the host.
            log_info("System update skipped", reason="docker_deployment")
            return _DOCKER_SYSTEM_UPDATE_MESSAGE
        async with _SYSTEM_UPDATE_LOCK:
            local_head = await self._get_git_ref("HEAD")
            remote_head = await self._get_remote_main_ref()
            if not local_head or not remote_head:
                raise RuntimeError(
                    "Unable to determine local and remote Git refs for system update"
                )

            if local_head == remote_head:
                log_info(
                    "System update skipped",
                    reason="already_up_to_date",
                    local_head=local_head,
                    remote_head=remote_head,
                    requested_from_ui=force_restart,
                )
                return _SYSTEM_UPDATE_NOT_AVAILABLE_MESSAGE

            # Scheduled updates always use the immutable blue/green rolling
            # coordinator. Manual callers retain their existing mode semantics.
            requested_mode = (
                "rolling"
                if tracked
                else self._resolve_requested_upgrade_mode(force_restart=force_restart)
            )
            changed_files: list[str] | None = None
            if not force_restart:
                fetched_head = await self._fetch_remote_main_ref()
                if fetched_head:
                    changed_files = await self._list_changed_files(
                        local_head, fetched_head
                    )

            # Try to apply the update via the in-process feature-pack
            # reload API when the incoming diff is limited to one or
            # more feature packs whose ``PACK.version`` has been bumped.
            # This avoids dropping connections for routine pack-only
            # updates.  Any failure or ambiguity falls through to the
            # full-restart flag-file path below.
            if not force_restart and not tracked:
                hot_reload_message = await self._try_feature_pack_hot_reload(
                    local_head=local_head,
                    remote_head=remote_head,
                )
                if hot_reload_message is not None:
                    return hot_reload_message

            self._ensure_update_flag_directory()
            timestamp = datetime.now(timezone.utc).isoformat()
            history = system_update_history.create_pending(
                requested_at=timestamp,
                target_revision=remote_head,
                source=source or ("scheduled" if scheduled else "manual"),
                mode=requested_mode,
                from_revision=local_head,
            )
            requested_reason = (
                "manual_restart_requested"
                if force_restart
                else self._classify_full_upgrade_reason(changed_files)
            )
            deployment_plan = build_deployment_plan(
                [("M", path) for path in (changed_files or [])]
            ).to_dict()
            flag_payload = (
                f"requested_at={timestamp}\n"
                f"update_id={history['id']}\n"
                f"requested_from_ui={str(force_restart).lower()}\n"
                f"requested_mode={requested_mode}\n"
                f"requested_reason={requested_reason}\n"
                f"deployment_plan={json.dumps(deployment_plan, separators=(',', ':'), sort_keys=True)}\n"
                f"local_head={local_head}\n"
                f"remote_head={remote_head}\n"
            )
            _SYSTEM_UPDATE_FLAG_PATH.write_text(flag_payload, encoding="utf-8")
            os.chmod(_SYSTEM_UPDATE_FLAG_PATH, 0o600)

            log_info(
                "System update scheduled",
                flag=str(_SYSTEM_UPDATE_FLAG_PATH),
                local_head=local_head,
                remote_head=remote_head,
                requested_mode=requested_mode,
                requested_reason=requested_reason,
                requested_from_ui=force_restart,
            )
            return (
                f"Update scheduled via {_SYSTEM_UPDATE_FLAG_PATH.name} "
                f"using {requested_mode} mode."
            )

    async def _try_feature_pack_hot_reload(
        self, *, local_head: str, remote_head: str
    ) -> str | None:
        """Attempt to apply the pending update via feature-pack hot reload.

        Returns a human-readable success message when every changed file
        belongs to a currently-loaded feature pack whose ``PACK.version``
        literal has been bumped in the incoming code, and every affected
        pack reloads cleanly.  Returns ``None`` to indicate the caller
        should fall back to the full-restart flag-file path.
        """

        try:
            from app.core.features import get_registry
        except Exception:  # pragma: no cover - defensive
            return None
        try:
            registry = get_registry()
        except RuntimeError:
            # Registry not initialised (e.g. tests, very early startup);
            # fall back to the standard restart path.
            return None

        fetched_head = await self._fetch_remote_main_ref()
        if not fetched_head:
            return None

        changed_files = await self._list_changed_files(local_head, fetched_head)
        if changed_files is None or not changed_files:
            return None

        slugs = self._classify_feature_pack_changes(changed_files)
        if slugs is None:
            log_info(
                "System update requires full restart",
                reason="changes_outside_feature_packs",
                changed_file_count=len(changed_files),
            )
            return None

        loaded_versions: dict[str, str] = {
            state["slug"]: state["version"] for state in registry.list()
        }
        from app.services.component_availability import get_component_availability

        for slug in slugs:
            if not get_component_availability().feature_pack_available(slug):
                log_info(
                    "Feature pack hot-reload skipped",
                    reason="pack_disabled_by_deployment",
                    slug=slug,
                )
                return None
            if slug not in loaded_versions:
                log_info(
                    "Feature pack hot-reload skipped",
                    reason="pack_not_loaded",
                    slug=slug,
                )
                return None

        # The ``PACK.version`` literal is no longer used as a gate for
        # hot-reload — pack-only file diffs are already proof that the
        # code changed, and requiring a manual version bump in every
        # edit was unreliable in practice (forgotten bumps silently
        # fell back to full restarts).  We still read the incoming
        # version literal for logging, and we still skip hot-reload if
        # the incoming ``__init__.py`` is missing entirely (which
        # implies the pack was removed/renamed and a restart is
        # needed).
        incoming_versions: dict[str, str] = {}
        for slug in sorted(slugs):
            new_version = await self._read_pack_version_at_ref(slug, fetched_head)
            if not new_version:
                log_info(
                    "Feature pack hot-reload skipped",
                    reason="missing_incoming_version",
                    slug=slug,
                )
                return None
            incoming_versions[slug] = new_version
            if new_version == loaded_versions[slug]:
                log_info(
                    "Feature pack hot-reload proceeding without version bump",
                    slug=slug,
                    version=new_version,
                )

        release_root = (
            Path(os.getenv("MYPORTAL_RELEASE_ROOT", "/opt/myportal/releases"))
            / fetched_head
        )
        if not release_root.is_dir():
            # Preparation belongs to the release coordinator.  Never advance
            # the control checkout merely to make code importable.
            log_info(
                "Feature pack hot-reload deferred to staged cutover",
                reason="candidate_release_not_prepared",
                revision=fetched_head,
            )
            return None
        reloaded = sorted(slugs)
        try:
            await registry.reload_many_from_release(
                reloaded, release_root, revision=fetched_head
            )
        except Exception as exc:
            log_error(
                "Feature pack transaction failed; scheduling staged cutover",
                error=str(exc),
                revision=fetched_head,
            )
            return None

        log_info(
            "Feature pack hot-reload completed",
            packs=reloaded,
            local_head=local_head,
            remote_head=remote_head,
        )
        summary = ", ".join(f"{slug}@{incoming_versions[slug]}" for slug in reloaded)
        return f"Feature pack(s) reloaded without restart: {summary}."

    async def _consume_feature_pack_reload_flag(self) -> None:
        """Reload feature packs listed in ``_FEATURE_PACK_RELOAD_FLAG_PATH``.

        ``scripts/upgrade.sh`` writes this flag (one slug per line) when it
        pulls a diff that is fully scoped to ``app/features/<slug>/`` so
        the running app can pick up the on-disk code without a service
        restart.  The flag is deleted once every listed pack has been
        reloaded successfully; if any reload fails the flag is left in
        place so the next tick can retry the remaining packs.
        """

        try:
            raw = _FEATURE_PACK_RELOAD_FLAG_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log_error(
                "Failed to read feature pack reload flag",
                path=str(_FEATURE_PACK_RELOAD_FLAG_PATH),
                error=str(exc),
            )
            return

        request_id = "legacy"
        revision = "unknown"
        release_path: Path | None = None
        result_path = _FEATURE_PACK_RELOAD_RESULT_PATH
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            request_id = str(payload.get("request_id", ""))
            revision = str(payload.get("revision", ""))
            configured_release_root = Path(
                os.getenv("MYPORTAL_RELEASE_ROOT", "/opt/myportal/releases")
            ).resolve()
            requested_release = Path(str(payload.get("release_path", ""))).resolve()
            if (
                not _FEATURE_PACK_RELOAD_REQUEST_ID_RE.fullmatch(request_id)
                or not _GIT_REVISION_RE.fullmatch(revision)
                or requested_release.parent != configured_release_root
                or requested_release.name != revision
            ):
                log_error(
                    "Rejected invalid feature pack reload request",
                    path=str(_FEATURE_PACK_RELOAD_FLAG_PATH),
                )
                with suppress(OSError):
                    _FEATURE_PACK_RELOAD_FLAG_PATH.unlink()
                return
            release_path = requested_release
            # Never trust a flag-file supplied output path.  Keeping results
            # beside the coordinator-owned flag prevents arbitrary file writes.
            result_path = _FEATURE_PACK_RELOAD_FLAG_PATH.parent / (
                f"feature_pack_reload.{request_id}.result"
            )
            raw_entries = payload.get("packs", [])
        elif payload is None:
            raw_entries = raw.splitlines()
        else:
            log_error(
                "Rejected malformed feature pack reload request",
                path=str(_FEATURE_PACK_RELOAD_FLAG_PATH),
            )
            with suppress(OSError):
                _FEATURE_PACK_RELOAD_FLAG_PATH.unlink()
            return

        slugs: list[str] = []
        seen: set[str] = set()
        for raw_line in raw_entries:
            slug = str(raw_line).strip()
            if not slug or slug.startswith("#"):
                continue
            if slug in seen:
                continue
            seen.add(slug)
            slugs.append(slug)

        if payload is not None and any(
            not _FEATURE_PACK_SLUG_RE.fullmatch(slug) for slug in slugs
        ):
            log_error(
                "Rejected invalid feature pack slug in reload request",
                path=str(_FEATURE_PACK_RELOAD_FLAG_PATH),
            )
            with suppress(OSError):
                _FEATURE_PACK_RELOAD_FLAG_PATH.unlink()
            return

        if not slugs:
            with suppress(OSError):
                _FEATURE_PACK_RELOAD_FLAG_PATH.unlink()
            return

        if payload is not None and result_path.is_file():
            try:
                existing_result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing_result = None
            existing_status = (
                existing_result.get("status")
                if isinstance(existing_result, dict)
                else None
            )
            existing_loaded = (
                existing_result.get("loaded", {})
                if isinstance(existing_result, dict)
                else {}
            )
            terminal_result = existing_status == "failed" or (
                existing_status == "succeeded"
                and isinstance(existing_loaded, dict)
                and set(existing_loaded) == set(slugs)
                and all(existing_loaded.get(slug) == revision for slug in slugs)
            )
            if (
                isinstance(existing_result, dict)
                and existing_result.get("request_id") == request_id
                and existing_result.get("revision") == revision
                and terminal_result
            ):
                # The prior attempt reached a terminal result but was
                # interrupted before clearing the request.  Do not activate
                # hooks, jobs, or routes for the same request twice.
                with suppress(OSError):
                    _FEATURE_PACK_RELOAD_FLAG_PATH.unlink()
                return

        try:
            from app.core.features import get_registry
        except Exception:  # pragma: no cover - defensive
            return
        try:
            registry = get_registry()
        except RuntimeError:
            # Registry not initialised yet; try again on the next tick.
            return

        reloaded: list[str] = []
        failed: list[str] = []
        try:
            if release_path is None:
                loaded = {state["slug"] for state in registry.list()}
                for slug in slugs:
                    if slug not in loaded:
                        failed.append(slug)
                        continue
                    try:
                        state = await registry.reload(slug)
                    except Exception:
                        failed.append(slug)
                        continue
                    if state.last_error:
                        failed.append(slug)
                    else:
                        reloaded.append(slug)
            else:
                states = await registry.reload_many_from_release(
                    slugs, release_path, revision=revision
                )
                reloaded = list(states)
        except Exception as exc:
            failed = list(slugs)
            log_error(
                "Feature pack reload transaction failed",
                revision=revision,
                error=str(exc),
            )

        if reloaded:
            log_info(
                "Feature pack reload flag applied",
                packs=reloaded,
                failed=failed,
            )

        if payload is not None:
            result = {
                "request_id": request_id,
                "revision": revision,
                "status": "succeeded" if not failed else "failed",
                "loaded": {slug: revision for slug in reloaded},
                "failed": failed,
            }
            result_path.parent.mkdir(parents=True, exist_ok=True)
            temporary_result = result_path.with_suffix(result_path.suffix + ".tmp")
            temporary_result.write_text(
                json.dumps(result, sort_keys=True), encoding="utf-8"
            )
            os.replace(temporary_result, result_path)

        if not failed:
            try:
                _FEATURE_PACK_RELOAD_FLAG_PATH.unlink(missing_ok=True)
            except OSError as exc:
                log_error(
                    "Failed to clear feature pack reload flag",
                    path=str(_FEATURE_PACK_RELOAD_FLAG_PATH),
                    error=str(exc),
                )
        elif payload is None:
            # Leave only the failed slugs in the flag so the next tick
            # retries them.  Successful reloads are dropped.
            try:
                _FEATURE_PACK_RELOAD_FLAG_PATH.write_text(
                    "\n".join(failed) + "\n", encoding="utf-8"
                )
            except OSError as exc:  # pragma: no cover - defensive
                log_error(
                    "Failed to write remaining slugs to feature pack reload flag",
                    path=str(_FEATURE_PACK_RELOAD_FLAG_PATH),
                    error=str(exc),
                )
        else:
            # A transactional request is terminal.  Its result tells the
            # coordinator to perform a full cutover; retrying individual packs
            # would violate all-or-nothing activation.
            with suppress(OSError):
                _FEATURE_PACK_RELOAD_FLAG_PATH.unlink()

    @staticmethod
    def _classify_feature_pack_changes(changed_files: list[str]) -> set[str] | None:
        """Return the affected slugs when every file is feature-pack scoped.

        Returns ``None`` if any changed file lives outside
        ``app/features/<slug>/`` (including files directly in
        ``app/features/`` itself, such as ``app/features/__init__.py``),
        because such changes require restarting the host application.
        """

        slugs: set[str] = set()
        for raw in changed_files:
            path = raw.strip()
            if not path:
                continue
            if not path.startswith(_FEATURE_PACKS_DIR_PREFIX):
                return None
            rest = path[len(_FEATURE_PACKS_DIR_PREFIX) :]
            parts = rest.split("/", 1)
            if len(parts) < 2 or not parts[0]:
                # File sits directly under ``app/features/`` (e.g. the
                # package ``__init__.py``); not a per-pack file.
                return None
            slugs.add(parts[0])
        return slugs or None

    async def _run_git(self, *args: str) -> tuple[int, str, str]:
        cwd, options = _git_context()
        process = await asyncio.create_subprocess_exec(
            "git",
            *options,
            *args,
            stdout=PIPE,
            stderr=PIPE,
            cwd=str(cwd),
        )
        stdout, stderr = await process.communicate()
        return (
            int(process.returncode or 0),
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    async def _fetch_remote_main_ref(self) -> str | None:
        rc, _, stderr = await self._run_git("fetch", "origin", "main")
        if rc != 0:
            log_error(
                "Failed to fetch origin/main for feature pack diff",
                error=_truncate_output(stderr),
            )
            return None
        rc, stdout, stderr = await self._run_git("rev-parse", "FETCH_HEAD")
        if rc != 0:
            log_error(
                "Failed to resolve FETCH_HEAD after fetching origin/main",
                error=_truncate_output(stderr),
            )
            return None
        ref = stdout.strip()
        return ref or None

    async def _list_changed_files(self, base: str, head: str) -> list[str] | None:
        rc, stdout, stderr = await self._run_git(
            "diff", "--name-only", f"{base}..{head}"
        )
        if rc != 0:
            log_error(
                "Failed to diff local HEAD against incoming refs",
                error=_truncate_output(stderr),
            )
            return None
        return [line.strip() for line in stdout.splitlines() if line.strip()]

    async def _read_pack_version_at_ref(self, slug: str, ref: str) -> str | None:
        rc, stdout, _ = await self._run_git(
            "show", f"{ref}:{_FEATURE_PACKS_DIR_PREFIX}{slug}/__init__.py"
        )
        if rc != 0:
            return None
        match = _PACK_VERSION_RE.search(stdout)
        return match.group(1) if match else None

    @staticmethod
    def _resolve_requested_upgrade_mode(*, force_restart: bool = False) -> str:
        if force_restart:
            return "restart"
        return _normalise_upgrade_mode(os.getenv("APP_UPGRADE_MODE"))

    @staticmethod
    def _classify_full_upgrade_reason(changed_files: list[str] | None) -> str:
        plan = build_deployment_plan([("M", path) for path in (changed_files or [])])
        return plan.reason

    def _ensure_update_flag_directory(self) -> None:
        _SYSTEM_UPDATE_FLAG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(_SYSTEM_UPDATE_FLAG_PATH.parent, 0o700)

    async def _get_git_ref(self, ref: str) -> str | None:
        if ref == "HEAD":
            # An immutable release is not a Git checkout; the revision it was
            # exported from is recorded in version.txt by scripts/upgrade.sh.
            release_revision = _release_revision()
            if release_revision:
                return release_revision
        cwd, options = _git_context()
        process = await asyncio.create_subprocess_exec(
            "git",
            *options,
            "rev-parse",
            ref,
            stdout=PIPE,
            stderr=PIPE,
            cwd=str(cwd),
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            stderr_preview = _truncate_output(stderr)
            log_error("Failed to resolve Git ref", ref=ref, error=stderr_preview)
            return None
        return _truncate_output(stdout)

    async def _get_remote_main_ref(self) -> str | None:
        ref = await self._ls_remote_main_ref()
        if ref:
            return ref
        # Immutable releases carry no .git directory, and the service account
        # often cannot read the control checkout (for example when it lives
        # under /root or /home, which the unit's ProtectHome hides). Ask the
        # GitHub API for the head of main instead.
        return await _github_main_ref()

    async def _ls_remote_main_ref(self) -> str | None:
        cwd, options = _git_context()
        try:
            process = await asyncio.create_subprocess_exec(
                "git",
                *options,
                "ls-remote",
                "--heads",
                "origin",
                "main",
                stdout=PIPE,
                stderr=PIPE,
                cwd=str(cwd),
            )
            stdout, stderr = await process.communicate()
        except OSError as exc:
            log_error("Failed to query GitHub for latest main ref", error=str(exc))
            return None
        if process.returncode != 0:
            stderr_preview = _truncate_output(stderr)
            log_error(
                "Failed to query GitHub for latest main ref", error=stderr_preview
            )
            return None
        response = _truncate_output(stdout)
        if not response:
            return None
        first_line = response.splitlines()[0]
        return first_line.split()[0] if first_line.split() else None


async def _github_main_ref() -> str | None:
    """Return the head of ``main`` from the GitHub API, or ``None``."""

    repo = os.getenv("MYPORTAL_REPO", "").strip() or "bradhawkins85/MyPortal"
    api = (os.getenv("MYPORTAL_GITHUB_API", "").strip() or "https://api.github.com").rstrip("/")
    headers = {"Accept": "application/vnd.github.sha"}
    token = (get_settings().github_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{api}/repos/{repo}/commits/main",
                headers=headers,
            )
            response.raise_for_status()
    except httpx.HTTPError as exc:
        log_error("Failed to query the GitHub API for latest main ref", error=str(exc))
        return None
    ref = response.text.strip()
    if not _GIT_REVISION_RE.fullmatch(ref):
        log_error("GitHub API returned an unexpected main ref", ref=_truncate_output(ref))
        return None
    log_info("Resolved latest main ref from the GitHub API", repo=repo, ref=ref)
    return ref


scheduler_service = SchedulerService()
