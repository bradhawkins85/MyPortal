"""Checks the email security of each company email domain.

Gathers what is published (public DNS over HTTPS, the MTA-STS policy file) and
what MyPortal already knows (Microsoft 365 DKIM settings, DMARC reports and the
DMARC mailbox), then stores the results worked out by
:mod:`app.services.email_security_rules`.

Public DNS over HTTPS is used, not the server's own resolver, so an internal
view of a domain never changes the answer.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.rcode
import dns.rdatatype
import httpx

from app.core.logging import log_info, log_warning
from app.repositories import companies as companies_repo
from app.repositories import email_security as repo
from app.services import dmarc as dmarc_service
from app.services import email_security_advice as advice
from app.services import email_security_alerts as alerts
from app.services import email_security_rules as rules
from app.services import website_monitoring
from app.services.email_security_rules import ABSENT, LOOKUP_ERROR, Answer, PolicyFetch

DOH_URLS = ("https://dns.google/dns-query", "https://cloudflare-dns.com/dns-query")
DOH_HEADERS = {"Accept": "application/dns-message", "Content-Type": "application/dns-message"}
DNS_TIMEOUT = 8.0
MAX_CONCURRENT_LOOKUPS = 12
MAX_CONCURRENT_DOMAINS = 4
MAX_REPORTED_SELECTORS = 10
MAX_MX_HOSTS = 20
POLICY_TIMEOUT = 15.0
MAX_POLICY_BYTES = 64 * 1024
REGISTRATION_TIMEOUT = 20.0
REGISTRATION_SPACING = 1.0

CHECK_INTERVAL = timedelta(hours=24)
JOB_INTERVAL_SECONDS = 60 * 60
JOB_STARTUP_DELAY_SECONDS = 5 * 60
REPORT_WINDOW = timedelta(days=60)

_SELECTOR = re.compile(r"[a-z0-9_](?:[a-z0-9._-]{0,61}[a-z0-9_])?$")
# Kept so background checks aren't garbage-collected before they finish.
_background: dict[int, asyncio.Task[Any]] = {}


@dataclass
class CompanyContext:
    """What MyPortal already knows about a company, read once per run."""

    addresses: list[str] = field(default_factory=list)
    selectors: dict[str, list[str]] = field(default_factory=dict)
    microsoft: dict[str, dict[str, Any]] | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


# --------------------------------------------------------------------------- #
# DNS
# --------------------------------------------------------------------------- #


def _value(rdata: Any) -> str:
    if rdata.rdtype == dns.rdatatype.TXT:
        # Long values are split into several strings that belong together.
        return b"".join(rdata.strings).decode("utf-8", "replace")
    return rdata.to_text()


def _parse_answer(response: dns.message.Message, record_type: str) -> Answer:
    code = response.rcode()
    secure = bool(response.flags & dns.flags.AD)
    if code == dns.rcode.NXDOMAIN:
        return Answer("absent", secure=secure)
    if code != dns.rcode.NOERROR:
        return LOOKUP_ERROR
    wanted = dns.rdatatype.from_text(record_type)
    values: list[str] = []
    alias: str | None = None
    for rrset in response.answer:
        if rrset.rdtype == wanted:
            values.extend(_value(rdata) for rdata in rrset)
        elif rrset.rdtype == dns.rdatatype.CNAME and alias is None:
            alias = rrset[0].target.to_text().rstrip(".").lower()
    if not values:
        return Answer("absent", alias=alias, secure=secure)
    return Answer("found", tuple(dict.fromkeys(values)), alias, secure)


class Resolver:
    """Public DNS lookups for one run, each name looked up once."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._limit = asyncio.Semaphore(MAX_CONCURRENT_LOOKUPS)
        self._cache: dict[tuple[str, str], asyncio.Future[Answer]] = {}

    async def lookup(self, name: str, record_type: str = "TXT") -> Answer:
        key = (name.rstrip(".").lower(), record_type)
        if key not in self._cache:
            self._cache[key] = asyncio.ensure_future(self._query(*key))
        return await self._cache[key]

    async def signatures_broken(self, name: str) -> bool:
        """Whether ``name`` only resolves when DNSSEC validation is off."""
        if not (await self.lookup(name, "SOA")).failed:
            return False
        if (await self._query(name, "SOA", validate=False)).failed:
            return False
        # DNS is reachable, so a second failure isn't a passing fault.
        return (await self._query(name, "SOA")).failed

    async def _query(self, name: str, record_type: str, *, validate: bool = True) -> Answer:
        try:
            query = dns.message.make_query(name, record_type, want_dnssec=True)
        except (dns.exception.DNSException, UnicodeError):
            return ABSENT  # Not a name that DNS can hold.
        query.id = 0
        query.flags |= dns.flags.AD if validate else dns.flags.CD
        body = query.to_wire()
        for url in DOH_URLS:
            try:
                async with self._limit:
                    response = await self._client.post(url, content=body, headers=DOH_HEADERS)
                response.raise_for_status()
                answer = _parse_answer(dns.message.from_wire(response.content), record_type)
            except (httpx.HTTPError, dns.exception.DNSException, ValueError):
                continue
            if not answer.failed:
                return answer
        return LOOKUP_ERROR


# --------------------------------------------------------------------------- #
# MTA-STS policy file
# --------------------------------------------------------------------------- #


def _certificate_problem(exc: BaseException) -> bool:
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


async def _download(url: str, host: str) -> PolicyFetch:
    """Read ``url`` (which names an IP address) as ``host``, without redirects."""
    async with httpx.AsyncClient(timeout=POLICY_TIMEOUT, follow_redirects=False) as client:
        async with client.stream(
            "GET", url, headers={"Host": host, "User-Agent": "MyPortal-Monitor/1"},
            extensions={"sni_hostname": host},
        ) as response:
            if response.is_redirect:
                return PolicyFetch("invalid", problem="The address redirects, and senders don't follow redirects.")
            if response.status_code != 200:
                return PolicyFetch("missing", problem=f"The web server answered with HTTP {response.status_code}.")
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_POLICY_BYTES:
                    return PolicyFetch("invalid", problem="The file is larger than 64 KB.")
            return PolicyFetch("ok", text=body.decode("utf-8", "replace"))


async def fetch_policy(domain: str, answers: Iterable[Answer]) -> PolicyFetch:
    """Download the policy file from one of the ``mta-sts`` host's addresses.

    The connection goes to an address checked here, so DNS can't be used to
    reach something on the server's own network.
    """
    host = f"mta-sts.{domain}"
    answers = list(answers)
    addresses = [value for answer in answers for value in answer.values]
    if not addresses:
        if any(answer.failed for answer in answers):
            return PolicyFetch("error", problem=rules.TRY_AGAIN)
        return PolicyFetch("missing", problem=f"{host} doesn't exist in DNS.")
    if any(not ipaddress.ip_address(address).is_global for address in addresses):
        return PolicyFetch("invalid", problem=f"{host} points to a private address that senders can't reach.")
    for address in addresses[:3]:
        authority = f"[{address}]" if ":" in address else address
        try:
            return await asyncio.wait_for(
                _download(f"https://{authority}/.well-known/mta-sts.txt", host), POLICY_TIMEOUT
            )
        except (httpx.HTTPError, OSError, asyncio.TimeoutError) as exc:
            if _certificate_problem(exc):
                return PolicyFetch("invalid", problem=f"The web server doesn't have a trusted certificate for {host}.")
    return PolicyFetch("error", problem=f"{host} didn't respond. Check again later.")


# --------------------------------------------------------------------------- #
# Domain registration
# --------------------------------------------------------------------------- #


class Registry:
    """Registration lookups for one run, one at a time and spaced out.

    They all go through one public service, which refuses callers in a hurry.
    """

    def __init__(self) -> None:
        self._turn = asyncio.Lock()
        self._next = 0.0
        self._cache: dict[str, dict[str, Any] | None] = {}

    async def lookup(self, domain: str) -> dict[str, Any] | None:
        """The registry's record of ``domain``, or ``None`` if it can't be read."""
        async with self._turn:
            if domain not in self._cache:
                await asyncio.sleep(max(0.0, self._next - asyncio.get_running_loop().time()))
                self._cache[domain] = await self._fetch(domain)
                self._next = asyncio.get_running_loop().time() + REGISTRATION_SPACING
            return self._cache[domain]

    async def _fetch(self, domain: str) -> dict[str, Any] | None:
        try:
            return await asyncio.wait_for(website_monitoring.lookup_domain_expiry(domain), REGISTRATION_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - registries answer in many broken ways
            log_info("Email security: domain registration unavailable", domain=domain, error=str(exc))
            return None


# --------------------------------------------------------------------------- #
# What MyPortal already knows
# --------------------------------------------------------------------------- #


async def _microsoft_dkim(company_id: int) -> dict[str, dict[str, Any]] | None:
    """DKIM settings by domain from Microsoft 365, or ``None`` if not available."""
    from app.services import m365

    if not await m365.get_credentials(company_id):
        return None
    token, tenant_id = await m365.acquire_exchange_session(company_id)
    data = await m365._exo_invoke_command(token, tenant_id, "Get-DkimSigningConfig")
    settings: dict[str, dict[str, Any]] = {}
    for row in data.get("value") or []:
        if not isinstance(row, dict):
            continue
        domain = str(row.get("Domain") or row.get("Identity") or "").strip().lower()
        cnames = {
            f"selector{number}": str(row.get(f"Selector{number}CNAME") or "").strip().rstrip(".").lower()
            for number in (1, 2)
        }
        settings[domain] = {
            "enabled": row.get("Enabled") is True,
            "cnames": {selector: target for selector, target in cnames.items() if target},
        }
    return settings


async def _load_context(company_id: int) -> CompanyContext:
    """Each source is optional: a failure only means fewer hints."""
    context = CompanyContext()
    try:
        context.addresses = [
            address for address in await dmarc_service.company_reporting_addresses(company_id)
            if re.fullmatch(r"[^@\s,;!]+@[^@\s,;!]+", address)
        ]
    except Exception as exc:  # noqa: BLE001
        log_warning("Email security: DMARC mailbox unavailable", company_id=company_id, error=str(exc))
    try:
        context.selectors = await repo.reported_dkim_selectors(company_id, _utcnow() - REPORT_WINDOW)
    except Exception as exc:  # noqa: BLE001
        log_warning("Email security: DMARC reports unavailable", company_id=company_id, error=str(exc))
    try:
        context.microsoft = await _microsoft_dkim(company_id)
    except Exception as exc:  # noqa: BLE001
        log_warning("Email security: Microsoft 365 DKIM settings unavailable", company_id=company_id, error=str(exc))
    return context


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


def _selectors(domain: str, context: CompanyContext) -> list[str]:
    reported = [name for name in context.selectors.get(domain, []) if _SELECTOR.match(name)]
    return list(dict.fromkeys([*reported[:MAX_REPORTED_SELECTORS], *rules.COMMON_SELECTORS]))


async def check_domain(
    domain: str, context: CompanyContext, resolver: Resolver, registry: Registry
) -> dict[str, Any]:
    """Run every check for ``domain`` and return the result to store."""
    domain = domain.strip().rstrip(".").lower()
    organisation = rules.organisational_domain(domain)
    is_subdomain = organisation != domain
    selectors = _selectors(domain, context)
    report_hosts = rules.report_authorisation_domains(domain, context.addresses)

    (
        mx, root, dmarc, inherited, sts, tls, web_a, web_aaaa, bimi, inherited_bimi, wildcard_key,
        ds, dnskey, probe, broken, registration,
    ) = await asyncio.gather(
        resolver.lookup(domain, "MX"),
        resolver.lookup(domain),
        resolver.lookup(f"_dmarc.{domain}"),
        resolver.lookup(f"_dmarc.{organisation}"),
        resolver.lookup(f"_mta-sts.{domain}"),
        resolver.lookup(f"_smtp._tls.{domain}"),
        resolver.lookup(f"mta-sts.{domain}", "A"),
        resolver.lookup(f"mta-sts.{domain}", "AAAA"),
        resolver.lookup(f"default._bimi.{domain}"),
        resolver.lookup(f"default._bimi.{organisation}"),
        resolver.lookup(f"*._domainkey.{domain}"),
        resolver.lookup(organisation, "DS"),
        resolver.lookup(organisation, "DNSKEY"),
        resolver.lookup(domain, "SOA"),
        resolver.signatures_broken(domain),
        registry.lookup(organisation),
    )
    hosts = rules.mx_hosts(mx)
    provider = rules.mail_provider(hosts)

    keys, authorisations, host_addresses, tlsa, policy = await asyncio.gather(
        asyncio.gather(*(resolver.lookup(f"{name}._domainkey.{domain}") for name in selectors)),
        asyncio.gather(*(
            resolver.lookup(rules.report_authorisation_name(domain, host)) for host in report_hosts
        )),
        asyncio.gather(*(_host_address(resolver, host) for host in hosts[:MAX_MX_HOSTS])),
        asyncio.gather(*(resolver.lookup(advice.tlsa_name(host), "TLSA") for host in hosts[:MAX_MX_HOSTS])),
        fetch_policy(domain, (web_a, web_aaaa)) if hosts else _no_policy(),
    )

    microsoft = None
    if context.microsoft is not None:
        microsoft = context.microsoft.get(domain, {"enabled": False, "cnames": {}})
    sts_check, policy_file = rules.check_mta_sts(
        domain, sts, policy, hosts=hosts, mx_known=not mx.failed,
        web_host_found=bool(web_a.values or web_aaaa.values),
    )
    sends_mail = not rules.sends_no_mail(root)
    dmarc_check = rules.check_dmarc(
        domain, dmarc, inherited if is_subdomain else None,
        addresses=context.addresses, authorisations=dict(zip(report_hosts, authorisations)), sends_mail=sends_mail,
    )
    checks = [
        rules.check_mx(domain, mx, _pad_hosts(hosts, host_addresses)),
        await rules.check_spf(domain, root, resolver.lookup, provider=provider, receives_mail=bool(hosts)),
        rules.check_dkim(
            domain, dict(zip(selectors, keys)), provider=provider, microsoft=microsoft,
            sends_mail=sends_mail,
        ),
        dmarc_check,
        sts_check,
        rules.check_tls_rpt(
            domain, tls, addresses=context.addresses, receives_mail=bool(hosts), mx_known=not mx.failed,
        ),
        advice.check_dnssec(domain, ds, dnskey, probe, broken=broken),
        advice.check_dane(domain, mx, _pad_hosts(hosts, tlsa), provider=provider),
        advice.check_expiry(domain, registration, _utcnow()),
        advice.check_bimi(
            domain, bimi, inherited_bimi if is_subdomain else None,
            dmarc_status=dmarc_check["status"], sends_mail=sends_mail,
        ),
    ]
    return {
        "status": rules.overall(checks),
        "checks": checks,
        "policy": policy_file,
        "lockdown": advice.lockdown(
            domain, mx, root, dmarc, inherited if is_subdomain else None, wildcard_key, addresses=context.addresses,
        ),
    }


async def _no_policy() -> PolicyFetch:
    return PolicyFetch("missing")


async def _host_address(resolver: Resolver, host: str) -> Answer:
    ipv4 = await resolver.lookup(host, "A")
    if ipv4.values:
        return ipv4
    ipv6 = await resolver.lookup(host, "AAAA")
    return ipv6 if ipv6.values or ipv6.failed else ipv4


def _pad_hosts(hosts: list[str], answers: Iterable[Answer]) -> dict[str, Answer]:
    """Hosts past the limit weren't looked up, so they don't count as missing."""
    known = dict(zip(hosts, answers))
    return {host: known.get(host, LOOKUP_ERROR) for host in hosts}


def _failed_result() -> dict[str, Any]:
    return {
        "status": rules.UNKNOWN,
        "checks": [
            {
                "key": key, "name": name, "status": rules.UNKNOWN,
                "label": rules.STATUS_LABELS[rules.UNKNOWN],
                "summary": "The check didn't finish. Check again later.",
                "details": [], "found": [], "records": [],
            }
            for key, name in rules.CHECK_NAMES.items()
        ],
        "policy": None,
    }


async def check_company(
    company_id: int, domains: Iterable[str] | None = None, *, registry: Registry | None = None
) -> int:
    """Check and store ``domains``, or all of the company's email domains."""
    names = list(domains) if domains is not None else await companies_repo.get_email_domains_for_company(company_id)
    if not names:
        return 0
    context = await _load_context(company_id)
    previous = await _previous_results(company_id)
    drops: dict[str, list[dict[str, Any]]] = {}
    registry = registry or Registry()
    limit = asyncio.Semaphore(MAX_CONCURRENT_DOMAINS)

    async with httpx.AsyncClient(timeout=DNS_TIMEOUT) as client:
        resolver = Resolver(client)

        async def run(domain: str) -> None:
            async with limit:
                try:
                    result = await check_domain(domain, context, resolver, registry)
                except Exception as exc:  # noqa: BLE001 - one domain must not stop the others
                    log_warning("Email domain check failed", company_id=company_id, domain=domain, error=str(exc))
                    result = _failed_result()
                status = result.pop("status")
                result["known"], dropped = alerts.compare(previous.get(domain.lower()), result["checks"])
                if dropped:
                    drops[domain] = dropped
                await repo.save_result(company_id, domain, status=status, result=result, checked_at=_utcnow())

        await asyncio.gather(*(run(domain) for domain in names))
    for domain, dropped in drops.items():
        await alerts.report_drops(company_id, domain, dropped)
    return len(names)


async def _previous_results(company_id: int) -> dict[str, dict[str, Any]]:
    try:
        return {row["domain"].lower(): row["result"] or {} for row in await repo.list_domains(company_id)}
    except Exception as exc:  # noqa: BLE001 - only alerts depend on it
        log_warning("Email security: previous results unavailable", company_id=company_id, error=str(exc))
        return {}


def start_company_check(company_id: int) -> bool:
    """Check all of a company's domains in the background.

    Returns ``False`` when a check is already running here.
    """
    if company_id in _background:
        return False

    async def run() -> None:
        try:
            await check_company(company_id)
        except Exception as exc:  # noqa: BLE001
            log_warning("Email domain checks failed", company_id=company_id, error=str(exc))
        finally:
            _background.pop(company_id, None)

    _background[company_id] = asyncio.create_task(run(), name=f"email_security_{company_id}")
    return True


async def run_due_checks() -> int:
    """Check every domain not checked in the last day."""
    await repo.prune_removed_domains()
    due: dict[int, list[str]] = {}
    for row in await repo.due_domains(_utcnow() - CHECK_INTERVAL):
        due.setdefault(int(row["company_id"]), []).append(str(row["domain"]))
    checked = 0
    registry = Registry()
    for company_id, domains in due.items():
        try:
            checked += await check_company(company_id, domains, registry=registry)
        except Exception as exc:  # noqa: BLE001 - one company must not stop the others
            log_warning("Email domain checks failed", company_id=company_id, error=str(exc))
    return checked


async def schedule_job() -> None:
    from app.services import email_lookalikes as lookalikes
    from app.services.singleton_jobs import singleton_run

    @singleton_run("email_security_checks", ttl_seconds=JOB_INTERVAL_SECONDS)
    async def _run_once() -> None:
        checked = await run_due_checks()
        if checked:
            log_info("Email domains checked", domains=checked)
        scanned = await lookalikes.run_due_scans()
        if scanned:
            log_info("Lookalike domains scanned", domains=scanned)

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            log_warning("Email domain check schedule failed", error=str(exc))
        await asyncio.sleep(JOB_INTERVAL_SECONDS)
