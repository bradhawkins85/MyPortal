"""Finds an icon on a company's own website when nobody has uploaded one.

Only the company's own domains are asked, never a logo lookup service, so the
client list stays private. Requests use the outbound URL guard (public
addresses only, checked on every redirect) with size and time limits, and
images are re-encoded like uploads.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from app.core.logging import log_info, log_warning
from app.repositories import companies as company_repo
from app.repositories import company_logos as logos_repo
from app.services import company_logo_files, company_logos
from app.services.background import queue_background_task
from app.services.company_domains import EmailDomainError, normalise_email_domains
from app.services.outbound_url_guard import redirect_guard_hooks

MESSAGES = {
    "found": "Icon found and saved.",
    "none": "No suitable icon was found on this company's website. Upload one instead.",
    "no_domains": "There is no website to search. Add the company's own email domain first; "
    "personal providers such as Gmail are not searched.",
    "skipped": "This company already has an uploaded icon. Remove it first to look for another.",
}

_RETRY_AFTER = timedelta(days=30)
_SEARCH_SECONDS = 30
_REQUEST_SECONDS = 8
_MAX_REDIRECTS = 5
_MAX_DOMAINS = 5
_MAX_IMAGES_PER_SITE = 6
_MAX_PAGE_BYTES = 1024 * 1024
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_MIN_EDGE = 48
# An icon this large is sharp everywhere; stop looking for a better one.
_GOOD_EDGE = 128
_CONCURRENT_SEARCHES = 4
_USER_AGENT = "Mozilla/5.0 (compatible; MyPortal-IconFinder/1.0)"

# Personal email services, by first label (they exist under many countries) or
# whole domain. Their websites show the provider's logo, not the client's.
_PROVIDER_LABELS = frozenset(
    "gmail googlemail hotmail outlook live msn yahoo ymail rocketmail icloud gmx bigpond optusnet yandex".split()
)
_PROVIDER_DOMAINS = frozenset(
    "me.com mac.com aol.com proton.me protonmail.com pm.me mail.com zoho.com zohomail.com fastmail.com "
    "fastmail.com.au hey.com tutanota.com qq.com 163.com 126.com onmicrosoft.com telstra.com iinet.net.au "
    "westnet.com.au tpg.com.au internode.on.net dodo.com.au adam.com.au ozemail.com.au aapt.net.au "
    "exemail.com.au netspace.net.au aussiebroadband.com.au xtra.co.nz btinternet.com sky.com talktalk.net "
    "virginmedia.com comcast.net verizon.net att.net sbcglobal.net bellsouth.net cox.net charter.net "
    "earthlink.net shaw.ca rogers.com".split()
)
# Websites a client's domain may redirect to that carry someone else's logo.
_SHARED_SITES = frozenset(
    "facebook.com instagram.com linkedin.com twitter.com x.com youtube.com tiktok.com linktr.ee google.com "
    "microsoft.com office.com godaddy.com wix.com wordpress.com squarespace.com weebly.com crazydomains.com.au "
    "ventraip.com.au sedo.com dan.com afternic.com hugedomains.com parkingcrew.net".split()
)
# Default icons of website builders.
_DEFAULT_ICONS = ("/wp-includes/images/w-logo-", "wp.com/i/", "pfavico", "default-favicon")


def _in(host: str, domains: frozenset[str]) -> bool:
    parts = host.lower().rstrip(".").split(".")
    return any(".".join(parts[index:]) in domains for index in range(len(parts)))


def _is_provider(domain: str) -> bool:
    return domain.split(".")[0] in _PROVIDER_LABELS or _in(domain, _PROVIDER_DOMAINS)


def searchable_domains(domains: Iterable[str]) -> list[str]:
    """The valid domains that belong to the company itself."""
    usable: list[str] = []
    for domain in domains:
        try:
            normalised = normalise_email_domains([domain])
        except EmailDomainError:
            continue
        usable += [item for item in normalised if item not in usable and not _is_provider(item)]
    return usable[:_MAX_DOMAINS]


async def _domains_for(company: Mapping[str, Any]) -> list[str]:
    domains = searchable_domains(company.get("email_domains") or [])
    if domains:
        return domains
    # A newly onboarded client has no email domains yet. Billing contacts are
    # left out because they can work for someone else, such as an accountant.
    emails = await logos_repo.list_site_contact_emails(int(company["id"]))
    return searchable_domains(email.rpartition("@")[2] for email in emails)


class _IconLinks(HTMLParser):
    """Collects ``(is_phone_icon, declared_edge, href)`` from a page's links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base = ""
        self.icons: list[tuple[bool, int, str]] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        values = {str(key).lower(): str(value or "").strip() for key, value in attrs}
        href = values.get("href", "")
        if tag == "base" and href and not self.base:
            self.base = href
        if tag != "link" or not href:
            return
        rel = values.get("rel", "").lower().split()
        phone = any(item.startswith("apple-touch-icon") for item in rel)
        if not phone and "icon" not in rel:
            return
        edges = [
            int(edge)
            for size in values.get("sizes", "").lower().split()
            if (edge := size.partition("x")[0]).isascii() and edge.isdigit() and len(edge) <= 5
        ]
        self.icons.append((phone, max(edges, default=180 if phone else 0), href))


def icon_urls(markup: str, page_url: str) -> list[str]:
    """Icon addresses to try, best first: phone icons, then favicons."""
    parser = _IconLinks()
    parser.feed(markup)
    base = urljoin(page_url, parser.base)
    declared = [href for _phone, _edge, href in sorted(parser.icons, key=lambda icon: icon[:2], reverse=True)]
    urls: list[str] = []
    for url in [
        *(urljoin(base, href) for href in declared),
        urljoin(page_url, "/apple-touch-icon.png"),
        urljoin(page_url, "/favicon.ico"),
    ]:
        parsed = urlparse(url)
        if parsed.scheme in {"http", "https"} and not parsed.path.lower().endswith(".svg") and url not in urls:
            urls.append(url)
    # Always leave room for the two standard addresses.
    return urls if len(urls) <= _MAX_IMAGES_PER_SITE else urls[: _MAX_IMAGES_PER_SITE - 2] + urls[-2:]


async def _get(
    client: httpx.AsyncClient, url: str, max_bytes: int, *, cut: bool = False
) -> tuple[int, str, bytes, str] | None:
    """``(status, final_url, body, encoding)``, or ``None`` when unreachable, refused or too large.

    With ``cut``, a body that is too large is cut off instead of refused.
    """
    try:
        async with client.stream("GET", url) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    if not cut:
                        return None
                    break
            return response.status_code, str(response.url), bytes(body[:max_bytes]), response.encoding or "utf-8"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
        return None


async def _best_icon(client: httpx.AsyncClient, urls: Sequence[str]) -> bytes | None:
    best: bytes | None = None
    best_edge = _MIN_EDGE - 1
    for url in urls:
        response = await _get(client, url, _MAX_IMAGE_BYTES)
        if response is None or response[0] != 200:
            continue
        if any(hint in address.lower() for hint in _DEFAULT_ICONS for address in (url, response[1])):
            continue
        edge = await asyncio.to_thread(company_logo_files.website_icon_edge, response[2])
        if edge and edge > best_edge:
            best, best_edge = response[2], edge
            if edge >= _GOOD_EDGE:
                break
    return best


async def _search(domains: Sequence[str]) -> tuple[bytes, str] | None:
    """The best icon and the website it is from, for the first domain that has one."""
    # Not recorded in the Webhook Monitor: most guessed addresses fail, as expected.
    async with httpx.AsyncClient(
        timeout=_REQUEST_SECONDS,
        follow_redirects=True,
        max_redirects=_MAX_REDIRECTS,
        headers={"User-Agent": _USER_AGENT},
        event_hooks=redirect_guard_hooks(allow_private=False),
    ) as client:
        seen: set[str] = set()
        for domain in domains:
            for url in (f"https://{domain}/", f"https://www.{domain}/", f"http://{domain}/"):
                page = await _get(client, url, _MAX_PAGE_BYTES, cut=True)
                if page is None:
                    continue
                page_status, final_url, body, encoding = page
                host = (urlparse(final_url).hostname or "").lower()
                if not host or host in seen:
                    continue
                seen.add(host)
                if _in(host, _SHARED_SITES) or _is_provider(host.removeprefix("www.")):
                    continue
                markup = body.decode(encoding, errors="replace") if page_status == 200 else ""
                icon = await _best_icon(client, icon_urls(markup, final_url))
                if icon:
                    return icon, host
    return None


async def find_icon(company_id: int, *, force: bool = False) -> str:
    """Look for the company's icon; returns a key of :data:`MESSAGES`.

    ``force`` is for someone asking for it: it also replaces an icon found
    earlier, and searches even if the icon was removed or not found recently.
    """
    company = await company_repo.get_company_by_id(company_id)
    if not company or (not force and (company.get("archived") or company.get("pending_approval"))):
        return "skipped"
    icon = await logos_repo.get(company_id, "icon")
    if icon and not (force and icon.get("source_host")):
        return "skipped"
    domains = await _domains_for(company)
    if not domains:
        return "no_domains"
    domains_hash = hashlib.sha256("\n".join(sorted(domains)).encode()).hexdigest()
    if not force:
        since = datetime.now(timezone.utc).replace(tzinfo=None) - _RETRY_AFTER
        if await _was_removed(company_id) or await logos_repo.icon_search_is_current(company_id, domains_hash, since):
            return "skipped"
    try:
        found = await asyncio.wait_for(_search(domains), _SEARCH_SECONDS)
    except TimeoutError:
        found = None
    await logos_repo.record_icon_search(company_id, domains_hash)
    if not found:
        return "none"
    if not force and await _was_removed(company_id):
        return "skipped"
    data, host = found
    if not await company_logos.save_found_icon(
        company_id, data, host[:255], replacing=icon["storage_name"] if icon else None
    ):
        return "skipped"
    log_info("Company icon found on its website", company_id=company_id, website=host)
    return "found"


async def _was_removed(company_id: int) -> bool:
    return bool((await logos_repo.get_icon_search(company_id) or {}).get("removed"))


def request_search(company_id: int) -> None:
    """Look for the company's icon in the background, if it needs one."""
    queue_background_task(lambda: find_icon(company_id), description=f"find-company-icon-{company_id}")


async def find_missing_icons() -> dict[str, int]:
    """Look for an icon for every active company that has none."""
    counts = dict.fromkeys(MESSAGES, 0)
    slots = asyncio.Semaphore(_CONCURRENT_SEARCHES)

    async def find(company_id: int) -> None:
        async with slots:
            try:
                counts[await find_icon(company_id)] += 1
            except Exception as exc:  # noqa: BLE001 - one company must not stop the rest
                log_warning("Company icon search failed", company_id=company_id, error=str(exc))

    await asyncio.gather(*(find(company_id) for company_id in await logos_repo.list_companies_missing_icon()))
    log_info("Company icon search finished", **counts)
    return counts
