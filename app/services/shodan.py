"""Shodan integration: company internet exposure and Fail2ban IP reputation.

How it works:

1. **Credentials and plan.** ``SHODAN_API_KEY`` and the plan's monthly limits
   (``SHODAN_MONTHLY_QUERY_CREDITS``, ``SHODAN_MONTHLY_SCAN_CREDITS``,
   ``SHODAN_MONITORED_IP_LIMIT``, ``SHODAN_RESERVE_PERCENT``,
   ``SHODAN_FAIL2BAN_MONTHLY_LIMIT``) come from the environment. Every host
   lookup MyPortal makes is written to ``shodan_usage`` and counted as one query
   credit, so the month's spend never exceeds the configured allowance, even
   though Shodan itself does not charge credits for host lookups on every plan.
2. **Scope.** Company addresses are the public WAN addresses live assets
   report, plus addresses an admin includes for a company. Admin rules
   exclude addresses or ranges (exclusions always win) and, in *included only*
   mode, only addresses that match an include rule are scanned. At most
   ``SHODAN_MONITORED_IP_LIMIT`` addresses are kept on the schedule.
3. **Schedule.** Every address in scope is looked up at least once each
   calendar month (UTC). The work is spread evenly over the month and finishes
   :data:`FINISH_DAYS_EARLY` days before it ends; the schedule never touches the
   reserve (``SHODAN_RESERVE_PERCENT``) or Fail2ban's share, which stay free for
   manual checks, newly detected addresses and Fail2ban reputation checks.
   Addresses never looked up before are checked first and may use the reserve.
4. **Results.** Each lookup is summarised (ports, services, CVEs, tags) and
   cached in ``shodan_host_results``. For company addresses, the services are
   compared with the last lookup; new ones are recorded and, when enabled for
   the company, raised as a ticket.
5. **Switches.** Company scanning and Fail2ban lookups can each be switched
   off on ``/admin/shodan`` to save credits; the whole integration is the
   ``shodan`` module in Admin -> Modules.
"""

from __future__ import annotations

import asyncio
import calendar
import ipaddress
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

import httpx

from app.core.config import get_settings
from app.core.logging import log_info, log_warning
from app.repositories import shodan as repo

MODULE_SLUG = "shodan"

PURPOSE_SCHEDULE = "schedule"
PURPOSE_NEW = "new"
PURPOSE_MANUAL = "manual"
PURPOSE_FAIL2BAN = "fail2ban"
PURPOSE_RESCAN = "rescan"
PURPOSE_LABELS = {
    PURPOSE_SCHEDULE: "Monthly schedule",
    PURPOSE_NEW: "New addresses",
    PURPOSE_MANUAL: "Manual checks",
    PURPOSE_FAIL2BAN: "Fail2ban reputation",
    PURPOSE_RESCAN: "Rescans",
}
CREDIT_QUERY = "query"
CREDIT_SCAN = "scan"

SCOPE_DETECTED = "detected"
SCOPE_INCLUDED = "included"

RULE_INCLUDE = "include"
RULE_EXCLUDE = "exclude"

FINISH_DAYS_EARLY = 3
REQUEST_INTERVAL_SECONDS = 1.1
REQUEST_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
MAX_SERVICES = 200
MAX_VULNS = 200
NEW_SERVICE_DAYS = 30
JOB_INTERVAL_SECONDS = 3600
JOB_STARTUP_DELAY_SECONDS = 120

# Services that should rarely face the internet.
RISKY_PORTS = {
    21: "FTP",
    23: "Telnet",
    135: "Windows RPC",
    139: "NetBIOS",
    445: "Windows file sharing (SMB)",
    1433: "Microsoft SQL Server",
    1521: "Oracle database",
    2375: "Docker API (unencrypted)",
    3306: "MySQL",
    3389: "Remote Desktop (RDP)",
    5432: "PostgreSQL",
    5900: "VNC",
    5985: "WinRM",
    6379: "Redis",
    9200: "Elasticsearch",
    11211: "Memcached",
    27017: "MongoDB",
}
MALICIOUS_TAGS = {"malware", "compromised", "c2", "botnet", "doublepulsar"}
SCANNER_TAGS = {"scanner"}
ANONYMISER_TAGS = {"tor", "vpn", "proxy", "onion"}
WEAK_TAGS = {"eol-os", "eol-product", "self-signed", "honeypot"}
TAG_LABELS = {
    "malware": "hosts malware",
    "compromised": "known to be compromised",
    "c2": "malware command-and-control server",
    "botnet": "part of a botnet",
    "doublepulsar": "infected with DoublePulsar",
    "scanner": "known internet scanner",
    "tor": "Tor exit node",
    "vpn": "VPN service",
    "proxy": "open proxy",
    "onion": "Tor hidden-service gateway",
    "eol-os": "end-of-life operating system",
    "eol-product": "end-of-life software",
    "self-signed": "self-signed certificate",
    "honeypot": "looks like a honeypot",
    "cloud": "cloud hosting",
}


ERROR_MESSAGES = {
    "no_key": "Set SHODAN_API_KEY in the .env file to use Shodan.",
    "unreachable": "Couldn't reach Shodan. Try again later.",
    "bad_key": "Shodan rejected the API key. Check SHODAN_API_KEY.",
    "rate_limited": "Shodan is rate limiting requests. Try again in a minute.",
    "server_error": "Shodan is having problems. Try again later.",
    "http_error": "Shodan refused the request. The MyPortal log has the details.",
    "unreadable": "Shodan sent an answer MyPortal couldn't read.",
    "budget": "This month's Shodan credits for this kind of check are used up. They reset on the 1st (UTC).",
    "scan_budget": "No Shodan scan credits are left this month (SHODAN_MONTHLY_SCAN_CREDITS).",
    "module": "Turn on the Shodan module in Admin -> Modules first.",
    "switched_off": "Fail2ban reputation checks are switched off on Admin -> Shodan.",
    "private": "Shodan only knows about public addresses.",
    "excluded": "This address is excluded from Shodan checks on Admin -> Shodan.",
}
GENERIC_ERROR = "Shodan couldn't be checked. The MyPortal log has the details."


def public_message(reason: str | None) -> str:
    """The fixed text shown to users for an error reason."""

    return ERROR_MESSAGES.get(str(reason or ""), GENERIC_ERROR)


class ShodanError(RuntimeError):
    """A lookup could not be made.

    ``reason`` keys :data:`ERROR_MESSAGES`, the only text shown to users;
    ``detail`` goes to the log. A failed request never counts as a credit.
    """

    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        super().__init__(f"{public_message(reason)}{f' ({detail})' if detail else ''}")
        self.reason = reason
        self.detail = detail


class BudgetExhausted(ShodanError):
    """The month's allowance for this kind of lookup is used up."""


# --------------------------------------------------------------------------- #
# Time and address helpers
# --------------------------------------------------------------------------- #


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month_start(now: datetime) -> datetime:
    days = calendar.monthrange(now.year, now.month)[1]
    return month_start(now) + timedelta(days=days)


def normalise_ip(value: Any) -> str | None:
    try:
        address = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def is_public(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def parse_network(value: str) -> str:
    """Return the canonical network for an address or CIDR range, or raise ``ValueError``."""

    text = str(value or "").strip()
    if not text:
        raise ValueError("Enter an address or a range such as 203.0.113.0/24.")
    try:
        network = ipaddress.ip_network(text, strict=False)
    except ValueError as exc:
        raise ValueError("Enter a valid address or range such as 203.0.113.0/24.") from exc
    if network.prefixlen < (16 if network.version == 4 else 32):
        raise ValueError("Ranges larger than a /16 (IPv4) or /32 (IPv6) aren't allowed.")
    return str(network)


# --------------------------------------------------------------------------- #
# Rules and scope
# --------------------------------------------------------------------------- #


def _rule_networks(rules: Iterable[Mapping[str, Any]]):
    for rule in rules:
        try:
            network = ipaddress.ip_network(str(rule.get("network") or ""), strict=False)
        except ValueError:
            continue
        yield rule, network


def matching_rules(ip: str, rules: Iterable[Mapping[str, Any]], company_id: int | None) -> dict[str, Mapping[str, Any] | None]:
    """The first include and exclude rule that cover ``ip`` for ``company_id``.

    Rules without a company apply everywhere (including Fail2ban); rules for a
    company apply only to that company's addresses.
    """

    found: dict[str, Mapping[str, Any] | None] = {RULE_INCLUDE: None, RULE_EXCLUDE: None}
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return found
    for rule, network in _rule_networks(rules):
        rule_company = rule.get("company_id")
        if rule_company is not None and (company_id is None or int(rule_company) != int(company_id)):
            continue
        if address.version == network.version and address in network:
            action = rule.get("action")
            if action in found and found[action] is None:
                found[action] = rule
    return found


def scope_status(ip: str, company_id: int | None, rules: Iterable[Mapping[str, Any]], scope_mode: str) -> tuple[bool, str]:
    """``(in_scope, reason)`` for a company address."""

    if not is_public(ip):
        return False, "Private address"
    matches = matching_rules(ip, rules, company_id)
    if matches[RULE_EXCLUDE]:
        return False, "Excluded by a rule"
    if scope_mode == SCOPE_INCLUDED and not matches[RULE_INCLUDE]:
        return False, "Not on the include list"
    return True, "Included by a rule" if matches[RULE_INCLUDE] else "Detected"


def fail2ban_allowed(ip: str, rules: Iterable[Mapping[str, Any]]) -> bool:
    return is_public(ip) and not matching_rules(ip, rules, None)[RULE_EXCLUDE]


def included_addresses(rules: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Single addresses admins include for a company (ranges are filters only)."""

    rows = []
    for rule, network in _rule_networks(rules):
        if rule.get("action") != RULE_INCLUDE or rule.get("company_id") is None:
            continue
        if network.num_addresses == 1:
            rows.append({"company_id": int(rule["company_id"]), "ip": str(network.network_address),
                         "company_name": rule.get("company_name")})
    return rows


# --------------------------------------------------------------------------- #
# Budget
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Plan:
    query_credits: int
    scan_credits: int
    monitored_ips: int
    reserve_percent: int
    fail2ban_limit: int
    cache_days: int


def current_plan() -> Plan:
    settings = get_settings()
    return Plan(
        query_credits=int(settings.shodan_monthly_query_credits),
        scan_credits=int(settings.shodan_monthly_scan_credits),
        monitored_ips=int(settings.shodan_monitored_ip_limit),
        reserve_percent=int(settings.shodan_reserve_percent),
        fail2ban_limit=int(settings.shodan_fail2ban_monthly_limit),
        cache_days=int(settings.shodan_cache_days),
    )


def build_budget(plan: Plan, usage: Mapping[str, Mapping[str, int]], *, fail2ban_enabled: bool) -> dict[str, Any]:
    """What the month's credits allow each kind of lookup to spend now."""

    queries = usage.get(CREDIT_QUERY, {})
    used = sum(queries.values())
    fail2ban_used = queries.get(PURPOSE_FAIL2BAN, 0)
    reserve = math.ceil(plan.query_credits * plan.reserve_percent / 100)
    remaining = max(0, plan.query_credits - used)
    fail2ban_held = max(0, plan.fail2ban_limit - fail2ban_used) if fail2ban_enabled and plan.fail2ban_limit else 0
    schedule_available = max(0, remaining - reserve - fail2ban_held)
    fail2ban_available = remaining if not plan.fail2ban_limit else min(remaining, max(0, plan.fail2ban_limit - fail2ban_used))
    scans_used = sum(usage.get(CREDIT_SCAN, {}).values())
    return {
        "total": plan.query_credits,
        "used": used,
        "remaining": remaining,
        "reserve": reserve,
        "fail2ban_held": fail2ban_held,
        "schedule_available": schedule_available,
        "manual_available": remaining,
        "fail2ban_used": fail2ban_used,
        "fail2ban_limit": plan.fail2ban_limit,
        "fail2ban_available": fail2ban_available if fail2ban_enabled else 0,
        "scan_total": plan.scan_credits,
        "scan_used": scans_used,
        "scan_available": max(0, plan.scan_credits - scans_used),
        "by_purpose": [
            {"purpose": purpose, "label": label, "used": queries.get(purpose, 0)}
            for purpose, label in PURPOSE_LABELS.items() if purpose != PURPOSE_RESCAN
        ],
        "percent_used": min(100, round(used * 100 / plan.query_credits)) if plan.query_credits else 100,
    }


def schedule_quota(*, targets: int, done_this_month: int, now: datetime) -> int:
    """Scheduled lookups due by the end of today to finish the month on time."""

    if targets <= 0:
        return 0
    days = calendar.monthrange(now.year, now.month)[1]
    finish_day = max(1, days - FINISH_DAYS_EARLY)
    expected = math.ceil(targets * min(now.day, finish_day) / finish_day)
    return max(0, expected - done_this_month)


def plan_lookups(
    targets: list[dict[str, Any]], results: Mapping[str, Mapping[str, Any]], budget: Mapping[str, Any], now: datetime
) -> list[dict[str, Any]]:
    """Choose which scheduled targets to look up now.

    Never-seen addresses come first and may use the whole remaining allowance
    (the reserve exists for them); the rest are paced across the month from
    the schedule's share only, oldest result first.
    """

    start = month_start(now)
    fresh, due, done = [], [], 0
    for target in targets:
        result = results.get(target["ip"])
        looked_up = result.get("looked_up_at") if result else None
        if looked_up is None:
            fresh.append(target)
        elif looked_up < start:
            due.append((looked_up, target))
        else:
            done += 1
    chosen = fresh[: max(0, int(budget["manual_available"]))]
    spare_schedule = max(0, int(budget["schedule_available"]) - len(chosen))
    due.sort(key=lambda item: (item[0], item[1]["ip"]))
    quota = schedule_quota(targets=len(targets) - len(fresh), done_this_month=done, now=now)
    chosen += [target for _when, target in due[: min(quota, spare_schedule)]]
    for target in chosen:
        target["purpose"] = PURPOSE_NEW if target in fresh else PURPOSE_SCHEDULE
    return chosen


# --------------------------------------------------------------------------- #
# Interpreting Shodan data
# --------------------------------------------------------------------------- #


def _text(value: Any, limit: int = 255) -> str | None:
    text = str(value or "").strip()
    return text[:limit] or None


def _float(value: Any) -> float | None:
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def summarise_host(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the parts of a ``/shodan/host/{ip}`` answer the pages show."""

    services: dict[tuple[int, str], dict[str, Any]] = {}
    vulns: dict[str, dict[str, Any]] = {}
    for item in raw.get("data") or []:
        if not isinstance(item, Mapping):
            continue
        try:
            port = int(item.get("port"))
        except (TypeError, ValueError):
            continue
        transport = str(item.get("transport") or "tcp").lower()[:8]
        http = item.get("http") if isinstance(item.get("http"), Mapping) else {}
        ssl = item.get("ssl") if isinstance(item.get("ssl"), Mapping) else {}
        cert = ssl.get("cert") if isinstance(ssl.get("cert"), Mapping) else {}
        shodan_meta = item.get("_shodan") if isinstance(item.get("_shodan"), Mapping) else {}
        services[(port, transport)] = {
            "port": port,
            "transport": transport,
            "product": _text(item.get("product")),
            "version": _text(item.get("version"), 128),
            "module": _text(shodan_meta.get("module"), 64),
            "title": _text(http.get("title")),
            "cert_expires": _text(cert.get("expires"), 32),
            "cert_expired": bool(cert.get("expired")),
            "timestamp": _text(item.get("timestamp"), 32),
            "risky": RISKY_PORTS.get(port),
        }
        item_vulns = item.get("vulns")
        if isinstance(item_vulns, Mapping):
            for cve, detail in item_vulns.items():
                detail = detail if isinstance(detail, Mapping) else {}
                entry = vulns.setdefault(str(cve), {"id": str(cve), "cvss": None, "summary": None,
                                                    "verified": False, "ports": []})
                entry["cvss"] = entry["cvss"] if entry["cvss"] is not None else _float(detail.get("cvss"))
                entry["summary"] = entry["summary"] or _text(detail.get("summary"), 400)
                entry["verified"] = entry["verified"] or bool(detail.get("verified"))
                if port not in entry["ports"]:
                    entry["ports"].append(port)
    for cve in raw.get("vulns") or []:
        vulns.setdefault(str(cve), {"id": str(cve), "cvss": None, "summary": None, "verified": False, "ports": []})
    ports = sorted({int(port) for port in raw.get("ports") or [] if str(port).isdigit()} | {key[0] for key in services})
    ordered_vulns = sorted(vulns.values(), key=lambda v: (-(v["cvss"] or 0), v["id"]))[:MAX_VULNS]
    return {
        "ip": _text(raw.get("ip_str"), 45),
        "org": _text(raw.get("org")),
        "isp": _text(raw.get("isp")),
        "asn": _text(raw.get("asn"), 32),
        "country": _text(raw.get("country_name"), 64),
        "city": _text(raw.get("city"), 64),
        "os": _text(raw.get("os"), 64),
        "hostnames": [str(name)[:255] for name in (raw.get("hostnames") or [])][:20],
        "domains": [str(name)[:255] for name in (raw.get("domains") or [])][:20],
        "tags": sorted({str(tag).lower()[:32] for tag in (raw.get("tags") or [])}),
        "last_update": _text(raw.get("last_update"), 32),
        "ports": ports,
        "services": sorted(services.values(), key=lambda s: (s["port"], s["transport"]))[:MAX_SERVICES],
        "vulns": ordered_vulns,
    }


def describe_tags(tags: Iterable[str]) -> list[str]:
    return [TAG_LABELS.get(tag, tag) for tag in tags]


def assess_exposure(summary: Mapping[str, Any] | None) -> dict[str, Any]:
    """Plain-language risk for one of a company's addresses."""

    if not summary:
        return {"level": "neutral", "label": "No data", "reasons": ["Shodan has no record of this address."]}
    reasons: list[str] = []
    tags = set(summary.get("tags") or [])
    vulns = summary.get("vulns") or []
    high = [v for v in vulns if (v.get("cvss") or 0) >= 7]
    risky = [s for s in summary.get("services") or [] if s.get("risky")]
    if tags & MALICIOUS_TAGS:
        reasons.append("Shodan flags it: " + ", ".join(describe_tags(sorted(tags & MALICIOUS_TAGS))) + ".")
    if high:
        reasons.append(f"{len(high)} high or critical CVE{'s' if len(high) != 1 else ''} on exposed services.")
    if risky:
        names = sorted({f"{s['risky']} ({s['port']})" for s in risky})
        reasons.append("Exposed to the internet: " + ", ".join(names) + ".")
    level = "danger" if reasons else None
    if vulns and not high:
        reasons.append(f"{len(vulns)} lower-severity CVE{'s' if len(vulns) != 1 else ''}.")
    if tags & WEAK_TAGS:
        reasons.append("Also: " + ", ".join(describe_tags(sorted(tags & WEAK_TAGS))) + ".")
    expired = [s for s in summary.get("services") or [] if s.get("cert_expired")]
    if expired:
        reasons.append(f"Expired certificate on port {', '.join(str(s['port']) for s in expired)}.")
    if level:
        return {"level": level, "label": "At risk", "reasons": reasons}
    if reasons:
        return {"level": "warning", "label": "Review", "reasons": reasons}
    ports = summary.get("ports") or []
    if ports:
        return {"level": "info", "label": "Open ports", "reasons": [f"{len(ports)} open port{'s' if len(ports) != 1 else ''}, nothing flagged."]}
    return {"level": "success", "label": "Nothing exposed", "reasons": ["No open ports seen."]}


def assess_reputation(status: str | None, summary: Mapping[str, Any] | None) -> dict[str, Any]:
    """Whether an address hitting MyPortal looks worth blocking."""

    if status == "not_found":
        return {"verdict": "unknown", "level": "neutral", "label": "No record",
                "reasons": ["Shodan has never seen services on this address, which is common for home and mobile connections."]}
    if not summary:
        return {"verdict": "unknown", "level": "neutral", "label": "Not checked", "reasons": []}
    tags = set(summary.get("tags") or [])
    reasons: list[str] = []
    if tags & MALICIOUS_TAGS:
        reasons.append("Shodan flags it: " + ", ".join(describe_tags(sorted(tags & MALICIOUS_TAGS))) + ".")
    if tags & SCANNER_TAGS:
        reasons.append("It is a known internet scanner.")
    if reasons:
        return {"verdict": "block", "level": "danger", "label": "Block", "reasons": reasons}
    if tags & ANONYMISER_TAGS:
        reasons.append("It hides the real sender: " + ", ".join(describe_tags(sorted(tags & ANONYMISER_TAGS))) + ".")
    high = [v for v in summary.get("vulns") or [] if (v.get("cvss") or 0) >= 7]
    if high:
        reasons.append(f"It runs vulnerable services ({len(high)} high or critical CVEs), so it may be compromised.")
    risky = [s for s in summary.get("services") or [] if s.get("risky")]
    if risky:
        reasons.append("It exposes " + ", ".join(sorted({s['risky'] for s in risky})) + ".")
    if "cloud" in tags:
        reasons.append("It is a cloud server, not a home or office connection.")
    if reasons:
        return {"verdict": "review", "level": "warning", "label": "Review", "reasons": reasons}
    return {"verdict": "ok", "level": "success", "label": "No flags",
            "reasons": ["Nothing in Shodan suggests this address is malicious."]}


# --------------------------------------------------------------------------- #
# Shodan API
# --------------------------------------------------------------------------- #

_request_lock = asyncio.Lock()
_throttle = {"last_request": 0.0}


def api_key() -> str:
    return (get_settings().shodan_api_key or "").strip()


def _base_url() -> str:
    return (get_settings().shodan_base_url or "https://api.shodan.io").strip().rstrip("/")


async def module_enabled() -> bool:
    from app.repositories import integration_modules as module_repo

    try:
        module = await module_repo.get_module(MODULE_SLUG)
    except Exception:  # noqa: BLE001 - treat an unreadable module table as off
        return False
    return bool(module and module.get("enabled"))


async def _request(method: str, path: str, *, data: Mapping[str, Any] | None = None) -> httpx.Response:
    """Call Shodan, at most once per :data:`REQUEST_INTERVAL_SECONDS`."""

    key = api_key()
    if not key:
        raise ShodanError("no_key")
    async with _request_lock:
        wait = _throttle["last_request"] + REQUEST_INTERVAL_SECONDS - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                return await client.request(method, f"{_base_url()}{path}", params={"key": key}, data=data)
        except httpx.HTTPError as exc:
            # The URL carries the key, so never pass httpx's message on.
            raise ShodanError("unreachable", detail=type(exc).__name__) from None
        finally:
            _throttle["last_request"] = time.monotonic()


def _error_for(response: httpx.Response) -> ShodanError:
    if response.status_code == 401:
        return ShodanError("bad_key")
    if response.status_code == 429:
        return ShodanError("rate_limited")
    if response.status_code >= 500:
        return ShodanError("server_error", detail=f"HTTP {response.status_code}")
    try:
        detail = str(response.json().get("error") or "")[:200]
    except ValueError:
        detail = ""
    return ShodanError("http_error", detail=f"HTTP {response.status_code}{': ' + detail if detail else ''}")


async def fetch_host(ip: str) -> tuple[str, dict[str, Any] | None]:
    """``("found", summary)`` or ``("not_found", None)``."""

    response = await _request("GET", f"/shodan/host/{ip}")
    if response.status_code == 404:
        return "not_found", None
    if response.status_code != 200:
        raise _error_for(response)
    try:
        payload = response.json()
    except ValueError:
        raise ShodanError("unreadable") from None
    return "found", summarise_host(payload if isinstance(payload, Mapping) else {})


async def api_info() -> dict[str, Any] | None:
    """The plan and credits Shodan reports (free to call); ``None`` if unavailable."""

    if not api_key():
        return None
    try:
        response = await _request("GET", "/api-info")
    except ShodanError as exc:
        log_warning("Shodan account details unavailable", error=str(exc))
        return {"error": public_message(exc.reason)}
    if response.status_code != 200:
        error = _error_for(response)
        log_warning("Shodan account details unavailable", error=str(error))
        return {"error": public_message(error.reason)}
    try:
        data = response.json()
    except ValueError:
        return {"error": public_message("unreadable")}
    limits = data.get("usage_limits") if isinstance(data.get("usage_limits"), Mapping) else {}
    return {
        "plan": _text(data.get("plan"), 64),
        "query_credits": data.get("query_credits"),
        "scan_credits": data.get("scan_credits"),
        "monitored_ips": data.get("monitored_ips"),
        "limit_query_credits": limits.get("query_credits"),
        "limit_scan_credits": limits.get("scan_credits"),
        "limit_monitored_ips": limits.get("monitored_ips"),
    }


# --------------------------------------------------------------------------- #
# Lookups with budget checks
# --------------------------------------------------------------------------- #


async def _budget(now: datetime, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or await repo.get_settings()
    usage = await repo.usage_since(month_start(now))
    return build_budget(current_plan(), usage, fail2ban_enabled=bool(settings.get("fail2ban_lookups_enabled")))


async def lookup(
    ip: str,
    *,
    purpose: str,
    company_id: int | None = None,
    user_id: int | None = None,
    now: datetime | None = None,
    budget: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Look ``ip`` up and cache the result; only a successful lookup counts as a credit."""

    now = now or utcnow()
    budget = budget or await _budget(now)
    allowance = {
        PURPOSE_SCHEDULE: budget["schedule_available"],
        PURPOSE_FAIL2BAN: budget["fail2ban_available"],
    }.get(purpose, budget["manual_available"])
    if allowance <= 0:
        raise BudgetExhausted("budget")
    try:
        status, summary = await fetch_host(ip)
    except ShodanError as exc:
        log_warning("Shodan lookup failed", ip=ip, purpose=purpose, error=str(exc))
        raise
    await repo.record_usage(credit_type=CREDIT_QUERY, purpose=purpose, ip=ip, company_id=company_id,
                            user_id=user_id, now=now)
    await repo.save_result(ip=ip, status=status, summary=summary, error=None, now=now)
    return {"ip": ip, "status": status, "summary": summary, "looked_up_at": now, "error": None}


async def request_rescan(ip: str, *, company_id: int | None, user_id: int | None) -> None:
    """Ask Shodan to crawl ``ip`` again; an accepted request counts as one scan credit."""

    now = utcnow()
    budget = await _budget(now)
    if budget["scan_available"] <= 0:
        raise BudgetExhausted("scan_budget")
    response = await _request("POST", "/shodan/scan", data={"ips": ip})
    if response.status_code not in (200, 201):
        error = _error_for(response)
        log_warning("Shodan rescan failed", ip=ip, error=str(error))
        raise error
    await repo.record_usage(credit_type=CREDIT_SCAN, purpose=PURPOSE_RESCAN, ip=ip, company_id=company_id,
                            user_id=user_id, now=now)


# --------------------------------------------------------------------------- #
# Company addresses
# --------------------------------------------------------------------------- #


def as_utc_naive(value: Any) -> datetime | None:
    """A stored timestamp as a naive UTC ``datetime``; SQLite may hand back text."""

    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str) and value.strip():
        try:
            return as_utc_naive(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def latest(*values: Any) -> datetime | None:
    """The most recent of the given timestamps, ignoring missing ones."""

    seen = [v for v in (as_utc_naive(value) for value in values) if v is not None]
    return max(seen) if seen else None


async def company_targets(company_id: int | None = None, *, settings=None, rules=None) -> list[dict[str, Any]]:
    """Every company address with its scope; scheduled ones are capped by the plan."""

    settings = settings or await repo.get_settings()
    rules = rules if rules is not None else await repo.list_rules()
    history = {(key[0], ip): seen for key, seen in (await repo.company_address_last_seen()).items()
               if (ip := normalise_ip(key[1]))}
    by_key: dict[tuple[int, str], dict[str, Any]] = {}
    for row in await repo.detected_company_addresses(company_id):
        for column in ("wan_ipv4", "wan_ipv6"):
            ip = normalise_ip(row.get(column))
            if not ip:
                continue
            key = (int(row["company_id"]), ip)
            entry = by_key.setdefault(key, {"company_id": key[0], "company_name": row.get("company_name"),
                                            "ip": ip, "assets": [], "source": "Detected"})
            name = str(row.get("asset_name") or f"Asset {row.get('asset_id')}")
            if name not in entry["assets"]:
                entry["assets"].append(name)
            entry["last_seen_at"] = latest(entry.get("last_seen_at"), row.get("wan_ip_updated_at"))
    for row in included_addresses(rules):
        if company_id is not None and row["company_id"] != company_id:
            continue
        by_key.setdefault((row["company_id"], row["ip"]), {**row, "assets": [], "source": "Added by an admin"})
    targets = sorted(by_key.values(), key=lambda t: (str(t.get("company_name") or ""), t["ip"]))
    for target in targets:
        target["last_seen_at"] = latest(target.get("last_seen_at"),
                                        history.get((target["company_id"], target["ip"])))
        target["in_scope"], target["scope_reason"] = scope_status(
            target["ip"], target["company_id"], rules, settings["scope_mode"])
    return targets


def cap_targets(targets: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Mark in-scope targets beyond the monitored-IP limit; included ones keep priority."""

    in_scope = [t for t in targets if t["in_scope"]]
    in_scope.sort(key=lambda t: (t["scope_reason"] != "Included by a rule", t["source"] != "Added by an admin",
                                 str(t.get("company_name") or ""), t["ip"]))
    for index, target in enumerate(in_scope):
        target["over_limit"] = index >= limit
    for target in targets:
        target.setdefault("over_limit", False)
        target["scheduled"] = target["in_scope"] and not target["over_limit"]
    return targets


async def _ticket_enabled(company_id: int, settings: Mapping[str, Any]) -> bool:
    override = await repo.get_company_ticket_setting(company_id)
    return bool(settings.get("ticket_new_services")) if override is None else override


async def sync_company_services(
    company_id: int, ip: str, summary: Mapping[str, Any] | None, *, had_baseline: bool, now: datetime,
    settings: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Record the services on ``ip``; return the ones that are new since the last lookup."""

    existing = {(int(row["port"]), str(row["transport"])): row
                for row in await repo.list_company_services(company_id, ip)}
    seen: set[tuple[int, str]] = set()
    new_services = []
    for service in (summary or {}).get("services") or []:
        key = (int(service["port"]), str(service["transport"]))
        seen.add(key)
        row = existing.get(key)
        if row is None:
            await repo.insert_company_service(company_id=company_id, ip=ip, port=key[0], transport=key[1],
                                              product=service.get("product"), version=service.get("version"),
                                              now=now)
            new_services.append(service)
        else:
            reopened = not row.get("active")
            await repo.update_company_service(int(row["id"]), product=service.get("product"),
                                              version=service.get("version"), active=True, now=now,
                                              reset_first_seen=reopened)
            if reopened:
                new_services.append(service)
    for key, row in existing.items():
        if key not in seen and row.get("active"):
            await repo.update_company_service(int(row["id"]), product=row.get("product"), version=row.get("version"),
                                              active=False, now=now)
    if new_services and had_baseline and await _ticket_enabled(company_id, settings):
        await _raise_new_service_ticket(company_id, ip, new_services, summary or {})
    return new_services


def new_service_ticket_description(company_name: str, ip: str, services: list[Mapping[str, Any]],
                                   summary: Mapping[str, Any]) -> str:
    lines = [
        f"Shodan found {len(services)} new internet-facing service{'s' if len(services) != 1 else ''} "
        f"on {ip} ({company_name}).",
        "",
    ]
    for service in services:
        what = " ".join(filter(None, [service.get("product"), service.get("version")])) or service.get("module") or "Unknown service"
        warn = f" - {service['risky']} should rarely face the internet" if service.get("risky") else ""
        lines.append(f"- {service['port']}/{service['transport']}: {what}{warn}")
    vulns = [v for v in summary.get("vulns") or [] if set(v.get("ports") or []) & {s["port"] for s in services}]
    if vulns:
        lines += ["", "Known CVEs on these services:"]
        lines += [f"- {v['id']}" + (f" (CVSS {v['cvss']})" if v.get("cvss") is not None else "") for v in vulns[:20]]
    lines += ["", "Check whether each service is meant to be reachable from the internet; close or restrict it if not."]
    return "\n".join(lines)


async def _raise_new_service_ticket(company_id: int, ip: str, services: list[dict[str, Any]],
                                    summary: Mapping[str, Any]) -> None:
    from app.repositories import companies as company_repo
    from app.services import tickets as tickets_service

    company = await company_repo.get_company_by_id(company_id) or {}
    company_name = str(company.get("name") or f"Company {company_id}")
    risky = any(service.get("risky") for service in services)
    ports = ", ".join(str(s["port"]) for s in services[:6])
    try:
        ticket = await tickets_service.create_ticket(
            subject=f"New internet-facing service on {ip}: port {ports}"[:255],
            description=new_service_ticket_description(company_name, ip, services, summary),
            requester_id=None,
            company_id=company_id,
            assigned_user_id=None,
            priority="high" if risky else "normal",
            status=None,
            category=None,
            module_slug=MODULE_SLUG,
            external_reference=f"shodan:{company_id}:{ip}:{utcnow():%Y%m%d%H%M}"[:255],
        )
    except Exception as exc:  # noqa: BLE001 - a failed ticket must not lose the scan
        log_warning("Could not raise a Shodan new-service ticket", company_id=company_id, ip=ip, error=str(exc))
        return
    rows = await repo.list_company_services(company_id, ip)
    wanted = {(int(s["port"]), str(s["transport"])) for s in services}
    await repo.set_service_ticket([int(r["id"]) for r in rows if (int(r["port"]), str(r["transport"])) in wanted],
                                  int(ticket["id"]))
    log_info("Raised Shodan new-service ticket", company_id=company_id, ip=ip, ticket_id=ticket["id"])


async def check_company_address(
    company_id: int, ip: str, *, purpose: str, user_id: int | None = None, budget=None, now: datetime | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    now = now or utcnow()
    settings = settings or await repo.get_settings()
    previous = (await repo.get_results([ip])).get(ip)
    result = await lookup(ip, purpose=purpose, company_id=company_id, user_id=user_id, now=now, budget=budget)
    had_baseline = bool(previous and previous.get("status") in ("found", "not_found"))
    result["new_services"] = await sync_company_services(
        company_id, ip, result.get("summary"), had_baseline=had_baseline, now=now, settings=settings)
    return result


async def run_schedule(now: datetime | None = None) -> dict[str, Any]:
    """Look up the company addresses due now. Safe to run often."""

    now = now or utcnow()
    if not await module_enabled():
        return {"status": "skipped", "reason": "The Shodan module is off."}
    if not api_key():
        return {"status": "skipped", "reason": "SHODAN_API_KEY is not set."}
    settings = await repo.get_settings()
    if not settings["company_scanning_enabled"]:
        return {"status": "skipped", "reason": "Company scanning is switched off."}
    targets = cap_targets(await company_targets(settings=settings), current_plan().monitored_ips)
    scheduled = [t for t in targets if t["scheduled"]]
    results = await repo.get_results(t["ip"] for t in scheduled)
    budget = await _budget(now, settings)
    chosen = plan_lookups(scheduled, results, budget, now)
    checked, failed = 0, 0
    for target in chosen:
        try:
            await check_company_address(target["company_id"], target["ip"], purpose=target["purpose"], now=now,
                                        settings=settings, budget=await _budget(now, settings))
            checked += 1
        except BudgetExhausted:
            break
        except ShodanError:
            failed += 1
    return {"status": "ok", "scheduled": len(scheduled), "checked": checked, "failed": failed}


async def schedule_job() -> None:
    from app.services.singleton_jobs import singleton_run

    @singleton_run("shodan_schedule", ttl_seconds=JOB_INTERVAL_SECONDS)
    async def _run_once() -> None:
        result = await run_schedule()
        if result.get("checked") or result.get("failed"):
            log_info("Shodan schedule ran", **{k: v for k, v in result.items() if k != "status"})

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Shodan schedule failed", error=str(exc))
        await asyncio.sleep(JOB_INTERVAL_SECONDS)


# --------------------------------------------------------------------------- #
# Fail2ban reputation
# --------------------------------------------------------------------------- #


async def fail2ban_state() -> dict[str, Any]:
    """Whether the Fail2ban page should offer reputation checks, and why not."""

    if not await module_enabled():
        return {"enabled": False, "reason": "module"}
    settings = await repo.get_settings()
    if not settings["fail2ban_lookups_enabled"]:
        return {"enabled": False, "reason": "switched_off"}
    if not api_key():
        return {"enabled": False, "reason": "no_key"}
    return {"enabled": True, "reason": None}


async def cached_reputations(addresses: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Reputation from earlier lookups only; never spends a credit."""

    results = await repo.get_results(normalise_ip(a) or "" for a in addresses)
    return {ip: {**assess_reputation(row["status"], row["summary"]), "looked_up_at": row["looked_up_at"]}
            for ip, row in results.items() if row["status"] in ("found", "not_found")}


async def fail2ban_reputation(raw_ip: str, *, user_id: int | None, refresh: bool = False) -> dict[str, Any]:
    """Reputation for one address, from cache when fresh, otherwise a new lookup."""

    ip = normalise_ip(raw_ip)
    if not ip:
        raise ValueError("Enter a valid IP address.")
    state = await fail2ban_state()
    if not state["enabled"]:
        raise ShodanError(str(state["reason"]))
    if not is_public(ip):
        raise ShodanError("private")
    if not fail2ban_allowed(ip, await repo.list_rules()):
        raise ShodanError("excluded")
    now = utcnow()
    cached = (await repo.get_results([ip])).get(ip)
    fresh = cached and cached["status"] in ("found", "not_found") and cached["looked_up_at"] \
        and cached["looked_up_at"] >= now - timedelta(days=current_plan().cache_days)
    if fresh and not refresh:
        result, from_cache = cached, True
    else:
        result, from_cache = await lookup(ip, purpose=PURPOSE_FAIL2BAN, user_id=user_id, now=now), False
    summary = result.get("summary")
    return {
        "ip": ip,
        "from_cache": from_cache,
        "looked_up_at": result["looked_up_at"].isoformat() if result.get("looked_up_at") else None,
        "reputation": assess_reputation(result["status"], summary),
        "summary": summary,
        "tags": describe_tags((summary or {}).get("tags") or []),
    }
