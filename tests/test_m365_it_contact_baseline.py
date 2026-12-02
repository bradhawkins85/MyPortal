from unittest.mock import AsyncMock

import pytest

from app.services import m365_best_practices as service
from app.services.m365 import M365Error


@pytest.fixture
def baseline_config(monkeypatch):
    profiles = [
        {"contact": "Hawkins IT", "group": "IT", "alias": "it", "group_hidden": True, "external": "it@msp.example"},
        {"contact": "Hawkins IT Support", "group": "IT Support", "alias": "itsupport", "group_hidden": False, "external": "support@msp.example"},
    ]
    monkeypatch.setattr(service, "_it_baseline_config", lambda: (profiles, "msp.example"))
    return profiles


@pytest.mark.anyio
async def test_it_contact_baseline_remediation_creates_only_missing_objects(monkeypatch, baseline_config):
    async def invoke(_token, _tenant, cmdlet, params=None):
        if cmdlet == "Get-AcceptedDomain":
            return {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]}
        if cmdlet.startswith("Get-"):
            return {"value": []}
        return {"value": []}

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is True
    assert "Created" in message
    calls = [(call.args[2], call.args[3] if len(call.args) > 3 else None) for call in command.await_args_list]
    assert ("New-MailContact", {"Name": "Hawkins IT", "ExternalEmailAddress": "it@msp.example"}) in calls
    assert ("New-DistributionGroup", {
        "Name": "IT Support", "Members": "support@msp.example",
        "PrimarySmtpAddress": "itsupport@customer.example",
        "RequireSenderAuthenticationEnabled": False,
    }) in calls
    assert any(cmdlet == "New-TransportRule" and params["RecipientAddressContainsWords"] == "msp.example"
               for cmdlet, params in calls)


@pytest.mark.anyio
async def test_it_contact_baseline_refuses_to_change_conflicting_existing_object(monkeypatch, baseline_config):
    async def invoke(_token, _tenant, cmdlet, params=None):
        responses = {
            "Get-AcceptedDomain": {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]},
            "Get-MailContact": {"value": [{"Name": "Hawkins IT", "ExternalEmailAddress": "wrong@msp.example", "HiddenFromAddressListsEnabled": True}]},
            "Get-DistributionGroup": {"value": []},
            "Get-Recipient": {"value": []},
            "Get-TransportRule": {"value": []},
        }
        return responses[cmdlet]

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is False
    assert "differs" in message
    assert all(not call.args[2].startswith(("New-", "Set-")) for call in command.await_args_list)


@pytest.mark.anyio
async def test_it_contact_baseline_refuses_to_create_when_recipient_conflicts(monkeypatch, baseline_config):
    async def invoke(_token, _tenant, cmdlet, params=None):
        responses = {
            "Get-AcceptedDomain": {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]},
            "Get-MailContact": {"value": []},
            "Get-DistributionGroup": {"value": []},
            "Get-Recipient": {"value": [{"Name": "Hawkins IT", "RecipientTypeDetails": "UserMailbox"}]},
            "Get-TransportRule": {"value": []},
        }
        return responses[cmdlet]

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is False
    assert "conflicts with an existing Exchange recipient" in message
    assert all(not call.args[2].startswith(("New-", "Set-")) for call in command.await_args_list)


@pytest.mark.anyio
async def test_it_contact_baseline_treats_create_conflict_as_success_after_reinspect(monkeypatch, baseline_config):
    mail_contacts = [
        [{"Name": "Hawkins IT Support", "ExternalEmailAddress": "support@msp.example", "HiddenFromAddressListsEnabled": True}],
        [
            {"Name": "Hawkins IT", "ExternalEmailAddress": "it@msp.example", "HiddenFromAddressListsEnabled": True},
            {"Name": "Hawkins IT Support", "ExternalEmailAddress": "support@msp.example", "HiddenFromAddressListsEnabled": True},
        ],
    ]

    async def invoke(_token, _tenant, cmdlet, params=None):
        if cmdlet == "Get-AcceptedDomain":
            return {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]}
        if cmdlet == "Get-MailContact":
            current = mail_contacts[0]
            if len(mail_contacts) > 1:
                mail_contacts.pop(0)
            return {"value": current}
        if cmdlet == "Get-DistributionGroup":
            return {"value": [
                {"Name": "IT", "PrimarySmtpAddress": "it@customer.example", "HiddenFromAddressListsEnabled": True, "RequireSenderAuthenticationEnabled": False},
                {"Name": "IT Support", "PrimarySmtpAddress": "itsupport@customer.example", "HiddenFromAddressListsEnabled": False, "RequireSenderAuthenticationEnabled": False},
            ]}
        if cmdlet == "Get-DistributionGroupMember":
            group = params["Identity"]
            external = "it@msp.example" if group == "IT" else "support@msp.example"
            return {"value": [{"ExternalEmailAddress": external}]}
        if cmdlet == "Get-Recipient":
            return {"value": []}
        if cmdlet == "Get-TransportRule":
            return {"value": [{
                "Name": service._IT_BASELINE_RULE_NAME,
                "RecipientAddressContainsWords": ["msp.example"],
                "StopRuleProcessing": True,
                "Enabled": True,
            }]}
        if cmdlet == "New-MailContact":
            raise M365Error("Exchange Online New-MailContact failed (409)", http_status=409)
        return {"value": []}

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is True
    assert "Created" in message
    assert any(call.args[2] == "New-MailContact" for call in command.await_args_list)
    assert ("Set-MailContact", {"Identity": "Hawkins IT", "HiddenFromAddressListsEnabled": True}) in [
        (call.args[2], call.args[3] if len(call.args) > 3 else None)
        for call in command.await_args_list
    ]


@pytest.mark.anyio
async def test_it_contact_baseline_treats_group_create_conflict_as_success_after_reinspect(monkeypatch, baseline_config):
    groups = [
        [{"Name": "IT", "PrimarySmtpAddress": "it@customer.example", "HiddenFromAddressListsEnabled": True, "RequireSenderAuthenticationEnabled": False}],
        [
            {"Name": "IT", "PrimarySmtpAddress": "it@customer.example", "HiddenFromAddressListsEnabled": True, "RequireSenderAuthenticationEnabled": False},
            {"Name": "IT Support", "PrimarySmtpAddress": "itsupport@customer.example", "HiddenFromAddressListsEnabled": False, "RequireSenderAuthenticationEnabled": False},
        ],
    ]

    async def invoke(_token, _tenant, cmdlet, params=None):
        if cmdlet == "Get-AcceptedDomain":
            return {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]}
        if cmdlet == "Get-MailContact":
            return {"value": [
                {"Name": "Hawkins IT", "ExternalEmailAddress": "it@msp.example", "HiddenFromAddressListsEnabled": True},
                {"Name": "Hawkins IT Support", "ExternalEmailAddress": "support@msp.example", "HiddenFromAddressListsEnabled": True},
            ]}
        if cmdlet == "Get-DistributionGroup":
            current = groups[0]
            if len(groups) > 1:
                groups.pop(0)
            return {"value": current}
        if cmdlet == "Get-DistributionGroupMember":
            group = params["Identity"]
            external = "it@msp.example" if group == "IT" else "support@msp.example"
            return {"value": [{"ExternalEmailAddress": external}]}
        if cmdlet == "Get-Recipient":
            return {"value": []}
        if cmdlet == "Get-TransportRule":
            return {"value": [{
                "Name": service._IT_BASELINE_RULE_NAME,
                "RecipientAddressContainsWords": ["msp.example"],
                "StopRuleProcessing": True,
                "Enabled": True,
            }]}
        if cmdlet == "New-DistributionGroup":
            raise M365Error("Exchange Online New-DistributionGroup failed (409)", http_status=409)
        return {"value": []}

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is True
    assert "Created" in message
    assert all(
        call.args[2] != "Set-DistributionGroup" for call in command.await_args_list
    )


@pytest.mark.anyio
async def test_it_contact_baseline_returns_structured_error_when_create_conflict_still_missing(monkeypatch, baseline_config):
    async def invoke(_token, _tenant, cmdlet, params=None):
        if cmdlet == "Get-AcceptedDomain":
            return {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]}
        if cmdlet.startswith("Get-"):
            return {"value": []}
        if cmdlet == "New-MailContact":
            raise M365Error("Exchange Online New-MailContact failed (409)", http_status=409)
        return {"value": []}

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is False
    assert "still missing" in message
    assert all(call.args[2] != "Set-MailContact" for call in command.await_args_list)


@pytest.mark.anyio
async def test_it_contact_baseline_rejects_onmicrosoft_default_domain(monkeypatch, baseline_config):
    monkeypatch.setattr(
        service,
        "_exo_invoke_command",
        AsyncMock(return_value={"value": [{
            "Name": "tenant.onmicrosoft.com", "DomainType": "Authoritative", "Default": True
        }]}),
    )

    result = await service._check_it_contact_baseline("token", "tenant")

    assert result["status"] == service.STATUS_FAIL
    assert "onmicrosoft.com" in result["details"]


@pytest.mark.anyio
async def test_it_contact_baseline_retries_hide_while_new_contact_replicates(monkeypatch, baseline_config):
    monkeypatch.setattr(service, "_EXO_REPLICATION_RETRY_DELAYS", (0, 0, 0))
    set_attempts: dict[str, int] = {}

    async def invoke(_token, _tenant, cmdlet, params=None):
        if cmdlet == "Get-AcceptedDomain":
            return {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]}
        if cmdlet in {"Set-MailContact", "Set-DistributionGroup"}:
            key = f'{cmdlet}:{params["Identity"]}'
            set_attempts[key] = set_attempts.get(key, 0) + 1
            if set_attempts[key] < 3:
                raise M365Error(
                    f"Exchange Online {cmdlet} failed (404): object couldn't be found",
                    http_status=404,
                )
        return {"value": []}

    monkeypatch.setattr(service, "_exo_invoke_command", AsyncMock(side_effect=invoke))

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is True, message
    assert set_attempts["Set-MailContact:Hawkins IT"] == 3
    assert set_attempts["Set-DistributionGroup:IT"] == 3
    assert "Set-DistributionGroup:IT Support" not in set_attempts


@pytest.mark.anyio
async def test_it_contact_baseline_hide_gives_up_after_replication_retries(monkeypatch, baseline_config):
    monkeypatch.setattr(service, "_EXO_REPLICATION_RETRY_DELAYS", (0, 0))

    async def invoke(_token, _tenant, cmdlet, params=None):
        if cmdlet == "Get-AcceptedDomain":
            return {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]}
        if cmdlet == "Set-MailContact":
            raise M365Error("Exchange Online Set-MailContact failed (404)", http_status=404)
        return {"value": []}

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    with pytest.raises(M365Error):
        await service._remediate_it_contact_baseline("token", "tenant")
    assert sum(call.args[2] == "Set-MailContact" for call in command.await_args_list) == 3


def _existing_unhidden_baseline(cmdlet, params):
    if cmdlet == "Get-AcceptedDomain":
        return {"value": [{"Name": "customer.example", "DomainType": "Authoritative", "Default": True}]}
    if cmdlet == "Get-MailContact":
        return {"value": [
            {"Name": "Hawkins IT", "ExternalEmailAddress": "SMTP:it@msp.example", "HiddenFromAddressListsEnabled": False},
            {"Name": "Hawkins IT Support", "ExternalEmailAddress": "support@msp.example", "HiddenFromAddressListsEnabled": True},
        ]}
    if cmdlet == "Get-DistributionGroup":
        return {"value": [
            {"Name": "IT", "PrimarySmtpAddress": "it@customer.example", "HiddenFromAddressListsEnabled": False, "RequireSenderAuthenticationEnabled": False},
            {"Name": "IT Support", "PrimarySmtpAddress": "itsupport@customer.example", "HiddenFromAddressListsEnabled": False, "RequireSenderAuthenticationEnabled": False},
        ]}
    if cmdlet == "Get-DistributionGroupMember":
        external = "it@msp.example" if params["Identity"] == "IT" else "support@msp.example"
        return {"value": [{"ExternalEmailAddress": external}]}
    if cmdlet == "Get-TransportRule":
        return {"value": [{
            "Name": service._IT_BASELINE_RULE_NAME,
            "RecipientAddressContainsWords": ["msp.example"],
            "StopRuleProcessing": True,
            "Enabled": True,
        }]}
    return {"value": []}


@pytest.mark.anyio
async def test_it_contact_baseline_check_reports_unhidden_objects(monkeypatch, baseline_config):
    async def invoke(_token, _tenant, cmdlet, params=None):
        return _existing_unhidden_baseline(cmdlet, params)

    monkeypatch.setattr(service, "_exo_invoke_command", AsyncMock(side_effect=invoke))

    result = await service._check_it_contact_baseline("token", "tenant")

    assert result["status"] == service.STATUS_FAIL
    assert "Hawkins IT not hidden" in result["details"]
    assert "lists, IT not hidden" in result["details"]
    assert "differs" not in result["details"]


@pytest.mark.anyio
async def test_it_contact_baseline_hides_existing_matching_objects(monkeypatch, baseline_config):
    async def invoke(_token, _tenant, cmdlet, params=None):
        return _existing_unhidden_baseline(cmdlet, params)

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    success, message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is True
    assert "visibility" in message
    writes = [
        (call.args[2], call.args[3])
        for call in command.await_args_list
        if call.args[2].startswith(("New-", "Set-"))
    ]
    assert writes == [
        ("Set-MailContact", {"Identity": "Hawkins IT", "HiddenFromAddressListsEnabled": True}),
        ("Set-DistributionGroup", {"Identity": "IT", "HiddenFromAddressListsEnabled": True}),
    ]


@pytest.mark.anyio
async def test_it_contact_baseline_shows_hidden_it_support_group_in_gal(monkeypatch, baseline_config):
    async def invoke(_token, _tenant, cmdlet, params=None):
        response = _existing_unhidden_baseline(cmdlet, params)
        if cmdlet in {"Get-MailContact", "Get-DistributionGroup"}:
            for row in response["value"]:
                row["HiddenFromAddressListsEnabled"] = True
        return response

    command = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(service, "_exo_invoke_command", command)

    result = await service._check_it_contact_baseline("token", "tenant")
    assert result["status"] == service.STATUS_FAIL
    assert "IT Support not shown in the address lists" in result["details"]

    success, _message = await service._remediate_it_contact_baseline("token", "tenant")

    assert success is True
    writes = [
        (call.args[2], call.args[3])
        for call in command.await_args_list
        if call.args[2].startswith(("New-", "Set-"))
    ]
    assert writes == [
        ("Set-DistributionGroup", {"Identity": "IT Support", "HiddenFromAddressListsEnabled": False}),
    ]


def test_it_baseline_config_keeps_only_it_support_group_in_gal():
    profiles, _words = service._it_baseline_config()
    by_group = {profile["group"]: profile["group_hidden"] for profile in profiles}
    assert by_group == {"IT": True, "IT Support": False}
