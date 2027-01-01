"""Decide which blocked addresses go on the UniFi gateway. Pure functions, no I/O."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

Network = ipaddress.IPv4Network | ipaddress.IPv6Network

MANUAL_JAIL = "myportal-manual"

REASON_INVALID = "Not a valid address"
REASON_PRIVATE = "Private or reserved address"
REASON_NEVER = "On your never-block list"
REASON_TRUSTED = "Trusted in MyPortal's settings"
REASON_WIDE = "Range too wide"
REASON_LIMIT = "Over the list's size limit"

# A wider range than this is almost certainly a mistake.
MIN_PREFIX = {4: 8, 6: 16}

# ``is_global`` only looks at a range's ends, so ranges are also checked for
# overlap with these.
_PRIVATE_RANGES: tuple[Network, ...] = tuple(
    ipaddress.ip_network(value)
    for value in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
        "192.168.0.0/16", "224.0.0.0/3", "::/127", "fc00::/7", "fe80::/10", "ff00::/8",
    )
)


def parse_network(value: Any) -> Network | None:
    """Return an address or range as a network, unwrapping IPv4-mapped IPv6 addresses."""

    try:
        network = ipaddress.ip_network(str(value or "").strip(), strict=False)
    except ValueError:
        return None
    if isinstance(network, ipaddress.IPv6Network) and network.prefixlen >= 96:
        mapped = network.network_address.ipv4_mapped
        if mapped is not None:
            return ipaddress.ip_network(f"{mapped}/{network.prefixlen - 96}", strict=False)
    return network


def network_text(network: Network) -> str:
    """``203.0.113.5`` for one address, ``203.0.113.0/24`` for a range."""

    return str(network.network_address) if network.num_addresses == 1 else str(network)


def overlaps(network: Network, others: Iterable[Network]) -> bool:
    return any(network.version == other.version and network.overlaps(other) for other in others)


def inside(network: Network, others: Iterable[Network]) -> bool:
    return any(network.version == other.version and network.subnet_of(other) for other in others)


@dataclass(frozen=True)
class KeepPolicy:
    """Which jails' addresses stay blocked on the gateway after Fail2ban releases them."""

    every_jail: bool = False
    jails: frozenset[str] = frozenset()

    @property
    def active(self) -> bool:
        return self.every_jail or bool(self.jails)

    def keeps(self, jail: str) -> bool:
        # Nobody leaves Manual blocks unless an admin removes them, and that
        # should count on the gateway too unless the jail is named outright.
        return jail in self.jails or (self.every_jail and jail != MANUAL_JAIL)


def parse_keep(value: Any) -> KeepPolicy:
    names = [part.strip() for part in str(value or "").split(",") if part.strip()]
    lowered = {name.lower() for name in names}
    if lowered & {"all", "true", "yes", "on"}:
        return KeepPolicy(every_jail=True, jails=frozenset({MANUAL_JAIL} & lowered))
    return KeepPolicy(jails=frozenset(name for name in names if name.lower() not in {"off", "false", "no", "none"}))


def refusal(network: Network | None, *, never_block: Iterable[Network], trusted: Iterable[Network]) -> str | None:
    """Why an address must not be sent to the gateway, or ``None`` if it may be."""

    if network is None:
        return REASON_INVALID
    if network.prefixlen < MIN_PREFIX[network.version]:
        return REASON_WIDE
    if not network.is_global or overlaps(network, _PRIVATE_RANGES):
        return REASON_PRIVATE
    if overlaps(network, never_block):
        return REASON_NEVER
    if overlaps(network, trusted):
        return REASON_TRUSTED
    return None


@dataclass
class Plan:
    ipv4: list[str] = field(default_factory=list)
    ipv6: list[str] = field(default_factory=list)
    # Address as Fail2ban names it -> why it isn't sent.
    skipped: dict[str, str] = field(default_factory=dict)


def build_plan(
    bans: Iterable[Mapping[str, Any]],
    *,
    kept: Iterable[str] = (),
    never_block: Iterable[Network] = (),
    trusted: Iterable[Network] = (),
    max_entries: int = 10000,
) -> Plan:
    """Turn the ban list into one list per address family.

    Permanent blocks come first and then the newest, so a full list drops the
    oldest temporary blocks; ``kept`` addresses fill what is left.
    """

    bans, never_block, trusted = list(bans), list(never_block), list(trusted)
    plan = Plan()
    permanent = [ban for ban in bans if ban.get("permanent")]
    temporary = [ban for ban in bans if not ban.get("permanent")]
    ordered = [
        str(ban.get("ip") or "")
        for group in (permanent, temporary)
        for ban in sorted(group, key=lambda ban: str(ban.get("banned_at") or ""), reverse=True)
    ]
    wanted: dict[Network, str] = {}
    for text in [*ordered, *kept]:
        network = parse_network(text)
        reason = refusal(network, never_block=never_block, trusted=trusted)
        if reason:
            plan.skipped[text] = reason
        elif network is not None:
            wanted.setdefault(network, text)

    for version, target in ((4, plan.ipv4), (6, plan.ipv6)):
        family = [network for network in wanted if network.version == version]
        ranges = [network for network in family if network.num_addresses > 1]
        for network in family:
            # UniFi doesn't need an address a listed range already covers.
            if inside(network, (other for other in ranges if other != network)):
                continue
            if len(target) >= max_entries:
                plan.skipped[wanted[network]] = REASON_LIMIT
                continue
            target.append(network_text(network))
    return plan


__all__ = [
    "KeepPolicy",
    "MANUAL_JAIL",
    "Network",
    "Plan",
    "build_plan",
    "inside",
    "network_text",
    "overlaps",
    "parse_keep",
    "parse_network",
    "refusal",
]
