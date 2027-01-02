"""RMM event logs (:mod:`app.services.rmm_event_logs`).

Technician side (company scoped, ``menu.rmm_scripts``; write access changes
which logs are collected):

* ``GET /rmm/event-logs`` the company's entries with filters, and the extra
  logs (Windows) and log files (Linux and macOS) collected for the company and
  each device
* ``POST /rmm/event-logs/company`` and ``/rmm/event-logs/assets/{id}`` save
  extra logs (``extra_logs``) and log files (``extra_files``), one per line, and the least severe level kept (``max_level``;
  blank uses the company's, then ``EVENT_LOG_MIN_LEVEL``)
* ``GET /api/rmm/event-logs`` the same entries as JSON
* each asset page's Event logs and Event log automations sections
  (:func:`asset_event_log_context`)

Event log rules live in :mod:`.event_log_rule_routes`.

Agent side (``Authorization: Bearer`` token):

* ``GET /api/rmm/agent/event-logs/config`` which logs to collect and the
  least severe level to send, or ``enabled: false`` without the event log
  database
* ``POST /api/rmm/agent/event-logs`` a batch of entries
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.event_log_database import event_log_db
from app.core.logging import log_warning
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_event_logs as event_log_repo
from app.repositories import rmm_event_log_rules as rules_repo
from app.repositories import rmm_rule_outcomes as outcomes
from app.security.flash import flash_redirect
from app.services import audit as audit_service
from app.services import rmm_action_steps
from app.services import rmm_event_log_rules as event_log_rules
from app.services import rmm_event_logs as event_logs
from app.services import tags as tags_service
from app.services.rmm_agent_deploy import version_label

from .routes import _assets_routes, _context, _serialise, get_current_rmm_agent

router = APIRouter(tags=["RMM event logs"])

PAGE_PATH = "/rmm/event-logs"
# The asset page gives up on its event log read after this, so it still loads.
ASSET_PAGE_TIMEOUT_SECONDS = 5.0
LEVEL_FILTERS = (("", "Any level"), ("3", "Warning or worse"), ("2", "Error or worse"), ("1", "Critical"))


def _entry(row: dict[str, Any]) -> dict[str, Any]:
    entry = _serialise(row) or {}
    entry["level_label"] = event_logs.level_label(row.get("level"))
    # Lines from Linux and macOS logs have no event ID.
    entry["is_file_log"] = event_log_rules.is_file_log(row.get("log_name"))
    return entry


_OS_TAG_PLATFORMS = {"os_linux": "linux", "os_macos": "darwin"}


def asset_platform(agent: dict[str, Any] | None, asset: dict[str, Any] | None) -> str:
    """The system an asset runs: its RMM agent's, else the one its OS name says."""

    if agent and agent.get("os"):
        return event_log_rules.platform_of(agent)
    return _OS_TAG_PLATFORMS.get(tags_service.os_family((asset or {}).get("os_name")) or "", "windows")


async def _filtered_entries(company_id: int, *, asset_id, log, level, event_id, q, limit, source=None,
                            date_from: date | None = None, date_to: date | None = None,
                            timeout_seconds: float | None = None) -> list[dict[str, Any]]:
    if not await event_logs.enabled():
        return []
    rows = await event_log_repo.list_entries(
        company_id=company_id,
        asset_id=asset_id,
        log_name=(log or "").strip() or None,
        max_level=level,
        event_id=event_id,
        search=(q or "").strip()[:200] or None,
        source=(source or "").strip()[:255] or None,
        # Dates are UTC days; "to" includes the whole day.
        since=datetime.combine(date_from, datetime.min.time()) if date_from else None,
        until=datetime.combine(date_to + timedelta(days=1), datetime.min.time()) if date_to else None,
        limit=limit,
        timeout_seconds=timeout_seconds,
    )
    return [_entry(row) for row in rows]


def _level_context(company_level: int | None) -> dict[str, Any]:
    """The least severe level choices, and what blank means at each scope."""

    default_level = event_logs.default_max_level()
    return {
        "max_level_choices": event_logs.MAX_LEVEL_CHOICES,
        "default_max_level": default_level,
        "company_max_level": company_level,
        "level_labels": dict(event_logs.MAX_LEVEL_CHOICES),
        "inherited_max_level": company_level or default_level,
    }


def _agent_version_context(is_super_admin: bool) -> dict[str, Any]:
    """The RMM agent Linux and macOS logs need, and whether the user can publish it."""

    return {
        "log_agent_versions": {
            name: version_label(version) for name, version in event_logs.SYSTEM_LOGS_AGENT_VERSIONS.items()
        },
        "can_publish_agent": is_super_admin,
    }


def _int_param(value: Any, low: int, high: int) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _date_param(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def asset_filters(params: Any) -> dict[str, Any]:
    """The asset page's event log filters, read from its query string (``el_*``)."""

    return {
        "log": str(params.get("el_log") or "").strip()[:255],
        "level": _int_param(params.get("el_level"), 1, 4),
        "event_id": _int_param(params.get("el_event_id"), 0, 2_147_483_647),
        "source": str(params.get("el_source") or "").strip()[:255],
        "q": str(params.get("el_q") or "").strip()[:200],
        "date_from": _date_param(params.get("el_from")),
        "date_to": _date_param(params.get("el_to")),
    }


def _back_path(form: Any, asset_id: int | None) -> str:
    """The asset page when the form came from there, else the Event logs page."""

    if asset_id is not None and str(form.get("return_to") or "") == "asset":
        return f"/assets/{int(asset_id)}#event-logs"
    return PAGE_PATH


def rule_summary(rule: dict[str, Any]) -> dict[str, Any]:
    """A rule as the rules page and the asset page list it."""

    if rule.get("asset_id") is not None:
        scope = f"Device: {rule.get('asset_name') or 'Asset ' + str(rule['asset_id'])}"
    elif rule.get("company_id") is not None:
        scope = f"Company: {rule.get('company_name') or rule['company_id']}"
    else:
        scope = "Every company"
    if rule.get("target_rules") is not None:
        scope += " (matching device rules)"
    actions = [] if rule.get("action") == "drop" else rmm_action_steps.steps(rule)
    if rule.get("action") == "drop":
        action = event_log_rules.ACTIONS["drop"]
    else:
        action = rmm_action_steps.describe_all(actions) or "Nothing"
    return {
        **(_serialise(rule) or {}),
        "scope_label": scope,
        "platforms_label": event_log_rules.describe_platforms(rule),
        "action_label": action,
        "action_steps": [rmm_action_steps.describe(step) for step in actions],
        "action_types": [step["type"] for step in actions],
        "conditions_text": [event_log_rules.describe_condition(item) for item in rule.get("conditions") or []],
    }


async def asset_event_log_context(company_id: int, asset_id: int, *, can_edit: bool, is_super_admin: bool,
                                  filters: dict[str, Any] | None = None,
                                  platform: str = "windows",
                                  agent: dict[str, Any] | None = None) -> dict[str, Any]:
    """The asset page's Event logs and Event log automations sections, with the
    logs and rules for the asset's own system. ``agent`` is its RMM agent."""

    database = event_log_db.status()
    filters = filters or asset_filters({})
    filtered = any(value not in (None, "") for value in filters.values())
    unavailable = False
    try:
        # A slow read must not hold the whole asset page past the gateway timeout.
        entries = await _filtered_entries(company_id, asset_id=asset_id, limit=100 if filtered else 25,
                                          timeout_seconds=ASSET_PAGE_TIMEOUT_SECONDS, **filters)
    except Exception as exc:  # the asset page must not fail with the event log database
        log_warning("Could not read event log entries for the asset page", asset_id=asset_id, error=str(exc)[:300])
        entries = []
        unavailable = True
    listed = [rule for rule in await rules_repo.list_rules_for_device(company_id, asset_id)
              if event_log_rules.covers(rule, platform)]
    if listed:
        owner = await rmm_repo.get_asset_agent(asset_id)
        listed = await outcomes.for_device(outcomes.EVENT_LOG_RULE, listed, company_id, int(owner["id"]) if owner else None)
    rules = [
        {**rule_summary(rule), "can_edit": can_edit and event_log_rules.can_edit(
            rule, company_id=company_id, is_super_admin=is_super_admin)}
        for rule in await rmm_action_steps.with_script_names(listed)
    ]
    company_settings = await event_log_repo.get_settings(company_id=company_id)
    extras = "extra_logs" if platform == "windows" else "extra_files"
    company_logs = company_settings.get(extras) or []
    asset_settings = await event_log_repo.get_settings(asset_id=asset_id)
    extra_logs = asset_settings.get(extras) or []
    default_logs = event_logs.default_logs(platform)
    return {
        "database": {**database, "error": None},
        "entries": entries,
        "entries_unavailable": unavailable,
        "platform": platform,
        "platform_label": event_log_rules.PLATFORMS[platform],
        "is_windows": platform == "windows",
        "extras_field": extras,
        "default_logs": default_logs,
        "company_logs": company_logs,
        "extra_logs": extra_logs,
        "rules": rules,
        "can_edit": can_edit,
        "agent_too_old": bool(agent and event_logs.agent_too_old(agent)),
        "agent_version": (agent or {}).get("agent_version"),
        **_agent_version_context(is_super_admin),
        **_level_context(company_settings["max_level"]),
        "max_level": asset_settings["max_level"],
        "filters": {**filters, "date_from": filters["date_from"].isoformat() if filters["date_from"] else "",
                    "date_to": filters["date_to"].isoformat() if filters["date_to"] else "",
                    "level": str(filters["level"] or ""),
                    "event_id": filters["event_id"] if filters["event_id"] is not None else ""},
        "filtered": filtered,
        "level_filters": LEVEL_FILTERS,
        "log_choices": event_logs.merge_logs(default_logs, company_logs, extra_logs),
    }


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="Browse RMM event logs")
async def event_logs_page(
    request: Request,
    asset_id: int | None = Query(default=None, ge=1),
    log: str | None = Query(default=None, max_length=255),
    level: int | None = Query(default=None, ge=1, le=4),
    event_id: int | None = Query(default=None, ge=0),
    q: str | None = Query(default=None, max_length=200),
    source: str | None = Query(default=None, max_length=255),
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    limit: int = Query(default=200, ge=1, le=1000),
):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, company, company_id, can_edit = context
    database = event_log_db.status()
    agents = await rmm_repo.list_company_agents(company_id)
    asset_ids = [int(agent["asset_id"]) for agent in agents if agent.get("asset_id")]
    asset_settings = await event_log_repo.list_asset_settings(asset_ids)
    company_settings = await event_log_repo.get_settings(company_id=company_id)
    company_logs = company_settings["extra_logs"]
    company_files = company_settings["extra_files"]
    entries = await _filtered_entries(
        company_id, asset_id=asset_id, log=log, level=level, event_id=event_id, q=q, limit=limit,
        source=source, date_from=date_from, date_to=date_to,
    )
    devices = [
        {
            **_serialise(agent),
            "platform": event_log_rules.platform_of(agent),
            "platform_label": event_log_rules.PLATFORMS[event_log_rules.platform_of(agent)],
            "agent_too_old": event_logs.agent_too_old(agent),
            "extra_logs": asset_settings.get(int(agent["asset_id"]), {}).get("extra_logs", [])
            if agent.get("asset_id") else [],
            "extra_files": asset_settings.get(int(agent["asset_id"]), {}).get("extra_files", [])
            if agent.get("asset_id") else [],
            "max_level": asset_settings.get(int(agent["asset_id"]), {}).get("max_level")
            if agent.get("asset_id") else None,
        }
        for agent in agents
    ]
    # Offer only the logs of systems the company has; a company with no agents yet sees Windows'.
    platforms = [name for name in event_log_rules.PLATFORMS
                 if any(device["platform"] == name for device in devices)] or ["windows"]
    file_platforms = [name for name in platforms if name != "windows"]
    log_choices = event_logs.merge_logs(
        *((event_logs.default_logs(), company_logs, *(device["extra_logs"] for device in devices))
          if "windows" in platforms else ()),
        *(event_logs.default_logs(name) for name in file_platforms),
        *((company_files, *(device["extra_files"] for device in devices)) if file_platforms else ()),
    )
    return await _assets_routes()._main()._render_template(
        "rmm/event_logs.html",
        request,
        user,
        extra={
            "title": "Event logs",
            "company": company,
            # Connection errors can name hosts, so only super admins see them.
            "database": {**database, "error": database["error"] if user.get("is_super_admin") else None},
            "default_logs": event_logs.default_logs(),
            "company_logs": company_logs,
            "company_files": company_files,
            "default_files": {
                event_log_rules.PLATFORMS[name]: event_logs.default_logs(name) for name in ("linux", "darwin")
            },
            "devices": devices,
            "outdated_devices": sum(device["agent_too_old"] for device in devices),
            **_agent_version_context(bool(user.get("is_super_admin"))),
            "log_choices": log_choices,
            "level_filters": LEVEL_FILTERS,
            "entries": entries,
            "filters": {
                "asset_id": asset_id, "log": log or "", "level": str(level or ""),
                "event_id": event_id if event_id is not None else "", "q": q or "", "limit": limit,
                "source": source or "", "from": date_from.isoformat() if date_from else "",
                "to": date_to.isoformat() if date_to else "",
            },
            "can_edit": can_edit,
            "can_manage_rules": can_edit,
            "retention_days": get_settings().event_log_retention_days,
            **_level_context(company_settings["max_level"]),
        },
    )


async def _save(request: Request, *, asset_id: int | None = None):
    context = await _context(request)
    if isinstance(context, RedirectResponse):
        return context
    user, _company, company_id, can_edit = context
    if not can_edit:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission to run scripts is required")
    if asset_id is not None and not any(
        agent.get("asset_id") == asset_id for agent in await rmm_repo.list_company_agents(company_id)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    form = await request.form()
    back = _back_path(form, asset_id)
    scope = {"company_id": None if asset_id is not None else company_id, "asset_id": asset_id}
    metadata: dict[str, Any] = {}
    try:
        # Check both before saving either.
        # Forms send only the lists they show, so the other one is left as it is.
        logs = event_logs.parse_log_names(str(form.get("extra_logs") or "")) if "extra_logs" in form else None
        files = event_logs.parse_log_files(str(form.get("extra_files") or "")) if "extra_files" in form else None
        level_value = str(form.get("max_level") or "").strip()
        if "max_level" in form and level_value and event_logs.parse_max_level(level_value) is None:
            raise event_logs.EventLogSettingsError("Choose a level from the list.")
        if logs is not None:
            metadata["extra_logs"] = await event_logs.save_extra_logs(logs, **scope, user_id=user.get("id"))
        if files is not None:
            metadata["extra_files"] = await event_logs.save_extra_files(files, **scope, user_id=user.get("id"))
        # Forms without the field leave the level as it is.
        if "max_level" in form:
            metadata["max_level"] = await event_logs.save_max_level(level_value, **scope, user_id=user.get("id"))
    except event_logs.EventLogSettingsError as exc:
        return flash_redirect(back, str(exc), "error")
    await audit_service.record(
        action="rmm.event_logs.settings",
        request=request,
        user_id=user.get("id"),
        entity_type="asset" if asset_id is not None else "company",
        entity_id=asset_id if asset_id is not None else company_id,
        metadata=metadata,
    )
    target = "the device" if asset_id is not None else "every device in the company"
    return flash_redirect(back, f"Event log settings saved for {target}.", "success")


@router.post(PAGE_PATH + "/company", response_class=HTMLResponse, summary="Save the company's event log settings")
async def save_company_logs(request: Request):
    return await _save(request)


@router.post(PAGE_PATH + "/assets/{asset_id:int}", response_class=HTMLResponse, summary="Save a device's event log settings")
async def save_asset_logs(asset_id: int, request: Request):
    return await _save(request, asset_id=asset_id)


@router.get("/api/rmm/event-logs", summary="List RMM event log entries for the current company")
async def list_event_logs_api(
    request: Request,
    asset_id: int | None = Query(default=None, ge=1),
    log: str | None = Query(default=None, max_length=255),
    level: int | None = Query(default=None, ge=1, le=4),
    event_id: int | None = Query(default=None, ge=0),
    q: str | None = Query(default=None, max_length=200),
    source: str | None = Query(default=None, max_length=255),
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    limit: int = Query(default=200, ge=1, le=1000),
):
    _user, _company, company_id, _can_edit = await _context(request, api=True)
    if not await event_logs.enabled():
        return JSONResponse(
            {"detail": "The event log database is not set up.", "entries": []},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    entries = await _filtered_entries(
        company_id, asset_id=asset_id, log=log, level=level, event_id=event_id, q=q, limit=limit,
        source=source, date_from=date_from, date_to=date_to,
    )
    return {"entries": entries}


# --------------------------------------------------------------------------- #
# Agent API
# --------------------------------------------------------------------------- #


@router.get("/api/rmm/agent/event-logs/config", summary="Which event logs the RMM agent collects")
async def agent_event_log_config(agent: dict = Depends(get_current_rmm_agent)):
    return await event_logs.agent_config(agent)


class AgentEventLogEntry(BaseModel):
    log_name: str = Field(min_length=1, max_length=255)
    record_id: int = Field(ge=0)
    event_id: int = Field(ge=0, le=2_147_483_647)
    level: int = Field(default=4, ge=0, le=255)
    provider: str | None = Field(default=None, max_length=1024)
    computer: str | None = Field(default=None, max_length=1024)
    message: str | None = Field(default=None, max_length=65_536)
    time_created: datetime


class AgentEventLogBatch(BaseModel):
    entries: list[AgentEventLogEntry] = Field(default_factory=list, max_length=event_logs.MAX_BATCH)


# Batches stored at once per worker. Agents that were cut off together (an
# outage, an upgrade) come back together with a backlog each; storing every
# batch at once used up the database pool, failed the rest of the portal and
# caused the next outage. A batch that finds no free slot is refused with 429,
# which agents retry on their next cycle without moving their cursor.
INGEST_CONCURRENCY = 4
INGEST_WAIT_SECONDS = 5.0
_ingest_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _ingest_semaphore() -> asyncio.Semaphore:
    global _ingest_slots
    loop = asyncio.get_running_loop()
    if _ingest_slots is None or _ingest_slots[0] is not loop:
        _ingest_slots = (loop, asyncio.Semaphore(INGEST_CONCURRENCY))
    return _ingest_slots[1]


@router.post("/api/rmm/agent/event-logs", summary="Send a batch of event log entries")
async def agent_event_logs(payload: AgentEventLogBatch, agent: dict = Depends(get_current_rmm_agent)):
    slots = _ingest_semaphore()
    try:
        await asyncio.wait_for(slots.acquire(), timeout=INGEST_WAIT_SECONDS)
    except TimeoutError:
        return JSONResponse(
            {"detail": "Too many event log batches at once; send this one again later."},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": "60"},
        )
    try:
        result = await event_logs.ingest(agent, [entry.model_dump() for entry in payload.entries])
    finally:
        slots.release()
    if result is None:
        return JSONResponse(
            {"detail": "Event log collection is off.", "enabled": False},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return result
