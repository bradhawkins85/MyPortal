"""Decides which Microsoft 365 log entries are worth an alert.

Pure functions over Microsoft Graph records: no network and no database. Each
returns :class:`Finding` objects whose ``key`` is the same every time the same
event is read, so overlapping reads never raise it twice.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.countries import country_name

NEW_COUNTRY = "new_country"
GUESSED_PASSWORD = "guessed_password"
RISKY_USER = "risky_user"
NEW_ADMIN = "new_admin"
MFA_REMOVED = "mfa_removed"
FORWARDING = "forwarding"

KIND_LABELS = {
    NEW_COUNTRY: "New country",
    GUESSED_PASSWORD: "Many wrong passwords",
    RISKY_USER: "Risk reported by Microsoft",
    NEW_ADMIN: "New administrator",
    MFA_REMOVED: "MFA removed",
    FORWARDING: "Email forwarded outside",
}

# Wrong password, and locked after too many of them.
WRONG_PASSWORD_CODES = {50126, 50053}
WRONG_PASSWORD_LIMIT = 10
WRONG_PASSWORD_WINDOW = timedelta(hours=1)

ROLE_ACTIVITIES = {
    "Add member to role",
    "Add eligible member to role",
    "Add scoped member to role",
    "Add member to role scoped over Restricted Management Administrative Unit",
    "Add member to role in PIM completed (permanent)",
    "Add member to role in PIM completed (timebound)",
    "Add eligible member to role in PIM completed (permanent)",
    "Add eligible member to role in PIM completed (timebound)",
    "Add member to role outside of PIM (permanent)",
}
# Writes the role itself when someone activates one they are eligible for.
PIM_APP_NAME = "MS-PIM"
# The directory log still uses the old name of this role.
ROLE_ALIASES = {"Company Administrator": "Global Administrator"}
MFA_DISABLED_ACTIVITY = "Disable Strong Authentication"
METHOD_DELETED_ACTIVITIES = {"User deleted security info", "Admin deleted security info"}
# Methods that can't stand in for a second factor at sign-in.
NOT_MFA_METHODS = {"passwordAuthenticationMethod", "emailAuthenticationMethod"}

RISK_STATES = {"atRisk": "at risk", "confirmedCompromised": "confirmed compromised"}
REPORTED_RISK_LEVELS = {"medium", "high"}

# Tells the two kinds of forwarding apart, as they are read separately.
RULE_KEY = "rule:"
MAILBOX_KEY = "mailbox:"

_ADDRESS = re.compile(r"[^\s@<>:;,\"]+@([^\s@<>:;,\"]+\.[^\s@<>:;,\"]+)")


@dataclass(frozen=True)
class Finding:
    kind: str
    key: str
    occurred_at: datetime
    user_id: str
    user_name: str
    principal_name: str
    summary: str
    details: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SignIn:
    """The few parts of a sign-in the rules need. The rest is never kept."""

    at: datetime
    user_id: str
    user_name: str
    principal_name: str
    error_code: int
    ip: str
    country: str
    city: str
    app: str


def _key(*parts: str) -> str:
    return hashlib.sha256("\n".join(part.lower() for part in parts).encode()).hexdigest()


def when(value: Any) -> datetime | None:
    """A Graph time as naive UTC."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.replace(microsecond=0)


def _text(value: Any) -> str:
    return str(value or "").strip()


# --------------------------------------------------------------------------- #
# Sign-ins
# --------------------------------------------------------------------------- #


def read_sign_in(raw: Mapping[str, Any]) -> SignIn | None:
    at, user_id = when(raw.get("createdDateTime")), _text(raw.get("userId"))
    if at is None or not user_id:
        return None
    location = raw.get("location") or {}
    country = _text(location.get("countryOrRegion")).upper()
    principal = _text(raw.get("userPrincipalName")).lower()
    try:
        error_code = int((raw.get("status") or {}).get("errorCode"))
    except (TypeError, ValueError):
        error_code = -1  # unknown, so neither a success nor a wrong password
    return SignIn(
        at=at, user_id=user_id, user_name=_text(raw.get("userDisplayName")) or principal or user_id,
        principal_name=principal, error_code=error_code, ip=_text(raw.get("ipAddress")),
        country=country if len(country) == 2 else "", city=_text(location.get("city")),
        app=_text(raw.get("appDisplayName")),
    )


def _sign_in_details(sign_in: SignIn) -> dict[str, str]:
    place = ", ".join(part for part in (sign_in.city, country_name(sign_in.country) if sign_in.country else "") if part)
    details = {"Where": place, "IP address": sign_in.ip, "App": sign_in.app}
    return {name: value for name, value in details.items() if value}


def usual_countries(people: Mapping[str, Collection[str]]) -> set[str]:
    """Countries normal for the company: its commonest, and any used by two people.

    Only used for someone never seen before, who has no history of their own.
    """
    counts = Counter(country for countries in people.values() for country in set(countries))
    if not counts:
        return set()
    top = max(counts.values())
    return {country for country, count in counts.items() if count >= 2 or count == top}


def new_countries(
    sign_ins: Iterable[SignIn], known: Mapping[str, Collection[str]], expected: Collection[str]
) -> list[Finding]:
    """Successful sign-ins from a country the person hasn't used before."""
    usual = usual_countries(known)
    seen: dict[str, set[str]] = {user_id: set(countries) for user_id, countries in known.items()}
    findings = []
    for sign_in in sorted(sign_ins, key=lambda item: item.at):
        if sign_in.error_code != 0 or not sign_in.country:
            continue
        history = seen.get(sign_in.user_id)
        is_new = sign_in.country not in (history if history else usual)
        seen.setdefault(sign_in.user_id, set()).add(sign_in.country)
        if is_new and sign_in.country not in expected:
            findings.append(Finding(
                kind=NEW_COUNTRY, key=_key(sign_in.user_id, sign_in.country), occurred_at=sign_in.at,
                user_id=sign_in.user_id, user_name=sign_in.user_name, principal_name=sign_in.principal_name,
                summary=f"Signed in from {country_name(sign_in.country)} for the first time.",
                details=_sign_in_details(sign_in),
            ))
    return findings


def guessed_passwords(sign_ins: Iterable[SignIn]) -> list[Finding]:
    """A success from an address that had just got the password wrong many times."""
    failures: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    findings: dict[str, Finding] = {}
    for sign_in in sorted(sign_ins, key=lambda item: item.at):
        if not sign_in.ip:
            continue
        source = (sign_in.user_id, sign_in.ip)
        if sign_in.error_code in WRONG_PASSWORD_CODES:
            failures[source].append(sign_in.at)
            continue
        if sign_in.error_code != 0:
            continue
        recent = sum(1 for at in failures[source] if sign_in.at - at <= WRONG_PASSWORD_WINDOW)
        if recent < WRONG_PASSWORD_LIMIT:
            continue
        key = _key(sign_in.user_id, sign_in.at.date().isoformat())
        findings.setdefault(key, Finding(
            kind=GUESSED_PASSWORD, key=key, occurred_at=sign_in.at, user_id=sign_in.user_id,
            user_name=sign_in.user_name, principal_name=sign_in.principal_name,
            summary=f"Signed in after {recent} wrong passwords from the same address within an hour.",
            details=_sign_in_details(sign_in),
        ))
    return list(findings.values())


# --------------------------------------------------------------------------- #
# Directory changes
# --------------------------------------------------------------------------- #


def _by(record: Mapping[str, Any]) -> str:
    initiated = record.get("initiatedBy") or {}
    user, app = initiated.get("user") or {}, initiated.get("app") or {}
    return _text(user.get("userPrincipalName")) or _text(user.get("displayName")) or _text(app.get("displayName"))


def _targets(record: Mapping[str, Any], *kinds: str) -> list[Mapping[str, Any]]:
    return [item for item in record.get("targetResources") or [] if _text(item.get("type")) in kinds]


def _role_name(record: Mapping[str, Any]) -> str:
    for target in record.get("targetResources") or []:
        for change in target.get("modifiedProperties") or []:
            if change.get("displayName") == "Role.DisplayName":
                name = _text(change.get("newValue")).strip('"')
                if name:
                    return ROLE_ALIASES.get(name, name)
    name = next((_text(role.get("displayName")) for role in _targets(record, "Role")), "")
    return ROLE_ALIASES.get(name, name)


def new_administrators(records: Iterable[Mapping[str, Any]]) -> list[Finding]:
    """People and groups given a directory role. Activating one isn't counted."""
    findings: dict[str, Finding] = {}
    for record in records:
        at = when(record.get("activityDateTime"))
        app = (record.get("initiatedBy") or {}).get("app") or {}
        if (
            at is None or record.get("activityDisplayName") not in ROLE_ACTIVITIES
            or record.get("result") != "success" or _text(app.get("displayName")) == PIM_APP_NAME
        ):
            continue
        role, by = _role_name(record), _by(record)
        for target in _targets(record, "User", "Group"):
            user_id, principal = _text(target.get("id")), _text(target.get("userPrincipalName")).lower()
            if not user_id:
                continue
            # The directory and PIM can both log one change, so the time isn't in the key.
            key = _key(user_id, role, at.date().isoformat())
            findings.setdefault(key, Finding(
                kind=NEW_ADMIN, key=key, occurred_at=at, user_id=user_id,
                user_name=_text(target.get("displayName")) or principal or user_id, principal_name=principal,
                summary=f"Given the {role} role." if role else "Given an administrator role.",
                details={"By": by} if by else {},
            ))
    return list(findings.values())


def mfa_changes(records: Iterable[Mapping[str, Any]]) -> list[tuple[Finding, bool]]:
    """MFA being removed, and whether to check that no method is left first."""
    findings: dict[str, tuple[Finding, bool]] = {}
    for record in records:
        activity, at = record.get("activityDisplayName"), when(record.get("activityDateTime"))
        if at is None or record.get("result") != "success":
            continue
        disabled = activity == MFA_DISABLED_ACTIVITY
        if not disabled and activity not in METHOD_DELETED_ACTIVITIES:
            continue
        by = _by(record)
        for target in _targets(record, "User"):
            user_id, principal = _text(target.get("id")), _text(target.get("userPrincipalName")).lower()
            if not user_id:
                continue
            key = _key(user_id, "disabled" if disabled else "deleted", at.date().isoformat())
            findings[key] = Finding(
                kind=MFA_REMOVED, key=key, occurred_at=at, user_id=user_id,
                user_name=_text(target.get("displayName")) or principal or user_id, principal_name=principal,
                summary=(
                    "Per-user MFA was turned off." if disabled
                    else "The last MFA method was deleted, so only a password is left."
                ),
                details={"By": by} if by else {},
            ), not disabled
    return list(findings.values())


def has_mfa_method(methods: Iterable[Mapping[str, Any]]) -> bool:
    return any(_text(item.get("@odata.type")).rsplit(".", 1)[-1] not in NOT_MFA_METHODS for item in methods)


# --------------------------------------------------------------------------- #
# Risk
# --------------------------------------------------------------------------- #


def risky_users(records: Iterable[Mapping[str, Any]], since: datetime) -> list[Finding]:
    findings = []
    for record in records:
        at, state = when(record.get("riskLastUpdatedDateTime")), _text(record.get("riskState"))
        level, user_id = _text(record.get("riskLevel")), _text(record.get("id"))
        if at is None or at < since or not user_id or state not in RISK_STATES or record.get("isDeleted"):
            continue
        if state == "atRisk" and level not in REPORTED_RISK_LEVELS:
            continue
        principal = _text(record.get("userPrincipalName")).lower()
        findings.append(Finding(
            kind=RISKY_USER, key=_key(user_id, state, level, at.date().isoformat()), occurred_at=at,
            user_id=user_id, user_name=_text(record.get("userDisplayName")) or principal or user_id,
            principal_name=principal,
            summary=(
                "This account is confirmed as compromised in Microsoft Entra." if state == "confirmedCompromised"
                else f"Microsoft rates this account as {level} risk."
            ),
        ))
    return findings


# --------------------------------------------------------------------------- #
# Forwarding
# --------------------------------------------------------------------------- #


def outside_addresses(values: Iterable[Any], internal: Collection[str]) -> list[str]:
    """Email addresses in ``values`` at a domain that isn't the company's."""
    found = set()
    for value in values:
        match = _ADDRESS.search(_text(value))
        if match and match.group(1).lower().rstrip(".") not in internal:
            found.add(match.group(0).lower())
    return sorted(found)


def _forwarding(user: Mapping[str, Any], key: str, addresses: list[str], now: datetime, how: str, name: str) -> Finding:
    principal = _text(user.get("userPrincipalName")).lower()
    details = {"To": ", ".join(addresses)}
    if name:
        details["Rule"] = name
    return Finding(
        kind=FORWARDING, key=key, occurred_at=now, user_id=_text(user.get("id")) or principal,
        user_name=_text(user.get("displayName")) or principal, principal_name=principal,
        summary=f"{how} sends email to {addresses[0]}"
                + (f" and {len(addresses) - 1} more." if len(addresses) > 1 else "."),
        details=details,
    )


def forwarding_rules(
    user: Mapping[str, Any], rules: Iterable[Mapping[str, Any]], internal: Collection[str], now: datetime
) -> list[Finding]:
    """The person's own inbox rules that send mail outside the company."""
    findings = []
    for rule in rules:
        if rule.get("isEnabled") is False:
            continue
        actions = rule.get("actions") or {}
        addresses = outside_addresses(
            ((item.get("emailAddress") or {}).get("address")
             for action in ("forwardTo", "redirectTo", "forwardAsAttachmentTo") for item in actions.get(action) or []),
            internal,
        )
        if addresses:
            key = RULE_KEY + _key(_text(user.get("id")), _text(rule.get("id")), *addresses)
            findings.append(_forwarding(user, key, addresses, now, "An inbox rule", _text(rule.get("displayName"))))
    return findings


def mailbox_forwarding(mailbox: Mapping[str, Any], internal: Collection[str], now: datetime) -> Finding | None:
    """Forwarding set on the mailbox itself, from an Exchange Online record."""
    addresses = outside_addresses([mailbox.get("ForwardingSmtpAddress")], internal)
    principal = _text(mailbox.get("UserPrincipalName") or mailbox.get("PrimarySmtpAddress")).lower()
    if not addresses or not principal:
        return None
    user = {
        "id": _text(mailbox.get("ExternalDirectoryObjectId")), "displayName": _text(mailbox.get("DisplayName")),
        "userPrincipalName": principal,
    }
    return _forwarding(user, MAILBOX_KEY + _key(principal, *addresses), addresses, now, "The mailbox", "")
