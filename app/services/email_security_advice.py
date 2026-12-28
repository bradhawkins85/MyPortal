"""Advisory rules for the email domain security page.

DNSSEC, DANE, domain renewal and BIMI, plus the lockdown records for a domain
that isn't used for email. Like :mod:`app.services.email_security_rules`,
nothing here touches the network or the database.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app.services.email_security_rules import (
    FAIL,
    NOT_NEEDED,
    NOT_SET_UP,
    PASS,
    TRY_AGAIN,
    UNKNOWN,
    WARNING,
    Answer,
    _exact_version,
    _join_tags,
    _record,
    _result,
    _spf_records,
    _tags,
    _versioned,
    _with_reports,
    mx_hosts,
    organisational_domain,
    sends_no_mail,
)

RENEWAL_WARNING_DAYS = 30
RENEWAL_FAIL_DAYS = 7


# --------------------------------------------------------------------------- #
# DNSSEC
# --------------------------------------------------------------------------- #


def check_dnssec(domain: str, ds: Answer, dnskey: Answer, probe: Answer, *, broken: bool) -> dict[str, Any]:
    """Check DNSSEC from the registry's DS record and an answer for ``domain``.

    ``broken`` means the domain only resolves with validation turned off.
    """
    zone = organisational_domain(domain)
    found = [f"{zone}  DS {value}" for value in ds.values]
    if broken and ds.status != "absent":
        return _result(
            "dnssec", FAIL, "The DNSSEC signatures are broken, so many providers can't look up this domain at all.",
            details=[
                "This usually happens when a domain moves to another DNS host while the old DS record stays at the registrar.",
                f"At the registrar for {zone}, remove the DS record or replace it with the one your DNS host gives you now.",
            ],
            found=found,
        )
    if ds.failed or probe.failed or (not ds.values and dnskey.failed):
        return _result("dnssec", UNKNOWN, "DNSSEC couldn't be looked up.", details=[TRY_AGAIN])
    if ds.values and probe.secure:
        return _result("dnssec", PASS, "DNS answers for this domain are signed and verified.", found=found)
    if ds.values:
        return _result(
            "dnssec", WARNING, "DNSSEC is set up, but the answers can't be verified.",
            details=["Ask your DNS host whether the domain is signed and which DS record the registrar should have."],
            found=found,
        )
    if dnskey.values:
        return _result(
            "dnssec", WARNING, "DNSSEC is on at your DNS host, but the registrar doesn't have the DS record.",
            details=[f"Copy the DS record from your DNS host to the registrar for {zone}. Until then, DNSSEC does nothing."],
        )
    return _result(
        "dnssec", NOT_SET_UP, "DNS answers for this domain aren't signed, so they could be forged.",
        details=["If your DNS host supports DNSSEC, turn it on there, then add the DS record it gives you at your registrar."],
    )


# --------------------------------------------------------------------------- #
# DANE
# --------------------------------------------------------------------------- #

_DIGEST_LENGTHS = {"1": 64, "2": 128}


def tlsa_name(host: str) -> str:
    return f"_25._tcp.{host}"


def _usable_tlsa(value: str) -> bool:
    """Whether mail servers can use a TLSA record (RFC 7672: usage 2 or 3 only)."""
    parts = value.split()
    if len(parts) < 4:
        return False
    usage, selector, matching, data = parts[0], parts[1], parts[2], "".join(parts[3:])
    if usage not in {"2", "3"} or selector not in {"0", "1"} or not re.fullmatch(r"[0-9a-fA-F]+", data):
        return False
    return matching == "0" or len(data) == _DIGEST_LENGTHS.get(matching)


def check_dane(domain: str, mx: Answer, tlsa: Mapping[str, Answer], *, provider: str | None) -> dict[str, Any]:
    """Check the TLSA records of every mail server in ``mx`` (host to answer)."""
    if mx.failed:
        return _result("dane", UNKNOWN, "The mail servers couldn't be looked up.", details=[TRY_AGAIN])
    hosts = mx_hosts(mx)
    if not hosts:
        return _result("dane", NOT_NEEDED, "This domain doesn't receive email.")
    published = [host for host in hosts if tlsa[host].values]
    found = [f"{tlsa_name(host)}  TLSA {value}" for host in published for value in tlsa[host].values]
    if published and not mx.secure:
        return _result(
            "dane", NOT_SET_UP, "Your mail servers support DANE, but senders only use it once this domain has DNSSEC.",
            found=found,
        )
    if any(tlsa[host].failed for host in hosts):
        return _result("dane", UNKNOWN, "The DANE records couldn't be looked up.", details=[TRY_AGAIN], found=found)
    if not published:
        guidance = (
            "Microsoft 365 supports DANE. Turn on DNSSEC for this domain at your DNS host first. Then, in Exchange Online "
            "PowerShell, run Enable-DnssecForVerifiedDomain, change the MX record to the one it gives you, and run "
            "Enable-SmtpDaneInbound."
            if provider == "microsoft" else
            "Your email provider publishes these records, so ask whether it supports DANE."
        )
        return _result(
            "dane", NOT_SET_UP, "DNS doesn't tell senders which certificates your mail servers use.",
            details=[guidance, "MTA-STS protects delivery in a similar way, so set that up first."],
        )
    problems = [
        f"{host}: {problem}" for host in hosts
        if (problem := _dane_problem(tlsa[host]))
    ]
    if problems:
        return _result(
            "dane", WARNING, "DANE doesn't protect all your mail servers.", details=problems, found=found,
        )
    return _result(
        "dane", PASS, "Senders that support DANE verify your mail servers before they deliver.",
        details=["This checks that the records are published and signed, not that they match the servers' certificates."],
        found=found,
    )


def _dane_problem(answer: Answer) -> str:
    if not answer.values:
        return "no DANE record is published."
    if not answer.secure:
        return "the record isn't signed with DNSSEC, so senders ignore it."
    if not any(_usable_tlsa(value) for value in answer.values):
        return "the record isn't a kind that mail servers can use."
    return ""


# --------------------------------------------------------------------------- #
# Domain renewal
# --------------------------------------------------------------------------- #


def check_expiry(domain: str, registration: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """Check when the registration of ``domain`` ends. ``None`` means the lookup failed."""
    zone = organisational_domain(domain)
    if registration is None or registration.get("status") != "available":
        return _result("expiry", UNKNOWN, f"The registration of {zone} couldn't be looked up.", details=[
            "Not every registry answers these lookups. Check the renewal date with your registrar.",
        ])
    statuses = {re.sub(r"[^a-z]", "", str(status).lower()) for status in registration.get("statuses") or []}
    expires = registration.get("expires_at")
    until = f"{expires.day} {expires:%B %Y}" if expires else ""
    details = ["If it lapses, all email and websites on the domain stop, and someone else can register it."]
    if statuses & {"serverhold", "clienthold", "redemptionperiod", "pendingdelete"}:
        return _result(
            "expiry", FAIL, f"The registry has suspended {zone}, so its email and websites don't work.",
            details=[
                "This usually means that it wasn't renewed or that the owner's details need confirming. Contact your registrar now.",
            ],
        )
    if not expires:
        return _result(
            "expiry", PASS, f"{zone} is registered. Its registry doesn't publish the renewal date.",
            details=["Check the date with your registrar, and turn on automatic renewal."],
        )
    days = (expires - now).days
    if expires <= now:
        return _result("expiry", FAIL, f"The registration of {zone} ended on {until}.", details=details)
    if days <= RENEWAL_WARNING_DAYS:
        left = "today" if days == 0 else "in 1 day" if days == 1 else f"in {days} days"
        return _result(
            "expiry", FAIL if days <= RENEWAL_FAIL_DAYS else WARNING,
            f"The registration of {zone} ends {left}, on {until}.",
            details=["If it renews automatically, check that the payment details are right.", *details],
        )
    return _result("expiry", PASS, f"{zone} is registered until {until}.")


# --------------------------------------------------------------------------- #
# BIMI
# --------------------------------------------------------------------------- #


def check_bimi(
    domain: str, answer: Answer, inherited: Answer | None, *, dmarc_status: str, sends_mail: bool
) -> dict[str, Any]:
    """Check ``default._bimi.<domain>``, or the parent domain's record."""
    if not sends_mail:
        return _result("bimi", NOT_NEEDED, "The SPF record says this domain never sends email.")
    if not answer.failed and not _versioned(answer, "BIMI1") and inherited is not None:
        answer = inherited
    if answer.failed:
        return _result("bimi", UNKNOWN, "The BIMI record couldn't be looked up.", details=[TRY_AGAIN])
    records = _versioned(answer, "BIMI1")
    enforced = dmarc_status == PASS
    if not records:
        return _result(
            "bimi", NOT_SET_UP, "Your logo doesn't show beside your email.",
            details=[
                "This is about branding, not security. Gmail and Apple Mail need a paid certificate for the logo, and Outlook doesn't show it.",
                "" if enforced else "DMARC must be set to quarantine or reject first.",
            ],
        )
    tags = _tags(records[0])
    logo, certificate = tags.get("l", ""), tags.get("a", "")
    if len(records) == 1 and _exact_version(records[0], "BIMI1") and "l" in tags and not logo and not certificate:
        return _result("bimi", NOT_NEEDED, "This domain has chosen not to show a logo.", found=records)
    if len(records) > 1 or not _exact_version(records[0], "BIMI1") or not re.match(r"https://\S+$", logo, re.IGNORECASE):
        return _result(
            "bimi", WARNING, "The BIMI record isn't valid, so your logo doesn't show.",
            details=["There must be one record, with v=BIMI1 first and the logo's https address (l)."], found=records,
        )
    if not enforced:
        return _result(
            "bimi", WARNING, "Your logo doesn't show, because DMARC isn't set to quarantine or reject for all email.",
            found=records,
        )
    return _result(
        "bimi", PASS, "Your logo is published for email apps that support it.",
        details=["" if certificate else "Gmail and Apple Mail only show it with a certificate (a), which this record doesn't have."],
        found=records,
    )


# --------------------------------------------------------------------------- #
# Domains that aren't used for email
# --------------------------------------------------------------------------- #


def lockdown(
    domain: str, mx: Answer, root: Answer, dmarc: Answer, inherited: Answer | None, wildcard_key: Answer,
    *, addresses: Iterable[str],
) -> dict[str, Any] | None:
    """Every record that says a domain isn't used for email, or ``None`` if it is.

    ``declared`` is whether the domain already says so in its MX or SPF record.
    """
    if mx.failed or root.failed or dmarc.failed or (inherited is not None and inherited.failed) or mx_hosts(mx):
        return None
    silent = sends_no_mail(root)
    if _spf_records(root) and not silent:
        return None

    own = _versioned(dmarc, "DMARC1")
    tags = _tags(own[0]) if own else {}
    if own:
        rejects = len(own) == 1 and tags.get("p", "").lower() == "reject" and tags.get("sp", "reject").lower() == "reject"
    else:
        parent = _versioned(inherited, "DMARC1") if inherited is not None else []
        inherited_tags = _tags(parent[0]) if len(parent) == 1 else {}
        rejects = (inherited_tags.get("sp") or inherited_tags.get("p", "")).lower() == "reject"
    policy = _join_tags(_with_reports(
        {**{key: value for key, value in tags.items() if key not in {"sp", "np", "pct", "t"}}, "v": "DMARC1", "p": "reject"},
        addresses,
    ))
    revoked = any(_tags(value).get("p") == "" for value in wildcard_key.values)
    records = [
        _record(domain, "MX", domain, "0 .", "published" if mx.values else "add", "Says that it doesn't receive email."),
        _record(domain, "TXT", domain, "v=spf1 -all", "published" if silent else "add", "Says that nothing sends email for it."),
        *([] if rejects and not own else [_record(
            domain, "TXT", f"_dmarc.{domain}", own[0] if rejects else policy,
            "published" if rejects else "change" if own else "add", "Tells receivers to refuse faked email.",
        )]),
        _record(
            domain, "TXT", f"*._domainkey.{domain}", "v=DKIM1; p=", "published" if revoked else "optional",
            "Says that no signature is valid.",
        ),
    ]
    return {
        "declared": bool(mx.values) or silent,
        "complete": bool(mx.values) and silent and rejects,
        "records": records,
    }
