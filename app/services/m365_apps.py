"""Keeps a list of the apps in each Microsoft 365 tenant, and reports new and listed ones.

An app here is an enterprise application (service principal) in Microsoft Entra
ID: what is created when someone connects an app to a tenant, or consents to
one. Two things are reported. Each company hears about apps that are new to its
tenant. Apps on the alert list, such as ones known to be compromised, open a
ticket for every tenant they are active in, now or later.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.database import db
from app.core.logging import log_info, log_warning
from app.repositories import companies as companies_repo
from app.repositories import m365_apps as repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as users_repo
from app.services import m365 as m365_service
from app.services import notifications
from app.services.component_availability import get_component_availability
from app.services.m365 import M365Error

APPS_URL = (
    "https://graph.microsoft.com/v1.0/servicePrincipals?$select=id,appId,displayName,appDisplayName,"
    "appOwnerOrganizationId,servicePrincipalType,accountEnabled,verifiedPublisher,disabledByMicrosoftStatus&$top=100"
)
PAGE_PATH = "/m365/apps"
MODULE_SLUG = "m365-apps"
ALERT_EVENT = "m365_apps.alert"

OK, BLOCKED, FAILED, DISCONNECTED = "ok", "blocked", "failed", "disconnected"

MICROSOFT, OWN, EXTERNAL, AZURE, UNKNOWN = "microsoft", "own", "external", "managed_identity", "unknown"
# The tenants Microsoft registers its own apps in.
MICROSOFT_TENANTS = {"f8cdef31-a31e-4b4a-93e4-5f571e91255a", "72f988bf-86f1-41af-91ab-2d7cd011db47"}
# Microsoft adds its own apps to tenants all the time, and Azure makes an
# identity for each resource. Neither is someone installing an app.
NOT_NEWS = {MICROSOFT, AZURE}

JOB_INTERVAL = timedelta(minutes=15)
JOB_STARTUP_DELAY_SECONDS = 6 * 60
CHECK_EVERY = {
    OK: timedelta(hours=1), FAILED: JOB_INTERVAL, DISCONNECTED: timedelta(hours=1), BLOCKED: timedelta(hours=24),
}
# The job doesn't wake at exactly the same second each time.
DUE_TOLERANCE = timedelta(minutes=2)
KEEP_REMOVED = timedelta(days=90)
MAX_TICKETS_PER_CHECK = 5
MAX_CONCURRENT_COMPANIES = 3

# Kept so background checks aren't garbage-collected before they finish.
_background: dict[int, asyncio.Task[Any]] = {}
_list_checks: set[asyncio.Task[Any]] = set()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def when(value: Any) -> datetime | None:
    """A stored UTC time, which SQLite returns as text."""
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return value


def is_active(app: Mapping[str, Any]) -> bool:
    return bool(app["enabled"]) and not app["microsoft_disabled"] and not app["removed_at"]


# --------------------------------------------------------------------------- #
# Reading a tenant
# --------------------------------------------------------------------------- #


def read_app(raw: Mapping[str, Any], tenant_id: str | None) -> dict[str, Any] | None:
    object_id = str(raw.get("id") or "").strip().lower()
    if not object_id:
        return None
    app_id = str(raw.get("appId") or "").strip().lower()
    owner = str(raw.get("appOwnerOrganizationId") or "").strip().lower()
    if str(raw.get("servicePrincipalType") or "").lower() == "managedidentity":
        origin = AZURE
    elif owner in MICROSOFT_TENANTS:
        origin = MICROSOFT
    elif not owner:
        origin = UNKNOWN
    else:
        origin = OWN if owner == (tenant_id or "").lower() else EXTERNAL
    publisher = str((raw.get("verifiedPublisher") or {}).get("displayName") or "").strip()
    return {
        "object_id": object_id[:64], "app_id": app_id[:64],
        "name": " ".join(str(raw.get("displayName") or raw.get("appDisplayName") or app_id or object_id).split())[:255],
        "publisher": (publisher or ("Microsoft" if origin == MICROSOFT else ""))[:255] or None,
        "origin": origin,
        "enabled": int(raw.get("accountEnabled") is not False),
        "microsoft_disabled": int(
            str(raw.get("disabledByMicrosoftStatus") or "NotDisabled").lower() != "notdisabled"
        ),
    }


async def _tenant_id(company_id: int) -> str | None:
    mapped = await companies_repo.get_company_csp_tenant_id(company_id)
    if mapped:
        return mapped.lower()
    credentials = await m365_service.get_credentials(company_id) or {}
    return str(credentials.get("tenant_id") or "").strip().lower() or None


def _is_due(check: Mapping[str, Any] | None, now: datetime) -> bool:
    checked_at = when(check["checked_at"]) if check else None
    if check is None or checked_at is None:
        return True
    return now - checked_at >= CHECK_EVERY.get(str(check["state"]), JOB_INTERVAL) - DUE_TOLERANCE


async def _read_tenant(company_id: int, check: Mapping[str, Any] | None, now: datetime) -> None:
    tenant_id = await _tenant_id(company_id)
    try:
        token = await m365_service.acquire_access_token(company_id, force_client_credentials=True)
    except M365Error as exc:
        log_warning("Could not sign in to Microsoft 365 to list apps", company_id=company_id, error=str(exc))
        await repo.save_check(company_id, state=DISCONNECTED, checked_at=now)
        return
    try:
        rows = await m365_service._graph_get_all(token, APPS_URL)
    except Exception as exc:  # noqa: BLE001 - tried again on a later pass
        state = BLOCKED if isinstance(exc, M365Error) and exc.http_status == 403 else FAILED
        log_warning("Could not list Microsoft 365 apps", company_id=company_id, error=str(exc))
        await repo.save_check(company_id, state=state, checked_at=now)
        return
    found = {app["object_id"]: app for raw in rows if (app := read_app(raw, tenant_id))}
    if not found:
        # Every tenant has apps, MyPortal's included, so don't take them all as removed.
        log_warning("Microsoft 365 returned no apps", company_id=company_id)
        await repo.save_check(company_id, state=FAILED, checked_at=now)
        return
    # The first read, of this tenant or of another one the company moved to,
    # learns what is there, so nothing in it is new.
    first = check is None or check["read_at"] is None or check["tenant_id"] != tenant_id
    await _store(company_id, found, first=first, now=now)
    await repo.save_check(company_id, state=OK, checked_at=now, read_at=now, tenant_id=tenant_id)


async def _store(company_id: int, found: Mapping[str, dict[str, Any]], *, first: bool, now: datetime) -> None:
    stored = {str(row["object_id"]): row for row in await repo.list_apps(company_id, include_removed=True)}
    for object_id, app in found.items():
        row = stored.get(object_id)
        reported_at = now if first or app["origin"] in NOT_NEWS else None
        if row is None:
            await repo.add_app(company_id, app, already_there=int(first), first_seen_at=now, reported_at=reported_at)
            continue
        if any(row[field] != value for field, value in app.items()):
            await repo.update_app(int(row["id"]), app)
        if row["removed_at"]:
            await repo.restore_app(
                int(row["id"]), already_there=int(first), first_seen_at=now, reported_at=reported_at
            )
    await repo.mark_removed(
        [int(row["id"]) for object_id, row in stored.items() if object_id not in found and not row["removed_at"]], now
    )


# --------------------------------------------------------------------------- #
# Checking companies
# --------------------------------------------------------------------------- #


async def check_company(company_id: int, *, force: bool = False) -> bool:
    """Read the company's apps if that is due, and report what is new or on the alert list.

    Returns ``False`` when it is already being checked.
    """
    async with db.acquire_lock(f"m365_apps_{company_id}", timeout=1) as acquired:
        if not acquired:
            return False
        now = _utcnow()
        check = await repo.get_check(company_id)
        if force or _is_due(check, now):
            await _read_tenant(company_id, check, now)
        # Also picks up anything an earlier check stored but couldn't report.
        await _report(company_id)
        return True


def start_company_check(company_id: int) -> bool:
    """Read a company's apps in the background. ``False`` when already doing so."""
    if company_id in _background:
        return False

    async def run() -> None:
        try:
            await check_company(company_id, force=True)
        except Exception as exc:  # noqa: BLE001
            log_warning("Microsoft 365 app check failed", company_id=company_id, error=str(exc))
        finally:
            _background.pop(company_id, None)

    _background[company_id] = asyncio.create_task(run(), name=f"m365_apps_{company_id}")
    return True


async def report_all_companies() -> None:
    """Report apps on the alert list from what is already known, without asking Microsoft."""
    for company_id in await repo.list_connected_companies():
        try:
            async with db.acquire_lock(f"m365_apps_{company_id}", timeout=30) as acquired:
                # Otherwise its own check is running, and the next one reports this.
                if acquired:
                    await _report(company_id)
        except Exception as exc:  # noqa: BLE001 - the other companies are still reported
            log_warning("Could not report Microsoft 365 apps", company_id=company_id, error=str(exc))


def start_alert_list_check() -> None:
    """Apply a change to the alert list to every company, in the background."""
    task = asyncio.create_task(report_all_companies(), name="m365_app_alert_list")
    _list_checks.add(task)
    task.add_done_callback(_list_checks.discard)


async def run_due_checks() -> int:
    """Check every connected company, a few at a time."""
    limit = asyncio.Semaphore(MAX_CONCURRENT_COMPANIES)

    async def run(company_id: int) -> bool:
        async with limit:
            try:
                return await check_company(company_id)
            except Exception as exc:  # noqa: BLE001 - the other companies are still checked
                log_warning("Microsoft 365 app check failed", company_id=company_id, error=str(exc))
                return False

    results = await asyncio.gather(*(run(company_id) for company_id in await repo.list_connected_companies()))
    await repo.prune_removed(_utcnow() - KEEP_REMOVED)
    return sum(results)


async def schedule_job() -> None:
    from app.services.singleton_jobs import singleton_run

    seconds = int(JOB_INTERVAL.total_seconds())

    @singleton_run("m365_apps", ttl_seconds=seconds)
    async def _run_once() -> None:
        if get_component_availability().feature_pack_available("office365"):
            await run_due_checks()

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Microsoft 365 app check schedule failed", error=str(exc))
        await asyncio.sleep(seconds)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

ORIGIN_LABELS = {
    MICROSOFT: "Microsoft", OWN: "This company", EXTERNAL: "Another organisation", AZURE: "Azure resource",
    UNKNOWN: "Unknown",
}
MATCH_LABELS = {repo.APP_ID: "App ID is", repo.NAME: "Name is", repo.CONTAINS: "Name contains"}


async def _report(company_id: int) -> None:
    company = await companies_repo.get_company_by_id(company_id) or {}
    company_name = str(company.get("name") or f"Company {company_id}")
    listed = await _report_listed(company_id, company_name)
    await _report_new(company_id, company_name, listed)


async def _report_listed(company_id: int, company_name: str) -> set[int]:
    """Open tickets for active apps on the alert list. Returns which apps those are."""
    active = [row for row in await repo.list_listed_apps_of(company_id) if is_active(row)]
    current = {(int(row["entry_id"]), int(row["id"])) for row in active}
    await repo.delete_alerts([
        int(alert["id"]) for alert in await repo.list_alerts(company_id)
        if (int(alert["entry_id"]), int(alert["app_row_id"])) not in current
    ])
    # Without a ticket, because none could be opened, it is tried again each time.
    waiting = [row for row in active if row["alert_ticket_id"] is None]
    by_app: dict[int, list[dict[str, Any]]] = {}
    for row in waiting:
        by_app.setdefault(int(row["id"]), []).append(row)
    for group in _groups(list(by_app.values())):
        rows = [row for matches in group for row in matches]
        ticket_id = await _raise_ticket(
            company_id, [matches[0] for matches in group], "m365-app-alert", priority="urgent",
            subject=("Microsoft 365 app on the alert list: {name}", "{count} Microsoft 365 apps on the alert list"),
            body=listed_description(group),
        )
        if ticket_id is None and any(row["alert_id"] is None for row in rows):
            await _notify(company_id, (
                f"Microsoft 365 apps on the alert list at {company_name}: {_names(matches[0] for matches in group)}. "
                "A ticket couldn't be opened."
            ))
        for row in rows:
            await repo.save_alert(company_id, int(row["entry_id"]), int(row["id"]), ticket_id=ticket_id, now=_utcnow())
        if ticket_id is not None:
            await repo.mark_reported([int(matches[0]["id"]) for matches in group], _utcnow(), ticket_id)
    return {app_row_id for _, app_row_id in current}


async def _report_new(company_id: int, company_name: str, listed: set[int]) -> None:
    new = [row for row in await repo.list_apps(company_id) if not row["reported_at"] and int(row["id"]) not in listed]
    if not new:
        return
    setting = await repo.get_new_apps_setting(company_id)
    for group in _groups(new):
        ticket_id = None
        if setting == repo.TICKET:
            ticket_id = await _raise_ticket(
                company_id, group, "m365-new-app", priority="normal",
                subject=("New Microsoft 365 app: {name}", "{count} new Microsoft 365 apps"),
                body=new_description(group),
            )
        if ticket_id is None and setting != repo.OFF:
            await _notify(company_id, f"New Microsoft 365 app at {company_name}: {_names(group)}.")
        await repo.mark_reported([int(row["id"]) for row in group], _utcnow(), ticket_id)


def _groups(items: list[Any]) -> list[list[Any]]:
    """One ticket each, unless there are so many that they should share one."""
    return [items] if len(items) > MAX_TICKETS_PER_CHECK else [[item] for item in items]


def _names(apps: Iterable[Mapping[str, Any]]) -> str:
    names = [str(app["name"]) for app in apps]
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _facts(app: Mapping[str, Any]) -> list[str]:
    return [
        str(app["name"]),
        f"- App ID: {app['app_id'] or 'None'}",
        f"- Object ID in this tenant: {app['object_id']}",
        f"- From: {ORIGIN_LABELS.get(str(app['origin']), 'Unknown')}",
        f"- Verified publisher: {app['publisher'] or 'None'}",
    ]


def listed_description(group: Iterable[list[dict[str, Any]]]) -> str:
    lines = ["This tenant has a Microsoft 365 app that is on MyPortal's app alert list, and people can sign in to it:", ""]
    for matches in group:
        lines += _facts(matches[0])
        for match in matches:
            reason = f". {match['reason']}" if match["reason"] else ""
            lines.append(f"- On the list because: {MATCH_LABELS.get(match['match_type'], 'Matches')} {match['match_value']}{reason}")
        lines.append("")
    return "\n".join([
        *lines,
        "In the Microsoft Entra admin center, open the app under Enterprise applications:",
        "1. Under Properties, turn off \"Enabled for users to sign in\".",
        "2. Under Permissions, note what it could access. Under Sign-in logs, see who used it and when.",
        "3. Revoke the sessions of the people who used it, and check what was accessed.",
        "4. Delete the app.",
        "",
        "MyPortal doesn't block or remove apps by itself.",
    ])


NEW_APP_ADVICE = (
    "Check that someone asked for it, and what it can access. In the Microsoft Entra admin center, open the app "
    "under Enterprise applications, then Permissions. Audit logs there show who added it.\n"
    "\n"
    "If it was expected, close this ticket. If not, turn off \"Enabled for users to sign in\" under Properties while "
    "you find out."
)


def new_description(apps: Iterable[Mapping[str, Any]]) -> str:
    lines = ["Added to this Microsoft 365 tenant since the last check:", ""]
    for app in apps:
        lines += [*_facts(app), ""]
    return "\n".join([*lines, NEW_APP_ADVICE])


async def _notify(company_id: int, message: str) -> None:
    for admin_id in await users_repo.list_active_super_admin_ids():
        try:
            await notifications.emit_notification(
                event_type=ALERT_EVENT, message=message, user_id=admin_id,
                metadata={"company_id": company_id, "url": f"{PAGE_PATH}?company={company_id}"},
            )
        except Exception as exc:  # noqa: BLE001 - the others are still told
            log_warning("Could not send a Microsoft 365 app notification", user_id=admin_id, error=str(exc))


async def _raise_ticket(
    company_id: int, apps: list[dict[str, Any]], kind: str, *, priority: str, subject: tuple[str, str], body: str
) -> int | None:
    from app.services import tickets as tickets_service

    if len(apps) == 1:
        which, title = str(apps[0]["app_id"] or apps[0]["object_id"]), subject[0].format(name=apps[0]["name"])
    else:
        which, title = "several", subject[1].format(count=len(apps))
    reference = f"{kind}:{company_id}:{which}"[:128]
    try:
        existing = await tickets_repo.find_open_ticket_by_external_reference(reference)
        if existing:
            await tickets_repo.create_reply(ticket_id=int(existing["id"]), author_id=None, is_internal=True, body=body)
            return int(existing["id"])
        ticket = await tickets_service.create_ticket(
            subject=title[:255], description=body, requester_id=None, company_id=company_id, assigned_user_id=None,
            priority=priority, status=None, category=None, module_slug=MODULE_SLUG, external_reference=reference,
        )
    except Exception as exc:  # noqa: BLE001 - a notification is sent instead
        log_warning("Could not raise a Microsoft 365 app ticket", company_id=company_id, error=str(exc))
        return None
    log_info("Raised Microsoft 365 app ticket", company_id=company_id, ticket_id=ticket["id"], kind=kind)
    return int(ticket["id"])
