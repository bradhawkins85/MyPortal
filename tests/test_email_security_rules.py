"""Email domain security: how published records are judged and what is suggested."""

import asyncio
import base64

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.services import email_security_rules as rules
from app.services.email_security_rules import ABSENT, LOOKUP_ERROR, Answer, PolicyFetch

DOMAIN = "example.com"
M365_MX = "example-com.mail.protection.outlook.com"
MAILBOX = "dmarc@msp.test"


def found(*values, alias=None):
    return Answer("found", tuple(values), alias)


def _key(bits):
    public = rsa.generate_private_key(public_exponent=65537, key_size=bits).public_key()
    return base64.b64encode(public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode()


KEY_2048 = f"v=DKIM1; k=rsa; p={_key(2048)}"
KEY_1024 = f"v=DKIM1; k=rsa; p={_key(1024)}"


def test_overall_is_the_worst_result_and_ignores_not_needed():
    assert rules.overall([{"status": "pass"}, {"status": "na"}]) == "pass"
    assert rules.overall([{"status": "pass"}, {"status": "unknown"}]) == "unknown"
    assert rules.overall([{"status": "warning"}, {"status": "unknown"}]) == "warning"
    assert rules.overall([{"status": "warning"}, {"status": "fail"}]) == "fail"


def test_advice_never_counts_against_a_domain_unless_something_is_wrong():
    spf = {"key": "spf", "status": "pass"}
    assert rules.overall([spf, {"key": "dnssec", "status": "advice"}]) == "pass"
    assert rules.overall([spf, {"key": "expiry", "status": "unknown"}]) == "pass"
    assert rules.overall([spf, {"key": "expiry", "status": "fail"}]) == "fail"
    assert rules.overall([{"key": "spf", "status": "unknown"}]) == "unknown"


def test_host_is_what_a_dns_control_panel_asks_for():
    assert rules.host_label("example.com", "example.com") == "@"
    assert rules.host_label("_dmarc.example.com", "example.com") == "_dmarc"
    assert rules.host_label("_dmarc.mail.example.com.au", "mail.example.com.au") == "_dmarc.mail"


# --------------------------------------------------------------------------- MX


def test_mx():
    answer = found("10 mx2.example.com.", "0 MX1.example.com.")
    assert rules.mx_hosts(answer) == ["mx1.example.com", "mx2.example.com"]
    up, down = found("203.0.113.1"), ABSENT
    check = lambda one, two: rules.check_mx(DOMAIN, answer, {"mx1.example.com": one, "mx2.example.com": two})
    assert check(up, up)["status"] == "pass"
    assert check(up, down)["status"] == "warning"
    assert check(down, down)["status"] == "fail"
    assert check(up, LOOKUP_ERROR)["status"] == "pass"
    assert rules.check_mx(DOMAIN, LOOKUP_ERROR, {})["status"] == "unknown"
    assert rules.check_mx(DOMAIN, ABSENT, {})["status"] == "warning"
    assert rules.check_mx(DOMAIN, found("0 ."), {})["status"] == "pass"


# -------------------------------------------------------------------------- SPF


def spf(answer, zone=None, provider=None, receives_mail=True):
    zone = zone or {}

    async def lookup(name):
        return zone.get(name, ABSENT)

    return asyncio.run(rules.check_spf(DOMAIN, answer, lookup, provider=provider, receives_mail=receives_mail))


@pytest.mark.parametrize("ending,status", [("-all", "pass"), ("~all", "pass"), ("?all", "fail"), ("+all", "fail"),
                                           ("all", "fail"), ("", "fail")])
def test_spf_ending(ending, status):
    assert spf(found(f"v=spf1 ip4:203.0.113.0/24 {ending}".strip()))["status"] == status


def test_spf_suggestion_keeps_current_senders():
    record = spf(found("v=spf1 include:_spf.a.test ip4:203.0.113.9 ?all"), {"_spf.a.test": found("v=spf1 -all")})
    assert record["records"][0]["value"] == "v=spf1 include:_spf.a.test ip4:203.0.113.9 ~all"
    assert record["records"][0]["state"] == "change"


@pytest.mark.parametrize("provider,receives,value", [
    ("microsoft", True, "v=spf1 include:spf.protection.outlook.com ~all"),
    ("google", True, "v=spf1 include:_spf.google.com ~all"),
    (None, True, "v=spf1 mx ~all"),
    (None, False, "v=spf1 -all"),
])
def test_missing_spf_suggests_the_mail_provider(provider, receives, value):
    result = spf(found("google-site-verification=abc", "v=spf10 nope"), provider=provider, receives_mail=receives)
    assert result["status"] == "fail"
    assert result["records"][0]["value"] == value
    assert result["records"][0]["host"] == "@"


def test_duplicate_spf_records_are_merged_and_the_rest_removed():
    result = spf(found("v=spf1 include:a.test -all", "v=spf1 include:a.test ip4:203.0.113.9 redirect=b.test"))
    assert result["status"] == "fail"
    assert [(item["state"], item["value"]) for item in result["records"]] == [
        ("change", "v=spf1 include:a.test ip4:203.0.113.9 include:b.test ~all"),
        ("remove", "v=spf1 include:a.test -all"),
        ("remove", "v=spf1 include:a.test ip4:203.0.113.9 redirect=b.test"),
    ]


def test_spf_lookup_limit_counts_nested_includes():
    zone = {f"n{i}.test": found("v=spf1 a mx -all") for i in range(4)}
    three = "v=spf1 " + " ".join(f"include:n{i}.test" for i in range(3)) + " a -all"
    assert spf(found(three), zone)["status"] == "pass"  # exactly 10
    four = "v=spf1 " + " ".join(f"include:n{i}.test" for i in range(4)) + " -all"
    result = spf(found(four), zone)
    assert result["status"] == "fail" and "more than 10" in result["summary"]


def test_spf_loops_end_and_broken_parts_fail():
    loop = {"a.test": found("v=spf1 include:b.test -all"), "b.test": found("v=spf1 include:a.test -all")}
    assert spf(found("v=spf1 include:a.test -all"), loop)["status"] == "fail"
    for record in ("v=spf1 include:missing.test -all", "v=spf1 ip4:300.1.1.1 -all", "v=spf1 inclde:a.test -all",
                   "v=spf1 include -all"):
        assert spf(found(record))["status"] == "fail", record


def test_spf_redirect_and_macros():
    assert spf(found("v=spf1 redirect=a.test"), {"a.test": found("v=spf1 mx -all")})["status"] == "pass"
    assert spf(found("v=spf1 exists:%{i}.x.test include:%{d}.x.test ~all"))["status"] == "pass"


def test_spf_lookup_failures_are_never_a_fail():
    assert spf(LOOKUP_ERROR)["status"] == "unknown"
    assert spf(found("v=spf1 include:a.test -all"), {"a.test": LOOKUP_ERROR})["status"] == "unknown"
    assert spf(found("v=spf1 redirect=a.test"), {"a.test": LOOKUP_ERROR})["status"] == "unknown"


# ------------------------------------------------------------------------- DKIM

CNAMES = {"selector1": "selector1-example-com._domainkey.contoso.onmicrosoft.com",
          "selector2": "selector2-example-com._domainkey.contoso.onmicrosoft.com"}


def dkim(keys, provider=None, microsoft=None):
    return rules.check_dkim(DOMAIN, keys, provider=provider, microsoft=microsoft)


def test_dkim_key_found():
    result = dkim({"s1": found(KEY_2048), "s2": ABSENT})
    assert result["status"] == "pass"
    assert result["records"][0]["name"] == "s1._domainkey.example.com"
    assert "1024-bit" in " ".join(dkim({"s1": found(KEY_1024)})["details"])


def test_dkim_alias_is_shown_as_the_cname_to_publish():
    record = dkim({"k1": found(KEY_2048, alias="dkim.mail.test")})["records"][0]
    assert (record["type"], record["value"]) == ("CNAME", "dkim.mail.test")


def test_dkim_not_found_is_not_a_fail_without_microsoft_365():
    result = dkim({"s1": ABSENT, "s2": found("v=DMARC1; p=none"), "s3": found("v=spf1 -all")})
    assert (result["status"], result["label"]) == ("warning", "Not found")
    assert dkim({"s1": LOOKUP_ERROR})["label"] == "Couldn't check"


def test_dkim_is_not_needed_when_spf_says_nothing_sends():
    assert rules.sends_no_mail(found("v=spf1 -all", "other=1"))
    assert not rules.sends_no_mail(found("v=spf1 mx -all"))
    result = rules.check_dkim(DOMAIN, {"s1": ABSENT}, provider=None, sends_mail=False)
    assert result["status"] == "na"


def test_dkim_unusable_keys_fail():
    for value in ("v=DKIM1; p=", "v=DKIM1; p=not*base64", "v=DKIM1; p=QUJD"):
        assert dkim({"s1": found(value)})["status"] == "fail", value


def test_dkim_uses_microsoft_365():
    missing = dkim({"selector1": ABSENT}, "microsoft", {"enabled": False, "cnames": CNAMES})
    assert missing["status"] == "fail"
    assert [(item["type"], item["value"], item["state"]) for item in missing["records"]] == [
        ("CNAME", CNAMES["selector1"], "add"), ("CNAME", CNAMES["selector2"], "add"),
    ]
    keys = {"selector1": found(KEY_2048, alias=CNAMES["selector1"])}
    off = dkim(keys, "microsoft", {"enabled": False, "cnames": CNAMES})
    assert off["status"] == "warning"
    on = dkim(keys, "microsoft", {"enabled": True, "cnames": CNAMES})
    assert on["status"] == "pass"
    assert [item["state"] for item in on["records"]] == ["published", "add"]
    elsewhere = dkim({"s1": found(KEY_2048)}, "microsoft", {"enabled": True, "cnames": CNAMES})
    assert elsewhere["status"] == "fail"


# ------------------------------------------------------------------------ DMARC


def dmarc(answer, inherited=None, addresses=(), authorisations=None, domain=DOMAIN, **options):
    return rules.check_dmarc(
        domain, answer, inherited, addresses=list(addresses), authorisations=authorisations or {}, **options)


@pytest.mark.parametrize("record,status", [
    ("v=DMARC1; p=reject", "pass"),
    ("v=DMARC1;p=quarantine;", "pass"),
    ("v=DMARC1; p=none", "warning"),
    ("v=DMARC1; p=reject; pct=50", "warning"),
    ("v=DMARC1; p=reject; t=y", "warning"),
    ("v=DMARC1; p=reject; sp=none", "warning"),
    ("v=DMARC1; p=reject; np=none", "warning"),
    ("v=DMARC1; rua=mailto:a@b.test", "fail"),
    ("v=DMARC1; p=block", "fail"),
    ("v=dmarc1; p=reject", "fail"),
])
def test_dmarc_policy(record, status):
    assert dmarc(found(record))["status"] == status


def test_missing_dmarc_starts_with_monitoring_and_the_customers_mailbox():
    result = dmarc(ABSENT, addresses=[MAILBOX], authorisations={"msp.test": ABSENT})
    record, authorisation = result["records"]
    assert result["status"] == "fail"
    assert (record["name"], record["value"]) == ("_dmarc.example.com", f"v=DMARC1; p=none; rua=mailto:{MAILBOX}")
    assert authorisation["name"] == "example.com._report._dmarc.msp.test"
    assert authorisation["host"] == "example.com._report._dmarc"
    assert authorisation["value"] == "v=DMARC1" and authorisation["state"] == "add"


def test_monitoring_dmarc_keeps_other_settings_when_strengthened():
    result = dmarc(found("v=DMARC1; p=none; rua=mailto:x@other.test; adkim=s; pct=10"), addresses=[MAILBOX],
                   authorisations={"msp.test": found("v=DMARC1")})
    assert result["records"][0]["value"] == (
        f"v=DMARC1; p=quarantine; rua=mailto:x@other.test,mailto:{MAILBOX}; adkim=s"
    )
    assert result["records"][1]["state"] == "published"


def test_passing_dmarc_only_suggests_the_mailbox():
    inside = dmarc(found(f"v=DMARC1; p=reject; rua=mailto:{MAILBOX}!10m"), addresses=[MAILBOX])
    assert inside["records"][0]["state"] == "published"
    outside = dmarc(found("v=DMARC1; p=reject; rua=mailto:x@other.test"), addresses=[MAILBOX])
    assert (outside["status"], outside["records"][0]["state"]) == ("pass", "optional")


def test_quarantine_passes_and_suggests_reject():
    result = dmarc(found("v=DMARC1; p=quarantine; sp=quarantine; adkim=s"))
    assert result["status"] == "pass"
    assert [(item["state"], item["value"]) for item in result["records"]] == [
        ("optional", "v=DMARC1; p=reject; sp=reject; adkim=s")]
    outside = dmarc(found("v=DMARC1; p=quarantine; rua=mailto:x@other.test"), addresses=[MAILBOX])
    assert MAILBOX in outside["records"][0]["value"]


def test_open_subdomains_are_closed():
    result = dmarc(found("v=DMARC1; p=reject; sp=none; np=none"))
    assert "sp=none, np=none" in result["summary"]
    assert result["records"][0]["value"] == "v=DMARC1; p=reject"


def test_domains_that_never_send_go_straight_to_reject():
    assert dmarc(ABSENT, sends_mail=False)["records"][0]["value"] == "v=DMARC1; p=reject"
    assert dmarc(found("v=DMARC1; p=none"), sends_mail=False)["records"][0]["value"] == "v=DMARC1; p=reject"


def test_duplicate_dmarc_records_fail_and_lookup_errors_do_not():
    result = dmarc(found("v=DMARC1; p=none", "v=DMARC1; p=reject"))
    assert result["status"] == "fail"
    assert [item["state"] for item in result["records"]] == ["published", "remove"]
    assert dmarc(LOOKUP_ERROR)["status"] == "unknown"
    assert dmarc(ABSENT, LOOKUP_ERROR, domain="mail.example.com")["status"] == "unknown"


def test_subdomain_inherits_the_parents_policy():
    inherit = lambda record: dmarc(ABSENT, found(record), domain="mail.example.com")
    result = inherit("v=DMARC1; p=reject")
    assert result["status"] == "pass" and "Inherited from example.com." in result["details"]
    weak = inherit("v=DMARC1; p=reject; sp=none")
    assert weak["status"] == "warning"
    assert (weak["records"][0]["name"], weak["records"][0]["state"]) == ("_dmarc.mail.example.com", "add")


# ---------------------------------------------------------------------- MTA-STS

GOOD_POLICY = f"version: STSv1\nmode: enforce\nmx: *.mail.protection.outlook.com\nmax_age: 604800\n"
STS = "v=STSv1; id=20260101"


def sts(answer=found(STS), fetch=PolicyFetch("ok", GOOD_POLICY), hosts=(M365_MX,), mx_known=True, web=True):
    return rules.check_mta_sts(DOMAIN, answer, fetch, hosts=list(hosts), mx_known=mx_known, web_host_found=web)


def test_mta_sts_enforced_policy_passes_unchanged():
    result, policy = sts()
    assert result["status"] == "pass"
    assert (policy["state"], policy["text"]) == ("published", GOOD_POLICY)
    assert policy["url"] == "https://mta-sts.example.com/.well-known/mta-sts.txt"
    assert result["records"][0]["value"] == STS


def test_missing_mta_sts_gives_a_testing_policy_and_three_steps():
    result, policy = sts(ABSENT, PolicyFetch("missing"), web=False)
    assert result["status"] == "fail"
    assert policy["text"] == f"version: STSv1\r\nmode: testing\r\nmx: {M365_MX}\r\nmax_age: 604800\r\n"
    assert not rules.parse_sts_policy(policy["text"]).problems
    record, web_host = result["records"]
    assert record["name"] == "_mta-sts.example.com"
    assert rules._tags(record["value"])["id"].isalnum()
    assert record == sts(ABSENT, PolicyFetch("missing"), web=False)[0]["records"][0]  # the id is stable
    assert web_host["name"] == "mta-sts.example.com"


def test_testing_mode_needs_attention_and_moves_to_enforce_with_a_new_id():
    result, policy = sts(fetch=PolicyFetch("ok", GOOD_POLICY.replace("enforce", "testing")))
    assert result["status"] == "warning"
    assert (policy["state"], policy["mode"]) == ("change", "enforce")
    assert "*.mail.protection.outlook.com" in policy["text"]
    assert result["records"][0]["state"] == "change" and result["records"][0]["value"] != STS


def test_uncovered_mail_server_fails_and_is_added():
    result, policy = sts(hosts=(M365_MX, "mx.backup.test"))
    assert result["status"] == "fail" and "mx.backup.test" in result["details"][0]
    assert "mx: mx.backup.test" in policy["text"] and "mode: enforce" in policy["text"]


def test_wildcard_covers_one_label_only():
    assert rules.mx_covered("a.example.com", ["*.example.com"])
    assert not rules.mx_covered("a.b.example.com", ["*.example.com"])
    assert not rules.mx_covered("example.com", ["*.example.com"])


@pytest.mark.parametrize("answer,fetch,status", [
    (found("v=STSv1; id=has-dash"), PolicyFetch("ok", GOOD_POLICY), "fail"),
    (found("v=STSv1;"), PolicyFetch("ok", GOOD_POLICY), "fail"),
    (found(STS, "v=STSv1; id=2"), PolicyFetch("ok", GOOD_POLICY), "fail"),
    (ABSENT, PolicyFetch("ok", GOOD_POLICY), "fail"),
    (found(STS), PolicyFetch("missing", problem="HTTP 404"), "fail"),
    (found(STS), PolicyFetch("invalid", problem="certificate"), "fail"),
    (found(STS), PolicyFetch("ok", "<html>Not a policy</html>"), "fail"),
    (found(STS), PolicyFetch("ok", GOOD_POLICY.replace("enforce", "none")), "fail"),
    (found(STS), PolicyFetch("ok", GOOD_POLICY.replace("604800", "99999999")), "fail"),
    (found(STS), PolicyFetch("error", problem="timeout"), "unknown"),
    (LOOKUP_ERROR, PolicyFetch("ok", GOOD_POLICY), "unknown"),
])
def test_mta_sts_problems(answer, fetch, status):
    result, policy = sts(answer, fetch)
    assert result["status"] == status
    assert not rules.parse_sts_policy(policy["text"]).problems


def test_mta_sts_is_not_needed_without_incoming_mail():
    assert sts(ABSENT, PolicyFetch("missing"), hosts=())[0]["status"] == "na"
    assert sts(ABSENT, PolicyFetch("missing"), hosts=(), mx_known=False) [0]["status"] == "unknown"


# ---------------------------------------------------------------------- TLS-RPT


def tls(answer, addresses=(MAILBOX,), receives_mail=True):
    return rules.check_tls_rpt(DOMAIN, answer, addresses=list(addresses), receives_mail=receives_mail)


def test_tls_rpt():
    missing = tls(ABSENT)
    assert missing["status"] == "fail"
    assert missing["records"][0]["name"] == "_smtp._tls.example.com"
    assert missing["records"][0]["value"] == f"v=TLSRPTv1; rua=mailto:{MAILBOX}"
    assert tls(ABSENT, ())["records"][0]["value"] == "v=TLSRPTv1; rua=mailto:tls-reports@example.com"
    assert tls(found(f"v=TLSRPTv1; rua=mailto:{MAILBOX}"))["records"][0]["state"] == "published"
    outside = tls(found("v=TLSRPTv1; rua=https://reports.test/x"))
    assert (outside["status"], outside["records"][0]["state"]) == ("pass", "optional")
    assert outside["records"][0]["value"] == f"v=TLSRPTv1; rua=https://reports.test/x,mailto:{MAILBOX}"
    for bad in ("v=TLSRPTv1;", "v=TLSRPTv1; rua=me@example.com", "v=tlsrptv1; rua=mailto:a@b.test"):
        assert tls(found(bad))["status"] == "fail", bad
    assert tls(found("v=TLSRPTv1; rua=mailto:a@b.test", "v=TLSRPTv1; rua=mailto:c@d.test"))["status"] == "fail"
    assert tls(LOOKUP_ERROR)["status"] == "unknown"
    assert tls(ABSENT, receives_mail=False)["status"] == "na"


def test_long_txt_values_say_they_may_need_splitting():
    record = rules._record(DOMAIN, "TXT", DOMAIN, "x" * 256, "add")
    assert "255 characters" in record["note"]
