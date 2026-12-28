"""Find registered domains that look like a company's own.

Criminals register near copies of a domain to send convincing fake invoices.
A weekly scan tries common misspellings and other endings of each company's
email domains and keeps the ones someone has registered, unless the company has
turned it off.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import timedelta

import httpx

from app.core.logging import log_warning
from app.repositories import email_security as repo
from app.services import email_security_alerts as alerts
from app.services import email_security_rules as rules
from app.services.email_security import DNS_TIMEOUT, Resolver, _utcnow

SCAN_INTERVAL = timedelta(days=7)
MAX_CANDIDATES = 300
# Shorter names have too many honest neighbours for misspellings to mean much.
MIN_NAME_LENGTH = 4
ENDINGS = (
    "com", "com.au", "net", "net.au", "org", "org.au", "au", "co", "io", "biz", "info",
    "co.nz", "nz", "co.uk", "uk", "us", "app", "online", "site", "shop", "store", "xyz", "cc",
)
# Characters and pairs that are easily mistaken for each other.
LOOKS_LIKE = {
    "a": ("e", "4"), "b": ("d",), "c": ("e",), "cl": ("d",), "d": ("b", "cl"), "e": ("c", "3", "a"), "g": ("q", "9"),
    "i": ("1", "l", "j"), "l": ("1", "i"), "m": ("rn", "n", "nn"), "n": ("m",), "nn": ("m",), "o": ("0",), "q": ("g",),
    "rn": ("m",), "s": ("5", "z"), "t": ("7",), "u": ("v",), "v": ("u",), "vv": ("w",), "w": ("vv",), "z": ("s", "2"),
    "0": ("o",), "1": ("l", "i"), "3": ("e",), "5": ("s",),
}


def candidates(domain: str) -> list[str]:
    """Names that could pass for ``domain`` (a registrable domain), likeliest first."""
    name, _, ending = domain.lower().partition(".")
    if not name or not ending:
        return []
    names = [f"{name}.{other}" for other in ENDINGS]
    if len(name) >= MIN_NAME_LENGTH:
        variants: list[str] = []
        for original, copies in LOOKS_LIKE.items():
            start = name.find(original)
            while start != -1:
                variants += [name[:start] + copy + name[start + len(original):] for copy in copies]
                start = name.find(original, start + 1)
        positions = range(len(name))
        variants += [name[:i] + name[i + 1] + name[i] + name[i + 2:] for i in positions[:-1]]  # swapped
        variants += [name[:i] + name[i + 1:] for i in positions]  # left out
        variants += [name[:i] + name[i] + name[i:] for i in positions]  # doubled
        variants += [name.replace("-", "")] if "-" in name else [f"{name[:i]}-{name[i:]}" for i in positions[1:]]
        names += [
            f"{variant}.{ending}" for variant in variants
            if not variant.startswith("-") and not variant.endswith("-") and "--" not in variant and len(variant) <= 63
        ]
    return [item for item in dict.fromkeys(names) if item != domain.lower()][:MAX_CANDIDATES]


async def _look_up(names: Iterable[str], resolver: Resolver) -> tuple[dict[str, bool], set[str]]:
    """Return the registered names (to whether they receive email) and the failed ones."""
    registered: dict[str, bool] = {}
    failed: set[str] = set()

    async def check(name: str) -> None:
        servers = await resolver.lookup(name, "NS")
        mail = await resolver.lookup(name, "MX") if servers.values else servers
        if servers.failed or mail.failed:
            failed.add(name)
        elif servers.values:
            registered[name] = bool(rules.mx_hosts(mail))

    await asyncio.gather(*(check(name) for name in names))
    return registered, failed


async def scan_domain(company_id: int, domain: str, own: set[str], resolver: Resolver) -> None:
    """Scan one registrable domain and say when a new lookalike appears."""
    names = [name for name in candidates(domain) if name not in own]
    registered, failed = await _look_up(names, resolver)
    if len(failed) * 2 > len(names):
        log_warning("Lookalike scan didn't finish", company_id=company_id, domain=domain, failed=len(failed))
        return  # Tried again on the next pass.
    known = {row["lookalike"]: row for row in await repo.list_lookalikes(company_id, domain)}
    first_scan = not await repo.was_scanned(company_id, domain)
    now = _utcnow()
    news = []
    for name, receives_mail in sorted(registered.items()):
        row = known.get(name)
        if row is None:
            await repo.add_lookalike(company_id, domain, name, receives_mail=receives_mail, now=now)
        elif bool(row["receives_mail"]) != receives_mail:
            await repo.set_lookalike_mail(int(row["id"]), receives_mail)
        if receives_mail and not (row and (row["receives_mail"] or row["ignored"])):
            news.append(name)
    for name, row in known.items():
        if name not in registered and name not in failed:
            await repo.delete_lookalike(int(row["id"]))
    await repo.record_scan(company_id, domain, now)
    if news and not first_scan:
        await _report(company_id, domain, news)


async def _report(company_id: int, domain: str, names: list[str]) -> None:
    company = await alerts.company_name(company_id)
    shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    await alerts.notify(
        alerts.LOOKALIKE_FOUND,
        f"New lookalike of {domain} ({company}) that can receive email: {shown}. "
        "It could be used for fake invoices, so check who owns it.",
        {"company_id": company_id, "domain": domain, "url": "/email-security/lookalikes"},
    )


async def run_due_scans() -> int:
    """Scan every watched domain not scanned in the last week."""
    await repo.prune_lookalikes(rules.organisational_domain)
    scanned = 0
    async with httpx.AsyncClient(timeout=DNS_TIMEOUT) as client:
        for company_id, domains in (await repo.watched_domains()).items():
            own = {rules.organisational_domain(domain) for domain in domains}
            recent = await repo.recent_scans(company_id, _utcnow() - SCAN_INTERVAL)
            for domain in sorted(own - recent):
                try:
                    await scan_domain(company_id, domain, own, Resolver(client))
                    scanned += 1
                except Exception as exc:  # noqa: BLE001 - one domain must not stop the others
                    log_warning("Lookalike scan failed", company_id=company_id, domain=domain, error=str(exc))
    return scanned
