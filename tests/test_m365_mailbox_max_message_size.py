"""Mailbox send/receive size best practice and Exchange Online remediation."""
from unittest.mock import AsyncMock, patch

import pytest

from app.services import m365_best_practices as service
from app.services.m365 import M365Error

CHECK_ID = "bp_mailbox_max_message_size"
MAX = "150 MB (157,286,400 bytes)"
DEFAULT_SEND = "35 MB (36,700,160 bytes)"
DEFAULT_RECEIVE = "36 MB (37,748,736 bytes)"


def _fake_exo(mailboxes, plans, *, plan_error=None, set_error_for=None, calls=None):
    async def fake(token, tenant, cmdlet, params=None):
        if calls is not None:
            calls.append((cmdlet, params))
        if cmdlet == "Get-Mailbox":
            return {"value": mailboxes}
        if cmdlet == "Get-MailboxPlan":
            if plan_error:
                raise M365Error(plan_error)
            return {"value": plans}
        if set_error_for and params and params.get("Identity") == set_error_for:
            raise M365Error("denied")
        return {}
    return fake


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (MAX, 157_286_400),
        (DEFAULT_SEND, 36_700_160),
        ("150 MB", 157_286_400),
        ("1.5 GB", int(1.5 * 1024 ** 3)),
        (157_286_400, 157_286_400),
        ({"value": MAX}, 157_286_400),
        ("Unlimited", None),
        (None, None),
        (True, None),
    ],
)
def test_parse_exo_size_bytes(value, expected):
    assert service._parse_exo_size_bytes(value) == expected


@pytest.mark.anyio("asyncio")
async def test_check_passes_when_all_at_maximum():
    mailboxes = [{"UserPrincipalName": "a@contoso.com", "MaxSendSize": MAX, "MaxReceiveSize": MAX}]
    plans = [{"DisplayName": "ExchangeOnline", "MaxSendSize": MAX, "MaxReceiveSize": MAX}]
    calls = []
    with patch.object(service, "_exo_invoke_command", side_effect=_fake_exo(mailboxes, plans, calls=calls)):
        result = await service._check_mailbox_max_message_size("token", "tenant")
    assert result["check_id"] == CHECK_ID
    assert result["status"] == "pass"
    get_params = next(p for c, p in calls if c == "Get-Mailbox")
    assert "SharedMailbox" in get_params["Filter"]


@pytest.mark.anyio("asyncio")
async def test_check_fails_for_default_mailbox_and_plan():
    mailboxes = [
        {"UserPrincipalName": "a@contoso.com", "MaxSendSize": MAX, "MaxReceiveSize": MAX},
        {"UserPrincipalName": "b@contoso.com", "MaxSendSize": DEFAULT_SEND, "MaxReceiveSize": MAX},
    ]
    plans = [{"DisplayName": "ExchangeOnline", "MaxSendSize": DEFAULT_SEND, "MaxReceiveSize": DEFAULT_RECEIVE}]
    with patch.object(service, "_exo_invoke_command", side_effect=_fake_exo(mailboxes, plans)):
        result = await service._check_mailbox_max_message_size("token", "tenant")
    assert result["status"] == "fail"
    assert [a["name"] for a in result["affected_accounts"]] == ["b@contoso.com"]
    assert "ExchangeOnline" in result["details"]


@pytest.mark.anyio("asyncio")
async def test_check_evaluates_mailboxes_when_plans_unavailable():
    mailboxes = [{"UserPrincipalName": "a@contoso.com", "MaxSendSize": MAX, "MaxReceiveSize": MAX}]
    with patch.object(service, "_exo_invoke_command", side_effect=_fake_exo(mailboxes, [], plan_error="nope")):
        result = await service._check_mailbox_max_message_size("token", "tenant")
    assert result["status"] == "pass"
    assert "could not be checked" in result["details"]


@pytest.mark.anyio("asyncio")
async def test_check_unknown_on_mailbox_query_error():
    with patch.object(service, "_exo_invoke_command", AsyncMock(side_effect=M365Error("down"))):
        result = await service._check_mailbox_max_message_size("token", "tenant")
    assert result["status"] == "unknown"


@pytest.mark.anyio("asyncio")
async def test_remediation_updates_only_objects_below_maximum():
    mailboxes = [
        {"UserPrincipalName": "a@contoso.com", "MaxSendSize": MAX, "MaxReceiveSize": MAX},
        {"UserPrincipalName": "b@contoso.com", "MaxSendSize": DEFAULT_SEND, "MaxReceiveSize": DEFAULT_RECEIVE},
    ]
    plans = [
        {"Identity": "plan-ok", "MaxSendSize": MAX, "MaxReceiveSize": MAX},
        {"Identity": "plan-low", "MaxSendSize": DEFAULT_SEND, "MaxReceiveSize": DEFAULT_RECEIVE},
    ]
    calls = []
    with patch.object(service, "_exo_invoke_command", side_effect=_fake_exo(mailboxes, plans, calls=calls)):
        ok, message = await service._remediate_mailbox_max_message_size("token", "tenant", 1, CHECK_ID)
    assert ok is True
    sets = [(c, p) for c, p in calls if c.startswith("Set-")]
    assert sets == [
        ("Set-MailboxPlan", {"Identity": "plan-low", "MaxSendSize": "150MB", "MaxReceiveSize": "150MB"}),
        ("Set-Mailbox", {"Identity": "b@contoso.com", "MaxSendSize": "150MB", "MaxReceiveSize": "150MB"}),
    ]
    assert "1 mailbox plan(s) and 1 mailbox(es)" in message


@pytest.mark.anyio("asyncio")
async def test_remediation_reports_failure_but_continues():
    mailboxes = [
        {"UserPrincipalName": "b@contoso.com", "MaxSendSize": DEFAULT_SEND, "MaxReceiveSize": MAX},
        {"UserPrincipalName": "c@contoso.com", "MaxSendSize": DEFAULT_SEND, "MaxReceiveSize": MAX},
    ]
    calls = []
    with patch.object(
        service, "_exo_invoke_command",
        side_effect=_fake_exo(mailboxes, [], set_error_for="b@contoso.com", calls=calls),
    ):
        ok, message = await service._remediate_mailbox_max_message_size("token", "tenant", 1, CHECK_ID)
    assert ok is False
    assert "b@contoso.com" in message
    assert ("Set-Mailbox", {"Identity": "c@contoso.com", "MaxSendSize": "150MB", "MaxReceiveSize": "150MB"}) in calls


def test_catalog_entry():
    entry = {bp["id"]: bp for bp in service._BEST_PRACTICES}[CHECK_ID]
    assert entry["source"] is service._check_mailbox_max_message_size
    assert entry["source_type"] == "exo"
    assert entry["has_remediation"] is True
    assert entry["remediation_type"] == "mailbox_max_message_size_exo"
    assert "150MB" in entry["remediation"]
