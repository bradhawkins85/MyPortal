"""WHOIS details for addresses on the Fail2ban page.

How it works:

1. **Which registry.** ``whois.iana.org`` names the regional registry (APNIC,
   ARIN, RIPE NCC, LACNIC or AFRINIC) that manages an address. The answer is
   kept in memory per IPv4 /8 or IPv6 /32, so IANA is asked rarely.
2. **The query.** The registry's WHOIS server (TCP port 43) is asked for the
   address. RIPE-style registries (APNIC, RIPE NCC, AFRINIC) get ``-r`` so they
   do not return personal contact objects; those are what their daily query
   limits count, so leaving them out keeps MyPortal well clear of being
   blocked. ARIN is asked with ``n`` (networks only) and a ``whois://``
   referral to another registry is followed once.
3. **What is kept.** The answer is summarised (ISP, upstream network and AS
   number, country, abuse contact, network range) and saved with the full text
   in ``fail2ban_whois``. Another address inside the same network range reuses
   that answer without a new query, so a busy range costs one lookup.
4. **Staying within limits.** Every query is written to
   ``fail2ban_whois_queries``. Each server gets at most
   ``FAIL2BAN_WHOIS_DAILY_LIMIT`` queries in 24 hours, with at least
   :data:`MIN_GAP_SECONDS` between them; the background backfill only uses
   :data:`BACKFILL_SHARE` of that so manual refreshes still work. An answer
   that looks like a refusal ("access denied", "query limit exceeded") pauses
   that server for :data:`BACKOFF` and nothing is sent to it until then.
5. **Backfill.** A background job looks up addresses in the Fail2ban log
   window and the ban list that have no fresh result, newest first, a few at a
   time with a pause between each.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from app.core.logging import log_info, log_warning
from app.repositories import fail2ban_whois as repo

IANA_SERVER = "whois.iana.org"
REGISTRIES = {
    "whois.apnic.net": "APNIC",
    "whois.arin.net": "ARIN",
    "whois.ripe.net": "RIPE NCC",
    "whois.lacnic.net": "LACNIC",
    "whois.afrinic.net": "AFRINIC",
}
RIPE_STYLE = {"whois.apnic.net", "whois.ripe.net", "whois.afrinic.net"}

PURPOSE_MANUAL = "manual"
PURPOSE_BACKFILL = "backfill"
PURPOSE_REFERRAL = "referral"

PORT = 43
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 20.0
MAX_ANSWER_BYTES = 256 * 1024
MIN_GAP_SECONDS = 3.0
BACKOFF = timedelta(hours=24)
WINDOW = timedelta(hours=24)
BACKFILL_SHARE = 0.8
BACKFILL_BATCH = 30
BACKFILL_PAUSE_SECONDS = 10.0
JOB_INTERVAL_SECONDS = 15 * 60
JOB_STARTUP_DELAY_SECONDS = 180
LEDGER_DAYS = 7

REFUSAL_PATTERNS = re.compile(
    r"access denied|query limit|limit exceeded|exceeded the (?:maximum|permitted|allowable)|"
    r"too many (?:queries|requests|connections)|rate limit|%error:201|temporarily (?:denied|blocked)",
    re.IGNORECASE,
)
PLACEHOLDER_NETNAMES = re.compile(r"^(?:IANA-|NON-RIPE|NON-APNIC|ERX-NETBLOCK$|NOT-MANAGED)", re.IGNORECASE)
COMPANY_NAME = re.compile(
    r"^(.*?\b(?:PTY\.?\s+LTD|CO\.?,?\s*LTD|LTD|LIMITED|INC|LLC|L\.L\.C|GMBH|CORP(?:ORATION)?|PLC))\b\.?",
    re.IGNORECASE,
)
ABUSE_LINE = re.compile(r"abuse contact for .*? is '([^']+)'", re.IGNORECASE)
HANDLE_SUFFIX = re.compile(r"\s*\([A-Z0-9-]+\)\s*$")

ERROR_MESSAGES = {
    "disabled": "WHOIS lookups are switched off (FAIL2BAN_WHOIS_ENABLED).",
    "private": "WHOIS only has records for public addresses.",
    "limit": "MyPortal has used today's WHOIS queries for this registry. Try again tomorrow.",
    "backoff": "The registry refused a recent WHOIS query, so MyPortal is pausing lookups to it for a day.",
    "refused": "The registry refused the WHOIS query (too many queries). MyPortal will pause lookups to it for a day.",
    "unreachable": "Couldn't reach the WHOIS server. Check that the server can connect out on TCP port 43.",
    "no_registry": "No registry says it manages this address.",
}
GENERIC_ERROR = "WHOIS couldn't be checked. The MyPortal log has the details."


def public_message(reason: str | None) -> str:
    return ERROR_MESSAGES.get(str(reason or ""), GENERIC_ERROR)


class WhoisError(RuntimeError):
    """A lookup could not be made; ``reason`` keys :data:`ERROR_MESSAGES`."""

    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        super().__init__(f"{public_message(reason)}{f' ({detail})' if detail else ''}")
        self.reason = reason
        self.detail = detail


class LimitReached(WhoisError):
    """The server's daily share is used up, or it is paused after a refusal."""


# --------------------------------------------------------------------------- #
# Settings and helpers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Limits:
    enabled: bool
    daily_limit: int
    cache_days: int


def current_limits() -> Limits:
    from app.core.config import get_settings

    settings = get_settings()
    return Limits(
        enabled=bool(getattr(settings, "fail2ban_whois_enabled", True)),
        daily_limit=int(getattr(settings, "fail2ban_whois_daily_limit", 500)),
        cache_days=int(getattr(settings, "fail2ban_whois_cache_days", 30)),
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


def range_key(value: int) -> str:
    """An address as 32 hex digits, so string order matches numeric order."""

    return f"{int(value):032x}"


_COUNTRY_NAMES: dict[str, str] | None = None


def country_name(code: str | None) -> str | None:
    """English name for an ISO 3166 country code, or ``None`` when unknown."""

    global _COUNTRY_NAMES
    code = str(code or "").strip().upper()
    if len(code) != 2:
        return None
    if _COUNTRY_NAMES is None:
        names: dict[str, str] = {}
        try:
            from phonenumbers.geodata.locale import LOCALE_DATA

            for region, by_language in LOCALE_DATA.items():
                name = by_language.get("en") or ""
                if name.startswith("*"):
                    name = by_language.get(name[1:]) or ""
                if name and not name.startswith("*"):
                    names[str(region).upper()] = name
        except Exception:  # noqa: BLE001 - codes still show without names
            names = {}
        names.setdefault("EU", "European Union")
        _COUNTRY_NAMES = names
    return _COUNTRY_NAMES.get(code)


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def parse_blocks(text: str) -> list[list[tuple[str, str]]]:
    """Split a WHOIS answer into blocks of ``(lowercase key, value)`` pairs."""

    blocks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue
        if line.startswith(("%", "#")):
            continue
        if line[:1] in (" ", "\t", "+") and current:
            key, value = current[-1]
            extra = line.lstrip(" \t+").strip()
            current[-1] = (key, f"{value} {extra}".strip() if extra else value)
            continue
        key, sep, value = line.partition(":")
        if not sep or not key.strip() or " " in key.strip():
            continue
        current.append((key.strip().lower(), value.strip()))
    if current:
        blocks.append(current)
    return blocks


def _first(block: Iterable[tuple[str, str]], *keys: str) -> str | None:
    for wanted in keys:
        for key, value in block:
            if key == wanted and value:
                return value
    return None


def _all(block: Iterable[tuple[str, str]], key: str) -> list[str]:
    return [value for name, value in block if name == key and value]


def _parse_address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = text.strip()
    if ":" not in text and text.count(".") < 3 and text.replace(".", "").isdigit():
        text = ".".join((text.split(".") + ["0", "0", "0"])[:4])
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def parse_range(value: str | None) -> tuple[int, int, int] | None:
    """``(version, first, last)`` for ``a - b`` or a CIDR (LACNIC may shorten it)."""

    text = str(value or "").split(",")[0].strip()
    if not text:
        return None
    if " - " in text or (text.count("-") == 1 and "/" not in text):
        left, _sep, right = text.partition("-")
        start, end = _parse_address(left), _parse_address(right)
        if start is None or end is None or start.version != end.version or int(start) > int(end):
            return None
        return start.version, int(start), int(end)
    address, slash, prefix = text.partition("/")
    parsed = _parse_address(address)
    if parsed is None:
        return None
    try:
        network = ipaddress.ip_network(f"{parsed}/{prefix}" if slash else str(parsed), strict=False)
    except ValueError:
        return None
    return network.version, int(network.network_address), int(network.broadcast_address)


def company_name(value: str | None) -> str | None:
    """Drop a street address that follows a company name in a ``descr`` line."""

    text = " ".join(str(value or "").split())
    if not text:
        return None
    match = COMPANY_NAME.match(text)
    if match:
        text = match.group(1)
    return text.strip(" ,;-")[:120] or None


def _same_name(left: str | None, right: str | None) -> bool:
    a = re.sub(r"[^a-z0-9]", "", str(left or "").lower())
    b = re.sub(r"[^a-z0-9]", "", str(right or "").lower())
    return bool(a and b) and (a in b or b in a)


def parse_whois(text: str, *, server: str | None = None, ip: str | None = None) -> dict[str, Any]:
    """Summarise a WHOIS answer: who runs the network, where, and its range.

    Returns ``found`` False when the answer has no network record for the
    address (or only a registry placeholder).
    """

    blocks = parse_blocks(text)
    address = _parse_address(ip) if ip else None
    networks = [b for b in blocks if b and b[0][0] in ("inetnum", "inet6num", "netrange")]
    network = networks[-1] if networks else []
    netname = _first(network, "netname")
    found = bool(network) and not (netname and PLACEHOLDER_NETNAMES.match(netname))

    parsed_range = parse_range(_first(network, "inetnum", "inet6num", "netrange"))
    if parsed_range is None:
        parsed_range = parse_range(_first(network, "cidr"))

    route_block = next((b for b in blocks if b and b[0][0] in ("route", "route6")), [])
    route_range = parse_range(_first(route_block, "route", "route6"))
    if address is not None and route_range and not (
        route_range[0] == address.version and route_range[1] <= int(address) <= route_range[2]
    ):
        route_block, route_range = [], None

    start = end = None
    version = parsed_range[0] if parsed_range else None
    if parsed_range:
        start, end = parsed_range[1], parsed_range[2]
        if route_range and route_range[0] == version:
            start, end = max(start, route_range[1]), min(end, route_range[2])
            if start > end:
                start, end = parsed_range[1], parsed_range[2]
    if address is not None and start is not None and not (version == address.version and start <= int(address) <= end):
        version = start = end = None

    org_name = _first(network, "orgname") or _first(
        next((b for b in blocks if b and b[0][0] == "organisation"), []), "org-name"
    ) or _first(next((b for b in blocks if b and b[0][0] == "orgname"), []), "orgname")
    organization = _first(network, "organization")
    if organization:
        organization = HANDLE_SUFFIX.sub("", organization)
    descr = _all(network, "descr")
    isp = company_name(org_name or organization or _first(network, "owner") or (descr[0] if descr else None) or netname)

    route_descr = _all(route_block, "descr")
    upstream = company_name(route_descr[0]) if route_descr else None
    if upstream and _same_name(upstream, isp):
        upstream = None
    asn = _first(route_block, "origin") or _first(network, "originas", "aut-num")
    if asn:
        asn = asn.split(",")[0].strip().upper()
        if asn.isdigit():
            asn = f"AS{asn}"

    country = None
    for code in _all(network, "country") + [value for b in blocks for value in _all(b, "country")]:
        code = code.strip().upper()[:2]
        if len(code) == 2 and code.isalpha() and code != "ZZ":
            country = code
            break

    abuse = None
    match = ABUSE_LINE.search(text or "")
    if match:
        abuse = match.group(1).strip()
    else:
        abuse = _first(network, "orgabuseemail", "abuse-mailbox") or next(
            (value for b in blocks for value in _all(b, "orgabuseemail") + _all(b, "abuse-mailbox")), None
        )

    if start is not None and version is not None:
        first_ip = ipaddress.ip_address(start) if version == 4 else ipaddress.IPv6Address(start)
        last_ip = ipaddress.ip_address(end) if version == 4 else ipaddress.IPv6Address(end)
        range_text = f"{first_ip} - {last_ip}"
    else:
        range_text = None

    route = _first(route_block, "route", "route6")
    network_label = None
    if upstream and asn:
        network_label = f"{upstream} ({asn})"
    elif upstream or asn:
        network_label = upstream or asn

    return {
        "found": found,
        "registry": REGISTRIES.get(str(server or "").lower()),
        "isp": isp if found else None,
        "upstream": upstream if found else None,
        "asn": asn if found else None,
        "network_label": network_label if found else None,
        "route": route if found else None,
        "country": country if found else None,
        "country_name": country_name(country) if found else None,
        "netname": netname if found else None,
        "description": ("; ".join(descr[:3])[:255] or None) if found else None,
        "abuse_email": abuse[:255] if (found and abuse) else None,
        "range": range_text if found else None,
        "ip_version": version if found else None,
        "range_start": range_key(start) if (found and start is not None) else None,
        "range_end": range_key(end) if (found and end is not None) else None,
    }


def is_refusal(text: str) -> bool:
    return bool(REFUSAL_PATTERNS.search(text or ""))


def referral_from_iana(text: str) -> str | None:
    for key, value in (pair for block in parse_blocks(text) for pair in block):
        if key in ("refer", "whois") and value:
            return value.strip().lower()
    return None


def arin_referral(text: str) -> str | None:
    match = re.search(r"^ReferralServer:\s*whois://([^\s/:]+)", text or "", re.IGNORECASE | re.MULTILINE)
    host = match.group(1).lower() if match else None
    return host if host in REGISTRIES and host != "whois.arin.net" else None


def query_for(server: str, ip: str) -> str:
    if server in RIPE_STYLE:
        return f"-r {ip}"
    if server == "whois.arin.net":
        return f"n {ip}"
    return ip


# --------------------------------------------------------------------------- #
# Network
# --------------------------------------------------------------------------- #


async def query_server(server: str, query: str) -> str:
    """Send one WHOIS query over TCP port 43 and return the answer."""

    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(server, PORT), timeout=CONNECT_TIMEOUT)
    except (OSError, asyncio.TimeoutError) as exc:
        raise WhoisError("unreachable", detail=f"{server}: {exc}") from exc
    try:
        writer.write(f"{query}\r\n".encode("ascii"))
        await writer.drain()
        chunks: list[bytes] = []
        total = 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + READ_TIMEOUT
        while total < MAX_ANSWER_BYTES:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            chunk = await asyncio.wait_for(reader.read(8192), timeout=remaining)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except (OSError, asyncio.TimeoutError) as exc:
        raise WhoisError("unreachable", detail=f"{server}: {exc}") from exc
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, asyncio.TimeoutError):  # pragma: no cover - best effort
            pass
    return b"".join(chunks)[:MAX_ANSWER_BYTES].decode("utf-8", errors="replace")


_lock: asyncio.Lock | None = None
_referrals: dict[str, str] = {}


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _send(server: str, query: str, *, ip: str | None, purpose: str, limits: Limits) -> str:
    """Query ``server`` within its daily limit and gap; record the attempt."""

    async with _get_lock():
        now = utcnow()
        usage = await repo.server_usage(server, now - WINDOW)
        if usage["refused_at"] and usage["refused_at"] >= now - BACKOFF:
            raise LimitReached("backoff", detail=server)
        allowance = limits.daily_limit if purpose != PURPOSE_BACKFILL else int(limits.daily_limit * BACKFILL_SHARE)
        if usage["used"] >= allowance:
            raise LimitReached("limit", detail=server)
        if usage["last_at"]:
            wait = MIN_GAP_SECONDS - (now - usage["last_at"]).total_seconds()
            if wait > 0:
                await _sleep(min(wait, MIN_GAP_SECONDS))
        try:
            text = await query_server(server, query)
        except WhoisError:
            await repo.record_query(server=server, ip=ip, purpose=purpose, outcome="error", now=utcnow())
            raise
        refused = is_refusal(text)
        await repo.record_query(server=server, ip=ip, purpose=purpose, outcome="refused" if refused else "ok",
                                now=utcnow())
    if refused:
        log_warning("WHOIS server refused a query; pausing lookups to it", server=server)
        raise LimitReached("refused", detail=server)
    return text


def _referral_key(ip: str) -> str:
    address = ipaddress.ip_address(ip)
    if address.version == 4:
        return f"4:{str(address).split('.')[0]}"
    return f"6:{ipaddress.IPv6Network(f'{address}/32', strict=False).network_address}"


async def registry_server(ip: str, *, limits: Limits) -> str:
    key = _referral_key(ip)
    if key in _referrals:
        return _referrals[key]
    text = await _send(IANA_SERVER, ip, ip=ip, purpose=PURPOSE_REFERRAL, limits=limits)
    server = referral_from_iana(text)
    if not server:
        raise WhoisError("no_registry", detail=ip)
    _referrals[key] = server
    return server


async def fetch(ip: str, *, purpose: str, limits: Limits) -> tuple[str, str]:
    """``(server, answer)`` from the registry that manages ``ip``."""

    server = await registry_server(ip, limits=limits)
    text = await _send(server, query_for(server, ip), ip=ip, purpose=purpose, limits=limits)
    if server == "whois.arin.net":
        referred = arin_referral(text)
        if referred:
            server = referred
            text = await _send(server, query_for(server, ip), ip=ip, purpose=purpose, limits=limits)
    return server, text


# --------------------------------------------------------------------------- #
# Lookups
# --------------------------------------------------------------------------- #


def _public_result(row: Mapping[str, Any], *, from_cache: bool, with_raw: bool = True) -> dict[str, Any]:
    looked_up = row.get("looked_up_at")
    result = {
        "ip": row.get("ip"),
        "status": row.get("status"),
        "from_cache": from_cache,
        "looked_up_at": looked_up.isoformat() if isinstance(looked_up, datetime) else looked_up,
        "registry": row.get("registry"),
        "server": row.get("server"),
        "source_ip": row.get("source_ip") if row.get("source_ip") != row.get("ip") else None,
        "summary": row.get("summary") or {},
    }
    if with_raw:
        result["raw_text"] = row.get("raw_text") or ""
    return result


def _is_fresh(row: Mapping[str, Any] | None, now: datetime, cache_days: int) -> bool:
    looked_up = (row or {}).get("looked_up_at")
    return bool(row and row.get("status") in ("found", "not_found") and isinstance(looked_up, datetime)
                and looked_up >= now - timedelta(days=cache_days))


async def saved(raw_ip: str) -> dict[str, Any] | None:
    """The saved result for one address (never queries a server)."""

    ip = normalise_ip(raw_ip)
    if not ip:
        raise ValueError("Enter a valid IP address.")
    row = await repo.get_result(ip)
    return _public_result(row, from_cache=True) if row else None


async def lookup(raw_ip: str, *, purpose: str = PURPOSE_MANUAL, refresh: bool = False) -> dict[str, Any]:
    """WHOIS for one address: saved when fresh, then a covering range, then a query."""

    ip = normalise_ip(raw_ip)
    if not ip:
        raise ValueError("Enter a valid IP address.")
    limits = current_limits()
    if not limits.enabled:
        raise WhoisError("disabled")
    if not is_public(ip):
        raise WhoisError("private")
    now = utcnow()
    address = ipaddress.ip_address(ip)
    if not refresh:
        cached = await repo.get_result(ip)
        if _is_fresh(cached, now, limits.cache_days):
            return _public_result(cached, from_cache=True)
        covering = await repo.find_covering(address.version, range_key(int(address)),
                                            now - timedelta(days=limits.cache_days))
        if covering:
            await repo.save_result(
                ip=ip, ip_version=address.version, status="found", range_start=covering["range_start"],
                range_end=covering["range_end"], registry=covering["registry"], server=covering["server"],
                summary=covering["summary"], raw_text=covering.get("raw_text"),
                source_ip=covering.get("source_ip") or covering["ip"], error=None, now=covering["looked_up_at"],
            )
            return _public_result({**covering, "ip": ip, "source_ip": covering.get("source_ip") or covering["ip"]},
                                  from_cache=True)

    server, text = await fetch(ip, purpose=purpose, limits=limits)
    summary = parse_whois(text, server=server, ip=ip)
    status = "found" if summary["found"] else "not_found"
    now = utcnow()
    await repo.save_result(
        ip=ip, ip_version=address.version, status=status, range_start=summary["range_start"],
        range_end=summary["range_end"], registry=summary["registry"], server=server, summary=summary,
        raw_text=text, source_ip=ip, error=None, now=now,
    )
    return _public_result({"ip": ip, "status": status, "registry": summary["registry"], "server": server,
                           "summary": summary, "raw_text": text, "source_ip": ip, "looked_up_at": now},
                          from_cache=False)


def row_fields(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    """The WHOIS cells the Fail2ban tables show for one address."""

    summary = (entry or {}).get("summary") or {}
    if not entry:
        return {"whois": None, "isp_label": "—", "network_label": "—", "country_label": "—", "country_code": None}
    if entry.get("status") != "found":
        return {"whois": summary, "isp_label": "No record", "network_label": "—", "country_label": "—",
                "country_code": None}
    code = summary.get("country")
    return {
        "whois": summary,
        "isp_label": summary.get("isp") or "—",
        "network_label": summary.get("network_label") or "—",
        "country_label": summary.get("country_name") or code or "—",
        "country_code": code,
    }


async def annotate(rows: Iterable[dict[str, Any]], *, key: str = "ip") -> bool:
    """Add saved WHOIS cells to each row; ``False`` if they couldn't be read."""

    rows = list(rows)
    try:
        saved_rows = await repo.get_results(normalise_ip(row.get(key)) or "" for row in rows)
        ok = True
    except Exception as exc:  # noqa: BLE001 - the page must render without it
        log_warning("Could not read WHOIS details for Fail2ban page", error=str(exc))
        saved_rows, ok = {}, False
    for row in rows:
        row.update(row_fields(saved_rows.get(normalise_ip(row.get(key)) or "")))
    return ok


# --------------------------------------------------------------------------- #
# Backfill
# --------------------------------------------------------------------------- #


def backfill_candidates(addresses: Iterable[str], saved_rows: Mapping[str, Mapping[str, Any]], *,
                        now: datetime, cache_days: int) -> list[str]:
    """Public addresses, in the order given, with no fresh saved result."""

    chosen: list[str] = []
    seen: set[str] = set()
    for value in addresses:
        ip = normalise_ip(value)
        if not ip or ip in seen or not is_public(ip):
            continue
        seen.add(ip)
        if not _is_fresh(saved_rows.get(ip), now, cache_days):
            chosen.append(ip)
    return chosen


async def run_backfill(addresses: Iterable[str], *, batch: int = BACKFILL_BATCH) -> dict[str, Any]:
    """Look up addresses without a fresh result, a few at a time. Safe to run often."""

    limits = current_limits()
    if not limits.enabled:
        return {"status": "skipped", "reason": "WHOIS lookups are switched off."}
    now = utcnow()
    addresses = list(addresses)
    saved_rows = await repo.get_results(normalise_ip(a) or "" for a in addresses)
    pending = backfill_candidates(addresses, saved_rows, now=now, cache_days=limits.cache_days)
    queried = reused = failed = 0
    paused: set[str] = set()
    for ip in pending:
        if queried >= batch:
            break
        try:
            result = await lookup(ip, purpose=PURPOSE_BACKFILL)
        except LimitReached as exc:
            paused.add(str(exc.detail or exc.reason))
            if exc.detail == IANA_SERVER:
                break
            continue
        except WhoisError as exc:
            failed += 1
            log_warning("WHOIS backfill lookup failed", ip=ip, reason=exc.reason, detail=exc.detail)
            continue
        if result["from_cache"]:
            reused += 1
            continue
        queried += 1
        await _sleep(BACKFILL_PAUSE_SECONDS)
    await repo.prune_queries(now - timedelta(days=LEDGER_DAYS))
    return {"status": "ok", "pending": len(pending), "queried": queried, "reused": reused, "failed": failed,
            "paused": sorted(paused)}


async def _recent_addresses() -> list[str]:
    from app.core.config import get_settings

    from . import service

    settings = get_settings()
    overview = await asyncio.to_thread(
        service.build_overview, settings.fail2ban_log_path, getattr(settings, "fail2ban_status_path", None)
    )
    addresses = [row["ip"] for row in overview["connections"]]
    addresses += [row["ip"] for row in overview["bans"]]
    return addresses


async def backfill_job() -> None:
    from app.services.singleton_jobs import singleton_run

    @singleton_run("fail2ban_whois_backfill", ttl_seconds=JOB_INTERVAL_SECONDS)
    async def _run_once() -> None:
        result = await run_backfill(await _recent_addresses())
        if result.get("queried") or result.get("failed") or result.get("paused"):
            log_info("Fail2ban WHOIS backfill ran", **{k: v for k, v in result.items() if k != "status"})

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Fail2ban WHOIS backfill failed", error=str(exc))
        await asyncio.sleep(JOB_INTERVAL_SECONDS)
