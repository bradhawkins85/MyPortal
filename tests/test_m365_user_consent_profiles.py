"""User consent best practice: global profile switch and company overrides."""
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.services import m365_access_baseline
from app.services import m365_best_practices as service
from tests.test_m365_best_practices_template import _render_best_practices_settings

_GRAPH_SP = {
    "id": "graph-sp",
    "oauth2PermissionScopes": [
        {"id": f"id-{name}", "value": name}
        for name in ("openid", "email", "profile", "User.Read", "offline_access", "Mail.Read")
    ],
}
_LOW_POLICY = "ManagePermissionGrantsForSelf.microsoft-user-default-low"


def _auth(*policies):
    return {"defaultUserRolePermissions": {"permissionGrantPoliciesAssigned": list(policies)}}


def _low(*names):
    return [
        {"id": f"c-{name}", "permissionName": name, "classification": "low"}
        for name in names
    ]


def test_user_consent_controls_are_alternatives_with_no_consent_as_default():
    catalog = {item["id"]: item for item in service._BEST_PRACTICES}
    disallowed = catalog["bp_user_consent_apps_disallowed"]
    verified = catalog["bp_user_consent_verified_publishers_low_impact"]

    assert disallowed["alternative_group"] == verified["alternative_group"] == "entra_user_consent"
    assert disallowed["default_enabled"] is True
    assert verified["default_enabled"] is False
    assert verified["has_remediation"] is True
    assert service._DEFAULT_POLICY_PROFILES["entra_user_consent"] == "no_user_consent"
    assert service.LOW_IMPACT_USER_CONSENT_PERMISSIONS == (
        "openid", "email", "profile", "User.Read", "offline_access",
    )


def test_both_user_consent_profiles_cannot_be_enabled_globally():
    with pytest.raises(ValueError, match="Conflicting policy controls"):
        service._validate_policy_selection({
            "bp_user_consent_apps_disallowed",
            "bp_user_consent_verified_publishers_low_impact",
        })


def test_company_override_swaps_the_globally_selected_profile():
    enabled = {"bp_user_consent_apps_disallowed", "bp_email_otp_disabled"}
    result = service._apply_policy_profile_overrides(
        enabled, {"entra_user_consent": "verified_publishers_low_impact"}
    )
    assert result == {"bp_user_consent_verified_publishers_low_impact", "bp_email_otp_disabled"}
    # Unknown profiles leave the global choice in place.
    assert service._apply_policy_profile_overrides(enabled, {"entra_user_consent": "bogus"}) == enabled


@pytest.mark.anyio("asyncio")
async def test_get_enabled_check_ids_applies_company_override():
    with patch.object(service.bp_repo, "get_settings_map", AsyncMock(return_value={})), patch.object(
        service.bp_repo,
        "get_company_policy_profiles",
        AsyncMock(return_value={"entra_user_consent": "verified_publishers_low_impact"}),
    ):
        global_ids = await service.get_enabled_check_ids()
        company_ids = await service.get_enabled_check_ids(7)
    assert "bp_user_consent_apps_disallowed" in global_ids
    assert "bp_user_consent_verified_publishers_low_impact" not in global_ids
    assert "bp_user_consent_apps_disallowed" not in company_ids
    assert "bp_user_consent_verified_publishers_low_impact" in company_ids


@pytest.mark.anyio("asyncio")
async def test_save_company_policy_profiles_drops_unknown_choices():
    saved = AsyncMock()
    with patch.object(service.bp_repo, "set_company_policy_profiles", saved):
        await service.save_company_policy_profiles(3, {
            "entra_user_consent": "verified_publishers_low_impact",
            "teams_global_lobby": "nope",
            "made_up_group": "x",
        })
    saved.assert_awaited_once_with(3, {"entra_user_consent": "verified_publishers_low_impact"})


@pytest.mark.anyio("asyncio")
async def test_list_policy_groups_reports_global_and_company_choice():
    with patch.object(service.bp_repo, "get_settings_map", AsyncMock(return_value={})), patch.object(
        service.bp_repo,
        "get_company_policy_profiles",
        AsyncMock(return_value={"entra_user_consent": "verified_publishers_low_impact"}),
    ):
        groups = {g["group"]: g for g in await service.list_policy_groups(1)}
    consent = groups["entra_user_consent"]
    assert consent["label"] == "User consent to apps"
    assert consent["global_label"] == "Do not allow user consent"
    assert consent["company_profile"] == "verified_publishers_low_impact"
    assert {o["profile"] for o in consent["options"]} == {
        "no_user_consent", "verified_publishers_low_impact",
    }


async def _run_check(auth, classifications):
    async def fake_get(_token, url):
        if url == service._AUTHORIZATION_POLICY_URL:
            return auth
        return _GRAPH_SP

    with patch.object(service, "_graph_get", AsyncMock(side_effect=fake_get)), patch.object(
        service, "_graph_get_all", AsyncMock(return_value=classifications)
    ):
        return await service._check_user_consent_verified_publishers_low_impact("token")


@pytest.mark.anyio("asyncio")
async def test_verified_publisher_check_passes_with_approved_low_impact_list():
    result = await _run_check(
        _auth(_LOW_POLICY, "ManagePermissionGrantsForOwnedResource.microsoft-dynamically-managed-permissions-for-team"),
        _low("openid", "email", "profile", "User.Read", "offline_access"),
    )
    assert result["status"] == "pass"


@pytest.mark.anyio("asyncio")
async def test_verified_publisher_check_fails_when_consent_is_disabled():
    result = await _run_check(_auth(), _low("openid"))
    assert result["status"] == "fail"
    assert "Do not allow user consent" in result["details"]


@pytest.mark.anyio("asyncio")
async def test_verified_publisher_check_fails_on_classification_drift():
    result = await _run_check(
        _auth(_LOW_POLICY), _low("openid", "email", "profile", "User.Read", "Mail.Read")
    )
    assert result["status"] == "fail"
    assert "offline_access" in result["details"]
    assert "Mail.Read" in result["details"]


@pytest.mark.anyio("asyncio")
async def test_remediation_fixes_classifications_before_setting_consent_policy():
    calls = []
    existing = _low("openid", "Mail.Read") + [
        {"id": "c-email", "permissionName": "email", "classification": "medium"},
    ]

    async def fake_get(_token, url):
        if url == service._AUTHORIZATION_POLICY_URL:
            return _auth(
                "ManagePermissionGrantsForSelf.microsoft-user-default-legacy",
                "ManagePermissionGrantsForOwnedResource.team",
            )
        return _GRAPH_SP

    async def record(kind):
        async def _inner(_token, url, payload=None):
            calls.append((kind, url, payload))
            return {}
        return _inner

    with patch.object(service, "_graph_get", AsyncMock(side_effect=fake_get)), patch.object(
        service, "_graph_get_all", AsyncMock(return_value=existing)
    ), patch.object(service, "_graph_delete", side_effect=await record("delete")), patch.object(
        service, "_graph_post", side_effect=await record("post")
    ), patch.object(service, "_graph_patch", side_effect=await record("patch")):
        success, message = await service._remediate_user_consent_low_impact("token")

    assert success is True
    deleted = {url.rsplit("/", 1)[-1] for kind, url, _ in calls if kind == "delete"}
    assert deleted == {"c-Mail.Read", "c-email"}
    posted = [payload["permissionName"] for kind, _, payload in calls if kind == "post"]
    assert posted == ["email", "profile", "User.Read", "offline_access"]
    assert all(p["classification"] == "low" for k, _, p in calls if k == "post")
    assert calls[-1] == (
        "patch",
        service._AUTHORIZATION_POLICY_URL,
        {"defaultUserRolePermissions": {"permissionGrantPoliciesAssigned": [
            "ManagePermissionGrantsForOwnedResource.team", _LOW_POLICY,
        ]}},
    )
    assert "Mail.Read" in message


def test_settings_page_renders_company_policy_override_select():
    html = _render_best_practices_settings(
        [],
        policy_groups=[{
            "group": "entra_user_consent",
            "label": "User consent to apps",
            "global_label": "Do not allow user consent",
            "company_profile": "verified_publishers_low_impact",
            "options": [
                {"profile": "no_user_consent", "label": "Do not allow user consent"},
                {"profile": "verified_publishers_low_impact", "label": "Allow verified"},
            ],
        }],
    )
    assert 'name="policy_profile__entra_user_consent"' in html
    assert 'value="verified_publishers_low_impact" selected' in html
    assert "Use the global choice (Do not allow user consent)" in html
    assert "Overridden for this company" in html


def test_permission_grant_role_is_provisioned():
    assert m365_access_baseline.GRAPH_APPLICATION_PERMISSION_IDS[
        "Policy.ReadWrite.PermissionGrant"
    ] == "a402ca1c-2696-4531-972d-6e5ee4aa11ea"


def test_company_policy_profile_migration_is_idempotent():
    sql = (
        Path(__file__).parent.parent / "migrations"
        / "634_m365_best_practice_company_policy_profiles.sql"
    ).read_text(encoding="utf-8")
    assert "-- phase: expand" in sql
    assert "CREATE TABLE IF NOT EXISTS m365_best_practice_company_policy_profiles" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_bp_company_policy_profile" in sql
