"""Client for the network lists in UniFi Network's official local API (version 10+).

Only the calls needed to keep a list up to date: find the site, find a list by
name, and replace a list's contents. It never touches firewall rules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import quote, urlsplit

import httpx

from .gateway_plan import network_text, parse_network

API_PREFIX = "/proxy/network/integration/v1"
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
PAGE_SIZE = 200
MAX_PAGES = 50

LIST_TYPES = {4: "IPV4_ADDRESSES", 6: "IPV6_ADDRESSES"}
# UniFi refuses an empty list, so an empty one holds an address reserved for
# documentation that nobody can connect from.
PLACEHOLDERS = {4: "192.0.2.1", 6: "2001:db8::1"}


class GatewayError(RuntimeError):
    """The gateway couldn't be used; the message is safe to show to an admin."""


@dataclass(frozen=True)
class GatewayConfig:
    url: str
    api_key: str = field(repr=False)
    site: str
    verify_ssl: bool
    ipv4_list: str
    ipv6_list: str
    max_entries: int

    def list_name(self, version: int) -> str:
        return self.ipv4_list if version == 4 else self.ipv6_list


def normalise_url(value: Any) -> str:
    raw = str(value or "").strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port, parts = None, None, None
    if parts is None or parts.scheme != "https" or not host or parts.username or parts.password:
        raise GatewayError("UNIFI_FIREWALL_URL must be an https address such as https://192.168.1.1.")
    host = f"[{host}]" if ":" in host else host
    return f"https://{host}:{port}" if port else f"https://{host}"


def list_entries(items: Iterable[Any]) -> set[str]:
    """Return a list's addresses in one spelling, without the placeholder."""

    entries: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "IP_ADDRESS_RANGE":
            entries.add(f"{item.get('start')}-{item.get('stop')}")
            continue
        network = parse_network(item.get("value"))
        entries.add(network_text(network) if network else str(item.get("value")))
    return entries - set(PLACEHOLDERS.values())


def list_items(version: int, entries: Iterable[str]) -> list[dict[str, str]]:
    items = [{"type": "SUBNET" if "/" in entry else "IP_ADDRESS", "value": entry} for entry in entries]
    return items or [{"type": "IP_ADDRESS", "value": PLACEHOLDERS[version]}]


class UnifiFirewallClient:
    def __init__(self, config: GatewayConfig, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        if not config.api_key.isascii() or not config.api_key.isprintable():
            raise GatewayError("UNIFI_FIREWALL_API_KEY has characters an API key can't contain. Copy it again.")
        self._client = httpx.AsyncClient(
            base_url=normalise_url(config.url) + API_PREFIX,
            headers={"X-API-Key": config.api_key, "Accept": "application/json"},
            timeout=TIMEOUT,
            verify=config.verify_ssl,
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self) -> "UnifiFirewallClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise GatewayError("The gateway didn't answer in time.") from exc
        except httpx.HTTPError as exc:
            hint = " Its certificate may not be trusted; see UNIFI_FIREWALL_VERIFY_SSL." if self.config.verify_ssl else ""
            raise GatewayError(f"MyPortal couldn't connect to the gateway at {self.config.url}.{hint}") from exc
        if response.status_code in (401, 403):
            raise GatewayError(
                "The gateway refused the API key. Check UNIFI_FIREWALL_API_KEY and that its account can change "
                "network settings."
            )
        if response.status_code == 404:
            raise GatewayError("The gateway doesn't offer this API. It needs UniFi Network 10 or newer.")
        if response.status_code == 429:
            raise GatewayError("The gateway is refusing requests because it received too many. MyPortal will try again.")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not response.is_success:
            detail = payload.get("message") if isinstance(payload, dict) else None
            detail = f": {str(detail)[:200]}" if detail else "."
            raise GatewayError(f"The gateway answered with error {response.status_code}{detail}")
        if not isinstance(payload, dict):
            raise GatewayError("The gateway sent an answer MyPortal doesn't understand. Check UNIFI_FIREWALL_URL.")
        return payload

    async def _pages(self, path: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            payload = await self._request("GET", path, params={"offset": len(rows), "limit": PAGE_SIZE})
            data = [row for row in payload.get("data") or [] if isinstance(row, dict)]
            rows.extend(data)
            total = payload.get("totalCount")
            if not data or not isinstance(total, int) or len(rows) >= total:
                break
        return rows

    async def find_site(self) -> dict[str, Any]:
        sites = await self._pages("/sites")
        wanted = self.config.site.strip().casefold()
        if wanted:
            for site in sites:
                if wanted in {str(site.get(key) or "").casefold() for key in ("name", "internalReference", "id")}:
                    return site
            raise GatewayError(f"The gateway has no site called \"{self.config.site}\". Check UNIFI_FIREWALL_SITE.")
        if len(sites) == 1:
            return sites[0]
        if not sites:
            raise GatewayError("The API key can't see any UniFi sites.")
        raise GatewayError("The gateway manages several sites. Set UNIFI_FIREWALL_SITE to the one to use.")

    async def find_list(self, site_id: str, version: int) -> dict[str, Any] | None:
        """Return the configured list for an address family, or ``None`` if nobody has created it."""

        name = self.config.list_name(version)
        base = f"/sites/{quote(site_id, safe='')}/traffic-matching-lists"
        for row in await self._pages(base):
            if str(row.get("name") or "").strip() != name:
                continue
            if row.get("type") != LIST_TYPES[version]:
                raise GatewayError(f"The UniFi list \"{name}\" isn't an IPv{version} list.")
            if isinstance(row.get("items"), list):
                return row
            return await self._request("GET", f"{base}/{quote(str(row.get('id')), safe='')}")
        return None

    async def replace_list(self, site_id: str, row: dict[str, Any], version: int, entries: Iterable[str]) -> None:
        path = f"/sites/{quote(site_id, safe='')}/traffic-matching-lists/{quote(str(row.get('id')), safe='')}"
        await self._request(
            "PUT",
            path,
            json={"type": LIST_TYPES[version], "name": row.get("name"), "items": list_items(version, entries)},
        )


__all__ = [
    "GatewayConfig",
    "GatewayError",
    "LIST_TYPES",
    "PLACEHOLDERS",
    "UnifiFirewallClient",
    "list_entries",
    "list_items",
    "normalise_url",
]
