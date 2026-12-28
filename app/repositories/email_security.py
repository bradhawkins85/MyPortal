"""Latest email security result for each company email domain.

Domains are matched in Python, not with a join: the two tables can have
different collations, which MySQL refuses to compare.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.core.database import db


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.pop("result_json", None)
    try:
        result = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        result = None
    row["result"] = result if isinstance(result, dict) else None
    return row


def _key(row: Any) -> tuple[int, str]:
    return int(row["company_id"]), str(row["domain"]).lower()


async def list_domains(company_id: int) -> list[dict[str, Any]]:
    """Every email domain the company has now, with its latest result if any."""
    domains = await db.fetch_all(
        "SELECT domain FROM company_email_domains WHERE company_id = ? ORDER BY domain", (company_id,)
    )
    results = await db.fetch_all(
        "SELECT domain, status, result_json, checked_at FROM email_domain_checks WHERE company_id = ?",
        (company_id,),
    )
    latest = {str(row["domain"]).lower(): _decode(dict(row)) for row in results or []}
    unchecked = {"status": None, "result": None, "checked_at": None}
    return [
        {**latest.get(str(row["domain"]).lower(), unchecked), "domain": str(row["domain"])}
        for row in domains or []
    ]


async def get_domain(company_id: int, domain: str) -> dict[str, Any] | None:
    """One of the company's own domains, or ``None``."""
    wanted = domain.lower()
    return next((row for row in await list_domains(company_id) if row["domain"].lower() == wanted), None)


async def save_result(
    company_id: int, domain: str, *, status: str, result: dict[str, Any], checked_at: datetime
) -> None:
    payload = json.dumps(result)
    if await _update_result(company_id, domain, status, payload, checked_at):
        return
    try:
        await db.execute(
            """INSERT INTO email_domain_checks (company_id, domain, status, result_json, checked_at)
               VALUES (?, ?, ?, ?, ?)""",
            (company_id, domain, status, payload, checked_at),
        )
    except Exception:  # noqa: BLE001 - another check of a new domain may have stored the row first
        if not await _update_result(company_id, domain, status, payload, checked_at):
            raise


async def _update_result(company_id: int, domain: str, status: str, payload: str, checked_at: datetime) -> bool:
    existing = await db.fetch_one(
        "SELECT id FROM email_domain_checks WHERE company_id = ? AND domain = ?", (company_id, domain)
    )
    if not existing:
        return False
    await db.execute(
        "UPDATE email_domain_checks SET status = ?, result_json = ?, checked_at = ? WHERE id = ?",
        (status, payload, checked_at, existing["id"]),
    )
    return True


async def due_domains(before: datetime) -> list[dict[str, Any]]:
    """Domains of active companies not checked since ``before``."""
    domains = await db.fetch_all(
        """SELECT d.company_id, d.domain
           FROM company_email_domains d
           INNER JOIN companies c ON c.id = d.company_id
           WHERE c.archived = 0 OR c.archived IS NULL
           ORDER BY d.company_id, d.domain""",
        (),
    )
    recent = await db.fetch_all(
        "SELECT company_id, domain FROM email_domain_checks WHERE checked_at >= ?", (before,)
    )
    done = {_key(row) for row in recent or []}
    return [dict(row) for row in domains or [] if _key(row) not in done]


async def prune_removed_domains() -> int:
    """Forget results for domains that no longer belong to the company."""
    current = {_key(row) for row in await db.fetch_all("SELECT company_id, domain FROM company_email_domains", ()) or []}
    stored = await db.fetch_all("SELECT id, company_id, domain FROM email_domain_checks", ()) or []
    removed = [int(row["id"]) for row in stored if _key(row) not in current]
    for check_id in removed:
        await db.execute("DELETE FROM email_domain_checks WHERE id = ?", (check_id,))
    return len(removed)


async def reported_dkim_selectors(company_id: int, since: datetime) -> dict[str, list[str]]:
    """DKIM selectors that DMARC reports have seen, by signing domain."""
    rows = await db.fetch_all(
        """SELECT a.domain, a.selector, MAX(p.date_end) AS last_seen
           FROM dmarc_auth_results a
           INNER JOIN dmarc_records r ON r.id = a.record_id
           INNER JOIN dmarc_reports p ON p.id = r.report_id
           WHERE a.company_id = ? AND a.mechanism = 'dkim' AND a.result = 'pass'
             AND a.selector IS NOT NULL AND a.selector <> '' AND p.date_end >= ?
           GROUP BY a.domain, a.selector
           ORDER BY last_seen DESC""",
        (company_id, since),
    )
    selectors: dict[str, list[str]] = {}
    for row in rows or []:
        selectors.setdefault(str(row["domain"]).rstrip(".").lower(), []).append(str(row["selector"]).lower())
    return selectors
