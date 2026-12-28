"""Rules for the email domain security page.

Turns DNS answers into a result per protection (MX, SPF, DKIM, DMARC, MTA-STS
and TLS-RPT) and the DNS records to publish. Nothing here touches the network
or the database; :mod:`app.services.email_security` gathers the answers. The
advisory checks are in :mod:`app.services.email_security_advice`.

Every check returns a dict with ``key``, ``name``, ``status``, ``label``,
``summary``, ``details`` (list of sentences), ``found`` (what is published now)
and ``records`` (what should be published).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import load_der_public_key
from publicsuffix2 import get_sld

PASS = "pass"
WARNING = "warning"
FAIL = "fail"
UNKNOWN = "unknown"
NOT_NEEDED = "na"
NOT_SET_UP = "advice"

STATUS_LABELS = {
    PASS: "Pass",
    WARNING: "Needs attention",
    FAIL: "Fail",
    UNKNOWN: "Couldn't check",
    NOT_NEEDED: "Not needed",
    NOT_SET_UP: "Not set up",
}
# Worst first. "Not needed" and "not set up" never affect the overall result.
_SEVERITY = (FAIL, WARNING, UNKNOWN, PASS)

CHECK_NAMES = {
    "mx": "MX",
    "spf": "SPF",
    "dkim": "DKIM",
    "dmarc": "DMARC",
    "mta_sts": "MTA-STS",
    "tls_rpt": "TLS-RPT",
    "dnssec": "DNSSEC",
    "dane": "DANE",
    "expiry": "Domain renewal",
    "bimi": "BIMI",
}
# Extras on top of the core checks: a failed lookup for one doesn't count
# against the domain.
ADVISORY_CHECKS = frozenset({"dnssec", "dane", "expiry", "bimi"})
# Raise this when a rule changes, so the new result isn't reported as a change
# to the domain.
RULES_VERSION = 2

SPF_LOOKUP_LIMIT = 10
DEFAULT_POLICY_MAX_AGE = 604_800
MAX_POLICY_AGE = 31_557_600
TRY_AGAIN = "The DNS lookup didn't finish, so this isn't a fail. Check again later."


@dataclass(frozen=True)
class Answer:
    """One DNS answer. ``absent`` means DNS said there is no such record."""

    status: str  # "found", "absent" or "error"
    values: tuple[str, ...] = ()
    alias: str | None = None
    secure: bool = False  # DNSSEC proved the answer is genuine.

    @property
    def failed(self) -> bool:
        return self.status == "error"


ABSENT = Answer("absent")
LOOKUP_ERROR = Answer("error")


@dataclass(frozen=True)
class PolicyFetch:
    """Result of downloading an MTA-STS policy file."""

    status: str  # "ok", "missing", "invalid" or "error"
    text: str = ""
    problem: str = ""


@dataclass
class StsPolicy:
    mode: str | None = None
    mx: list[str] = field(default_factory=list)
    max_age: int | None = None
    problems: list[str] = field(default_factory=list)


SpfLookup = Callable[[str], Awaitable[Answer]]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def organisational_domain(domain: str) -> str:
    try:
        return get_sld(domain.lower().rstrip("."), strict=True) or domain
    except (ValueError, IndexError):
        return domain


def host_label(name: str, domain: str) -> str:
    """The part of ``name`` most DNS control panels ask for."""
    zone = organisational_domain(domain)
    if name == zone:
        return "@"
    return name[: -len(zone) - 1] if name.endswith("." + zone) else name


def _record(domain: str, record_type: str, name: str, value: str, state: str, note: str = "") -> dict[str, Any]:
    if record_type == "TXT" and len(value) > 255 and state != "published":
        note = f"{note} This is over 255 characters, so your DNS host may ask you to split it into quoted parts.".strip()
    return {
        "type": record_type,
        "name": name,
        "host": host_label(name, domain),
        "value": value,
        "state": state,
        "note": note,
    }


def _result(
    key: str,
    status: str,
    summary: str,
    *,
    label: str | None = None,
    details: Iterable[str] = (),
    found: Iterable[str] = (),
    records: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    return {
        "key": key,
        "name": CHECK_NAMES[key],
        "status": status,
        "label": label or STATUS_LABELS[status],
        "summary": summary,
        "details": [item for item in details if item],
        "found": list(found),
        "records": list(records),
    }


def overall(checks: Iterable[Mapping[str, Any]]) -> str:
    """Return the worst status among ``checks``."""
    statuses = {
        check["status"] for check in checks
        if not (check["status"] == UNKNOWN and check.get("key") in ADVISORY_CHECKS)
    }
    return next((status for status in _SEVERITY if status in statuses), UNKNOWN)


def _tags(record: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for part in record.split(";"):
        name, separator, value = part.partition("=")
        if separator and name.strip():
            tags.setdefault(name.strip().lower(), value.strip())
    return tags


def _versioned(answer: Answer, version: str) -> list[str]:
    """Records that announce ``version``, e.g. ``v=TLSRPTv1``, in any letter case."""
    pattern = re.compile(rf"v\s*=\s*{re.escape(version)}\s*(;|$)", re.IGNORECASE)
    return [value.strip() for value in answer.values if pattern.match(value.strip())]


def _exact_version(record: str, version: str) -> bool:
    return _tags(record).get("v") == version


def _addresses(value: str) -> list[str]:
    """Mailboxes in an ``rua`` list, without the optional ``!10m`` size limit."""
    return [
        uri.strip()[7:].split("!", 1)[0].lower()
        for uri in value.split(",")
        if uri.strip().lower().startswith("mailto:")
    ]


def _duplicates(records: Iterable[str], keep: str, domain: str, name: str) -> list[dict[str, Any]]:
    return [
        _record(domain, "TXT", name, record, "remove", "Only one of these records is allowed.")
        for record in records
        if record != keep
    ]


# --------------------------------------------------------------------------- #
# MX
# --------------------------------------------------------------------------- #


def mx_hosts(answer: Answer) -> list[str]:
    """Mail server names in preference order. A null MX (``0 .``) gives none."""
    entries: list[tuple[int, str]] = []
    for value in answer.values:
        preference, _, host = value.strip().partition(" ")
        host = host.strip().rstrip(".").lower()
        if host:
            entries.append((int(preference) if preference.isdigit() else 0, host))
    return [host for _, host in sorted(set(entries))]


def mail_provider(hosts: Iterable[str]) -> str | None:
    for host in hosts:
        if host.endswith((".mail.protection.outlook.com", ".mx.microsoft")):
            return "microsoft"
        if host.endswith((".google.com", ".googlemail.com")):
            return "google"
    return None


def check_mx(domain: str, answer: Answer, addresses: Mapping[str, Answer]) -> dict[str, Any]:
    if answer.failed:
        return _result("mx", UNKNOWN, "The mail servers couldn't be looked up.", details=[TRY_AGAIN])
    hosts = mx_hosts(answer)
    published = [_record(domain, "MX", domain, value, "published") for value in answer.values]
    if not hosts:
        if answer.values:
            return _result(
                "mx", PASS, "This domain says it doesn't receive email.",
                found=answer.values, records=published,
            )
        return _result(
            "mx", WARNING, "No mail servers are published, so this domain can't reliably receive email.",
            details=["If the domain should receive email, add the MX records your email provider gives you."],
            records=[_record(
                domain, "MX", domain, "0 .", "optional",
                "Only if this domain never receives email. It tells senders so.",
            )],
        )
    broken = [host for host in hosts if addresses.get(host, ABSENT).status == "absent"]
    if len(broken) == len(hosts):
        return _result(
            "mx", FAIL, "None of the mail servers can be found, so email can't be delivered.",
            details=[f"No address was found for {', '.join(broken)}."], found=answer.values,
        )
    if broken:
        return _result(
            "mx", WARNING, "Some of the mail servers can't be found.",
            details=[f"No address was found for {', '.join(broken)}. Correct or remove them."],
            found=answer.values, records=published,
        )
    count = len(hosts)
    return _result(
        "mx", PASS, f"{count} mail server{'s' if count != 1 else ''} published.",
        found=answer.values, records=published,
    )


# --------------------------------------------------------------------------- #
# SPF
# --------------------------------------------------------------------------- #

_SPF_RECORD = re.compile(r"v=spf1( |$)", re.IGNORECASE)
_SPF_MECHANISM = re.compile(r"([+\-~?]?)(all|include|a|mx|ptr|ip4|ip6|exists)([:/].*)?$", re.IGNORECASE)
_SPF_MODIFIER = re.compile(r"([a-z][a-z0-9_.-]*)=(.*)$", re.IGNORECASE)


@dataclass
class _SpfState:
    lookups: int = 0
    incomplete: bool = False
    problems: list[str] = field(default_factory=list)


def _spf_records(answer: Answer) -> list[str]:
    return [value.strip() for value in answer.values if _SPF_RECORD.match(value.strip())]


def _valid_ip(kind: str, argument: str) -> bool:
    try:
        network = ipaddress.ip_network(argument, strict=False)
    except ValueError:
        return False
    return network.version == (4 if kind == "ip4" else 6)


def sends_no_mail(answer: Answer) -> bool:
    """Whether SPF says that nothing sends email for the domain (``v=spf1 -all``)."""
    return [record.lower().split() for record in _spf_records(answer)] == [["v=spf1", "-all"]]


async def _walk_spf(
    record: str, lookup: SpfLookup, state: _SpfState, path: tuple[str, ...]
) -> str | None:
    """Count DNS lookups below ``record`` and return its qualifier for ``all``."""
    redirect: str | None = None
    for term in record.split()[1:]:
        modifier = _SPF_MODIFIER.match(term)
        if modifier:
            if modifier.group(1).lower() == "redirect":
                redirect = modifier.group(2)
            continue
        mechanism = _SPF_MECHANISM.match(term)
        if not mechanism:
            state.problems.append(f"“{term}” isn't a valid part of an SPF record.")
            continue
        qualifier, kind, argument = mechanism.group(1) or "+", mechanism.group(2).lower(), mechanism.group(3) or ""
        if kind == "all":
            return qualifier
        if kind in {"ip4", "ip6"}:
            if not _valid_ip(kind, argument[1:]):
                state.problems.append(f"“{term}” doesn't hold a valid IP address.")
            continue
        state.lookups += 1
        if kind in {"include", "exists"} and not argument.startswith(":"):
            state.problems.append(f"“{term}” doesn't name a domain.")
        elif kind == "include":
            await _follow_spf(argument[1:], lookup, state, path)
    if redirect is not None:
        state.lookups += 1
        return await _follow_spf(redirect, lookup, state, path)
    return None


async def _follow_spf(
    target: str, lookup: SpfLookup, state: _SpfState, path: tuple[str, ...]
) -> str | None:
    target = target.strip().rstrip(".").lower()
    # Macros depend on each message, and past the limit receivers stop too.
    if "%" in target or state.lookups > SPF_LOOKUP_LIMIT:
        return None
    if target in path:
        state.problems.append(f"{target} refers back to itself.")
        return None
    answer = await lookup(target)
    if answer.failed:
        state.incomplete = True
        return None
    records = _spf_records(answer)
    if len(records) != 1:
        state.problems.append(
            f"{target} has {'more than one' if records else 'no'} SPF record, which makes the whole record invalid."
        )
        return None
    return await _walk_spf(records[0], lookup, state, (*path, target))


def _merge_spf(records: Iterable[str]) -> str:
    """Combine every sender into one record that ends with ``~all``."""
    terms: list[str] = []
    for record in records:
        parts = record.split()[1:]
        ends = any((match := _SPF_MECHANISM.match(part)) and match.group(2).lower() == "all" for part in parts)
        for term in parts:
            mechanism = _SPF_MECHANISM.match(term)
            if mechanism and mechanism.group(2).lower() == "all":
                break  # Receivers stop reading here.
            if term.lower().startswith("redirect="):
                if ends:
                    continue
                term = f"include:{term[9:]}"
            if term not in terms:
                terms.append(term)
    return " ".join(["v=spf1", *terms, "~all"])


async def check_spf(
    domain: str, answer: Answer, lookup: SpfLookup, *, provider: str | None, receives_mail: bool
) -> dict[str, Any]:
    if answer.failed:
        return _result("spf", UNKNOWN, "The SPF record couldn't be looked up.", details=[TRY_AGAIN])
    records = _spf_records(answer)
    if not records:
        if provider == "microsoft":
            senders, note = "include:spf.protection.outlook.com ~all", "Lets Microsoft 365 send for this domain."
        elif provider == "google":
            senders, note = "include:_spf.google.com ~all", "Lets Google Workspace send for this domain."
        elif receives_mail:
            senders, note = "mx ~all", "Lets this domain's own mail servers send for it."
        else:
            senders, note = "-all", "Says that nothing sends email for this domain."
        return _result(
            "spf", FAIL, "No SPF record is published, so anyone can claim to send email from this domain.",
            records=[_record(
                domain, "TXT", domain, f"v=spf1 {senders}", "add",
                f"{note} Add any other services that send as this domain, such as marketing or accounting tools, before “all”.",
            )],
        )
    if len(records) > 1:
        merged = _merge_spf(records)
        return _result(
            "spf", FAIL, "More than one SPF record is published, so receivers ignore them all.",
            details=["Replace them with one record that holds every sender."],
            found=records,
            records=[
                _record(domain, "TXT", domain, merged, "change", "Holds the senders from all your current records."),
                *_duplicates(records, merged, domain, domain),
            ],
        )

    record = records[0]
    state = _SpfState()
    qualifier = await _walk_spf(record, lookup, state, (domain,))
    published = [_record(domain, "TXT", domain, record, "published")]
    if state.problems:
        return _result(
            "spf", FAIL, "The SPF record has a mistake, so receivers can't use it.",
            details=state.problems, found=records,
        )
    if state.lookups > SPF_LOOKUP_LIMIT:
        return _result(
            "spf", FAIL, f"The SPF record needs more than {SPF_LOOKUP_LIMIT} DNS lookups, so receivers ignore it.",
            details=[
                "Remove senders you no longer use, or give a service its own subdomain to send from.",
                "Each include, a, mx, ptr, exists and redirect counts, including those inside the services you include.",
            ],
            found=records,
        )
    if state.incomplete and qualifier is None:
        return _result(
            "spf", UNKNOWN, "Part of the SPF record couldn't be looked up.", details=[TRY_AGAIN], found=records,
            records=published,
        )
    if qualifier not in {"-", "~"}:
        summary = {
            "+": "The SPF record lets anyone send email from this domain.",
            "?": "The SPF record doesn't say what to do with unlisted senders.",
        }.get(qualifier or "", "The SPF record doesn't end with a rule for unlisted senders.")
        return _result(
            "spf", FAIL, summary, found=records,
            records=[_record(
                domain, "TXT", domain, _merge_spf(records), "change",
                "Keeps your current senders and marks email from anyone else as suspicious.",
            )],
        )
    if state.incomplete:
        return _result(
            "spf", UNKNOWN, "Part of the SPF record couldn't be looked up.", details=[TRY_AGAIN], found=records,
            records=published,
        )
    ending = "rejected" if qualifier == "-" else "treated as suspicious"
    return _result(
        "spf", PASS, f"Email from unlisted senders is {ending}.",
        details=[
            f"Uses {state.lookups} of {SPF_LOOKUP_LIMIT} allowed DNS lookups.",
            "" if qualifier == "-" else
            "The Australian Government's ISM asks for a hard fail (-all). Only change to it once every sender is listed, because some forwarded email may then be rejected.",
        ],
        found=records, records=published,
    )


# --------------------------------------------------------------------------- #
# DKIM
# --------------------------------------------------------------------------- #

COMMON_SELECTORS = (
    "selector1", "selector2", "google", "default", "dkim", "mail", "smtp",
    "s1", "s2", "k1", "k2", "k3", "key1", "key2", "mandrill", "mxvault", "zoho",
    "protonmail", "protonmail2", "protonmail3", "fm1", "fm2", "fm3", "sig1", "cm", "resend",
)
MICROSOFT_SELECTORS = ("selector1", "selector2")


def _dkim_key(answer: Answer) -> tuple[str, str] | None:
    """Return ``(state, note)`` for the key in ``answer``, or ``None`` without one.

    ``state`` is ``valid``, ``revoked`` or ``broken``.
    """
    for value in answer.values:
        tags = _tags(value)
        if "p" not in tags or tags.get("v", "DKIM1") != "DKIM1":
            continue
        encoded = re.sub(r"\s+", "", tags["p"])
        if not encoded:
            return "revoked", "This key has been withdrawn."
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return "broken", "This key isn't complete or was pasted incorrectly."
        if tags.get("k", "rsa").lower() == "ed25519":
            return ("valid", "") if len(raw) == 32 else ("broken", "This key isn't complete.")
        try:
            key = load_der_public_key(raw)
        except (ValueError, UnsupportedAlgorithm):
            return "broken", "This key isn't complete or was pasted incorrectly."
        if not isinstance(key, rsa.RSAPublicKey):
            return "broken", "This isn't a key type that DKIM supports."
        if key.key_size < 1024:
            return "broken", f"This {key.key_size}-bit key is too short, so receivers ignore it."
        if key.key_size < 2048:
            return "valid", f"This is a {key.key_size}-bit key. 2048 bits is recommended."
        return "valid", ""
    return None


def check_dkim(
    domain: str,
    keys: Mapping[str, Answer],
    *,
    provider: str | None,
    microsoft: Mapping[str, Any] | None = None,
    sends_mail: bool = True,
) -> dict[str, Any]:
    """Check the DKIM keys found under ``keys`` (selector to TXT answer).

    ``microsoft`` holds what Microsoft 365 reports for the domain: ``enabled``
    and ``cnames`` (selector to target). ``None`` means it couldn't be asked.
    """
    states: dict[str, tuple[str, str]] = {}
    for selector, answer in keys.items():
        key = _dkim_key(answer)
        if key:
            states[selector] = key
    valid = [selector for selector, (state, _) in states.items() if state == "valid"]
    cnames: Mapping[str, str] = (microsoft or {}).get("cnames") or {}
    enabled = bool((microsoft or {}).get("enabled"))

    found: list[str] = []
    records: list[dict[str, Any]] = []
    for selector, (state, note) in states.items():
        name = f"{selector}._domainkey.{domain}"
        answer = keys[selector]
        value = answer.alias or next(item for item in answer.values if "p" in _tags(item))
        found.append(f"{name}  {value}")
        if state != "revoked" and selector not in cnames:
            records.append(_record(
                domain, "CNAME" if answer.alias else "TXT", name, value,
                "published" if state == "valid" else "change",
                note if state == "valid" else f"{note} Get a new one from the service that uses it.",
            ))
    for selector, target in cnames.items():
        records.append(_record(
            domain, "CNAME", f"{selector}._domainkey.{domain}", target,
            "published" if selector in valid else "add",
            "From Microsoft 365.",
        ))

    notes = [f"{selector}: {note}" for selector, (_, note) in states.items() if note]
    microsoft_valid = [selector for selector in valid if selector in MICROSOFT_SELECTORS]
    turn_on = "Then turn on DKIM signing for the domain in Microsoft Defender, under Email authentication settings."
    if valid:
        if enabled and cnames and not microsoft_valid:
            return _result(
                "dkim", FAIL, "Microsoft 365 signs email for this domain, but its keys aren't published.",
                details=notes, found=found, records=records,
            )
        if cnames and not enabled and valid == microsoft_valid:
            return _result(
                "dkim", WARNING, "Keys are published, but signing is off in Microsoft 365.",
                details=[turn_on.replace("Then turn", "Turn"), *notes], found=found, records=records,
            )
        return _result(
            "dkim", PASS, f"A signing key is published ({', '.join(valid)}).",
            details=[
                *notes,
                "" if enabled else "DNS shows that a key exists, not that every service signs with it. DMARC reports show that.",
            ],
            found=found, records=records,
        )
    if any(answer.failed for answer in keys.values()):
        return _result(
            "dkim", UNKNOWN, "The DKIM keys couldn't be looked up.", details=[TRY_AGAIN], found=found, records=records,
        )
    if states:
        return _result(
            "dkim", FAIL, "The only DKIM keys published can't be used.", details=notes, found=found, records=records,
        )
    if microsoft is not None and (enabled or cnames or provider == "microsoft"):
        return _result(
            "dkim", FAIL, "Email from this domain isn't signed.",
            details=[f"Publish the records from Microsoft 365. {turn_on}" if cnames else
                     "Create DKIM keys for the domain in Microsoft Defender, under Email authentication settings, then check again to see the records."],
            records=records,
        )
    if not sends_mail:
        return _result("dkim", NOT_NEEDED, "The SPF record says this domain never sends email.")
    guidance = {
        "microsoft": "Microsoft 365 gives you two records in Microsoft Defender, under Email authentication settings. Connect Microsoft 365 for this customer to see them here.",
        "google": "Google Workspace gives you the record in the Admin console, under Apps, Gmail, Authenticate email.",
    }.get(provider or "", "The service that sends your email gives you the record to publish.")
    return _result(
        "dkim", WARNING, "No DKIM key was found under any of the usual names.", label="Not found",
        details=["DNS can't list a domain's DKIM keys, so one may exist under a name we didn't try.", guidance],
    )


# --------------------------------------------------------------------------- #
# DMARC
# --------------------------------------------------------------------------- #

_DMARC_POLICIES = {"none", "quarantine", "reject"}


def _with_reports(tags: dict[str, str], addresses: Iterable[str]) -> dict[str, str]:
    current = tags.get("rua", "")
    known = _addresses(current)
    missing = [f"mailto:{address}" for address in addresses if address.lower() not in known]
    if not missing:
        return tags
    return {**tags, "rua": ",".join([*([current] if current else []), *missing])}


def _join_tags(tags: Mapping[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in tags.items())


def report_authorisation_domains(domain: str, addresses: Iterable[str]) -> list[str]:
    """Mailbox domains that must agree to receive ``domain``'s DMARC reports."""
    own = organisational_domain(domain)
    hosts = [address.rpartition("@")[2].lower() for address in addresses]
    return [host for host in dict.fromkeys(hosts) if host and organisational_domain(host) != own]


def report_authorisation_name(domain: str, mailbox_domain: str) -> str:
    return f"{domain}._report._dmarc.{mailbox_domain}"


def check_dmarc(
    domain: str,
    answer: Answer,
    inherited: Answer | None,
    *,
    addresses: list[str],
    authorisations: Mapping[str, Answer],
    sends_mail: bool = True,
) -> dict[str, Any]:
    """Check ``_dmarc.<domain>``, or the parent domain's record for a subdomain.

    With ``sends_mail`` off there is no genuine email to lose, so the strictest
    policy is suggested straight away.
    """
    careful = "Only publish this once DMARC reports show that your own email passes."
    if not sends_mail:
        careful = "The SPF record says nothing sends email for this domain, so this is safe to publish now."
    name = f"_dmarc.{domain}"
    if answer.failed:
        return _result("dmarc", UNKNOWN, "The DMARC record couldn't be looked up.", details=[TRY_AGAIN])
    records = _versioned(answer, "DMARC1")

    extra: list[dict[str, Any]] = []
    for host in report_authorisation_domains(domain, addresses):
        reply = authorisations.get(host, ABSENT)
        if reply.failed:
            continue
        extra.append({
            **_record(
                domain, "TXT", report_authorisation_name(domain, host), "v=DMARC1",
                "published" if _versioned(reply, "DMARC1") else "add",
                f"Publish this in the DNS for {host}, not {domain}. Without it, most providers won't send reports there.",
            ),
            "host": host_label(report_authorisation_name(domain, host), host),
        })

    source = ""
    if not records and inherited is not None:
        if inherited.failed:
            return _result("dmarc", UNKNOWN, "The DMARC record couldn't be looked up.", details=[TRY_AGAIN])
        records = _versioned(inherited, "DMARC1")
        source = organisational_domain(domain) if records else ""

    if not records:
        value = _join_tags(_with_reports({"v": "DMARC1", "p": "none" if sends_mail else "reject"}, addresses))
        return _result(
            "dmarc", FAIL, "No DMARC record is published, so receivers don't act on faked email.",
            details=["" if addresses else "Set up a DMARC reports mailbox in MyPortal to get this domain's reports here."],
            records=[_record(
                domain, "TXT", name, value, "add",
                "Starts by monitoring only, so no email is blocked. Move to p=quarantine, then p=reject, once reports show that your own email passes."
                if sends_mail else careful,
            ), *extra],
        )
    if len(records) > 1:
        return _result(
            "dmarc", FAIL, "More than one DMARC record is published, so receivers ignore them all.",
            found=records, details=["Keep one and remove the rest."],
            records=[] if source else [
                _record(domain, "TXT", name, records[0], "published", "Keep this one, or whichever you prefer."),
                *_duplicates(records[1:], "", domain, name), *extra,
            ],
        )

    record = records[0]
    tags = _tags(record)
    policy = (tags.get("sp") or tags.get("p", "")).lower() if source else tags.get("p", "").lower()
    if not _exact_version(record, "DMARC1") or policy not in _DMARC_POLICIES:
        fixed = {**tags, "v": "DMARC1", "p": policy if policy in _DMARC_POLICIES else "none"}
        return _result(
            "dmarc", FAIL, "The DMARC record isn't valid, so receivers ignore it.",
            details=["It needs v=DMARC1 first and a policy (p) of none, quarantine or reject."], found=records,
            records=[] if source else [_record(
                domain, "TXT", name, _join_tags(_with_reports({"v": "", "p": "", **fixed}, addresses)), "change",
                "Starts by monitoring only, so no email is blocked." if fixed["p"] == "none" else "",
            ), *extra],
        )

    details = [f"Inherited from {source}." if source else ""]
    reported = _addresses(tags.get("rua", ""))
    missing_mailbox = bool(addresses) and not any(address.lower() in reported for address in addresses)
    if not reported:
        details.append("No mailbox receives the reports, so you can't see who sends as this domain.")
    elif missing_mailbox:
        details.append("Reports go elsewhere, so they don't appear in MyPortal.")
    open_tags = [] if source else [tag for tag in ("sp", "np") if tags.get(tag, "").lower() == "none"]

    percentage = tags.get("pct", "100")
    partial = percentage.isdigit() and int(percentage) < 100
    testing = tags.get("t", "").lower() == "y"
    if policy == "none" or partial or testing or open_tags:
        summary = (
            "DMARC is only monitoring, so faked email is still delivered." if policy == "none"
            else f"The policy only applies to {percentage}% of email." if partial
            else "The policy is marked as a test, so receivers may not act on it." if testing
            else "Email that pretends to come from a subdomain is still delivered "
                 f"({', '.join(f'{tag}=none' for tag in open_tags)})."
        )
        if partial:
            details.append("The newer DMARC standard drops the percentage (pct), so some receivers ignore it.")
        stronger = {key: value for key, value in tags.items() if key not in {"pct", "t", *open_tags}}
        stronger["p"] = ("quarantine" if policy == "none" else tags["p"]) if sends_mail else "reject"
        return _result(
            "dmarc", WARNING, summary, details=details, found=records,
            records=[_record(
                domain, "TXT", name, _join_tags(_with_reports(stronger, addresses)),
                "add" if source else "change", careful,
            ), *extra],
        )

    suggestions: list[dict[str, Any]] = []
    if not source:
        suggestions.append(_record(domain, "TXT", name, record, "published"))
        if missing_mailbox or policy == "quarantine":
            reports = "reports also sent to MyPortal"
            stronger = {**tags, "p": "reject"}
            if stronger.get("sp", "").lower() == "quarantine":
                stronger["sp"] = "reject"
            suggestions = [_record(
                domain, "TXT", name, _join_tags(_with_reports(stronger, addresses)), "optional",
                f"Your current record, with {reports}." if policy == "reject" else
                f"Your current record, with the strongest policy{f' and {reports}' if missing_mailbox else ''}. {careful}",
            ), *(extra if addresses else [])]
        elif addresses:
            suggestions.extend(extra)
    if policy == "quarantine":
        details.append("Reject is stronger: receivers then refuse faked email instead of putting it in junk.")
    action = "rejected" if policy == "reject" else "sent to junk"
    return _result(
        "dmarc", PASS, f"Email that fails the checks is {action}.",
        details=details, found=records, records=suggestions,
    )


# --------------------------------------------------------------------------- #
# MTA-STS
# --------------------------------------------------------------------------- #


def policy_url(domain: str) -> str:
    return f"https://mta-sts.{domain}/.well-known/mta-sts.txt"


def parse_sts_policy(text: str) -> StsPolicy:
    policy = StsPolicy()
    version: str | None = None
    for line in text.splitlines():
        name, separator, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not separator:
            if line.strip():
                policy.problems.append(f"“{line.strip()[:80]}” isn't a valid line.")
        elif name == "mx":
            policy.mx.append(value.lower().rstrip("."))
        elif name == "version" and version is None:
            version = value
        elif name == "mode" and policy.mode is None:
            policy.mode = value
        elif name == "max_age" and policy.max_age is None and value.isascii() and value.isdigit() and len(value) <= 10:
            policy.max_age = int(value)
    if version != "STSv1":
        policy.problems.append("It must include “version: STSv1”.")
    if policy.mode not in {"enforce", "testing", "none"}:
        policy.problems.append("The mode must be enforce, testing or none.")
    if policy.max_age is None or policy.max_age > MAX_POLICY_AGE:
        policy.problems.append(f"The max_age must be a number of seconds up to {MAX_POLICY_AGE}.")
    if not policy.mx and policy.mode != "none":
        policy.problems.append("It must list at least one mail server (mx).")
    return policy


def mx_covered(host: str, patterns: Iterable[str]) -> bool:
    """Whether a policy covers ``host``. ``*.`` stands for exactly one label."""
    parent = host.partition(".")[2]
    return any(pattern == host or (pattern.startswith("*.") and pattern[2:] == parent) for pattern in patterns)


def build_sts_policy(mode: str, hosts: Iterable[str], max_age: int = DEFAULT_POLICY_MAX_AGE) -> str:
    lines = ["version: STSv1", f"mode: {mode}", *(f"mx: {host}" for host in hosts), f"max_age: {max_age}"]
    return "\r\n".join(lines) + "\r\n"


def _policy_id(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def check_mta_sts(
    domain: str, answer: Answer, fetch: PolicyFetch, *, hosts: list[str], mx_known: bool, web_host_found: bool
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Return the result and the policy file to host (``None`` if not needed)."""
    if not mx_known:
        return _result("mta_sts", UNKNOWN, "The mail servers couldn't be looked up.", details=[TRY_AGAIN]), None
    if not hosts:
        return _result("mta_sts", NOT_NEEDED, "This domain doesn't receive email."), None
    name = f"_mta-sts.{domain}"
    records = [] if answer.failed else _versioned(answer, "STSv1")
    policy = parse_sts_policy(fetch.text) if fetch.status == "ok" else None
    uncovered = [host for host in hosts if policy and not mx_covered(host, policy.mx)]
    usable = policy is not None and not policy.problems

    # The file to host: the current one when it is right, else a corrected one.
    if usable and policy.mode == "enforce" and not uncovered:
        text = fetch.text
    else:
        mode = "testing"
        if usable and (policy.mode == "enforce" or (policy.mode == "testing" and not uncovered)):
            mode = "enforce"
        patterns = [*(policy.mx if usable else []), *uncovered] if usable else hosts
        text = build_sts_policy(mode, patterns, (policy.max_age if usable else None) or DEFAULT_POLICY_MAX_AGE)
    unchanged = fetch.status == "ok" and text == fetch.text
    file = {
        "url": policy_url(domain),
        "text": text,
        "state": "published" if unchanged else {"ok": "change", "error": "unknown"}.get(fetch.status, "add"),
        "mode": parse_sts_policy(text).mode,
    }

    valid_record = len(records) == 1 and _exact_version(records[0], "STSv1") and bool(
        re.fullmatch(r"[A-Za-z0-9]{1,32}", _tags(records[0]).get("id", ""))
    )
    suggested: list[dict[str, Any]] = []
    if valid_record and file["state"] != "change":
        suggested.append(_record(domain, "TXT", name, records[0], "published"))
    elif not answer.failed:
        suggested.append(_record(
            domain, "TXT", name, f"v=STSv1; id={_policy_id(text)}", "change" if records else "add",
            "The id must change whenever the policy file does." if records else
            "Publish this after the policy file is online.",
        ))
        if len(records) > 1:
            suggested.extend(_duplicates(records, "", domain, name))
    if not web_host_found and fetch.status != "error":
        suggested.append(_record(
            domain, "A or CNAME", f"mta-sts.{domain}", "The web server that hosts the policy file", "add",
            "It needs a trusted certificate for this name.",
        ))

    def result(status: str, summary: str, details: Iterable[str] = ()) -> tuple[dict[str, Any], dict[str, Any]]:
        return _result(
            "mta_sts", status, summary, details=details, found=records, records=suggested,
        ), file

    if answer.failed:
        return result(UNKNOWN, "The MTA-STS record couldn't be looked up.", [TRY_AGAIN])
    if not records and fetch.status != "ok":
        return result(FAIL, "MTA-STS isn't set up, so incoming email can be sent unencrypted.")
    if not records:
        return result(FAIL, "The policy file is online, but the DNS record that announces it is missing.")
    if len(records) > 1:
        return result(FAIL, "More than one MTA-STS record is published, so senders ignore them all.")
    if not valid_record:
        return result(FAIL, "The MTA-STS record isn't valid.", ["It needs an id of up to 32 letters and numbers."])
    if fetch.status == "error":
        return result(UNKNOWN, "The policy file couldn't be downloaded.", [fetch.problem])
    if fetch.status != "ok":
        return result(FAIL, "Senders can't download the policy file.", [fetch.problem])
    if policy.problems:
        return result(FAIL, "The policy file isn't valid.", policy.problems)
    if policy.mode == "none":
        return result(FAIL, "MTA-STS is turned off in the policy file.")
    if uncovered:
        effect = (
            "Senders that follow the policy won't deliver to them." if policy.mode == "enforce" else ""
        )
        return result(
            FAIL, "The policy file doesn't cover all your mail servers.",
            [f"Missing: {', '.join(uncovered)}.", effect],
        )
    if policy.mode == "testing":
        return result(
            WARNING, "MTA-STS is in testing mode, so insecure delivery is reported but still allowed.",
            ["Switch to enforce once TLS reports show no failures."],
        )
    return result(PASS, "Senders must use a secure connection to your mail servers.")


# --------------------------------------------------------------------------- #
# TLS-RPT
# --------------------------------------------------------------------------- #


def check_tls_rpt(
    domain: str, answer: Answer, *, addresses: list[str], receives_mail: bool, mx_known: bool = True
) -> dict[str, Any]:
    if mx_known and not receives_mail:
        return _result("tls_rpt", NOT_NEEDED, "This domain doesn't receive email.")
    if answer.failed:
        return _result("tls_rpt", UNKNOWN, "The TLS-RPT record couldn't be looked up.", details=[TRY_AGAIN])
    name = f"_smtp._tls.{domain}"
    records = _versioned(answer, "TLSRPTv1")
    targets = ",".join(f"mailto:{address}" for address in addresses) or f"mailto:tls-reports@{domain}"
    note = "" if addresses else "Use a mailbox that you watch."
    suggestion = f"v=TLSRPTv1; rua={targets}"
    if not records:
        return _result(
            "tls_rpt", FAIL, "No TLS-RPT record is published, so you won't hear about insecure or failed delivery.",
            records=[_record(domain, "TXT", name, suggestion, "add", note)],
        )
    if len(records) > 1:
        return _result(
            "tls_rpt", FAIL, "More than one TLS-RPT record is published, so senders ignore them all.", found=records,
            records=[
                _record(domain, "TXT", name, records[0], "published", "Keep this one, or whichever you prefer."),
                *_duplicates(records[1:], "", domain, name),
            ],
        )
    record = records[0]
    targets_published = [item.strip() for item in _tags(record).get("rua", "").split(",") if item.strip()]
    if not _exact_version(record, "TLSRPTv1") or not targets_published or not all(
        re.match(r"(mailto:[^@\s]+@[^@\s]+|https://\S+)$", item, re.IGNORECASE) for item in targets_published
    ):
        return _result(
            "tls_rpt", FAIL, "The TLS-RPT record isn't valid.",
            details=["It needs v=TLSRPTv1 first and an rua that starts with mailto: or https:."], found=records,
            records=[_record(domain, "TXT", name, suggestion, "change", note)],
        )
    here = _addresses(",".join(targets_published))
    elsewhere = bool(addresses) and not any(address.lower() in here for address in addresses)
    if elsewhere:
        combined = _join_tags(_with_reports(_tags(record), addresses))
        suggested = _record(
            domain, "TXT", name, combined, "optional", "Your current record, with reports also sent to MyPortal.",
        )
    else:
        suggested = _record(domain, "TXT", name, record, "published")
    return _result(
        "tls_rpt", PASS, "Reports about failed and insecure delivery are requested.",
        details=["Reports go elsewhere, so they don't appear in MyPortal." if elsewhere else ""],
        found=records, records=[suggested],
    )
