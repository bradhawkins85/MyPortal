"""Email security results, alert settings and lookalike domains of each company.

Domains are matched in Python, not with a join: the two tables can have
different collations, which MySQL refuses to compare.
"""

from __future__ import annotations

import json
from collections.abc import Callable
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


# --------------------------------------------------------------------------- #
# Alert settings
# --------------------------------------------------------------------------- #


async def get_settings(company_id: int) -> dict[str, bool]:
    """The company's choices. Both alerts are on until someone turns them off."""
    row = await db.fetch_one(
        "SELECT ticket_on_fail, watch_lookalikes FROM email_security_settings WHERE company_id = ?", (company_id,)
    )
    if not row:
        return {"ticket_on_fail": True, "watch_lookalikes": True}
    return {"ticket_on_fail": bool(row["ticket_on_fail"]), "watch_lookalikes": bool(row["watch_lookalikes"])}


async def save_settings(company_id: int, *, ticket_on_fail: bool, watch_lookalikes: bool, now: datetime) -> None:
    values = (int(ticket_on_fail), int(watch_lookalikes), now, company_id)
    if await db.fetch_one("SELECT company_id FROM email_security_settings WHERE company_id = ?", (company_id,)):
        await db.execute(
            "UPDATE email_security_settings SET ticket_on_fail = ?, watch_lookalikes = ?, updated_at = ? "
            "WHERE company_id = ?",
            values,
        )
        return
    await db.execute(
        "INSERT INTO email_security_settings (ticket_on_fail, watch_lookalikes, updated_at, company_id) "
        "VALUES (?, ?, ?, ?)",
        values,
    )


# --------------------------------------------------------------------------- #
# Lookalike domains
# --------------------------------------------------------------------------- #


async def watched_domains() -> dict[int, list[str]]:
    """Email domains of the active companies that haven't turned lookalikes off."""
    rows = await db.fetch_all(
        """SELECT d.company_id, d.domain
           FROM company_email_domains d
           INNER JOIN companies c ON c.id = d.company_id
           LEFT JOIN email_security_settings s ON s.company_id = d.company_id
           WHERE (s.watch_lookalikes = 1 OR s.company_id IS NULL) AND (c.archived = 0 OR c.archived IS NULL)
           ORDER BY d.company_id, d.domain""",
        (),
    )
    domains: dict[int, list[str]] = {}
    for row in rows or []:
        domains.setdefault(int(row["company_id"]), []).append(str(row["domain"]))
    return domains


async def recent_scans(company_id: int, since: datetime) -> set[str]:
    rows = await db.fetch_all(
        "SELECT domain FROM email_lookalike_scans WHERE company_id = ? AND scanned_at >= ?", (company_id, since)
    )
    return {str(row["domain"]) for row in rows or []}


async def last_scan(company_id: int) -> datetime | str | None:
    row = await db.fetch_one(
        "SELECT MAX(scanned_at) AS scanned_at FROM email_lookalike_scans WHERE company_id = ?", (company_id,)
    )
    return row["scanned_at"] if row else None


async def was_scanned(company_id: int, domain: str) -> bool:
    return bool(await db.fetch_one(
        "SELECT id FROM email_lookalike_scans WHERE company_id = ? AND domain = ?", (company_id, domain)
    ))


async def record_scan(company_id: int, domain: str, now: datetime) -> None:
    if await was_scanned(company_id, domain):
        await db.execute(
            "UPDATE email_lookalike_scans SET scanned_at = ? WHERE company_id = ? AND domain = ?",
            (now, company_id, domain),
        )
        return
    await db.execute(
        "INSERT INTO email_lookalike_scans (company_id, domain, scanned_at) VALUES (?, ?, ?)",
        (company_id, domain, now),
    )


async def list_company_lookalikes(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """SELECT id, domain, lookalike, receives_mail, ignored, first_seen_at
           FROM email_lookalike_domains WHERE company_id = ?
           ORDER BY domain, ignored, receives_mail DESC, lookalike""",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def list_lookalikes(company_id: int, domain: str) -> list[dict[str, Any]]:
    return [row for row in await list_company_lookalikes(company_id) if row["domain"] == domain]


async def add_lookalike(company_id: int, domain: str, lookalike: str, *, receives_mail: bool, now: datetime) -> None:
    await db.execute(
        """INSERT INTO email_lookalike_domains (company_id, domain, lookalike, receives_mail, first_seen_at)
           VALUES (?, ?, ?, ?, ?)""",
        (company_id, domain, lookalike, int(receives_mail), now),
    )


async def set_lookalike_mail(lookalike_id: int, receives_mail: bool) -> None:
    await db.execute(
        "UPDATE email_lookalike_domains SET receives_mail = ? WHERE id = ?", (int(receives_mail), lookalike_id)
    )


async def set_lookalike_ignored(company_id: int, lookalike_id: int, ignored: bool) -> str | None:
    """Return the lookalike's name, or ``None`` when it isn't the company's."""
    row = await db.fetch_one(
        "SELECT lookalike FROM email_lookalike_domains WHERE id = ? AND company_id = ?", (lookalike_id, company_id)
    )
    if not row:
        return None
    await db.execute(
        "UPDATE email_lookalike_domains SET ignored = ? WHERE id = ? AND company_id = ?",
        (int(ignored), lookalike_id, company_id),
    )
    return str(row["lookalike"])


async def delete_lookalike(lookalike_id: int) -> None:
    await db.execute("DELETE FROM email_lookalike_domains WHERE id = ?", (lookalike_id,))


async def prune_lookalikes(registrable: Callable[[str], str]) -> None:
    """Forget scans of domains that no longer belong to the company."""
    current = {
        (int(row["company_id"]), registrable(str(row["domain"]).lower()))
        for row in await db.fetch_all("SELECT company_id, domain FROM company_email_domains", ()) or []
    }
    for row in await db.fetch_all("SELECT id, company_id, domain FROM email_lookalike_scans", ()) or []:
        if _key(row) in current:
            continue
        await db.execute(
            "DELETE FROM email_lookalike_domains WHERE company_id = ? AND domain = ?",
            (row["company_id"], row["domain"]),
        )
        await db.execute("DELETE FROM email_lookalike_scans WHERE id = ?", (row["id"],))
