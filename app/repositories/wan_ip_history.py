"""History of the public (WAN) addresses tray agents report for assets.

``assets.wan_ipv4`` / ``assets.wan_ipv6`` hold the addresses a tray agent
reports now; ``asset_wan_ip_history`` keeps every address an asset has ever
reported so the Fail2ban page can recognise addresses that used to be ours.
"""

from __future__ import annotations

import ipaddress
from datetime import datetime, timezone
from typing import Any, Iterable

from app.core.database import db
from app.core.logging import log_warning

KNOWN_CURRENT = "current"
KNOWN_HISTORICAL = "historical"
KNOWN_UNKNOWN = "unknown"

_LOOKUP_CHUNK = 500


def normalise_address(value: Any) -> str | None:
    """Return the canonical text of an IP address, or ``None`` if it isn't one."""

    try:
        address = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


async def record_asset_wan_ips(asset_id: int, addresses: Iterable[str | None]) -> None:
    """Add or refresh the history rows for the addresses ``asset_id`` reports."""

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for raw in addresses:
        address = normalise_address(raw)
        if not address:
            continue
        await db.execute(
            "UPDATE asset_wan_ip_history SET last_seen_at = %s WHERE asset_id = %s AND ip_address = %s",
            (now, asset_id, address),
        )
        await db.execute(
            """INSERT INTO asset_wan_ip_history (asset_id, company_id, ip_address, first_seen_at, last_seen_at)
               SELECT a.id, a.company_id, %s, %s, %s
               FROM assets a
               WHERE a.id = %s
                 AND NOT EXISTS (
                     SELECT 1 FROM asset_wan_ip_history h WHERE h.asset_id = %s AND h.ip_address = %s
                 )""",
            (address, now, now, asset_id, asset_id, address),
        )


def _chunks(values: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(values), _LOOKUP_CHUNK):
        yield values[start:start + _LOOKUP_CHUNK]


def _label(row: dict[str, Any]) -> str:
    name = str(row.get("asset_name") or f"Asset {row.get('asset_id')}")
    company = row.get("company_name")
    return f"{name} ({company})" if company else name


async def classify_addresses(addresses: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Say whether each address is a current, historical or unknown tray WAN IP.

    Returns ``{address: {"status": ..., "assets": [labels]}}`` keyed by the
    canonical form of each address given. Current means a live (unarchived)
    asset reports it now; historical means an asset reported it before.
    """

    wanted = sorted({a for a in (normalise_address(value) for value in addresses) if a})
    result: dict[str, dict[str, Any]] = {
        address: {"status": KNOWN_UNKNOWN, "assets": []} for address in wanted
    }
    if not wanted:
        return result

    for chunk in _chunks(wanted):
        placeholders = ", ".join(["%s"] * len(chunk))
        query = "SELECT a.id AS asset_id, a.name AS asset_name, c.name AS company_name, a.wan_ipv4, a.wan_ipv6 FROM assets a LEFT JOIN companies c ON c.id = a.company_id WHERE a.archived_at IS NULL AND (a.wan_ipv4 IN (" + placeholders + ") OR a.wan_ipv6 IN (" + placeholders + ")) ORDER BY a.name ASC, a.id ASC"  # nosec B608
        rows = await db.fetch_all(query, tuple(chunk) + tuple(chunk))
        for row in rows or []:
            for column in ("wan_ipv4", "wan_ipv6"):
                address = normalise_address(row.get(column))
                entry = result.get(address or "")
                if entry is None:
                    continue
                entry["status"] = KNOWN_CURRENT
                label = _label(row)
                if label not in entry["assets"]:
                    entry["assets"].append(label)

    remaining = [address for address, entry in result.items() if entry["status"] == KNOWN_UNKNOWN]
    for chunk in _chunks(remaining):
        placeholders = ", ".join(["%s"] * len(chunk))
        query = "SELECT h.ip_address, h.asset_id, a.name AS asset_name, c.name AS company_name FROM asset_wan_ip_history h LEFT JOIN assets a ON a.id = h.asset_id LEFT JOIN companies c ON c.id = h.company_id WHERE h.ip_address IN (" + placeholders + ") ORDER BY h.last_seen_at DESC, h.id DESC"  # nosec B608
        rows = await db.fetch_all(query, tuple(chunk))
        for row in rows or []:
            entry = result.get(normalise_address(row.get("ip_address")) or "")
            if entry is None:
                continue
            entry["status"] = KNOWN_HISTORICAL
            label = _label(row)
            if label not in entry["assets"]:
                entry["assets"].append(label)
    return result


async def recently_reported_addresses(since: datetime) -> set[str]:
    """Public addresses live (unarchived) assets have reported since ``since``."""

    rows = await db.fetch_all(
        "SELECT wan_ipv4, wan_ipv6 FROM assets WHERE archived_at IS NULL AND wan_ip_updated_at >= ? "
        "AND (wan_ipv4 IS NOT NULL OR wan_ipv6 IS NOT NULL)",
        (since,),
    )
    found = {normalise_address(row.get(column)) for row in rows or [] for column in ("wan_ipv4", "wan_ipv6")}
    return {address for address in found if address and ipaddress.ip_address(address).is_global}


async def safe_record_asset_wan_ips(asset_id: int, addresses: Iterable[str | None]) -> None:
    """Record history without ever failing the caller (e.g. a tray heartbeat)."""

    try:
        await record_asset_wan_ips(asset_id, list(addresses))
    except Exception as exc:  # noqa: BLE001 - history is best effort
        log_warning("Could not record WAN IP history", asset_id=asset_id, error=str(exc))
