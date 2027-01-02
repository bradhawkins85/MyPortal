"""The apps in each Microsoft 365 tenant, and the list of apps to alert about."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app.core.database import db

TICKET, NOTIFY, OFF = "ticket", "notify", "off"
APP_ID, NAME, CONTAINS = "app_id", "name", "contains"


# --------------------------------------------------------------------------- #
# Settings and checks
# --------------------------------------------------------------------------- #


async def get_new_apps_setting(company_id: int) -> str:
    row = await db.fetch_one("SELECT new_apps FROM m365_app_settings WHERE company_id = ?", (company_id,))
    return str(row["new_apps"]) if row else TICKET


async def save_new_apps_setting(company_id: int, new_apps: str, now: datetime) -> None:
    if await db.fetch_one("SELECT company_id FROM m365_app_settings WHERE company_id = ?", (company_id,)):
        await db.execute(
            "UPDATE m365_app_settings SET new_apps = ?, updated_at = ? WHERE company_id = ?", (new_apps, now, company_id)
        )
        return
    await db.execute(
        "INSERT INTO m365_app_settings (company_id, new_apps, updated_at) VALUES (?, ?, ?)", (company_id, new_apps, now)
    )


async def is_connected(company_id: int) -> bool:
    return bool(await db.fetch_one(
        "SELECT company_id FROM company_m365_credentials WHERE company_id = ?", (company_id,)
    ))


async def list_connected_companies() -> list[int]:
    rows = await db.fetch_all(
        """SELECT DISTINCT m.company_id
           FROM company_m365_credentials m
           INNER JOIN companies c ON c.id = m.company_id
           WHERE c.archived = 0 OR c.archived IS NULL
           ORDER BY m.company_id""",
        (),
    )
    return [int(row["company_id"]) for row in rows or []]


async def get_check(company_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT tenant_id, state, checked_at, read_at FROM m365_app_checks WHERE company_id = ?", (company_id,)
    )
    return dict(row) if row else None


async def save_check(
    company_id: int, *, state: str, checked_at: datetime, read_at: datetime | None = None, tenant_id: str | None = None
) -> None:
    """Record a check. One that failed keeps when the apps were last read, and from which tenant."""
    if await db.fetch_one("SELECT company_id FROM m365_app_checks WHERE company_id = ?", (company_id,)):
        await db.execute(
            """UPDATE m365_app_checks SET state = ?, checked_at = ?, read_at = COALESCE(?, read_at),
                   tenant_id = COALESCE(?, tenant_id)
               WHERE company_id = ?""",
            (state, checked_at, read_at, tenant_id, company_id),
        )
        return
    await db.execute(
        "INSERT INTO m365_app_checks (company_id, tenant_id, state, checked_at, read_at) VALUES (?, ?, ?, ?, ?)",
        (company_id, tenant_id, state, checked_at, read_at),
    )


# --------------------------------------------------------------------------- #
# Apps
# --------------------------------------------------------------------------- #


async def list_apps(company_id: int, *, include_removed: bool = False) -> list[dict[str, Any]]:
    if include_removed:
        rows = await db.fetch_all("SELECT * FROM m365_apps WHERE company_id = ? ORDER BY name, id", (company_id,))
    else:
        rows = await db.fetch_all(
            "SELECT * FROM m365_apps WHERE company_id = ? AND removed_at IS NULL ORDER BY name, id", (company_id,)
        )
    return [dict(row) for row in rows or []]


async def add_app(
    company_id: int, app: Mapping[str, Any], *, already_there: int, first_seen_at: datetime, reported_at: datetime | None
) -> None:
    await db.execute(
        """INSERT INTO m365_apps
           (company_id, object_id, app_id, name, publisher, origin, enabled, microsoft_disabled, already_there,
            first_seen_at, reported_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (company_id, app["object_id"], app["app_id"], app["name"], app["publisher"], app["origin"], app["enabled"],
         app["microsoft_disabled"], already_there, first_seen_at, reported_at),
    )


async def update_app(row_id: int, app: Mapping[str, Any]) -> None:
    await db.execute(
        """UPDATE m365_apps SET app_id = ?, name = ?, publisher = ?, origin = ?, enabled = ?, microsoft_disabled = ?
           WHERE id = ?""",
        (app["app_id"], app["name"], app["publisher"], app["origin"], app["enabled"], app["microsoft_disabled"], row_id),
    )


async def restore_app(row_id: int, *, already_there: int, first_seen_at: datetime, reported_at: datetime | None) -> None:
    """An app that had gone is back, so it counts as new again."""
    await db.execute(
        """UPDATE m365_apps SET removed_at = NULL, ticket_id = NULL, already_there = ?, first_seen_at = ?, reported_at = ?
           WHERE id = ?""",
        (already_there, first_seen_at, reported_at, row_id),
    )


async def mark_removed(row_ids: Iterable[int], now: datetime) -> None:
    for row_id in row_ids:
        await db.execute("UPDATE m365_apps SET removed_at = ? WHERE id = ?", (now, row_id))


async def mark_reported(row_ids: Iterable[int], now: datetime, ticket_id: int | None) -> None:
    for row_id in row_ids:
        await db.execute("UPDATE m365_apps SET reported_at = ?, ticket_id = ? WHERE id = ?", (now, ticket_id, row_id))


async def prune_removed(before: datetime) -> None:
    await db.execute("DELETE FROM m365_apps WHERE removed_at < ?", (before,))


async def search_all_companies(query: str, *, limit: int = 500) -> list[dict[str, Any]]:
    """Apps whose name contains the text, or with that app ID or object ID, in every tenant."""
    rows = await db.fetch_all(
        """SELECT a.*, c.name AS company_name
           FROM m365_apps a
           INNER JOIN companies c ON c.id = a.company_id
           WHERE (c.archived = 0 OR c.archived IS NULL) AND a.removed_at IS NULL
             AND (INSTR(LOWER(a.name), LOWER(?)) > 0 OR a.app_id = LOWER(?) OR a.object_id = LOWER(?))
           ORDER BY c.name, a.name, a.id LIMIT ?""",
        (query, query, query, limit),
    )
    return [dict(row) for row in rows or []]


# --------------------------------------------------------------------------- #
# Alert list
# --------------------------------------------------------------------------- #


async def list_entries() -> list[dict[str, Any]]:
    rows = await db.fetch_all("SELECT * FROM m365_app_alert_list ORDER BY created_at DESC, id DESC", ())
    return [dict(row) for row in rows or []]


async def get_entry(entry_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM m365_app_alert_list WHERE id = ?", (entry_id,))
    return dict(row) if row else None


async def find_entry(match_type: str, match_value: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM m365_app_alert_list WHERE match_type = ? AND LOWER(match_value) = LOWER(?)",
        (match_type, match_value),
    )
    return dict(row) if row else None


async def add_entry(
    match_type: str, match_value: str, reason: str | None, *, created_by: int | None, now: datetime
) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO m365_app_alert_list (match_type, match_value, reason, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (match_type, match_value, reason, created_by, now),
    )


async def update_entry(entry_id: int, match_type: str, match_value: str, reason: str | None) -> None:
    await db.execute(
        "UPDATE m365_app_alert_list SET match_type = ?, match_value = ?, reason = ? WHERE id = ?",
        (match_type, match_value, reason, entry_id),
    )


async def delete_entry(entry_id: int) -> None:
    await db.execute("DELETE FROM m365_app_alerts WHERE entry_id = ?", (entry_id,))
    await db.execute("DELETE FROM m365_app_alert_list WHERE id = ?", (entry_id,))


async def find_matches(match_type: str, match_value: str, *, limit: int = 500) -> list[dict[str, Any]]:
    """What an alert list entry would find in every tenant, before it is saved."""
    rows = await db.fetch_all(
        """SELECT a.*, c.name AS company_name
           FROM m365_apps a
           INNER JOIN companies c ON c.id = a.company_id
           WHERE (c.archived = 0 OR c.archived IS NULL) AND a.removed_at IS NULL
             AND ((? = 'app_id' AND a.app_id = LOWER(?))
               OR (? = 'name' AND LOWER(a.name) = LOWER(?))
               OR (? = 'contains' AND INSTR(LOWER(a.name), LOWER(?)) > 0))
           ORDER BY c.name, a.name, a.id LIMIT ?""",
        (match_type, match_value, match_type, match_value, match_type, match_value, limit),
    )
    return [dict(row) for row in rows or []]


async def list_listed_apps() -> list[dict[str, Any]]:
    """Every app that is on the alert list, in every tenant, with the entry it matches."""
    rows = await db.fetch_all(
        """SELECT a.*, c.name AS company_name, e.id AS entry_id, s.ticket_id AS alert_ticket_id
           FROM m365_app_alert_list e
           INNER JOIN m365_apps a ON (e.match_type = 'app_id' AND a.app_id = LOWER(e.match_value))
             OR (e.match_type = 'name' AND LOWER(a.name) = LOWER(e.match_value))
             OR (e.match_type = 'contains' AND INSTR(LOWER(a.name), LOWER(e.match_value)) > 0)
           INNER JOIN companies c ON c.id = a.company_id
           LEFT JOIN m365_app_alerts s ON s.entry_id = e.id AND s.app_row_id = a.id
           WHERE (c.archived = 0 OR c.archived IS NULL) AND a.removed_at IS NULL
           ORDER BY c.name, a.name, a.id""",
        (),
    )
    return [dict(row) for row in rows or []]


async def list_listed_apps_of(company_id: int) -> list[dict[str, Any]]:
    """The company's apps that are on the alert list, one row for each entry an app matches."""
    rows = await db.fetch_all(
        """SELECT a.*, e.id AS entry_id, e.match_type, e.match_value, e.reason,
                  s.id AS alert_id, s.ticket_id AS alert_ticket_id
           FROM m365_app_alert_list e
           INNER JOIN m365_apps a ON (e.match_type = 'app_id' AND a.app_id = LOWER(e.match_value))
             OR (e.match_type = 'name' AND LOWER(a.name) = LOWER(e.match_value))
             OR (e.match_type = 'contains' AND INSTR(LOWER(a.name), LOWER(e.match_value)) > 0)
           LEFT JOIN m365_app_alerts s ON s.entry_id = e.id AND s.app_row_id = a.id
           WHERE a.company_id = ? AND a.removed_at IS NULL
           ORDER BY a.name, a.id, e.id""",
        (company_id,),
    )
    return [dict(row) for row in rows or []]


async def list_alerts(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, entry_id, app_row_id, ticket_id FROM m365_app_alerts WHERE company_id = ?", (company_id,)
    )
    return [dict(row) for row in rows or []]


async def save_alert(company_id: int, entry_id: int, app_row_id: int, *, ticket_id: int | None, now: datetime) -> None:
    existing = await db.fetch_one(
        "SELECT id FROM m365_app_alerts WHERE entry_id = ? AND app_row_id = ?", (entry_id, app_row_id)
    )
    if existing:
        await db.execute("UPDATE m365_app_alerts SET ticket_id = ? WHERE id = ?", (ticket_id, existing["id"]))
        return
    await db.execute(
        "INSERT INTO m365_app_alerts (company_id, entry_id, app_row_id, ticket_id, alerted_at) VALUES (?, ?, ?, ?, ?)",
        (company_id, entry_id, app_row_id, ticket_id, now),
    )


async def delete_alerts(alert_ids: Iterable[int]) -> None:
    for alert_id in alert_ids:
        await db.execute("DELETE FROM m365_app_alerts WHERE id = ?", (alert_id,))
