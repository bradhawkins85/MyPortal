"""Block every address Fail2ban blocks on a UniFi gateway too.

MyPortal keeps two network lists on the gateway (IPv4 and IPv6) in step with
the ban snapshot; the admin's own firewall rules block whatever is on them.
MyPortal never creates or changes a firewall rule.

Nothing is ever removed on guesswork: while the snapshot is missing, out of
date or reports that Fail2ban is down, the lists stay as they are.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from app.core.logging import log_info, log_warning
from app.repositories import fail2ban_gateway as repo
from app.repositories import wan_ip_history
from app.security.trusted_networks import parse_networks

from . import service
from .gateway_plan import (
    REASON_WIDE,
    KeepPolicy,
    Network,
    Plan,
    build_plan,
    inside,
    network_text,
    parse_keep,
    parse_network,
    refusal,
)
from .unifi_firewall import GatewayConfig, GatewayError, UnifiFirewallClient, list_entries, normalise_url

JOB_INTERVAL_SECONDS = 60
JOB_STARTUP_DELAY_SECONDS = 45
SYNC_TIMEOUT_SECONDS = 50
OUT_OF_DATE_AFTER = timedelta(minutes=5)
# A tray agent's address counts as a client's for this long after its last
# report. Blocked agents can't report, so this must outlast a typical block.
KNOWN_CLIENT_AGE = timedelta(days=7)
MAX_LOGGED_ADDRESSES = 20

WHERE_BOTH = "Server and gateway"
WHERE_SERVER = "Server only"
WHERE_GATEWAY = "Gateway only"

_sync_lock: tuple[Any, asyncio.Lock] | None = None


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _lock() -> asyncio.Lock:
    global _sync_lock
    loop = asyncio.get_running_loop()
    if _sync_lock is None or _sync_lock[0] is not loop:
        _sync_lock = (loop, asyncio.Lock())
    return _sync_lock[1]


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


def _settings() -> Any:
    from app.core import config

    return config.get_settings()


def missing_settings(settings: Any) -> list[str]:
    names = (("unifi_firewall_url", "UNIFI_FIREWALL_URL"), ("unifi_firewall_api_key", "UNIFI_FIREWALL_API_KEY"))
    return [env for name, env in names if not str(getattr(settings, name, None) or "").strip()]


def gateway_config(settings: Any) -> GatewayConfig:
    missing = missing_settings(settings)
    if missing:
        raise GatewayError(f"Set {' and '.join(missing)} in MyPortal's .env file.")
    return GatewayConfig(
        url=normalise_url(settings.unifi_firewall_url),
        api_key=settings.unifi_firewall_api_key.strip(),
        site=settings.unifi_firewall_site or "",
        verify_ssl=settings.unifi_firewall_verify_ssl,
        ipv4_list=settings.unifi_firewall_ipv4_list.strip(),
        ipv6_list=settings.unifi_firewall_ipv6_list.strip(),
        max_entries=settings.unifi_firewall_max_entries,
    )


def _trusted(settings: Any) -> list[Network]:
    networks: list[Network] = []
    for name in ("trusted_ips", "trusted_proxies"):
        networks.extend(parse_networks(getattr(settings, name, None))[0])
    # "Trust everything" must not stop every block.
    return [network for network in networks if network.prefixlen > 0]


def _rule_networks(rules: Iterable[Mapping[str, Any]], action: str) -> list[Network]:
    networks = (parse_network(rule.get("network")) for rule in rules if rule.get("action") == action)
    return [network for network in networks if network is not None]


# --------------------------------------------------------------------------- #
# What should be on the gateway
# --------------------------------------------------------------------------- #


def snapshot_problem(snapshot: service.SnapshotRead) -> str | None:
    """Why the ban list can't be relied on right now, or ``None`` if it can."""

    if snapshot.state != "ok":
        return "MyPortal can't read Fail2ban's ban list, so the gateway keeps its last list. See Health."
    if snapshot.stale:
        return "Fail2ban's ban list is out of date, so the gateway keeps its last list. See Health."
    fail2ban = (snapshot.data or {}).get("fail2ban") or {}
    if not fail2ban.get("available") or not fail2ban.get("running") or not (snapshot.data or {}).get("jails"):
        return "Fail2ban isn't running, so the gateway keeps its last list. See Health."
    return None


def failed_jails(snapshot: service.SnapshotRead) -> set[str]:
    return {
        str(jail.get("name"))
        for jail in (snapshot.data or {}).get("jails") or []
        if isinstance(jail, dict) and not jail.get("running")
    }


def snapshot_bans(snapshot: service.SnapshotRead) -> list[dict[str, Any]]:
    return service.build_bans(snapshot, service.build_jails(snapshot), [])


def read_snapshot(settings: Any) -> service.SnapshotRead:
    return service.load_snapshot(settings.fail2ban_status_path, datetime.now(timezone.utc))


async def known_client_addresses(now: datetime) -> set[str]:
    """Addresses tray agents reported recently; empty when they can't be looked up."""

    try:
        return await wan_ip_history.recently_reported_addresses(now - KNOWN_CLIENT_AGE)
    except Exception as exc:  # noqa: BLE001 - addresses just stay blocked until the next pass
        log_warning("Could not look up known client addresses for Fail2ban", error=str(exc))
        return set()


@dataclass
class KeptChanges:
    """How the stored keep-blocked addresses differ from what they should be."""

    add: set[tuple[str, str]] = field(default_factory=set)
    released: list[int] = field(default_factory=list)
    banned_again: list[int] = field(default_factory=list)
    delete: list[int] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)


def plan_kept(
    bans: Iterable[Mapping[str, Any]],
    kept: Iterable[Mapping[str, Any]],
    *,
    policy: KeepPolicy,
    never_block: list[Network],
    trusted: list[Network],
    auto_unblock: list[Network],
    failed: set[str],
) -> KeptChanges:
    changes = KeptChanges()
    current: set[tuple[str, str]] = set()
    for ban in bans:
        network = parse_network(ban.get("ip"))
        if network is None or refusal(network, never_block=never_block, trusted=trusted):
            continue
        if policy.keeps(str(ban.get("jail"))):
            current.add((network_text(network), str(ban.get("jail"))))
    stored: set[tuple[str, str]] = set()
    networks: dict[str, None] = {}
    for row in kept:
        key = (str(row["network"]), str(row["jail"]))
        network = parse_network(key[0])
        stored.add(key)
        if (
            network is None
            or not policy.keeps(key[1])
            or refusal(network, never_block=never_block, trusted=trusted)
        ):
            changes.delete.append(int(row["id"]))
            continue
        if key not in current and key[1] not in failed:
            if inside(network, auto_unblock):
                changes.delete.append(int(row["id"]))
                continue
            if not row.get("released_at"):
                changes.released.append(int(row["id"]))
        elif key in current and row.get("released_at"):
            changes.banned_again.append(int(row["id"]))
        networks.setdefault(key[0])
    changes.add = current - stored
    for network_name, _jail in changes.add:
        networks.setdefault(network_name)
    changes.networks = list(networks)
    return changes


@dataclass
class Desired:
    plan: Plan
    partial: set[str]
    never_block: list[Network]
    trusted: list[Network]


async def _prepare(settings: Any, snapshot: service.SnapshotRead, now: datetime) -> Desired:
    """Work out the lists and bring the stored keep-blocked addresses up to date."""

    rules = await repo.list_rules()
    never_block = _rule_networks(rules, repo.RULE_NEVER_BLOCK)
    trusted = _trusted(settings)
    policy = parse_keep(settings.unifi_firewall_keep_blocked)
    bans = snapshot_bans(snapshot)
    stored = await repo.list_kept()
    failed = failed_jails(snapshot)
    auto_unblock = _rule_networks(rules, repo.RULE_AUTO_UNBLOCK)
    if stored:
        known = (parse_network(address) for address in await known_client_addresses(now))
        auto_unblock += [network for network in known if network is not None]
    changes = plan_kept(
        bans, stored, policy=policy, never_block=never_block, trusted=trusted, auto_unblock=auto_unblock, failed=failed
    )
    await repo.add_kept(sorted(changes.add), now=now)
    await repo.set_released(changes.released, now)
    await repo.set_released(changes.banned_again, None)
    await repo.delete_kept(changes.delete)
    plan = build_plan(
        bans, kept=changes.networks, never_block=never_block, trusted=trusted,
        max_entries=settings.unifi_firewall_max_entries,
    )
    return Desired(plan, failed, never_block, trusted)


# --------------------------------------------------------------------------- #
# Talking to the gateway
# --------------------------------------------------------------------------- #


@dataclass
class Outcome:
    ok: bool
    message: str


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}" if count == 1 else f"{count:,} {word}{'es' if word.endswith('s') else 's'}"


def _client(config: GatewayConfig) -> UnifiFirewallClient:
    return UnifiFirewallClient(config)


def _still_wanted(desired: Desired, entries: set[str]) -> set[str]:
    """Addresses already on the gateway that may stay there while a jail can't be read."""

    return {
        entry for entry in entries
        if (network := parse_network(entry)) is not None
        and not refusal(network, never_block=desired.never_block, trusted=desired.trusted)
    }


class _TurnedOff(Exception):
    """An admin turned blocking off while an update was running."""


async def _push(config: GatewayConfig, desired: Desired) -> tuple[dict[int, list[str]], list[str]]:
    placed: dict[int, list[str]] = {4: [], 6: []}
    notes: list[str] = []
    async with _client(config) as client:
        site_id = str((await client.find_site()).get("id") or "")
        for version, wanted in ((4, desired.plan.ipv4), (6, desired.plan.ipv6)):
            row = await client.find_list(site_id, version)
            if row is None:
                name = config.list_name(version)
                if version == 4:
                    raise GatewayError(f"Create an IPv4 list called \"{name}\" on the gateway first.")
                if wanted:
                    notes.append(f"{_plural(len(wanted), 'IPv6 address')} can't be blocked until you create an IPv6 "
                                 f"list called \"{name}\" on the gateway.")
                continue
            current = list_entries(row.get("items") or [])
            entries = list(wanted)
            if desired.partial:
                entries += sorted(_still_wanted(desired, current) - set(entries))
            if set(entries) != current or not row.get("items"):
                # Someone may have turned this off while the gateway answered.
                if not (await repo.get_state())["enabled"]:
                    raise _TurnedOff
                await client.replace_list(site_id, row, version, entries)
                added, removed = sorted(set(entries) - current), sorted(current - set(entries))
                log_info(
                    "Updated the Fail2ban block list on the UniFi gateway",
                    family=f"IPv{version}", added=len(added), removed=len(removed),
                    added_addresses=",".join(added[:MAX_LOGGED_ADDRESSES]),
                    removed_addresses=",".join(removed[:MAX_LOGGED_ADDRESSES]),
                )
            placed[version] = entries
    return placed, notes


async def _clear(settings: Any, now: datetime) -> Outcome:
    """Empty the gateway lists after the feature was turned off."""

    try:
        config = gateway_config(settings)
        async with asyncio.timeout(SYNC_TIMEOUT_SECONDS), _client(config) as client:
            site_id = str((await client.find_site()).get("id") or "")
            for version in (4, 6):
                row = await client.find_list(site_id, version)
                if row is not None and list_entries(row.get("items") or []):
                    await client.replace_list(site_id, row, version, [])
    except TimeoutError:
        return await _failed("The gateway took too long to answer.", now)
    except GatewayError as exc:
        return await _failed(str(exc), now)
    await repo.record_cleared(now=now)
    log_info("Emptied the Fail2ban block lists on the UniFi gateway")
    return Outcome(True, "The gateway's block lists are empty.")


async def _failed(message: str, now: datetime) -> Outcome:
    previous = (await repo.get_state())["last_error"]
    await repo.record_failure(now=now, error=message)
    if previous != message:  # The job runs every minute; log a problem once.
        log_warning("Could not update the UniFi gateway block list", error=message)
    return Outcome(False, message)


async def sync() -> Outcome | None:
    """Bring the gateway lists up to date. ``None`` when the feature is off."""

    async with _lock():
        state = await repo.get_state()
        if not state["enabled"] and not state["clear_pending"]:
            return None
        settings, now = _settings(), utcnow()
        if not state["enabled"]:
            return await _clear(settings, now)
        try:
            config = gateway_config(settings)
            snapshot = await asyncio.to_thread(read_snapshot, settings)
            problem = snapshot_problem(snapshot)
            if problem:
                raise GatewayError(problem)
            desired = await _prepare(settings, snapshot, now)
            async with asyncio.timeout(SYNC_TIMEOUT_SECONDS):
                placed, notes = await _push(config, desired)
        except _TurnedOff:
            return None  # The next pass empties the lists.
        except TimeoutError:
            return await _failed("The gateway took too long to answer.", now)
        except GatewayError as exc:
            return await _failed(str(exc), now)
        if desired.partial:
            notes.append(f"Fail2ban couldn't report {', '.join(sorted(desired.partial))}, so nothing was unblocked.")
        if truncated := [jail["name"] for jail in snapshot.data["jails"] if jail.get("bans_truncated")]:
            notes.append(f"{', '.join(truncated)} has more blocked addresses than MyPortal can read, so some are missing.")
        entries = {*placed[4], *placed[6]}
        if entries != set(await repo.get_entries()):
            await repo.save_entries(entries)
        await repo.record_success(
            now=now, note=" ".join(notes) or None, ipv4_count=len(placed[4]), ipv6_count=len(placed[6])
        )
        total = len(entries)
        return Outcome(True, " ".join([f"{_plural(total, 'address')} blocked on the gateway.", *notes]))


async def check_connection() -> Outcome:
    """Check the address, key, site and lists without changing anything."""

    try:
        config = gateway_config(_settings())
        async with asyncio.timeout(SYNC_TIMEOUT_SECONDS), _client(config) as client:
            site = await client.find_site()
            found = {version: await client.find_list(str(site.get("id") or ""), version) for version in (4, 6)}
    except TimeoutError:
        return Outcome(False, "The gateway took too long to answer.")
    except GatewayError as exc:
        return Outcome(False, str(exc))
    missing = [f"\"{config.list_name(version)}\" (IPv{version})" for version, row in found.items() if row is None]
    if missing:
        return Outcome(False, f"Connected to {site.get('name')}, but these lists don't exist yet: {', '.join(missing)}.")
    return Outcome(True, f"Connected to {site.get('name')} and found both lists. Nothing was changed. This test "
                         "can't tell whether the key may change them or whether your firewall rules use them.")


# --------------------------------------------------------------------------- #
# The page
# --------------------------------------------------------------------------- #


def _iso(value: Any) -> str | None:
    parsed = _as_datetime(value)
    return parsed.isoformat() + "+00:00" if parsed else None


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def describe_keep(policy: KeepPolicy) -> str:
    if not policy.active:
        return "Addresses are unblocked on the gateway when Fail2ban releases them."
    if policy.every_jail:
        return ("Addresses stay blocked on the gateway after Fail2ban releases them, except ones you remove "
                "from Manual blocks.")
    jails = ", ".join(_jail_label(name) for name in sorted(policy.jails))
    return f"Addresses blocked by {jails} stay blocked on the gateway after Fail2ban releases them."


def _status(state: Mapping[str, Any], missing: list[str], now: datetime) -> tuple[str, str]:
    if not state["enabled"]:
        if state["clear_pending"]:
            return "warning", "Turning off"
        return ("neutral", "Not set up") if missing else ("neutral", "Off")
    if state["last_error"]:
        return "danger", "Not updating"
    last = _as_datetime(state["last_success_at"])
    if last is None:
        return "info", "Waiting for the first update"
    if now - last > OUT_OF_DATE_AFTER:
        return "warning", "Out of date"
    return ("warning", "Needs attention") if state["last_note"] else ("success", "Up to date")


def _jail_label(name: str) -> str:
    info = service.EXPECTED_JAILS.get(name)
    return info.label if info else name


def build_locations(
    bans: Iterable[Mapping[str, Any]],
    entries: Iterable[str],
    stored: Iterable[Mapping[str, Any]],
    skipped: Mapping[str, str],
    *,
    failing: bool = False,
) -> list[dict[str, Any]]:
    """One row per blocked address, saying whether the server, the gateway or both block it."""

    on_gateway = {network for entry in entries if (network := parse_network(entry)) is not None}
    ranges = [network for network in on_gateway if network.num_addresses > 1]
    rows: dict[str, dict[str, Any]] = {}
    for ban in bans:
        network = parse_network(ban["ip"])
        key = network_text(network) if network else str(ban["ip"])
        row = rows.setdefault(key, {
            "ip": key, "jails": [], "blocked_at": ban.get("banned_at"), "released_at": None, "where": WHERE_SERVER,
            "reason": "", "removable": False,
        })
        label = str(ban.get("jail_label") or ban.get("jail"))
        if label not in row["jails"]:
            row["jails"].append(label)
        row["blocked_at"] = min(filter(None, (row["blocked_at"], ban.get("banned_at"))), default=None)
        if network in on_gateway or (network and inside(network, ranges)):
            row["where"] = WHERE_BOTH
        else:
            row["reason"] = skipped.get(ban["ip"]) or (
                "The gateway isn't updating" if failing else "Waiting for the next gateway update")
    kept: dict[str, list[Mapping[str, Any]]] = {}
    for item in stored:
        kept.setdefault(str(item["network"]), []).append(item)
    for network in on_gateway:
        key = network_text(network)
        if key in rows:
            continue
        items = kept.get(key, [])
        rows[key] = {
            "ip": key,
            "jails": [_jail_label(str(item["jail"])) for item in items],
            "blocked_at": min((value for item in items if (value := _iso(item["first_blocked_at"]))), default=None),
            "released_at": max((value for item in items if (value := _iso(item["released_at"]))), default=None),
            "where": WHERE_GATEWAY,
            "reason": "Kept after Fail2ban released it" if items else (
                "The gateway isn't updating" if failing else "Comes off at the next gateway update"),
            "removable": bool(items),
        }
    order = {WHERE_GATEWAY: 0, WHERE_BOTH: 1, WHERE_SERVER: 2}
    newest_first = sorted(rows.values(), key=lambda row: row["blocked_at"] or "", reverse=True)
    return sorted(newest_first, key=lambda row: order[row["where"]])


async def view(bans: list[dict[str, Any]]) -> dict[str, Any]:
    """Everything the page shows about the gateway."""

    settings, now = _settings(), utcnow()
    try:
        state, entries = await repo.get_state(), await repo.get_entries()
        rules, stored = await repo.list_rules(), await repo.list_kept()
    except Exception as exc:  # noqa: BLE001 - the page must render without it
        log_warning("Could not read the UniFi gateway settings for the Fail2ban page", error=str(exc))
        return {"available": False, "enabled": False}
    missing = missing_settings(settings)
    policy = parse_keep(getattr(settings, "unifi_firewall_keep_blocked", None))
    plan = build_plan(
        bans,
        never_block=_rule_networks(rules, repo.RULE_NEVER_BLOCK),
        trusted=_trusted(settings),
        max_entries=getattr(settings, "unifi_firewall_max_entries", 10000),
    )
    locations = build_locations(bans, entries, stored, plan.skipped, failing=bool(state["last_error"]))
    level, label = _status(state, missing, now)
    return {
        "available": True,
        "enabled": state["enabled"],
        "clear_pending": state["clear_pending"],
        "missing": missing,
        "level": level,
        "label": label,
        "error": state["last_error"],
        "note": state["last_note"],
        "last_success_at": _iso(state["last_success_at"]),
        "ipv4_count": state["ipv4_count"],
        "ipv6_count": state["ipv6_count"],
        "skipped_count": len(plan.skipped),
        "rules": rules,
        "locations": locations,
        "gateway_only": sum(1 for row in locations if row["where"] == WHERE_GATEWAY),
        "keep_active": policy.active,
        "keep_text": describe_keep(policy),
        "ipv4_list": getattr(settings, "unifi_firewall_ipv4_list", ""),
        "ipv6_list": getattr(settings, "unifi_firewall_ipv6_list", ""),
    }


def health_check(gateway: Mapping[str, Any]) -> dict[str, str] | None:
    """A Health entry for the page, or ``None`` while the feature is off."""

    if not gateway.get("enabled") and not gateway.get("clear_pending"):
        return None
    if gateway["level"] == "success":
        total = gateway["ipv4_count"] + gateway["ipv6_count"]
        return {"status": "success", "title": "The UniFi gateway is up to date",
                "detail": f"{_plural(total, 'address')} blocked for your whole network."}
    detail = gateway.get("error") or gateway.get("note") or "MyPortal updates it every minute."
    return {"status": gateway["level"], "title": f"UniFi gateway: {gateway['label'].lower()}", "detail": detail}


def validate_rule_network(value: str) -> str:
    """Return a rule's address or range in one spelling; ``ValueError`` explains a bad one."""

    network = parse_network(value)
    if network is None:
        raise ValueError("Enter a valid address or range, such as 203.0.113.10 or 203.0.113.0/24.")
    if refusal(network, never_block=(), trusted=()) == REASON_WIDE:
        raise ValueError("That range is too wide. Use /8 or smaller for IPv4, or /16 or smaller for IPv6.")
    return network_text(network)


async def gateway_job() -> None:
    from app.services.singleton_jobs import singleton_run

    # The lease outlives one interval so the same instance normally keeps the
    # job, and another takes over within two minutes if it stops.
    @singleton_run("fail2ban_unifi_gateway", ttl_seconds=JOB_INTERVAL_SECONDS * 2)
    async def _run_once() -> None:
        await sync()

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("UniFi gateway update failed", error=str(exc))
        await asyncio.sleep(JOB_INTERVAL_SECONDS)
