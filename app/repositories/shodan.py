"""Storage for the Shodan integration (see :mod:`app.services.shodan`)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable

from app.core.database import db

SETTINGS_DEFAULTS: dict[str, Any] = {
    "company_scanning_enabled": True,
    "fail2ban_lookups_enabled": True,
    "scope_mode": "detected",
    "ticket_new_services": False,
}

_LOOKUP_CHUNK = 500


def _chunks(values: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(values), _LOOKUP_CHUNK):
        yield values[start:start + _LOOKUP_CHUNK]


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


async def get_settings() -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT company_scanning_enabled, fail2ban_lookups_enabled, scope_mode, ticket_new_services, "
        "updated_at, updated_by FROM shodan_settings WHERE id = 1"
    )
    settings = dict(SETTINGS_DEFAULTS)
    if row:
        settings.update({
            "company_scanning_enabled": bool(row.get("company_scanning_enabled")),
            "fail2ban_lookups_enabled": bool(row.get("fail2ban_lookups_enabled")),
            "scope_mode": "included" if row.get("scope_mode") == "included" else "detected",
            "ticket_new_services": bool(row.get("ticket_new_services")),
            "updated_at": row.get("updated_at"),
        })
    return settings


async def save_settings(
    *,
    company_scanning_enabled: bool,
    fail2ban_lookups_enabled: bool,
    scope_mode: str,
    ticket_new_services: bool,
    user_id: int | None,
    now: datetime,
) -> None:
    values = (
        1 if company_scanning_enabled else 0,
        1 if fail2ban_lookups_enabled else 0,
        scope_mode,
        1 if ticket_new_services else 0,
        now,
        user_id,
    )
    if await db.fetch_one("SELECT id FROM shodan_settings WHERE id = 1"):
        await db.execute(
            "UPDATE shodan_settings SET company_scanning_enabled = %s, fail2ban_lookups_enabled = %s, "
            "scope_mode = %s, ticket_new_services = %s, updated_at = %s, updated_by = %s WHERE id = 1",
            values,
        )
        return
    await db.execute(
        "INSERT INTO shodan_settings (id, company_scanning_enabled, fail2ban_lookups_enabled, scope_mode, "
        "ticket_new_services, updated_at, updated_by) VALUES (1, %s, %s, %s, %s, %s, %s)",
        values,
    )


# --------------------------------------------------------------------------- #
# Include / exclude rules
# --------------------------------------------------------------------------- #


async def list_rules() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT r.id, r.action, r.network, r.company_id, r.note, r.created_at, c.name AS company_name "
        "FROM shodan_ip_rules r LEFT JOIN companies c ON c.id = r.company_id "
        "ORDER BY r.action ASC, r.network ASC, r.id ASC"
    )
    return [dict(row) for row in rows or []]


async def get_rule(rule_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, action, network, company_id, note FROM shodan_ip_rules WHERE id = %s", (rule_id,)
    )
    return dict(row) if row else None


async def create_rule(
    *, action: str, network: str, company_id: int | None, note: str | None, user_id: int | None, now: datetime
) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO shodan_ip_rules (action, network, company_id, note, created_at, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (action, network, company_id, note, now, user_id),
    )


async def delete_rule(rule_id: int) -> None:
    await db.execute("DELETE FROM shodan_ip_rules WHERE id = %s", (rule_id,))


# --------------------------------------------------------------------------- #
# Host results
# --------------------------------------------------------------------------- #


def _result_row(row: dict[str, Any]) -> dict[str, Any]:
    summary = None
    raw = row.get("summary_json")
    if raw:
        try:
            summary = json.loads(raw)
        except (TypeError, ValueError):
            summary = None
    return {
        "ip": row.get("ip_address"),
        "status": row.get("status"),
        "summary": summary,
        "error": row.get("error"),
        "looked_up_at": row.get("looked_up_at"),
    }


async def get_results(addresses: Iterable[str]) -> dict[str, dict[str, Any]]:
    wanted = sorted({address for address in addresses if address})
    found: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(wanted):
        placeholders = ", ".join(["%s"] * len(chunk))
        # Only generated %s placeholders are joined in; every address is bound.
        query = "SELECT ip_address, status, summary_json, error, looked_up_at FROM shodan_host_results WHERE ip_address IN (" + placeholders + ")"  # nosec B608
        for row in await db.fetch_all(query, tuple(chunk)) or []:
            found[str(row["ip_address"])] = _result_row(row)
    return found


async def save_result(
    *, ip: str, status: str, summary: dict[str, Any] | None, error: str | None, now: datetime
) -> None:
    payload = json.dumps(summary, default=str) if summary is not None else None
    if await db.fetch_one("SELECT id FROM shodan_host_results WHERE ip_address = %s", (ip,)):
        await db.execute(
            "UPDATE shodan_host_results SET status = %s, summary_json = %s, error = %s, looked_up_at = %s "
            "WHERE ip_address = %s",
            (status, payload, error, now, ip),
        )
        return
    await db.execute(
        "INSERT INTO shodan_host_results (ip_address, status, summary_json, error, looked_up_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (ip, status, payload, error, now),
    )


# --------------------------------------------------------------------------- #
# Credit ledger
# --------------------------------------------------------------------------- #


async def record_usage(
    *, credit_type: str, purpose: str, ip: str | None, company_id: int | None, user_id: int | None, now: datetime
) -> None:
    await db.execute(
        "INSERT INTO shodan_usage (used_at, credit_type, purpose, ip_address, company_id, user_id) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (now, credit_type, purpose, ip, company_id, user_id),
    )


async def usage_since(since: datetime) -> dict[str, dict[str, int]]:
    """``{credit_type: {purpose: count}}`` for credits spent since ``since``."""

    rows = await db.fetch_all(
        "SELECT credit_type, purpose, COUNT(*) AS used FROM shodan_usage WHERE used_at >= %s "
        "GROUP BY credit_type, purpose",
        (since,),
    )
    usage: dict[str, dict[str, int]] = {}
    for row in rows or []:
        usage.setdefault(str(row["credit_type"]), {})[str(row["purpose"])] = int(row["used"] or 0)
    return usage


# --------------------------------------------------------------------------- #
# Company addresses and services
# --------------------------------------------------------------------------- #


async def detected_company_addresses(company_id: int | None = None) -> list[dict[str, Any]]:
    """Public addresses live (unarchived) assets report now, one row per asset and address."""

    if company_id is None:
        rows = await db.fetch_all(
            "SELECT a.company_id, c.name AS company_name, a.id AS asset_id, a.name AS asset_name, "
            "a.wan_ipv4, a.wan_ipv6, a.wan_ip_updated_at FROM assets a JOIN companies c ON c.id = a.company_id "
            "WHERE a.archived_at IS NULL AND (a.wan_ipv4 IS NOT NULL OR a.wan_ipv6 IS NOT NULL) "
            "ORDER BY c.name ASC, a.name ASC, a.id ASC"
        )
    else:
        rows = await db.fetch_all(
            "SELECT a.company_id, c.name AS company_name, a.id AS asset_id, a.name AS asset_name, "
            "a.wan_ipv4, a.wan_ipv6, a.wan_ip_updated_at FROM assets a JOIN companies c ON c.id = a.company_id "
            "WHERE a.archived_at IS NULL AND (a.wan_ipv4 IS NOT NULL OR a.wan_ipv6 IS NOT NULL) "
            "AND a.company_id = %s ORDER BY c.name ASC, a.name ASC, a.id ASC",
            (company_id,),
        )
    return [dict(row) for row in rows or []]


async def company_address_last_seen() -> dict[tuple[int, str], Any]:
    """When a device last reported each company's public address: ``{(company_id, ip): last_seen_at}``."""

    rows = await db.fetch_all(
        "SELECT company_id, ip_address, MAX(last_seen_at) AS last_seen_at FROM asset_wan_ip_history "
        "WHERE company_id IS NOT NULL GROUP BY company_id, ip_address"
    )
    return {(int(row["company_id"]), str(row["ip_address"])): row["last_seen_at"] for row in rows or []}


async def list_company_services(company_id: int, ip: str | None = None) -> list[dict[str, Any]]:
    if ip is None:
        rows = await db.fetch_all(
            "SELECT id, company_id, ip_address, port, transport, product, version, first_seen_at, "
            "last_seen_at, active, ticket_id FROM shodan_company_services WHERE company_id = %s "
            "ORDER BY ip_address ASC, port ASC, transport ASC",
            (company_id,),
        )
    else:
        rows = await db.fetch_all(
            "SELECT id, company_id, ip_address, port, transport, product, version, first_seen_at, "
            "last_seen_at, active, ticket_id FROM shodan_company_services WHERE company_id = %s "
            "AND ip_address = %s ORDER BY port ASC, transport ASC",
            (company_id, ip),
        )
    return [dict(row) for row in rows or []]


async def insert_company_service(
    *, company_id: int, ip: str, port: int, transport: str, product: str | None, version: str | None, now: datetime
) -> None:
    await db.execute(
        "INSERT INTO shodan_company_services (company_id, ip_address, port, transport, product, version, "
        "first_seen_at, last_seen_at, active) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1)",
        (company_id, ip, port, transport, product, version, now, now),
    )


async def update_company_service(
    service_id: int, *, product: str | None, version: str | None, active: bool, now: datetime,
    reset_first_seen: bool = False,
) -> None:
    if reset_first_seen:
        await db.execute(
            "UPDATE shodan_company_services SET product = %s, version = %s, active = %s, last_seen_at = %s, "
            "first_seen_at = %s, ticket_id = NULL WHERE id = %s",
            (product, version, 1 if active else 0, now, now, service_id),
        )
        return
    if active:
        await db.execute(
            "UPDATE shodan_company_services SET product = %s, version = %s, active = 1, last_seen_at = %s "
            "WHERE id = %s",
            (product, version, now, service_id),
        )
    else:
        await db.execute("UPDATE shodan_company_services SET active = 0 WHERE id = %s", (service_id,))


async def set_service_ticket(service_ids: list[int], ticket_id: int) -> None:
    for service_id in service_ids:
        await db.execute(
            "UPDATE shodan_company_services SET ticket_id = %s WHERE id = %s", (ticket_id, service_id)
        )


async def get_company_ticket_setting(company_id: int) -> bool | None:
    row = await db.fetch_one(
        "SELECT ticket_new_services FROM shodan_company_settings WHERE company_id = %s", (company_id,)
    )
    if not row or row.get("ticket_new_services") is None:
        return None
    return bool(row["ticket_new_services"])


async def set_company_ticket_setting(company_id: int, value: bool | None, now: datetime) -> None:
    stored = None if value is None else (1 if value else 0)
    if await db.fetch_one("SELECT company_id FROM shodan_company_settings WHERE company_id = %s", (company_id,)):
        await db.execute(
            "UPDATE shodan_company_settings SET ticket_new_services = %s, updated_at = %s WHERE company_id = %s",
            (stored, now, company_id),
        )
        return
    await db.execute(
        "INSERT INTO shodan_company_settings (company_id, ticket_new_services, updated_at) VALUES (%s, %s, %s)",
        (company_id, stored, now),
    )
