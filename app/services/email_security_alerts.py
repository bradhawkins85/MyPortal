"""Tell people when a domain's email security gets worse.

A check that starts failing opens a ticket for the company, or adds an internal
note to the one already open for the domain. Smaller drops, and lookalike
domains, are sent to super admins as notifications, which each of them can
change under *Notifications > Configure*.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.core.logging import log_info, log_warning
from app.repositories import companies as companies_repo
from app.repositories import email_security as repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as users_repo
from app.services import email_security_rules as rules
from app.services import notifications

MODULE_SLUG = "email-security"
CHECK_DROPPED = "email_security.check_dropped"
LOOKALIKE_FOUND = "email_security.lookalike_found"

# Best last. "Not needed" isn't here: starting to need a check isn't a drop.
_RANK = {rules.FAIL: 0, rules.WARNING: 1, rules.NOT_SET_UP: 2, rules.PASS: 3}


def compare(
    previous: Mapping[str, Any] | None, checks: Iterable[Mapping[str, Any]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return the statuses to remember and the checks that got worse.

    A check that couldn't finish keeps its last known status, so a fault in
    between never hides a drop. Results from older rules only set the start.
    """
    known = (previous or {}).get("known") or {}
    before: Mapping[str, str] = known.get("statuses") or {} if known.get("version") == rules.RULES_VERSION else {}
    statuses = dict(before)
    dropped = []
    for check in checks:
        if check["status"] == rules.UNKNOWN:
            continue
        old, new = before.get(check["key"]), check["status"]
        statuses[check["key"]] = new
        if old in _RANK and new in _RANK and _RANK[new] < _RANK[old]:
            dropped.append({"name": check["name"], "status": new, "label": check["label"], "summary": check["summary"]})
    return {"version": rules.RULES_VERSION, "statuses": statuses}, dropped


async def report_drops(company_id: int, domain: str, dropped: list[dict[str, Any]]) -> None:
    """Raise a ticket or notify about ``dropped``. Never fails the check."""
    try:
        failed = [check for check in dropped if check["status"] == rules.FAIL]
        if failed and (await repo.get_settings(company_id))["ticket_on_fail"]:
            if await _raise_ticket(company_id, domain, failed):
                dropped = [check for check in dropped if check not in failed]
        if dropped:
            company = await company_name(company_id)
            lines = " ".join(f"{check['name']}: {check['summary']}" for check in dropped)
            await notify(
                CHECK_DROPPED, f"Email security got worse for {domain} ({company}). {lines}",
                {"company_id": company_id, "domain": domain, "url": f"/email-security/{domain}"},
            )
    except Exception as exc:  # noqa: BLE001
        log_warning("Could not report an email security change", company_id=company_id, domain=domain, error=str(exc))


async def notify(event_type: str, message: str, metadata: dict[str, Any]) -> None:
    for admin_id in await users_repo.list_active_super_admin_ids():
        try:
            await notifications.emit_notification(
                event_type=event_type, message=message, user_id=admin_id, metadata=metadata
            )
        except Exception as exc:  # noqa: BLE001 - the others are still told
            log_warning("Could not send an email security notification", user_id=admin_id, error=str(exc))


async def company_name(company_id: int) -> str:
    company = await companies_repo.get_company_by_id(company_id) or {}
    return str(company.get("name") or f"Company {company_id}")


def ticket_description(domain: str, failed: Iterable[Mapping[str, Any]]) -> str:
    return "\n".join([
        f"An email security check found a new problem with {domain}.",
        "",
        *(f"- {check['name']}: {check['summary']}" for check in failed),
        "",
        "This wasn't failing at the last check. Open Security & Compliance > Email domain security and "
        f"choose {domain} to see what is published now and what to publish instead.",
    ])


async def _raise_ticket(company_id: int, domain: str, failed: list[dict[str, Any]]) -> bool:
    from app.services import tickets as tickets_service

    reference = f"email-security:{company_id}:{domain.lower()}"[:128]
    names = ", ".join(check["name"] for check in failed)
    try:
        existing = await tickets_repo.find_open_ticket_by_external_reference(reference)
        if existing:
            await tickets_repo.create_reply(
                ticket_id=int(existing["id"]), author_id=None, is_internal=True,
                body=ticket_description(domain, failed),
            )
            return True
        ticket = await tickets_service.create_ticket(
            subject=f"Email security problem on {domain}: {names}"[:255],
            description=ticket_description(domain, failed),
            requester_id=None,
            company_id=company_id,
            assigned_user_id=None,
            priority="high",
            status=None,
            category=None,
            module_slug=MODULE_SLUG,
            external_reference=reference,
        )
    except Exception as exc:  # noqa: BLE001 - a notification is sent instead
        log_warning("Could not raise an email security ticket", company_id=company_id, domain=domain, error=str(exc))
        return False
    log_info("Raised email security ticket", company_id=company_id, domain=domain, ticket_id=ticket["id"])
    return True
