"""Storage for Fail2ban WHOIS lookups (see :mod:`app.features.fail2ban.whois`)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable

from app.core.database import db

_LOOKUP_CHUNK = 500


def _when(value: Any) -> Any:
    """SQLite returns dates as text."""

    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return value


def _row(row: dict[str, Any], *, with_raw: bool = False) -> dict[str, Any]:
    summary = None
    payload = row.get("summary_json")
    if payload:
        try:
            summary = json.loads(payload)
        except (TypeError, ValueError):
            summary = None
    result = {
        "ip": row.get("ip_address"),
        "ip_version": row.get("ip_version"),
        "status": row.get("status"),
        "range_start": row.get("range_start"),
        "range_end": row.get("range_end"),
        "registry": row.get("registry"),
        "server": row.get("server"),
        "summary": summary,
        "source_ip": row.get("source_ip"),
        "error": row.get("error"),
        "looked_up_at": _when(row.get("looked_up_at")),
    }
    if with_raw:
        result["raw_text"] = row.get("raw_text")
    return result


async def get_results(addresses: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Saved results (without the raw answer) for each address that has one."""

    wanted = sorted({address for address in addresses if address})
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(wanted), _LOOKUP_CHUNK):
        chunk = wanted[start:start + _LOOKUP_CHUNK]
        placeholders = ", ".join(["?"] * len(chunk))
        # Only generated ? placeholders are joined in; every address is bound.
        query = (
            "SELECT ip_address, ip_version, status, range_start, range_end, registry, server, summary_json, "
            "source_ip, error, looked_up_at FROM fail2ban_whois WHERE ip_address IN (" + placeholders + ")"  # nosec B608
        )
        for row in await db.fetch_all(query, tuple(chunk)) or []:
            found[str(row["ip_address"])] = _row(dict(row))
    return found


async def get_result(ip: str) -> dict[str, Any] | None:
    """One address's saved result, including the full WHOIS answer."""

    row = await db.fetch_one(
        "SELECT ip_address, ip_version, status, range_start, range_end, registry, server, summary_json, "
        "raw_text, source_ip, error, looked_up_at FROM fail2ban_whois WHERE ip_address = ?",
        (ip,),
    )
    return _row(dict(row), with_raw=True) if row else None


async def find_covering(version: int, key: str, since: datetime) -> dict[str, Any] | None:
    """The narrowest fresh, found result whose network range covers ``key``.

    ``key`` is the address as 32 lowercase hex digits (see ``whois.range_key``),
    so a plain string comparison orders addresses of the same version.
    """

    row = await db.fetch_one(
        "SELECT ip_address, ip_version, status, range_start, range_end, registry, server, summary_json, "
        "raw_text, source_ip, error, looked_up_at FROM fail2ban_whois "
        "WHERE ip_version = ? AND status = 'found' AND range_start <= ? AND range_end >= ? "
        "AND looked_up_at >= ? ORDER BY range_start DESC, range_end ASC LIMIT 1",
        (version, key, key, since),
    )
    return _row(dict(row), with_raw=True) if row else None


async def list_found(limit: int) -> list[dict[str, Any]]:
    """The newest found results with the network each address belongs to."""

    rows = await db.fetch_all(
        "SELECT ip_address, ip_version, status, range_start, range_end, summary_json FROM fail2ban_whois "
        "WHERE status = 'found' AND range_start IS NOT NULL AND range_end IS NOT NULL "
        "ORDER BY looked_up_at DESC LIMIT ?",
        (limit,),
    )
    return [_row(dict(row)) for row in rows or []]


async def save_result(
    *,
    ip: str,
    ip_version: int,
    status: str,
    range_start: str | None,
    range_end: str | None,
    registry: str | None,
    server: str | None,
    summary: dict[str, Any] | None,
    raw_text: str | None,
    source_ip: str | None,
    error: str | None,
    now: datetime,
) -> None:
    payload = json.dumps(summary, default=str) if summary is not None else None
    values = (ip_version, status, range_start, range_end, registry, server, payload, raw_text, source_ip, error, now)
    if await db.fetch_one("SELECT id FROM fail2ban_whois WHERE ip_address = ?", (ip,)):
        await db.execute(
            "UPDATE fail2ban_whois SET ip_version = ?, status = ?, range_start = ?, range_end = ?, "
            "registry = ?, server = ?, summary_json = ?, raw_text = ?, source_ip = ?, error = ?, "
            "looked_up_at = ? WHERE ip_address = ?",
            values + (ip,),
        )
        return
    await db.execute(
        "INSERT INTO fail2ban_whois (ip_address, ip_version, status, range_start, range_end, registry, server, "
        "summary_json, raw_text, source_ip, error, looked_up_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ip,) + values,
    )


# --------------------------------------------------------------------------- #
# Query ledger
# --------------------------------------------------------------------------- #


async def record_query(*, server: str, ip: str | None, purpose: str, outcome: str, now: datetime) -> None:
    await db.execute(
        "INSERT INTO fail2ban_whois_queries (server, queried_at, ip_address, purpose, outcome) "
        "VALUES (?, ?, ?, ?, ?)",
        (server, now, ip, purpose, outcome),
    )


async def server_usage(server: str, since: datetime) -> dict[str, Any]:
    """Queries sent to ``server`` since ``since``, the last one, and the last refusal."""

    row = await db.fetch_one(
        "SELECT COUNT(*) AS used, MAX(queried_at) AS last_at FROM fail2ban_whois_queries "
        "WHERE server = ? AND queried_at >= ?",
        (server, since),
    )
    refused = await db.fetch_one(
        "SELECT MAX(queried_at) AS refused_at FROM fail2ban_whois_queries "
        "WHERE server = ? AND outcome = 'refused' AND queried_at >= ?",
        (server, since),
    )
    return {
        "used": int((row or {}).get("used") or 0),
        "last_at": _when((row or {}).get("last_at")),
        "refused_at": _when((refused or {}).get("refused_at")),
    }


async def usage_by_server(since: datetime) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT server, COUNT(*) AS used FROM fail2ban_whois_queries WHERE queried_at >= ? "
        "GROUP BY server ORDER BY server ASC",
        (since,),
    )
    return [{"server": str(row["server"]), "used": int(row["used"] or 0)} for row in rows or []]


async def prune_queries(before: datetime) -> None:
    await db.execute("DELETE FROM fail2ban_whois_queries WHERE queried_at < ?", (before,))
