"""Blocks a super admin asks for on the Fail2ban page.

MyPortal has no root access, so a block is a row in the database. Each pass
writes the waiting rows to a file, and the root snapshot job
(``scripts/fail2ban_snapshot.py``) adds them to the Manual blocks jail within a
minute and reports back through the ban snapshot.

Blocking an ISP blocks the WHOIS range of every address seen from it, and adds
new ranges as new addresses appear.

There is deliberately no way to unblock here or anywhere else in the web UI or
API: that takes a command on the server. Each row is carried out once, so
MyPortal doesn't repeat a block that was removed there.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import tempfile
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.core.logging import log_info, log_warning
from app.repositories import fail2ban_blocks as repo
from app.repositories import fail2ban_whois as whois_repo
from app.repositories import wan_ip_history

from . import gateway
from . import whois
from .gateway_plan import MANUAL_JAIL, Network, inside, network_text, parse_network, refusal

REQUEST_PATH = Path(__file__).resolve().parents[3] / "var" / "state" / "fail2ban_block.json"
REQUEST_VERSION = 1
MAX_PENDING = 200
MAX_WHOIS_ROWS = 10000
# A registry range that isn't a power of two becomes several networks.
MAX_NETWORKS_PER_RANGE = 32
# An ISP block leaves out ranges with a customer's address in them. This is
# long, so an office that closes for a few weeks isn't blocked meanwhile.
CLIENT_AGE = timedelta(days=90)
# A new block shows in the ban snapshot after the one that reports it was made.
SETTLE_TIME = timedelta(minutes=3)
JOB_INTERVAL_SECONDS = 60
JOB_STARTUP_DELAY_SECONDS = 30

REASON_CLIENT = "A customer's address is in this range"
REASON_OWN = "Your own address is in this range"


class BlockRefused(ValueError):
    """The block can't be asked for; the message is for the admin."""


def isp_key(name: Any) -> str:
    return " ".join(str(name or "").split()).casefold()[:191]


# --------------------------------------------------------------------------- #
# Ranges and what may not be blocked
# --------------------------------------------------------------------------- #


def whois_networks(row: Mapping[str, Any] | None) -> list[Network]:
    """The registry range of a saved WHOIS result as networks; empty when it has none."""

    if not row or row.get("status", "found") != "found":
        return []
    address_type = ipaddress.IPv4Address if int(row.get("ip_version") or 0) == 4 else ipaddress.IPv6Address
    try:
        first = address_type(int(str(row["range_start"]), 16))
        last = address_type(int(str(row["range_end"]), 16))
        networks = []
        for network in ipaddress.summarize_address_range(first, last):
            networks.append(network)
            if len(networks) > MAX_NETWORKS_PER_RANGE:
                return []
    except (KeyError, ValueError, TypeError):
        return []
    return networks


class _Addresses:
    """Answers quickly whether any of many addresses is inside a network."""

    def __init__(self, addresses: Iterable[str | None]) -> None:
        self._sorted: dict[int, list[int]] = {4: [], 6: []}
        for value in addresses:
            network = parse_network(value)
            if network is not None:
                self._sorted[network.version].append(int(network.network_address))
        for values in self._sorted.values():
            values.sort()

    def count_in(self, network: Network) -> int:
        values = self._sorted[network.version]
        first, last = int(network.network_address), int(network.broadcast_address)
        return bisect_left(values, last + 1) - bisect_left(values, first)


def refused(network: Network | None, settings: Any, own: _Addresses) -> str | None:
    """Why this address or range can't be blocked, or ``None``."""

    reason = refusal(network, never_block=gateway.never_block_networks(settings),
                     trusted=gateway.trusted_networks(settings))
    if reason is None and network is not None and own.count_in(network):
        return REASON_OWN
    return reason


async def client_addresses() -> set[str]:
    return await wan_ip_history.recently_reported_addresses(gateway.utcnow() - CLIENT_AGE)


# --------------------------------------------------------------------------- #
# One address, or the range it belongs to
# --------------------------------------------------------------------------- #


@dataclass
class Options:
    """What an admin can choose from when blocking one address."""

    ip: str
    refused: str | None = None
    networks: list[Network] = field(default_factory=list)
    range_refused: str | None = None
    isp: str | None = None
    customers: int = 0

    def as_dict(self) -> dict[str, Any]:
        addresses = sum(network.num_addresses for network in self.networks)
        return {
            "ip": self.ip,
            "refused": self.refused,
            "range": {
                "networks": [network_text(network) for network in self.networks],
                # Nobody needs the exact size of an IPv6 network.
                "addresses": addresses if addresses <= 2**32 else None,
                "refused": self.range_refused,
                "customers": self.customers,
            } if self.networks else None,
            "isp": self.isp,
        }


async def block_options(raw_ip: str, *, own_ip: str | None, look_up: bool = True) -> Options:
    """Check one address and find its range in WHOIS, asking the registry when nothing is saved."""

    ip = whois.normalise_ip(raw_ip)
    if not ip:
        raise BlockRefused("Enter a valid IP address.")
    settings, own = gateway._settings(), _Addresses([own_ip])
    options = Options(ip, refused=refused(parse_network(ip), settings, own))
    if options.refused or not whois.is_public(ip):
        return options
    if look_up:
        try:
            await whois.lookup(ip)
        except whois.WhoisError as exc:
            log_warning("WHOIS lookup before a block failed", ip=ip, reason=exc.reason, detail=exc.detail)
    row = await whois_repo.get_result(ip)
    networks = whois_networks(row)
    if not any(ipaddress.ip_address(ip) in network for network in networks):
        return options
    options.isp = ((row or {}).get("summary") or {}).get("isp")
    if all(network.num_addresses == 1 for network in networks):
        return options
    options.networks = networks
    options.range_refused = next((reason for network in networks if (reason := refused(network, settings, own))), None)
    try:
        clients = _Addresses(await client_addresses())
        options.customers = sum(clients.count_in(network) for network in networks)
    except Exception as exc:  # noqa: BLE001 - the count is only a warning
        log_warning("Could not look up customer addresses before a block", error=str(exc))
    return options


async def request_block(raw_ip: str, *, whole_range: bool, own_ip: str | None, user_id: int | None) -> list[str]:
    """Ask for an address, or its WHOIS range, to be blocked; returns the networks asked for.

    The range always comes from MyPortal's own WHOIS record, never the browser.
    """

    options = await block_options(raw_ip, own_ip=own_ip, look_up=whole_range)
    if options.refused:
        raise BlockRefused(f"{options.ip} can't be blocked: {options.refused[0].lower()}{options.refused[1:]}.")
    networks = [options.ip]
    if whole_range:
        if not options.networks:
            raise BlockRefused(f"WHOIS has no range for {options.ip}, so nothing was blocked.")
        if options.range_refused:
            raise BlockRefused(
                f"The range can't be blocked: {options.range_refused[0].lower()}{options.range_refused[1:]}.")
        networks = [network_text(network) for network in options.networks]
    waiting = {row["network"] for row in await repo.list_pending(MAX_PENDING)}
    for network in networks:
        if network not in waiting:
            await repo.add_request(network, isp_block_id=None, user_id=user_id, now=gateway.utcnow())
    await process()
    return networks


# --------------------------------------------------------------------------- #
# ISPs
# --------------------------------------------------------------------------- #


@dataclass
class Isp:
    key: str
    name: str
    countries: set[str] = field(default_factory=set)
    addresses: set[str] = field(default_factory=set)
    networks: set[Network] = field(default_factory=set)


def group_by_isp(rows: Iterable[Mapping[str, Any]]) -> dict[str, Isp]:
    """Saved WHOIS results grouped by the company each range is registered to."""

    isps: dict[str, Isp] = {}
    for row in rows:
        summary = row.get("summary") or {}
        key = isp_key(summary.get("isp"))
        networks = whois_networks(row) if key else []
        if not networks:
            continue
        isp = isps.setdefault(key, Isp(key, " ".join(str(summary["isp"]).split())[:255]))
        isp.addresses.add(str(row["ip"]))
        isp.networks.update(networks)
        if country := summary.get("country_name") or summary.get("country"):
            isp.countries.add(str(country))
    return isps


async def _detected() -> dict[str, Isp]:
    rows = await whois_repo.list_found(MAX_WHOIS_ROWS)
    return await asyncio.to_thread(group_by_isp, rows)


def _isp_refusal(network: Network, settings: Any, own: _Addresses, clients: _Addresses) -> str | None:
    return refused(network, settings, own) or (REASON_CLIENT if clients.count_in(network) else None)


async def request_isp_block(name: str, *, own_ip: str | None, user_id: int | None) -> tuple[int, str]:
    """Block an ISP's ranges now and as new ones appear; returns its id and name."""

    isp = (await _detected()).get(isp_key(name))
    if isp is None:
        raise BlockRefused("MyPortal hasn't seen any addresses from that ISP.")
    own = _Addresses([own_ip])
    if any(own.count_in(network) for network in isp.networks):
        raise BlockRefused(f"You're connected through {isp.name}, so blocking it would lock you out.")
    block_id = await repo.block_isp(key=isp.key, name=isp.name, user_id=user_id, now=gateway.utcnow())
    # Asking again also repeats ranges that were since unblocked on the server.
    blocked = _ban_networks(await _snapshot_bans())
    for row in await repo.list_requests():
        network = parse_network(row["network"])
        if row["isp_block_id"] == block_id and network is not None and not inside(network, blocked):
            await repo.delete_request(row["id"])
    await process()
    return block_id, isp.name


async def _add_isp_ranges(settings: Any) -> None:
    """Queue ranges of blocked ISPs that haven't been asked for yet."""

    active = [row for row in await repo.list_isps() if row["active"]]
    if not active:
        return
    detected = await _detected()
    # Without the customer list nothing new is blocked; the next pass retries.
    clients, nobody = _Addresses(await client_addresses()), _Addresses([])
    asked: dict[int, set[Network]] = {}
    for row in await repo.list_requests():
        network = parse_network(row["network"])
        if row["isp_block_id"] is not None and network is not None:
            asked.setdefault(int(row["isp_block_id"]), set()).add(network)
    for row in active:
        isp, seen = detected.get(row["isp_key"]), asked.get(int(row["id"]), set())
        # Widest first, so a range inside another isn't asked for separately.
        for network in sorted(isp.networks if isp else (), key=lambda item: (item.version, item.prefixlen, item)):
            if inside(network, seen) or _isp_refusal(network, settings, nobody, clients):
                continue
            seen.add(network)
            await repo.add_request(network_text(network), isp_block_id=row["id"], user_id=None, now=gateway.utcnow())


# --------------------------------------------------------------------------- #
# Handing requests to the server
# --------------------------------------------------------------------------- #


def write_request(rows: Iterable[Mapping[str, Any]], path: Path, now: datetime) -> None:
    payload = {
        "version": REQUEST_VERSION,
        "requested_at": now.isoformat(timespec="seconds"),
        "blocks": [{"id": int(row["id"]), "network": str(row["network"])} for row in rows],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".fail2ban-block-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temp_path, path)
    except BaseException:
        Path(temp_path).unlink(missing_ok=True)
        raise


async def _read_snapshot() -> Any:
    return await asyncio.to_thread(gateway.read_snapshot, gateway._settings())


async def _snapshot_bans() -> list[dict[str, Any]]:
    return gateway.snapshot_bans(await _read_snapshot())


def _ban_networks(bans: Iterable[Mapping[str, Any]]) -> set[Network]:
    return {network for ban in bans if (network := parse_network(ban["ip"])) is not None}


async def process() -> None:
    """Note what the server has done, queue new ISP ranges and hand over what is waiting."""

    settings, now = gateway._settings(), gateway.utcnow()
    report = ((await _read_snapshot()).data or {}).get("blocks")
    results = report.get("results") if isinstance(report, dict) else None
    for result in results if isinstance(results, list) else []:
        if isinstance(result, dict) and isinstance(result.get("id"), int):
            await repo.finish_request(result["id"], error=str(result["error"]) if result.get("error") else None, now=now)
    try:
        await _add_isp_ranges(settings)
    except Exception as exc:  # noqa: BLE001 - requests already waiting still go ahead
        log_warning("Could not add new ranges for blocked ISPs", error=str(exc))
    pending = await repo.list_pending(MAX_PENDING)
    # The root job ignores an old file, so a waiting request is written again
    # every pass. An empty one lets it forget finished requests.
    if pending or await asyncio.to_thread(REQUEST_PATH.exists):
        await asyncio.to_thread(write_request, pending, REQUEST_PATH, datetime.now(timezone.utc))
    if pending:
        log_info("Asked the server to block addresses", count=len(pending),
                 addresses=",".join(row["network"] for row in pending[:gateway.MAX_LOGGED_ADDRESSES]))


# --------------------------------------------------------------------------- #
# The page
# --------------------------------------------------------------------------- #


def unblock_command(networks: Iterable[str]) -> str:
    return f"sudo fail2ban-client set {MANUAL_JAIL} unbanip {' '.join(networks)}"


def build_isp_rows(
    detected: Mapping[str, Isp],
    blocked_isps: Iterable[Mapping[str, Any]],
    requests: Iterable[Mapping[str, Any]],
    connections: Iterable[Mapping[str, Any]],
    bans: Iterable[Mapping[str, Any]],
    clients: _Addresses,
    settings: Any,
) -> list[dict[str, Any]]:
    """One row per ISP MyPortal has seen, busiest first."""

    traffic: dict[str, int] = {}
    for row in connections:
        key = isp_key((row.get("whois") or {}).get("isp"))
        traffic[key] = traffic.get(key, 0) + int(row.get("total") or 0)
    stored = {row["isp_key"]: row for row in blocked_isps}
    banned, nobody = _ban_networks(bans), _Addresses([])
    by_isp: dict[int, dict[Network, Mapping[str, Any]]] = {}
    for request in requests:
        network = parse_network(request["network"])
        if request["isp_block_id"] is not None and network is not None:
            by_isp.setdefault(int(request["isp_block_id"]), {})[network] = request
    settled = gateway.utcnow() - SETTLE_TIME
    rows = []
    for key in {*detected, *stored}:
        isp = detected.get(key) or Isp(key, stored[key]["isp_name"])
        block = stored.get(key)
        asked = by_isp.get(int(block["id"]), {}) if block else {}
        ranges = []
        for network in sorted({*isp.networks, *asked} if block else (), key=lambda item: (item.version, item)):
            request = asked.get(network)
            if inside(network, banned):
                state, note = "blocked", ""
            elif request and request["status"] == repo.PENDING:
                state, note = "waiting", "Waiting for the server"
            elif request and request["status"] == repo.FAILED:
                state, note = "failed", str(request["error"] or "Fail2ban refused it")
            elif request and (gateway.as_datetime(request["completed_at"]) or settled) > settled:
                state, note = "waiting", "Waiting for the server"
            elif request:
                state, note = "unblocked", "Unblocked on the server"
            else:
                reason = _isp_refusal(network, settings, nobody, clients)
                state, note = "skipped", reason or "Not blocked"
            ranges.append({"network": network_text(network), "state": state, "note": note})
        counts = {state: sum(1 for item in ranges if item["state"] == state)
                  for state in ("blocked", "waiting", "failed", "unblocked", "skipped")}
        rows.append({
            "id": block["id"] if block else None,
            "name": isp.name,
            "active": bool(block and block["active"]),
            "countries": ", ".join(sorted(isp.countries)),
            "addresses": len(isp.addresses),
            "range_count": len(isp.networks),
            "requests": traffic.get(key, 0),
            "customers": sum(clients.count_in(network) for network in isp.networks),
            "ranges": ranges,
            "counts": counts,
            "unblock_command": unblock_command(
                item["network"] for item in ranges if item["state"] == "blocked") if counts["blocked"] else None,
        })
    return sorted(rows, key=lambda row: (not row["active"], -row["requests"], -row["addresses"], row["name"].lower()))


async def view(connections: list[dict[str, Any]], bans: list[dict[str, Any]]) -> dict[str, Any]:
    """Everything the page shows about ISPs and blocks that are on their way."""

    try:
        detected, isps, requests = await _detected(), await repo.list_isps(), await repo.list_requests()
        clients = _Addresses(await client_addresses())
        banned = _ban_networks(bans)
        rows = await asyncio.to_thread(
            build_isp_rows, detected, isps, requests, connections, bans, clients, gateway._settings())
    except Exception as exc:  # noqa: BLE001 - the page must render without it
        log_warning("Could not read ISP blocks for the Fail2ban page", error=str(exc))
        return {"available": False, "isps": [], "waiting": [], "failed": []}
    return {
        "available": True,
        "isps": rows,
        "waiting": [row["network"] for row in requests if row["status"] == repo.PENDING],
        "failed": [
            {"network": row["network"], "error": row["error"]}
            for row in requests
            if row["status"] == repo.FAILED and row["isp_block_id"] is None
            and not inside(parse_network(row["network"]), banned)
        ][-20:],
    }


async def block_job() -> None:
    from app.services.singleton_jobs import singleton_run

    @singleton_run("fail2ban_block_requests", ttl_seconds=JOB_INTERVAL_SECONDS * 2)
    async def _run_once() -> None:
        await process()

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Could not hand blocks to the server", error=str(exc))
        await asyncio.sleep(JOB_INTERVAL_SECONDS)


__all__ = [
    "BlockRefused",
    "block_job",
    "block_options",
    "process",
    "request_block",
    "request_isp_block",
    "view",
]
