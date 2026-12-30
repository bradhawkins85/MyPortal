"""Reads each connected tenant's logs and reports what looks like a takeover.

What counts is decided by :mod:`app.services.m365_sign_in_rules`. This module
reads Microsoft Graph and Exchange Online, remembers how far each log has been
read, and opens a ticket per person. Every log is read on its own, so one a
tenant isn't licensed for never hides the others.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from app.core.database import db
from app.core.logging import log_info, log_warning
from app.repositories import companies as companies_repo
from app.repositories import m365_sign_in_alerts as repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as users_repo
from app.services import m365 as m365_service
from app.services import m365_out_of_office as graph_batches
from app.services import m365_sign_in_rules as rules
from app.services import notifications
from app.services.component_availability import get_component_availability
from app.services.m365 import M365Error
from app.services.m365_sign_in_rules import Finding

GRAPH = "https://graph.microsoft.com/v1.0"
PAGE_PATH = "/m365/sign-in-alerts"
MODULE_SLUG = "m365-sign-in-alerts"
ALERT_EVENT = "m365_sign_in.alert"

SIGN_INS, CHANGES, RISK, RULES, MAILBOXES = "sign_ins", "changes", "risk", "inbox_rules", "mailbox_forwarding"
OK, BLOCKED, FAILED, DISCONNECTED = "ok", "blocked", "failed", "disconnected"

JOB_INTERVAL = timedelta(minutes=15)
JOB_STARTUP_DELAY_SECONDS = 4 * 60
INTERVALS = {
    SIGN_INS: JOB_INTERVAL, CHANGES: JOB_INTERVAL, RISK: timedelta(hours=1),
    RULES: timedelta(hours=6), MAILBOXES: timedelta(hours=6),
}
RETRY_AFTER = {BLOCKED: timedelta(hours=24), DISCONNECTED: timedelta(hours=1)}
# The job doesn't wake at exactly the same second each time.
DUE_TOLERANCE = timedelta(minutes=2)

LOOK_BACK = timedelta(days=7)
# Microsoft can log an event well after it happened.
OVERLAP = timedelta(hours=2)
MAX_LOG_PAGES = 50
KEEP_ALERTS = timedelta(days=90)
KEEP_COUNTRIES = timedelta(days=180)
MAX_TICKETS_PER_CHECK = 5
MAX_CONCURRENT_COMPANIES = 3

# Kept so background checks aren't garbage-collected before they finish.
_background: dict[int, asyncio.Task[Any]] = {}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


@dataclass
class _Tenant:
    """One check of one tenant. Holds what more than one log needs."""

    company_id: int
    now: datetime
    token: str
    expected_countries: set[str]
    _people: list[dict[str, Any]] | None = None
    _domains: set[str] | None = None

    async def people(self) -> list[dict[str, Any]]:
        if self._people is None:
            self._people = await m365_service._graph_get_all(
                self.token, f"{GRAPH}/users?$select=id,displayName,userPrincipalName,mail,accountEnabled&$top=999"
            )
        return self._people

    async def internal_domains(self) -> set[str]:
        """Every domain that belongs to the company, so forwarding inside it is ignored."""
        if self._domains is None:
            rows = await m365_service._graph_get_all(self.token, f"{GRAPH}/domains?$select=id,isVerified")
            verified = {str(row.get("id") or "").strip().lower() for row in rows if row.get("isVerified")}
            self._domains = (verified | await repo.email_domains(self.company_id)) - {""}
        return self._domains


async def _read_log(token: str, path: str, time_field: str, since: datetime) -> list[dict[str, Any]]:
    url: str | None = f"{GRAPH}{path}?$filter={quote(f'{time_field} ge {since.isoformat()}Z')}"
    records: list[dict[str, Any]] = []
    for _ in range(MAX_LOG_PAGES):
        page = await m365_service._graph_get(token, url)
        records.extend(page.get("value") or [])
        url = page.get("@odata.nextLink")
        if not url:
            return records
    log_warning("A Microsoft 365 log was too long to read in full", path=path, records=len(records))
    return records


# --------------------------------------------------------------------------- #
# One reader per log. ``since`` is None the first time.
# --------------------------------------------------------------------------- #


async def _sign_ins(tenant: _Tenant, since: datetime | None) -> list[Finding]:
    entries = [
        entry for raw in await _read_log(
            tenant.token, "/auditLogs/signIns", "createdDateTime", since or tenant.now - LOOK_BACK
        ) if (entry := rules.read_sign_in(raw))
    ]
    known = await repo.known_countries(tenant.company_id)
    # The first read learns what is normal, so nothing in it is new.
    findings = rules.new_countries(entries, known, tenant.expected_countries) if since else []
    findings += rules.guessed_passwords(entries)
    # Stored before the countries: if this stops in between, the alert isn't lost.
    await _store(tenant, findings, since is None)

    latest: dict[tuple[str, str], rules.SignIn] = {}
    for entry in entries:
        if entry.error_code == 0 and entry.country:
            current = latest.get((entry.user_id, entry.country))
            if current is None or entry.at > current.at:
                latest[(entry.user_id, entry.country)] = entry
    for (user_id, country), entry in latest.items():
        seen_at = rules.when(known.get(user_id, {}).get(country))
        if seen_at is None or entry.at - seen_at > timedelta(days=1):
            await repo.save_country(tenant.company_id, user_id, entry.principal_name, country, entry.at)
    return findings


async def _changes(tenant: _Tenant, since: datetime | None) -> list[Finding]:
    records = await _read_log(
        tenant.token, "/auditLogs/directoryAudits", "activityDateTime", since or tenant.now - LOOK_BACK
    )
    findings = rules.new_administrators(records)
    for finding, check_methods in rules.mfa_changes(records):
        if check_methods:
            has_method = await _has_mfa_method(tenant.token, finding.user_id)
            if has_method:
                continue
            if has_method is None:
                finding = replace(finding, summary="An MFA method was deleted. MyPortal couldn't check what is left.")
        findings.append(finding)
    await _store(tenant, findings, since is None)
    return findings


async def _has_mfa_method(token: str, user_id: str) -> bool | None:
    """Whether a deleted method still leaves one. People often delete one to replace it."""
    segment = m365_service._graph_path_segment(user_id)
    try:
        methods = await m365_service._graph_get_all(token, f"{GRAPH}/users/{segment}/authentication/methods")
    except M365Error as exc:
        return True if exc.http_status == 404 else None  # 404: the account has gone too
    return rules.has_mfa_method(methods)


async def _risk(tenant: _Tenant, since: datetime | None) -> list[Finding]:
    records: list[dict[str, Any]] = []
    for state in rules.RISK_STATES:
        condition = quote(f"riskState eq '{state}'")
        records += await m365_service._graph_get_all(
            tenant.token, f"{GRAPH}/identityProtection/riskyUsers?$filter={condition}"
        )
    findings = rules.risky_users(records, since or tenant.now - LOOK_BACK)
    await _store(tenant, findings, since is None)
    return findings


async def _inbox_rules(tenant: _Tenant, since: datetime | None) -> list[Finding]:
    internal = await tenant.internal_domains()
    people = [person for person in await tenant.people() if person.get("accountEnabled") and person.get("mail")]
    results = await graph_batches._run_batched(tenant.token, [
        {"method": "GET", "url": f"/users/{m365_service._graph_path_segment(person['id'])}/mailFolders/inbox/messageRules"}
        for person in people
    ])
    findings: list[Finding] = []
    read: list[str] = []
    refused = 0
    for person, (status, body, _error) in zip(people, results):
        if status == 200:
            findings += rules.forwarding_rules(person, (body or {}).get("value") or [], internal, tenant.now)
        elif status != 404:  # 404: no mailbox, so no rules
            refused += status == 403
            continue
        read.append(str(person["id"]))
    if people and not read:
        raise M365Error("No inbox rules could be read", http_status=403 if refused else None)
    await _store(tenant, findings, since is None)
    # Someone who has left or been blocked can't be read, so their old rules stay listed.
    await repo.end_missing_forwarding(
        tenant.company_id, rules.RULE_KEY, [item.key for item in findings], read, tenant.now
    )
    return findings


async def _mailbox_forwarding(tenant: _Tenant, since: datetime | None) -> list[Finding]:
    internal = await tenant.internal_domains()
    token, tenant_id = await m365_service._acquire_exo_access_token(tenant.company_id)
    data = await m365_service._exo_invoke_command(
        token, tenant_id, "Get-Mailbox", {"ResultSize": "Unlimited", "Filter": "ForwardingSmtpAddress -ne $null"}
    )
    rows = data.get("value") or []
    findings = [
        finding for row in ([rows] if isinstance(rows, dict) else rows)
        if (finding := rules.mailbox_forwarding(row, internal, tenant.now))
    ]
    await _store(tenant, findings, since is None)
    await repo.end_missing_forwarding(
        tenant.company_id, rules.MAILBOX_KEY, [item.key for item in findings], None, tenant.now
    )
    return findings


READERS: dict[str, Callable[[_Tenant, datetime | None], Awaitable[list[Finding]]]] = {
    SIGN_INS: _sign_ins, CHANGES: _changes, RISK: _risk, RULES: _inbox_rules, MAILBOXES: _mailbox_forwarding,
}


async def _store(tenant: _Tenant, findings: Iterable[Finding], first_check: bool) -> None:
    for finding in findings:
        await repo.save_alert(tenant.company_id, finding, first_check=first_check)


# --------------------------------------------------------------------------- #
# Checking a company
# --------------------------------------------------------------------------- #


def _is_due(check: Mapping[str, Any] | None, source: str, now: datetime) -> bool:
    checked_at = rules.when(check["checked_at"]) if check else None
    if checked_at is None:
        return True
    wait = RETRY_AFTER.get(str(check["state"]), INTERVALS[source])
    return now - checked_at >= wait - DUE_TOLERANCE


async def check_company(company_id: int, *, force: bool = False) -> bool:
    """Read the company's logs that are due, or all of them, and report new alerts.

    Returns ``False`` when it is turned off, or already being checked.
    """
    async with db.acquire_lock(f"m365_sign_in_alerts_{company_id}", timeout=1) as acquired:
        if not acquired:
            return False
        settings = await repo.get_settings(company_id)
        if not settings["enabled"]:
            return False
        now = _utcnow()
        checks = await repo.list_checks(company_id)
        due = [source for source in READERS if force or _is_due(checks.get(source), source, now)]
        if due:
            await _read_sources(company_id, due, checks, settings, now)
        # Also picks up anything an earlier check stored but couldn't report.
        await _report(company_id, bool(settings["open_tickets"]))
        return True


async def _read_sources(
    company_id: int, due: list[str], checks: Mapping[str, Mapping[str, Any]], settings: Mapping[str, Any], now: datetime
) -> None:
    try:
        token = await m365_service.acquire_access_token(company_id, force_client_credentials=True)
    except M365Error as exc:
        log_warning("Could not sign in to Microsoft 365 for sign-in alerts", company_id=company_id, error=str(exc))
        for source in due:
            await repo.save_check(company_id, source, state=DISCONNECTED, checked_at=now)
        return
    tenant = _Tenant(company_id, now, token, set(settings["expected_countries"]))
    for source in due:
        through = rules.when((checks.get(source) or {}).get("through_at"))
        since = max(through - OVERLAP, now - LOOK_BACK) if through else None
        try:
            await READERS[source](tenant, since)
        except Exception as exc:  # noqa: BLE001 - the other logs are still read
            state = BLOCKED if isinstance(exc, M365Error) and exc.http_status == 403 else FAILED
            log_warning("Could not read a Microsoft 365 log", company_id=company_id, source=source, error=str(exc))
            await repo.save_check(company_id, source, state=state, checked_at=now)
        else:
            await repo.save_check(company_id, source, state=OK, checked_at=now, through_at=now)


def start_company_check(company_id: int) -> bool:
    """Read all of a company's logs in the background. ``False`` when already doing so."""
    if company_id in _background:
        return False

    async def run() -> None:
        try:
            await check_company(company_id, force=True)
        except Exception as exc:  # noqa: BLE001
            log_warning("Microsoft 365 sign-in check failed", company_id=company_id, error=str(exc))
        finally:
            _background.pop(company_id, None)

    _background[company_id] = asyncio.create_task(run(), name=f"m365_sign_in_alerts_{company_id}")
    return True


async def run_due_checks() -> int:
    """Check every connected company, a few at a time."""
    limit = asyncio.Semaphore(MAX_CONCURRENT_COMPANIES)

    async def run(company_id: int) -> bool:
        async with limit:
            try:
                return await check_company(company_id)
            except Exception as exc:  # noqa: BLE001 - the other companies are still checked
                log_warning("Microsoft 365 sign-in check failed", company_id=company_id, error=str(exc))
                return False

    results = await asyncio.gather(*(run(company_id) for company_id in await repo.list_watched_companies()))
    now = _utcnow()
    await repo.prune(alerts_before=now - KEEP_ALERTS, countries_before=now - KEEP_COUNTRIES)
    return sum(results)


async def schedule_job() -> None:
    from app.services.singleton_jobs import singleton_run

    seconds = int(JOB_INTERVAL.total_seconds())

    @singleton_run("m365_sign_in_alerts", ttl_seconds=seconds)
    async def _run_once() -> None:
        if get_component_availability().feature_pack_available("office365"):
            await run_due_checks()

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Microsoft 365 sign-in check schedule failed", error=str(exc))
        await asyncio.sleep(seconds)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def _who(alert: Mapping[str, Any]) -> str:
    name, principal = str(alert["user_name"]), str(alert["principal_name"])
    return name if not principal or principal.lower() == name.lower() else f"{name} ({principal})"


def _line(alert: Mapping[str, Any]) -> str:
    at = rules.when(alert["occurred_at"])
    details = "; ".join(f"{name}: {value}" for name, value in alert["details"].items())
    seen = f" ({at:%d %b %Y %H:%M} UTC)" if at else ""
    return f"{alert['summary']}{f' {details}.' if details else ''}{seen}"


def ticket_description(people: Mapping[str, list[dict[str, Any]]]) -> str:
    lines = ["Microsoft 365 activity that can mean an account has been taken over:", ""]
    for alerts in people.values():
        lines += [_who(alerts[0]), *(f"- {_line(alert)}" for alert in alerts), ""]
    return "\n".join([
        *lines,
        "Ask the person if this was them, using a phone number you already have and not email. If it wasn't:",
        "1. Block sign-in, reset the password and sign them out everywhere.",
        "2. Remove sign-in methods, inbox rules and forwarding they don't recognise.",
        "3. Check what was sent from the mailbox, and warn anyone who received it.",
        "",
        "If it was expected, close this ticket and mark the alert as reviewed under Office 365 > Sign-in alerts.",
    ])


async def _report(company_id: int, open_tickets: bool) -> None:
    alerts = await repo.list_unreported(company_id)
    if not alerts:
        return
    company = await companies_repo.get_company_by_id(company_id) or {}
    company_name = str(company.get("name") or f"Company {company_id}")

    found_first = [alert for alert in alerts if alert["first_check"]]
    if found_first:
        await _notify(company_id, (
            f"The first check of {company_name}'s Microsoft 365 found {len(found_first)} "
            f"thing{'' if len(found_first) == 1 else 's'} to review, such as forwarding and administrators "
            "added recently. No tickets were opened."
        ))
        await repo.mark_reported([alert["id"] for alert in found_first], _utcnow(), None)

    people: dict[str, list[dict[str, Any]]] = {}
    for alert in alerts:
        if not alert["first_check"]:
            people.setdefault(str(alert["principal_name"] or alert["user_id"]).lower(), []).append(alert)
    if not people:
        return
    groups = [people] if len(people) > MAX_TICKETS_PER_CHECK else [{who: found} for who, found in people.items()]
    for group in groups:
        ticket_id = await _raise_ticket(company_id, company_name, group) if open_tickets else None
        if ticket_id is None:
            await _notify(company_id, _notification(company_name, group))
        await repo.mark_reported(
            [alert["id"] for found in group.values() for alert in found], _utcnow(), ticket_id
        )


def _notification(company_name: str, people: Mapping[str, list[dict[str, Any]]]) -> str:
    if len(people) > 1:
        return f"Microsoft 365 sign-in alerts for {len(people)} people at {company_name}."
    alerts = next(iter(people.values()))
    return f"{_who(alerts[0])} at {company_name}: {' '.join(str(alert['summary']) for alert in alerts)}"


async def _notify(company_id: int, message: str) -> None:
    for admin_id in await users_repo.list_active_super_admin_ids():
        try:
            await notifications.emit_notification(
                event_type=ALERT_EVENT, message=message, user_id=admin_id,
                metadata={"company_id": company_id, "url": f"{PAGE_PATH}?company={company_id}"},
            )
        except Exception as exc:  # noqa: BLE001 - the others are still told
            log_warning("Could not send a sign-in alert notification", user_id=admin_id, error=str(exc))


async def _raise_ticket(company_id: int, company_name: str, people: Mapping[str, list[dict[str, Any]]]) -> int | None:
    from app.services import tickets as tickets_service

    if len(people) == 1:
        alerts = next(iter(people.values()))
        who, subject = str(alerts[0]["user_id"]).lower(), f"Microsoft 365 sign-in alert: {_who(alerts[0])}"
    else:
        who, subject = "several", f"Microsoft 365 sign-in alerts for {len(people)} people"
    reference = f"m365-sign-in:{company_id}:{who}"[:128]
    body = ticket_description(people)
    try:
        existing = await tickets_repo.find_open_ticket_by_external_reference(reference)
        if existing:
            await tickets_repo.create_reply(ticket_id=int(existing["id"]), author_id=None, is_internal=True, body=body)
            return int(existing["id"])
        ticket = await tickets_service.create_ticket(
            subject=subject[:255], description=body, requester_id=None, company_id=company_id, assigned_user_id=None,
            priority="high", status=None, category=None, module_slug=MODULE_SLUG, external_reference=reference,
        )
    except Exception as exc:  # noqa: BLE001 - a notification is sent instead
        log_warning("Could not raise a sign-in alert ticket", company_id=company_id, error=str(exc))
        return None
    log_info("Raised Microsoft 365 sign-in ticket", company_id=company_id, company=company_name, ticket_id=ticket["id"])
    return int(ticket["id"])
