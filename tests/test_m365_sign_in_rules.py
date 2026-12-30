"""Microsoft 365 sign-in alerts: which log entries become alerts."""

from datetime import datetime, timedelta

import pytest

from app.core.countries import country_name, country_names
from app.services import m365_sign_in_rules as rules

NOW = datetime(2026, 12, 30, 6, 0)


def sign_in(user="ann", country="AU", code=0, minutes=0, ip="203.0.113.5"):
    return rules.read_sign_in({
        "createdDateTime": (NOW + timedelta(minutes=minutes)).isoformat() + ".1234567Z", "userId": user,
        "userDisplayName": user.title(), "userPrincipalName": f"{user}@example.com", "ipAddress": ip,
        "appDisplayName": "Outlook", "status": {"errorCode": code},
        "location": {"city": "Somewhere", "countryOrRegion": country},
    })


def audit(activity, targets, *, result="success", user="boss@example.com", app=None, at="2026-12-30T05:00:00Z"):
    return {"activityDisplayName": activity, "activityDateTime": at, "result": result, "targetResources": targets,
            "initiatedBy": {"user": {"userPrincipalName": user} if user else None, "app": {"displayName": app} if app else None}}


ANN = {"type": "User", "id": "ann", "userPrincipalName": "Ann@example.com", "displayName": None}


def with_role(name):
    return {**ANN, "modifiedProperties": [{"displayName": "Role.DisplayName", "newValue": f'"{name}"'}]}


def test_country_names():
    assert country_name("AU") == "Australia" and country_name("GB") == "United Kingdom" and country_name("ZZ") == "ZZ"
    assert len(country_names()) > 240 and all(len(code) == 2 for code in country_names())


# ------------------------------------------------------------------ countries


def test_a_country_new_to_the_person_is_reported_once():
    found = rules.new_countries(
        [sign_in(country="NG", minutes=5), sign_in(country="NG", minutes=9), sign_in()], {"ann": {"AU"}}, set())
    assert [(item.user_id, item.occurred_at) for item in found] == [("ann", NOW + timedelta(minutes=5))]
    assert found[0].summary == "Signed in from Nigeria for the first time."
    assert found[0].details == {"Where": "Somewhere, Nigeria", "IP address": "203.0.113.5", "App": "Outlook"}


@pytest.mark.parametrize("entry,expected", [
    (sign_in(country="NG", code=50126), set()),   # didn't get in
    (sign_in(country="NG", code=None), set()),    # unknown result
    (sign_in(country=""), set()),                 # no location
    (sign_in(country="NZ"), {"NZ"}),              # the company expects it
])
def test_ordinary_sign_ins_are_not_reported(entry, expected):
    assert rules.new_countries([entry], {"ann": {"AU"}}, expected) == []


def test_someone_never_seen_is_compared_with_the_company():
    known = {"bob": {"AU"}, "cat": {"AU", "NZ"}, "dan": {"NZ", "NG"}}
    assert rules.usual_countries(known) == {"AU", "NZ"}
    assert rules.new_countries([sign_in(country="NZ")], known, set()) == []
    assert len(rules.new_countries([sign_in(country="NG")], known, set())) == 1


def test_a_single_person_company_has_a_usual_country():
    assert rules.usual_countries({"bob": {"AU"}}) == {"AU"}
    assert rules.usual_countries({}) == set()


# ------------------------------------------------------------ wrong passwords


def failures(count, ip="198.51.100.9", start=0):
    return [sign_in(code=50126, minutes=start + index, ip=ip) for index in range(count)]


def test_success_after_many_wrong_passwords():
    entries = failures(10) + [sign_in(minutes=20, ip="198.51.100.9"), sign_in(minutes=21, ip="198.51.100.9")]
    found = rules.guessed_passwords(reversed(entries))
    assert [item.summary for item in found] == ["Signed in after 10 wrong passwords from the same address within an hour."]


@pytest.mark.parametrize("entries", [
    failures(9) + [sign_in(minutes=20, ip="198.51.100.9")],
    failures(10) + [sign_in(minutes=20, ip="203.0.113.5")],        # the real person, elsewhere
    failures(10) + [sign_in(minutes=90, ip="198.51.100.9")],       # much later
    failures(10) + [sign_in(minutes=20, ip="198.51.100.9", code=50076)],
    failures(10, ip="") + [sign_in(minutes=20, ip="")],
])
def test_other_wrong_passwords_are_not_reported(entries):
    assert rules.guessed_passwords(entries) == []


# ------------------------------------------------------------- administrators


def test_new_administrator_logged_twice_is_one_alert():
    records = [
        audit("Add member to role", [with_role("Company Administrator")]),
        audit("Add member to role in PIM completed (permanent)",
              [{"type": "Role", "id": "r", "displayName": "Global Administrator"}, {**ANN, "displayName": "Ann"}]),
    ]
    found = rules.new_administrators(records)
    assert [(item.summary, item.principal_name, item.details) for item in found] == [
        ("Given the Global Administrator role.", "ann@example.com", {"By": "boss@example.com"})]


@pytest.mark.parametrize("record", [
    audit("Add member to role", [with_role("Global Administrator")], result="failure"),
    audit("Add member to role", [with_role("Global Administrator")], user=None, app="MS-PIM"),
    audit("Add member to role completed (PIM activation)", [ANN]),
    audit("Remove member from role", [ANN]),
    audit("Add member to role", [{"type": "ServicePrincipal", "id": "app"}]),
    audit("Add member to role", [ANN], at="nonsense"),
])
def test_other_role_activity_is_not_reported(record):
    assert rules.new_administrators([record]) == []


# ------------------------------------------------------------------------ MFA


def test_mfa_changes():
    found = rules.mfa_changes([
        audit("Disable Strong Authentication", [ANN]), audit("Admin deleted security info", [ANN]),
        audit("User registered security info", [ANN]), audit("User deleted security info", [ANN], result="failure"),
    ])
    assert [(item.summary, check) for item, check in found] == [
        ("Per-user MFA was turned off.", False), ("The last MFA method was deleted, so only a password is left.", True)]


def test_password_and_recovery_email_are_not_mfa():
    password = {"@odata.type": "#microsoft.graph.passwordAuthenticationMethod"}
    email = {"@odata.type": "#microsoft.graph.emailAuthenticationMethod"}
    phone = {"@odata.type": "#microsoft.graph.phoneAuthenticationMethod"}
    assert not rules.has_mfa_method([password, email])
    assert rules.has_mfa_method([password, phone])


# ----------------------------------------------------------------------- risk


def test_risky_users():
    def user(**changes):
        return {"id": "ann", "riskState": "atRisk", "riskLevel": "high", "userDisplayName": "Ann",
                "riskLastUpdatedDateTime": "2026-12-30T05:00:00Z", **changes}

    since = NOW - timedelta(days=1)
    assert [item.summary for item in rules.risky_users([user()], since)] == ["Microsoft rates this account as high risk."]
    assert rules.risky_users([user(riskState="confirmedCompromised", riskLevel="hidden")], since)
    for changes in ({"riskLevel": "low"}, {"riskState": "remediated"}, {"isDeleted": True},
                    {"riskLastUpdatedDateTime": "2026-12-01T05:00:00Z"}):
        assert rules.risky_users([user(**changes)], since) == []


# ----------------------------------------------------------------- forwarding


PERSON = {"id": "ann", "displayName": "Ann", "userPrincipalName": "ann@example.com"}


def inbox_rule(*addresses, action="forwardTo", **changes):
    return {"id": "r1", "displayName": ".", "isEnabled": True,
            "actions": {action: [{"emailAddress": {"address": address}} for address in addresses]}, **changes}


@pytest.mark.parametrize("action", ["forwardTo", "redirectTo", "forwardAsAttachmentTo"])
def test_rules_that_forward_outside(action):
    found = rules.forwarding_rules(PERSON, [inbox_rule("bob@example.com", "Thief@evil.test", action=action)], {"example.com"}, NOW)
    assert [(item.summary, item.details) for item in found] == [
        ("An inbox rule sends email to thief@evil.test.", {"To": "thief@evil.test", "Rule": "."})]


@pytest.mark.parametrize("rule", [
    inbox_rule("bob@example.com"), inbox_rule("/O=EXCHANGELABS/OU=X/CN=BOB"), inbox_rule("thief@evil.test", isEnabled=False),
    {"id": "r2", "actions": None}, {"id": "r3", "actions": {"moveToFolder": "x"}},
])
def test_other_inbox_rules_are_not_reported(rule):
    assert rules.forwarding_rules(PERSON, [rule], {"example.com"}, NOW) == []


def test_a_changed_address_is_a_new_alert():
    first, second = (rules.forwarding_rules(PERSON, [inbox_rule(address)], set(), NOW)[0].key for address in ("a@x.test", "b@x.test"))
    assert first != second


def test_mailbox_forwarding():
    mailbox = {"UserPrincipalName": "ann@example.com", "DisplayName": "Ann", "ForwardingSmtpAddress": "smtp:thief@evil.test"}
    assert rules.mailbox_forwarding(mailbox, {"example.com"}, NOW).summary == "The mailbox sends email to thief@evil.test."
    assert rules.mailbox_forwarding(mailbox, {"evil.test"}, NOW) is None
    assert rules.mailbox_forwarding({**mailbox, "ForwardingSmtpAddress": None}, set(), NOW) is None
