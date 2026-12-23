"""Microsoft 365 workflow steps: safe to repeat, and honest about free seats."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.services import m365 as m365_service
from app.services import staff_onboarding_workflows as workflows
from app.services.m365 import M365Error

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def graph(monkeypatch):
    """Records Graph writes and answers reads from ``graph.user`` and ``graph.skus``."""

    class Graph:
        user: dict = {"usageLocation": "AU"}
        skus: list = []
        writes: list = []
        refuse: dict = {}

    Graph.writes = []
    Graph.refuse = {}

    async def _get(_token, url):
        return {"value": Graph.skus} if "subscribedSkus" in url else Graph.user

    async def _write(_token, url, payload=None):
        for part, error in Graph.refuse.items():
            if part in url:
                raise error
        Graph.writes.append((url, payload))
        return {}

    monkeypatch.setattr(
        workflows.m365_service, "acquire_access_token", AsyncMock(return_value="token")
    )
    monkeypatch.setattr(workflows.m365_service, "_graph_get", _get)
    monkeypatch.setattr(workflows.m365_service, "_graph_post", _write)
    monkeypatch.setattr(workflows.m365_service, "_graph_delete", _write)
    return Graph


async def _run(step: dict) -> dict:
    return await workflows._execute_policy_step(
        step=step,
        company_id=1,
        staff={"id": 5, "email": "jane@example.com"},
        policy_config={},
        vars_map={"m365_user_id": "user-1"},
    )


def _sku(sku_id: str, part: str, *, free: int) -> dict:
    return {
        "skuId": sku_id,
        "skuPartNumber": part,
        "consumedUnits": 5,
        "prepaidUnits": {"enabled": 5 + free},
    }


async def test_no_free_seat_pauses_instead_of_failing(graph):
    graph.skus = [_sku("sku-e3", "E3", free=0)]
    with pytest.raises(workflows.LicenseExhaustionError):
        await _run({"type": "assign_licenses", "licenses_csv": "E3"})
    assert graph.writes == []


async def test_licence_already_held_needs_no_seat(graph):
    graph.skus = [_sku("sku-e3", "E3", free=0), _sku("sku-visio", "VISIO", free=1)]
    graph.user = {
        "usageLocation": "AU",
        "licenseAssignmentStates": [{"skuId": "sku-e3", "assignedByGroup": "group-1"}],
    }
    result = await _run({"type": "assign_licenses", "licenses_csv": "E3,VISIO,visio"})

    assert result["licenses_already_held"] == ["E3"]
    assert [payload for _, payload in graph.writes] == [
        {"addLicenses": [{"skuId": "sku-visio"}], "removeLicenses": []}
    ]


async def test_replacing_licences_keeps_wanted_and_group_ones(graph):
    graph.skus = [_sku("sku-e3", "E3", free=0)]
    graph.user = {
        "usageLocation": "AU",
        "licenseAssignmentStates": [
            {"skuId": "sku-e3", "assignedByGroup": None},
            {"skuId": "sku-old", "assignedByGroup": None},
            {"skuId": "sku-group", "assignedByGroup": "group-1"},
        ],
    }
    await _run(
        {"type": "assign_licenses", "licenses_csv": "E3", "remove_existing_licenses": True}
    )
    assert graph.writes[0][1] == {"addLicenses": [], "removeLicenses": ["sku-old"]}


@pytest.mark.parametrize(
    "step",
    [
        {"type": "m365_add_group", "group_id": "group-1"},
        {"type": "m365_add_teams_group_member", "group_ids": ["group-1"]},
        {"type": "add_to_groups", "group_ids_csv": "group-1"},
    ],
)
async def test_already_being_in_a_group_is_not_a_failure(graph, step):
    graph.user = {"groupTypes": []}
    graph.refuse = {
        "/groups/group-1/members/$ref": M365Error(
            "Microsoft Graph POST failed (400): One or more added object references "
            "already exist for the following modified properties: 'members'.",
            http_status=400,
        )
    }
    assert await _run(step)

    graph.refuse = {"/groups/": M365Error("Microsoft Graph POST failed (400)", http_status=400)}
    with pytest.raises(M365Error):
        await _run(step)


async def test_site_access_falls_back_to_the_document_library(graph):
    graph.refuse = {"/sites/site-1/permissions": M365Error("Not supported", http_status=400)}
    result = await _run(
        {"type": "m365_add_sharepoint_site_member", "site_ids": ["site-1"], "site_role": "write"}
    )
    assert result["access_scopes"] == {"site-1": "library"}
    url, payload = graph.writes[0]
    assert url.endswith("/sites/site-1/drive/root/invite")
    assert payload["recipients"] == [{"objectId": "user-1"}]
    assert payload["roles"] == ["write"]


async def test_offboarding_leaves_groups_first_and_skips_group_licences(graph, monkeypatch):
    monkeypatch.setattr(
        workflows,
        "_resolve_staff_m365_user",
        AsyncMock(return_value={"id": "user-1", "userPrincipalName": "jane@example.com"}),
    )
    graph.user = {
        "value": [{"id": "group-1", "groupTypes": []}],
        "licenseAssignmentStates": [
            {"skuId": "sku-direct", "assignedByGroup": None},
            {"skuId": "sku-group", "assignedByGroup": "group-1"},
        ],
    }
    result = await workflows._run_offboarding_step(
        company_id=1,
        staff={"id": 5, "email": "jane@example.com"},
        policy_config={},
        step_config={
            "disable_sign_in": False,
            "revoke_licenses": True,
            "remove_from_groups": True,
        },
        vars_map={"staff": {}},
    )
    assert [url.rsplit("/v1.0", 1)[1] for url, _ in graph.writes] == [
        "/groups/group-1/members/user-1/$ref",
        "/users/user-1/assignLicense",
    ]
    assert graph.writes[1][1]["removeLicenses"] == ["sku-direct"]
    assert result["licenses_removed"] == 1


async def test_user_is_found_by_sign_in_name_when_mail_differs(monkeypatch):
    monkeypatch.setattr(
        workflows.m365_service,
        "get_all_users",
        AsyncMock(
            return_value=[
                {"id": "alias", "mail": "jane@example.com", "userPrincipalName": "old@example.com"},
                {"id": "match", "mail": "j.doe@example.com", "userPrincipalName": "Jane@example.com"},
            ]
        ),
    )
    found = await workflows._resolve_staff_m365_user(1, {"email": "jane@example.com"})
    assert found["id"] == "match"


async def test_hiding_from_the_address_list_uses_exchange(monkeypatch, graph):
    monkeypatch.setattr(
        workflows,
        "_resolve_staff_m365_user",
        AsyncMock(return_value={"id": "user-1", "userPrincipalName": "jane@example.com"}),
    )
    patch = AsyncMock()
    monkeypatch.setattr(workflows, "_graph_patch", patch)
    monkeypatch.setattr(
        m365_service, "_acquire_exo_access_token", AsyncMock(return_value=("exo", "tenant"))
    )
    invoke = AsyncMock(return_value={})
    monkeypatch.setattr(m365_service, "_exo_invoke_command", invoke)

    await _run({"type": "m365_hide_from_gal"})
    invoke.assert_awaited_once_with(
        "exo",
        "tenant",
        "Set-Mailbox",
        {"Identity": "jane@example.com", "HiddenFromAddressListsEnabled": True},
    )
    patch.assert_not_awaited()

    # Someone without a mailbox is hidden in the directory instead.
    invoke.side_effect = M365Error("No mailbox", http_status=404)
    await _run({"type": "m365_hide_from_gal"})
    assert patch.await_args.args[2] == {"showInAddressList": False}
