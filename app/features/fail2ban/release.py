"""Once an hour, ask for known client addresses to be unblocked.

A device with the tray agent is one of ours, so an address it reported in the
last few days shouldn't stay blocked. MyPortal has no access to Fail2ban: it
writes a request that the root snapshot job (``scripts/fail2ban_snapshot.py``)
checks and carries out within a minute. That job never touches Manual blocks.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.logging import log_info, log_warning

from . import gateway
from .gateway_plan import MANUAL_JAIL, parse_network

REQUEST_PATH = Path(__file__).resolve().parents[3] / "var" / "state" / "fail2ban_release.json"
REQUEST_VERSION = 1
MAX_ADDRESSES = 1000
JOB_INTERVAL_SECONDS = 60 * 60
# The lease ends just before the next pass so a restart can't skip an hour.
JOB_LEASE_SECONDS = JOB_INTERVAL_SECONDS - 60
JOB_RETRY_SECONDS = 5 * 60
JOB_STARTUP_DELAY_SECONDS = 120


def write_request(addresses: list[str], path: Path, now: datetime) -> dict[str, Any]:
    payload = {
        "version": REQUEST_VERSION,
        "id": uuid.uuid4().hex,
        "requested_at": now.isoformat(timespec="seconds"),
        "addresses": addresses,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".fail2ban-release-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temp_path, path)
    except BaseException:
        Path(temp_path).unlink(missing_ok=True)
        raise
    return payload


async def request_release() -> list[str]:
    """Ask for blocked client addresses to be released; returns the addresses asked for."""

    settings = gateway._settings()
    if not settings.fail2ban_release_known:
        return []
    snapshot = await asyncio.to_thread(gateway.read_snapshot, settings)
    if gateway.snapshot_problem(snapshot):
        return []
    known = await gateway.known_client_addresses(gateway.utcnow())
    blocked = {
        str(ban["ip"])
        for ban in gateway.snapshot_bans(snapshot)
        if ban["jail"] != MANUAL_JAIL
        and (network := parse_network(ban["ip"])) is not None
        and network.num_addresses == 1
        and str(network.network_address) in known
    }
    addresses = sorted(blocked)[:MAX_ADDRESSES]
    if addresses:
        await asyncio.to_thread(write_request, addresses, REQUEST_PATH, datetime.now(timezone.utc))
        log_info("Asked Fail2ban to unblock known client addresses", count=len(addresses),
                 addresses=",".join(addresses[:gateway.MAX_LOGGED_ADDRESSES]))
    return addresses


def health_check(enabled: bool, last: Any) -> dict[str, str]:
    """The Health entry; ``last`` is the root job's report on the newest request."""

    if not enabled:
        return {"status": "off", "title": "Client addresses aren't unblocked automatically",
                "detail": "Set FAIL2BAN_RELEASE_KNOWN=true to unblock addresses your tray agents report, every hour."}
    detail = "Every hour, addresses your tray agents reported in the last 7 days are unblocked, except Manual blocks."
    released = sorted({str(row.get("ip")) for row in (last or {}).get("released") or [] if isinstance(row, dict)}) \
        if isinstance(last, dict) else []
    if released:
        shown = ", ".join(released[:5]) + (f" and {len(released) - 5} more" if len(released) > 5 else "")
        detail += f" Last unblocked: {shown}."
    if isinstance(last, dict) and last.get("failed"):
        return {"status": "warning", "title": "Some client addresses couldn't be unblocked",
                "detail": f"{detail} Fail2ban refused {last['failed']}; MyPortal will try again within the hour."}
    return {"status": "info", "title": "Client addresses are unblocked automatically", "detail": detail}


async def release_job() -> None:
    from app.services.singleton_jobs import singleton_run

    @singleton_run("fail2ban_release_known", ttl_seconds=JOB_LEASE_SECONDS)
    async def _run_once() -> list[str]:
        return await request_release()

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        delay = JOB_RETRY_SECONDS
        try:
            # ``None`` means another instance holds this hour's lease.
            if await _run_once() is not None:
                delay = JOB_INTERVAL_SECONDS
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Could not ask Fail2ban to unblock known client addresses", error=str(exc))
        await asyncio.sleep(delay)
