"""Email domain security: DNSSEC, DANE, renewal, BIMI and the lockdown records."""

from datetime import datetime, timedelta

import pytest

from app.services import email_security_advice as advice
from app.services.email_security_rules import ABSENT, LOOKUP_ERROR, Answer

DOMAIN = "example.com"
NOW = datetime(2026, 12, 28, 6, 0)
SIGNED = Answer("absent", secure=True)
TLSA = "3 1 1 " + "ab" * 32
MX = Answer("found", ("0 mx1.example.com.", "10 mx2.example.com."), secure=True)


def found(*values, secure=False):
    return Answer("found", tuple(values), secure=secure)


@pytest.mark.parametrize("ds,dnskey,probe,broken,status", [
    (found("1 13 2 ab"), ABSENT, SIGNED, False, "pass"),
    (found("1 13 2 ab"), ABSENT, ABSENT, False, "warning"),
    (ABSENT, found("257 3 13 ab"), ABSENT, False, "warning"),
    (ABSENT, ABSENT, ABSENT, False, "advice"),
    (found("1 13 2 ab"), LOOKUP_ERROR, LOOKUP_ERROR, True, "fail"),
    (found("1 13 2 ab"), ABSENT, LOOKUP_ERROR, False, "unknown"),
    (LOOKUP_ERROR, ABSENT, ABSENT, False, "unknown"),
    (ABSENT, ABSENT, LOOKUP_ERROR, True, "unknown"),
    (ABSENT, LOOKUP_ERROR, ABSENT, False, "unknown"),
])
def test_dnssec(ds, dnskey, probe, broken, status):
    assert advice.check_dnssec(DOMAIN, ds, dnskey, probe, broken=broken)["status"] == status


def dane(first, second=None, mx=MX, provider=None):
    return advice.check_dane(
        DOMAIN, mx, {"mx1.example.com": first, "mx2.example.com": second or first}, provider=provider)


def test_dane():
    good = found(TLSA, secure=True)
    assert dane(good)["status"] == "pass"
    assert dane(good, ABSENT)["status"] == "warning"
    assert dane(good, found(TLSA))["status"] == "warning"
    assert dane(good, LOOKUP_ERROR)["status"] == "unknown"
    assert dane(ABSENT)["status"] == "advice"
    assert dane(good, mx=Answer("found", MX.values))["status"] == "advice"
    assert dane(good, mx=LOOKUP_ERROR)["status"] == "unknown"
    assert dane(good, mx=found("0 ."))["status"] == "na"
    assert "Enable-SmtpDaneInbound" in dane(ABSENT, provider="microsoft")["details"][0]


@pytest.mark.parametrize("value,usable", [
    (TLSA, True), ("2 0 2 " + "ab" * 64, True), ("3 1 0 abcd", True),
    ("1 1 1 " + "ab" * 32, False), ("3 1 1 abcd", False), ("3 1 9 abcd", False), ("3 1 1", False),
])
def test_usable_dane_records(value, usable):
    assert advice._usable_tlsa(value) is usable


@pytest.mark.parametrize("days,status", [
    (400, "pass"), (31, "pass"), (30, "warning"), (8, "warning"), (7, "fail"), (0, "fail"), (-1, "fail")])
def test_renewal_date(days, status):
    registration = {"status": "available", "statuses": ["active"], "expires_at": NOW + timedelta(days=days)}
    assert advice.check_expiry(DOMAIN, registration, NOW)["status"] == status


def test_renewal_without_a_date():
    active = {"status": "available", "statuses": ["active", "server transfer prohibited"], "expires_at": None}
    assert advice.check_expiry("mail.example.com.au", active, NOW)["status"] == "pass"
    assert advice.check_expiry(DOMAIN, {**active, "statuses": ["server hold"]}, NOW)["status"] == "fail"
    assert advice.check_expiry(DOMAIN, {**active, "statuses": ["pendingDelete"]}, NOW)["status"] == "fail"
    assert advice.check_expiry(DOMAIN, None, NOW)["status"] == "unknown"
    assert advice.check_expiry(DOMAIN, {"status": "unavailable"}, NOW)["status"] == "unknown"


@pytest.mark.parametrize("record,dmarc,status", [
    ("v=BIMI1; l=https://example.com/logo.svg; a=https://example.com/c.pem", "pass", "pass"),
    ("v=BIMI1; l=https://example.com/logo.svg", "warning", "warning"),
    ("v=BIMI1; l=http://example.com/logo.svg", "pass", "warning"),
    ("v=BIMI1; l=; a=", "pass", "na"),
    ("other", "pass", "advice"),
])
def test_bimi(record, dmarc, status):
    check = advice.check_bimi(DOMAIN, found(record), None, dmarc_status=dmarc, sends_mail=True)
    assert check["status"] == status


def test_bimi_is_inherited_and_not_needed_without_sending():
    parent = found("v=BIMI1; l=https://example.com/logo.svg")
    assert advice.check_bimi("mail.example.com", ABSENT, parent, dmarc_status="pass", sends_mail=True)["status"] == "pass"
    assert advice.check_bimi(DOMAIN, ABSENT, None, dmarc_status="pass", sends_mail=False)["status"] == "na"
    assert advice.check_bimi(DOMAIN, LOOKUP_ERROR, None, dmarc_status="pass", sends_mail=True)["status"] == "unknown"


# --------------------------------------------------------------------- lockdown


def lock(mx=ABSENT, root=ABSENT, dmarc=ABSENT, inherited=None, key=ABSENT, addresses=(), domain=DOMAIN):
    return advice.lockdown(domain, mx, root, dmarc, inherited, key, addresses=addresses)


def test_lockdown_is_offered_to_domains_with_no_sign_of_email():
    result = lock(addresses=["dmarc@example.com"])
    assert (result["declared"], result["complete"]) == (False, False)
    assert [(item["type"], item["name"], item["value"]) for item in result["records"]] == [
        ("MX", "example.com", "0 ."),
        ("TXT", "example.com", "v=spf1 -all"),
        ("TXT", "_dmarc.example.com", "v=DMARC1; p=reject; rua=mailto:dmarc@example.com"),
        ("TXT", "*._domainkey.example.com", "v=DKIM1; p="),
    ]


def test_lockdown_is_not_for_domains_that_use_email():
    assert lock(mx=MX) is None
    assert lock(root=found("v=spf1 mx ~all")) is None
    for name in ("mx", "root", "dmarc", "inherited"):
        assert lock(**{name: LOOKUP_ERROR}) is None


def test_lockdown_complete():
    silent = {"mx": found("0 ."), "root": found("v=spf1 -all")}
    result = lock(**silent, dmarc=found("v=DMARC1; p=reject"), key=found("v=DKIM1; p="))
    assert result["complete"] and {item["state"] for item in result["records"]} == {"published"}
    weak = lock(**silent, dmarc=found("v=DMARC1; p=quarantine; pct=5; adkim=s"))
    assert weak["declared"] and not weak["complete"]
    assert (weak["records"][2]["state"], weak["records"][2]["value"]) == ("change", "v=DMARC1; p=reject; adkim=s")
    parent = lock(**silent, inherited=found("v=DMARC1; p=reject"), domain="old.example.com")
    assert parent["complete"] and len(parent["records"]) == 3
