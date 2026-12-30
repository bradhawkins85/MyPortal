"""Microsoft 365 sign-in alerts, their settings, and the countries people use."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app.core.database import db

DEFAULT_SETTINGS: dict[str, Any] = {"enabled": True, "open_tickets": True, "expected_countries": []}


def _alert(row: Mapping[str, Any]) -> dict[str, Any]:
    alert = dict(row)
    try:
        details = json.loads(alert.pop("details_json", None) or "{}")
    except (TypeError, ValueError):
        details = {}
    alert["details"] = details if isinstance(details, dict) else {}
    return alert


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


async def get_settings(company_id: int) -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT enabled, open_tickets, expected_countries FROM m365_sign_in_settings WHERE company_id = ?",
        (company_id,),
    )
    if not row:
        return {**DEFAULT_SETTINGS, "expected_countries": []}
    return {
        "enabled": bool(row["enabled"]), "open_tickets": bool(row["open_tickets"]),
        "expected_countries": [code for code in str(row["expected_countries"] or "").split(",") if code],
    }


async def save_settings(
    company_id: int, *, enabled: bool, open_tickets: bool, expected_countries: Iterable[str], now: datetime
) -> None:
    values = (int(enabled), int(open_tickets), ",".join(sorted(expected_countries)), now, company_id)
    if await db.fetch_one("SELECT company_id FROM m365_sign_in_settings WHERE company_id = ?", (company_id,)):
        await db.execute(
            "UPDATE m365_sign_in_settings SET enabled = ?, open_tickets = ?, expected_countries = ?, updated_at = ? "
            "WHERE company_id = ?",
            values,
        )
        return
    await db.execute(
        "INSERT INTO m365_sign_in_settings (enabled, open_tickets, expected_countries, updated_at, company_id) "
        "VALUES (?, ?, ?, ?, ?)",
        values,
    )


async def is_connected(company_id: int) -> bool:
    return bool(await db.fetch_one(
        "SELECT company_id FROM company_m365_credentials WHERE company_id = ?", (company_id,)
    ))


async def list_watched_companies() -> list[int]:
    """Active companies connected to Microsoft 365 that haven't turned this off."""
    rows = await db.fetch_all(
        """SELECT DISTINCT m.company_id
           FROM company_m365_credentials m
           INNER JOIN companies c ON c.id = m.company_id
           LEFT JOIN m365_sign_in_settings s ON s.company_id = m.company_id
           WHERE (s.enabled = 1 OR s.company_id IS NULL) AND (c.archived = 0 OR c.archived IS NULL)
           ORDER BY m.company_id""",
        (),
    )
    return [int(row["company_id"]) for row in rows or []]


async def email_domains(company_id: int) -> set[str]:
    rows = await db.fetch_all("SELECT domain FROM company_email_domains WHERE company_id = ?", (company_id,))
    return {str(row["domain"]).strip().lower() for row in rows or []}


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


async def list_checks(company_id: int) -> dict[str, dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT source, state, through_at, checked_at FROM m365_sign_in_checks WHERE company_id = ?", (company_id,)
    )
    return {str(row["source"]): dict(row) for row in rows or []}


async def save_check(
    company_id: int, source: str, *, state: str, checked_at: datetime, through_at: datetime | None = None
) -> None:
    """Record a read. Without ``through_at`` the log is read from the same point next time."""
    existing = await db.fetch_one(
        "SELECT id FROM m365_sign_in_checks WHERE company_id = ? AND source = ?", (company_id, source)
    )
    if existing:
        await db.execute(
            "UPDATE m365_sign_in_checks SET state = ?, checked_at = ?, through_at = COALESCE(?, through_at) WHERE id = ?",
            (state, checked_at, through_at, existing["id"]),
        )
        return
    await db.execute(
        "INSERT INTO m365_sign_in_checks (company_id, source, state, through_at, checked_at) VALUES (?, ?, ?, ?, ?)",
        (company_id, source, state, through_at, checked_at),
    )


# --------------------------------------------------------------------------- #
# Countries
# --------------------------------------------------------------------------- #


async def known_countries(company_id: int) -> dict[str, dict[str, Any]]:
    """When each person was last seen in each country they have used."""
    rows = await db.fetch_all(
        "SELECT user_id, country, last_seen_at FROM m365_sign_in_countries WHERE company_id = ?", (company_id,)
    )
    people: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        people.setdefault(str(row["user_id"]), {})[str(row["country"])] = row["last_seen_at"]
    return people


async def save_country(company_id: int, user_id: str, principal_name: str, country: str, seen_at: datetime) -> None:
    existing = await db.fetch_one(
        "SELECT id FROM m365_sign_in_countries WHERE company_id = ? AND user_id = ? AND country = ?",
        (company_id, user_id, country),
    )
    if existing:
        await db.execute("UPDATE m365_sign_in_countries SET last_seen_at = ? WHERE id = ?", (seen_at, existing["id"]))
        return
    await db.execute(
        "INSERT INTO m365_sign_in_countries (company_id, user_id, principal_name, country, last_seen_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (company_id, user_id, principal_name, country, seen_at),
    )


# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #


async def save_alert(company_id: int, finding: Any, *, first_check: bool) -> bool:
    """Store a new alert. An event already stored only has its last sighting updated."""
    existing = await db.fetch_one(
        "SELECT id FROM m365_sign_in_alerts WHERE company_id = ? AND kind = ? AND event_key = ?",
        (company_id, finding.kind, finding.key),
    )
    if existing:
        await db.execute(
            "UPDATE m365_sign_in_alerts SET last_seen_at = ? WHERE id = ?", (finding.occurred_at, existing["id"])
        )
        return False
    await db.execute(
        """INSERT INTO m365_sign_in_alerts
           (company_id, kind, event_key, user_id, user_name, principal_name, summary, details_json, first_check,
            occurred_at, last_seen_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (company_id, finding.kind, finding.key, finding.user_id[:320], finding.user_name[:255],
         finding.principal_name[:320], finding.summary[:500], json.dumps(finding.details), int(first_check),
         finding.occurred_at, finding.occurred_at),
    )
    return True


async def end_missing_forwarding(
    company_id: int, prefix: str, current: Iterable[str], checked_users: Iterable[str] | None, now: datetime
) -> None:
    """Close alerts for forwarding that has gone, so putting it back raises a new one.

    ``prefix`` picks rules or mailbox forwarding. ``checked_users`` limits this
    to people whose rules were read, when some couldn't be.
    """
    keep, checked = set(current), None if checked_users is None else set(checked_users)
    rows = await db.fetch_all(
        """SELECT id, event_key, user_id FROM m365_sign_in_alerts
           WHERE company_id = ? AND kind = 'forwarding' AND ended_at IS NULL""",
        (company_id,),
    )
    for row in rows or []:
        key = str(row["event_key"])
        if not key.startswith(prefix) or key in keep or (checked is not None and str(row["user_id"]) not in checked):
            continue
        await db.execute(
            "UPDATE m365_sign_in_alerts SET ended_at = ?, event_key = ? WHERE id = ?",
            (now, f"ended:{row['id']}", row["id"]),
        )


async def list_alerts(company_id: int, *, reviewed: bool, limit: int = 500) -> list[dict[str, Any]]:
    if reviewed:
        rows = await db.fetch_all(
            """SELECT * FROM m365_sign_in_alerts WHERE company_id = ? AND reviewed_at IS NOT NULL
               ORDER BY reviewed_at DESC, id DESC LIMIT ?""",
            (company_id, limit),
        )
    else:
        rows = await db.fetch_all(
            """SELECT * FROM m365_sign_in_alerts WHERE company_id = ? AND reviewed_at IS NULL
               ORDER BY occurred_at DESC, id DESC LIMIT ?""",
            (company_id, limit),
        )
    return [_alert(row) for row in rows or []]


async def list_unreported(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT * FROM m365_sign_in_alerts WHERE company_id = ? AND reported_at IS NULL ORDER BY occurred_at, id",
        (company_id,),
    )
    return [_alert(row) for row in rows or []]


async def mark_reported(alert_ids: Iterable[int], now: datetime, ticket_id: int | None) -> None:
    for alert_id in alert_ids:
        await db.execute(
            "UPDATE m365_sign_in_alerts SET reported_at = ?, ticket_id = ? WHERE id = ?", (now, ticket_id, alert_id)
        )


async def set_reviewed(company_id: int, alert_id: int, *, user_id: int | None, now: datetime | None) -> str | None:
    """Mark an alert reviewed, or not when ``now`` is empty. Returns whose it is."""
    row = await db.fetch_one(
        "SELECT id, user_name FROM m365_sign_in_alerts WHERE company_id = ? AND id = ?", (company_id, alert_id)
    )
    if not row:
        return None
    await db.execute(
        "UPDATE m365_sign_in_alerts SET reviewed_at = ?, reviewed_by = ? WHERE id = ?",
        (now, user_id if now else None, alert_id),
    )
    return str(row["user_name"])


async def prune(*, alerts_before: datetime, countries_before: datetime) -> None:
    await db.execute("DELETE FROM m365_sign_in_alerts WHERE last_seen_at < ?", (alerts_before,))
    await db.execute("DELETE FROM m365_sign_in_countries WHERE last_seen_at < ?", (countries_before,))
