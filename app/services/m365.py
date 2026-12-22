from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import string
import tempfile
import uuid
from datetime import date, datetime, timedelta, timezone
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx
import jwt

from app.services.monitored_http import monitored_client

from app.core.config import get_settings
from app.core.logging import log_error, log_info, log_warning
from app.services import company_domains
from app.repositories import apps as apps_repo
from app.repositories import companies as companies_repo
from app.repositories import licenses as license_repo
from app.repositories import license_sku_friendly_names as sku_friendly_repo
from app.repositories import integration_modules as modules_repo
from app.repositories import m365 as m365_repo
from app.repositories import m365_connections as connection_repo
from app.repositories import staff as staff_repo
from app.repositories import staff_custom_fields as staff_custom_fields_repo
from app.security.encryption import decrypt_secret, encrypt_secret
from app.services import modules as modules_service
from app.services.m365_access_baseline import (
    GRAPH_APPLICATION_PERMISSION_IDS,
    GRAPH_APPLICATION_DYNAMIC_PERMISSIONS,
    PERMISSION_CONTRACT,
    REQUIRED_DIRECTORY_ROLES,
    RESOURCE_APP_IDS,
    TENANT_OPTIONAL_GRAPH_PERMISSIONS,
    permissions_by_resource,
)

if TYPE_CHECKING:
    from starlette.requests import Request


_GRAPH_SCOPE = "https://graph.microsoft.com/.default"
_GRAPH_ALLOWED_HOSTS = frozenset({"graph.microsoft.com"})
_GRAPH_API_VERSIONS = frozenset({"v1.0", "beta"})
_GRAPH_MIN_PATH_SEGMENTS = 3
_GRAPH_OBJECT_ID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# Microsoft Graph's least-privileged application permission mapping for staff
# lifecycle commands.  Keep this close to the implementations so UI actions,
# workflows and actionable errors cannot drift from the consent inventory.
STAFF_LIFECYCLE_PERMISSION_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "reset_password": ("User-PasswordProfile.ReadWrite.All",),
    "set_account_enabled": ("User.EnableDisableAccount.All", "User.Read.All"),
    "revoke_sessions": ("User.RevokeSessions.All",),
    "create_user": ("User.ReadWrite.All",),
    "update_user": ("User.ReadWrite.All",),
    "set_manager": ("User.ReadWrite.All",),
    "assign_license": ("LicenseAssignment.ReadWrite.All", "User.Read.All"),
    "change_group_membership": ("GroupMember.ReadWrite.All",),
}

# Exchange Online (Office 365 Exchange Online) service principal app ID and scope.
# Used to acquire app-only tokens for Exchange Online PowerShell REST API calls
# (e.g. Get-MailboxPermission) which are not available via Microsoft Graph.
_EXO_APP_ID = "00000002-0000-0ff1-ce00-000000000000"
_EXO_SCOPE = "https://outlook.office365.com/.default"
# Exchange.ManageAsApp application role – grants app-only access to Exchange Online
# PowerShell cmdlets when combined with an appropriate Exchange RBAC role assignment.
_EXO_MANAGE_AS_APP_ROLE = "dc50a0fb-09a3-484d-be87-e023b12c6440"
# Security & Compliance PowerShell is a different resource service principal
# from Office 365 Exchange Online.  Purview tokens require the EOP assignment;
# granting the identically named role only on EXO does not authorize them.
_SCC_APP_ID = "00000007-0000-0ff1-ce00-000000000000"
_SCC_MANAGE_AS_APP_ROLE = _EXO_MANAGE_AS_APP_ROLE
# Azure AD built-in Exchange Administrator directory role template ID.
# Assigning this role (or a suitable Exchange RBAC role) to the app's service
# principal is required *in addition to* the Exchange.ManageAsApp app role for
# Exchange Online PowerShell REST API access (e.g. Get-MailboxPermission).
_EXO_ADMIN_ROLE_TEMPLATE_ID = "29232cdf-9323-42fd-ade2-1d097af3e4de"
_COMPLIANCE_ADMIN_ROLE_TEMPLATE_ID = "17315797-102d-40b4-93e0-432062caca18"

# This role is intentionally resolved from Graph by display name rather than
# relying on a copied identifier.  The remediation below verifies that Graph
# returned the built-in, tenant-wide role definition before assigning it.
_COMPLIANCE_ADMIN_ROLE_NAME = "Compliance Administrator"
_COMPLIANCE_ROLE_VERIFY_ATTEMPTS = 5
_COMPLIANCE_ROLE_VERIFY_DELAY_SECONDS = 2.0

# Security & Compliance (Microsoft Purview) PowerShell REST API.
# Protection alert policies (Get-ProtectionAlert / New-ProtectionAlert) require a
# token scoped to the compliance endpoint rather than the Exchange Online endpoint.
# The app must have the ``ComplianceManager.ReadWrite.All`` (or equivalent) application
# permission and be assigned a Compliance Administrator (or global admin) role in the tenant.
_SCC_SCOPE = "https://ps.compliance.protection.outlook.com/.default"
# Purview InvokeCommand requests: a short connect timeout surfaces unreachable
# endpoints quickly, while the read timeout stays generous because compliance
# search creation can take long on large tenants.
_SCC_TIMEOUT = httpx.Timeout(120.0, connect=10.0)
# Connect-phase failures (ConnectTimeout/ConnectError) mean the cmdlet request
# was never delivered to Purview, so bounded retries are safe.
_SCC_CONNECT_RETRIES = 2
_SCC_CONNECT_RETRY_BASE_SECONDS = 5
_SCC_CONNECT_RETRY_HINT = (
    " The MyPortal server could not open a network connection to "
    "ps.compliance.protection.outlook.com (HTTPS port 443). Verify outbound "
    "internet access and DNS resolution from the MyPortal host or container "
    "network, including any proxy or firewall between it and Microsoft "
    "endpoints, then retry."
)
_SCC_ORGANIZATION_PATTERN = re.compile(
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.onmicrosoft\.com"
)

PURVIEW_ADMIN_CONSENT_STEPS = (
    "App registrations → select MyPortal application; API permissions → "
    "Add a permission → APIs my organization uses; select Microsoft Exchange "
    "Online Protection; Application permissions → Exchange → "
    "Exchange.ManageAsApp; Grant admin consent for the organization."
)

# Skype and Teams Tenant Admin API service principal app ID.
# Teams PowerShell cmdlets (Get-CsTeamsMeetingPolicy, Get-CsTenantFederationConfiguration,
# Get-CsTeamsClientConfiguration) invoked via the Exchange Online InvokeCommand REST
# endpoint require the Teams.ManageAsApp application role from this service principal
# in addition to Exchange.ManageAsApp.
_TEAMS_APP_ID = "48ac35b8-9aa8-4d74-927d-1f4a14a0b239"
_TEAMS_SCOPE = "https://api.interfaces.records.teams.microsoft.com/.default"
# Teams.ManageAsApp application role ID.
# Note: Microsoft assigns the same GUID to both Exchange.ManageAsApp and
# Teams.ManageAsApp – they share the same role ID (dc50a0fb-...) but target
# different resource service principals (_EXO_APP_ID vs _TEAMS_APP_ID).
_TEAMS_MANAGE_AS_APP_ROLE = "dc50a0fb-09a3-484d-be87-e023b12c6440"
# Azure AD built-in Teams Service Administrator directory role template ID.
# Assigning this role (or Teams Communications Administrator) to the app's service
# principal is required in addition to Teams.ManageAsApp for Teams PowerShell cmdlets
# to succeed when called via the Exchange Online InvokeCommand REST endpoint.
_TEAMS_ADMIN_ROLE_TEMPLATE_ID = "69091246-20e8-4a56-aa4d-066075b2a7a8"

# Microsoft Graph application permission required for SharePoint Online best-practice checks.
# Grants access to GET and PATCH /admin/sharepoint/settings via the Graph API.
_SHAREPOINT_TENANT_SETTINGS_ROLE = "19b94e34-907c-4f43-bde9-38b1909ed408"

# Pattern matching auto-generated package mailbox names, e.g. package_9024cbae-6e9a-4cee-934e-5f05143cd7ae
PACKAGE_MAILBOX_RE = re.compile(
    r"^package_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_PACKAGE_MAILBOX_RE = PACKAGE_MAILBOX_RE  # backward-compat alias

# Microsoft Graph's own well-known app ID (constant across all tenants)
_GRAPH_APP_ID = "00000003-0000-0000-c000-000000000000"
_APP_SELF_OWNER_CHECK_ID = "myportal-app-self-owner"
_EXO_ADMIN_ROLE_CHECK_ID = "myportal-exchange-admin-role"
# Global Administrator also satisfies Exchange Online app-only RBAC.
_GLOBAL_ADMIN_ROLE_TEMPLATE_ID = "62e90394-69f5-4237-9190-012177145e10"

# Application-permission role IDs required for the provisioned integration app.
# The CIS benchmark checks require several additional read-only permissions so
# that the app can inspect security policies, Intune compliance policies, and
# audit logs.  These are included in the initial provisioning grant so that
# newly provisioned apps immediately support CIS benchmarking without requiring
# re-provisioning.
_GRAPH_ROLE_NAMES: dict[str, str] = {
    permission.permission_id: permission.name
    for permission in PERMISSION_CONTRACT
    if permission.resource == "Microsoft Graph"
    and permission.permission_type == "Application"
    and permission.permission_id
}
_PROVISION_APP_ROLES: list[str] = list(_GRAPH_ROLE_NAMES)

def get_required_app_role_ids() -> list[str]:
    """Return the list of Microsoft Graph application permission role IDs
    required for the provisioned integration app.

    Callers can compare these against stored
    ``m365_permission_check_results`` rows to determine whether a tenant's
    admin consent is current.
    """
    return list(_PROVISION_APP_ROLES)


# OAuth scopes requested during the admin-consent provisioning flow
PROVISION_SCOPE = (
    "https://graph.microsoft.com/Application.ReadWrite.All "
    "https://graph.microsoft.com/AppRoleAssignment.ReadWrite.All "
    "https://graph.microsoft.com/RoleManagement.ReadWrite.Directory "
    "openid profile offline_access"
)

# Delegated scopes requested during the "Authorize portal access" (connect) flow.
# The connect callback calls try_grant_missing_permissions() which needs
# AppRoleAssignment.ReadWrite.All to add any newly-required application permissions
# (e.g. SharePointTenantSettings.Read.All for SPO best-practice checks),
# Application.ReadWrite.All to register the integration service principal as an
# owner of its app registration (required for automatic credential renewal),
# Directory.Read.All to look up service principals (including the Teams SP for
# Teams.ManageAsApp grants), and RoleManagement.ReadWrite.Directory to assign the
# Exchange Administrator, Teams Service Administrator and Compliance
# Administrator directory roles.
# Using explicit Graph scopes instead of ``/.default`` ensures the admin grants
# those delegated permissions even if they are not statically configured on the
# enterprise app registration (Microsoft Entra ID dynamic consent).
#
# The Security & Compliance scope is deliberately NOT part of this string:
# Microsoft rejects an authorization request that combines one resource's
# ``/.default`` with another resource's specific scopes (AADSTS70011:
# ".default scope can't be combined with resource-specific scopes").  It is
# captured in a second, chained authorization during the connect flow (see
# :data:`SCC_CONNECT_SCOPE`); the resulting refresh token is cumulative and
# then covers both this scope set and the Security & Compliance scope.
CONNECT_SCOPE = (
    "https://graph.microsoft.com/Application.ReadWrite.All "
    "https://graph.microsoft.com/AppRoleAssignment.ReadWrite.All "
    "https://graph.microsoft.com/Directory.Read.All "
    "https://graph.microsoft.com/RoleManagement.ReadWrite.Directory "
    "https://graph.microsoft.com/eDiscovery.ReadWrite.All "
    "openid profile offline_access"
)

# Delegated Microsoft Graph scope for Spam Search & Purge.  Microsoft supports
# eDiscovery search and purge through the Graph eDiscovery API; the Security &
# Compliance InvokeCommand route now requires an undocumented search-only
# session (Connect-IPPSSession -EnableSearchOnlySession) and fails with
# "Value cannot be null. Parameter name: orgUnit" without it.
EDISCOVERY_SCOPE_NAME = "eDiscovery.ReadWrite.All"
EDISCOVERY_SCOPE = f"https://graph.microsoft.com/{EDISCOVERY_SCOPE_NAME}"
# MicrosoftPurviewEDiscovery: serves eDiscovery report and export downloads.
PURVIEW_EDISCOVERY_APP_ID = "b26e684c-5068-4120-a679-64a5d2c909d9"
EDISCOVERY_DOWNLOAD_SCOPE_NAME = "eDiscovery.Download.Read"
EDISCOVERY_DOWNLOAD_SCOPE = f"{PURVIEW_EDISCOVERY_APP_ID}/.default"

# Security & Compliance delegated scope, requested in its own authorization
# request (the connect flow chains it after :data:`CONNECT_SCOPE`).  The
# ``/.default`` resolves against the *EOP* resource app's own default delegated
# permission — the same one the Microsoft Purview portal uses — not against
# our enterprise app.  Capturing this consent at connect time is what lets
# Spam Search & Purge run under the delegated permissions of the signed-in
# administrator instead of the MyPortal application (see
# :func:`_acquire_scc_access_token`).
SCC_CONNECT_SCOPE = (
    "https://ps.compliance.protection.outlook.com/.default "
    "openid profile offline_access"
)

# Minimal scopes used for the tenant-discovery sign-in step
DISCOVER_SCOPE = "openid profile"
# Guided setup also reads the signed-in tenant's name (GET /organization needs
# only delegated User.Read) so the administrator can confirm it by name.
DISCOVER_TENANT_SCOPE = f"{DISCOVER_SCOPE} https://graph.microsoft.com/User.Read"

# Module slug used to store the admin app credentials for PKCE bootstrap flows
_M365_ADMIN_MODULE_SLUG = "m365-admin"
_M365_SECRET_DISPLAY_NAME = "MyPortal"

# Well-known Microsoft public client used as a fallback for PKCE-based bootstrap
# provisioning when no custom PKCE client is configured.  This is the Azure CLI
# application registered by Microsoft.  Note: some Azure AD tenants restrict
# external applications via Conditional Access or app-approval policies, which
# can prevent this client from being used.  Set M365_PKCE_CLIENT_ID to a public
# client app registration in your own tenant to avoid this issue.
AZURE_CLI_CLIENT_ID = "04b07795-8542-4ab8-9e00-81f6b0a2c83a"

# Microsoft Graph error code returned when a tenant does not have an Azure AD
# Premium P1/P2 licence.  Endpoints that require premium (e.g. signInActivity
# in $select) return 403 with this code.  Callers should detect this and retry
# without the premium-only field rather than treating it as a permissions error.
_NON_PREMIUM_ERROR_CODE = "Authentication_RequestFromNonPremiumTenantOrB2CTenant"

# Microsoft Graph error code returned when the app's service principal is missing
# a required application permission for the requested field or endpoint.  For example,
# requesting ``signInActivity`` in a ``$select`` query requires ``AuditLog.Read.All``
# and returns this code if that permission has not been granted (or has not yet
# propagated after provisioning).  Callers should detect this and retry without the
# permission-gated field rather than propagating a hard failure.
_MISSING_PERMISSION_ERROR_CODE = "Authentication_MSGraphPermissionMissing"

# Microsoft Graph application permissions that must be requested/granted even
# when a tenant's servicePrincipal appRoles projection does not include them.
# SharePointTenantSettings.ReadWrite.All is assignable in tenants where the Entra
# portal can add it manually, but Graph service-principal lookups can omit it;
# filtering it out here caused diagnostics repair/re-authorisation to leave the
# permission missing while still reporting it as an actionable failure.  The
# same omission was later seen for Mail.Send and SecurityAlert.Read.All, so
# every long-standing Graph application permission in the access baseline is
# forced.  Roles some tenants genuinely lack (the staff lifecycle roles) are
# still only requested where the tenant's Graph resource lists them.
_FORCE_GRANT_GRAPH_APP_ROLES: frozenset[str] = frozenset(
    {
        _SHAREPOINT_TENANT_SETTINGS_ROLE,
        # This permission is a hard requirement for automatic credential
        # rotation.  Never silently omit it because a tenant's Graph service
        # principal projection is stale or incomplete.
        "18a4783c-866b-4cc7-a460-3d5e5662c884",
        *(
            role_id
            for name, role_id in GRAPH_APPLICATION_PERMISSION_IDS.items()
            if name not in TENANT_OPTIONAL_GRAPH_PERMISSIONS
        ),
    }
)


def _is_graph_role_grantable(role_id: str, graph_sp_role_ids: set[str]) -> bool:
    """Return whether a Graph application role should be requested/granted."""
    return role_id in graph_sp_role_ids or role_id in _FORCE_GRANT_GRAPH_APP_ROLES


def _app_role_assignment_url(resource_sp_id: str) -> str:
    """Return the resource-side endpoint used to grant an application role.

    Graph supports creating the same grant from the assignee's
    ``appRoleAssignments`` collection or the resource's ``appRoleAssignedTo``
    collection.  New MyPortal service principals are not always immediately
    routable through their assignee-side collection.  The resource principal
    (Microsoft Graph, Exchange, and so on) is already established, so posting
    to its collection avoids that propagation race.
    """
    return (
        "https://graph.microsoft.com/v1.0/servicePrincipals/"
        f"{_graph_path_segment(resource_sp_id)}/appRoleAssignedTo"
    )


# Catalog of enterprise apps and their expected application permissions.
# Used by the diagnostics page to display Pass/Fail per permission per app.
ENTERPRISE_APP_CATALOG: list[dict[str, Any]] = [
    {
        "name": "Microsoft Graph",
        "app_id": _GRAPH_APP_ID,
        "permissions": [
            {"id": role_id, "name": _GRAPH_ROLE_NAMES.get(role_id, role_id)}
            for role_id in _PROVISION_APP_ROLES
        ] + [
            {
                "id": _APP_SELF_OWNER_CHECK_ID,
                "name": "App registration self-owner",
            }
        ],
    },
    {
        "name": "Office 365 Exchange Online",
        "app_id": _EXO_APP_ID,
        "permissions": [
            {"id": _EXO_MANAGE_AS_APP_ROLE, "name": "Exchange.ManageAsApp"},
            {
                "id": _EXO_ADMIN_ROLE_CHECK_ID,
                "name": "Exchange Administrator role",
            },
        ],
    },
]


async def diagnose_required_m365_access(company_id: int) -> dict[str, Any]:
    """Verify manifest configuration, tenant consent, and directory roles.

    Configuration and effective grants are intentionally checked separately:
    ``requiredResourceAccess`` is only a request in an app manifest and does not
    prove that an administrator granted tenant-wide consent.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")
    access_token, _, _ = await _exchange_token(
        tenant_id=creds["tenant_id"],
        client_id=creds["client_id"],
        client_secret=creds.get("client_secret") or "",
        refresh_token=None,
    )
    client_id = str(creds["client_id"])
    applications = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/applications"
        f"?$filter=appId eq '{quote(client_id, safe='')}'&$select=id,requiredResourceAccess",
    )
    if not applications.get("value"):
        raise M365Error("MyPortal app registration not found in tenant")
    app = applications["value"][0]
    configured = {
        (str(entry.get("resourceAppId")), str(item.get("type")), str(item.get("id")))
        for entry in app.get("requiredResourceAccess", [])
        for item in entry.get("resourceAccess", [])
    }
    principals = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/servicePrincipals"
        f"?$filter=appId eq '{quote(client_id, safe='')}'&$select=id",
    )
    if not principals.get("value"):
        raise M365Error("MyPortal service principal not found in tenant")
    principal_id = str(principals["value"][0]["id"])
    assignments = await _graph_get(
        access_token,
        f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(principal_id)}/appRoleAssignments",
    )
    assigned = {
        (str(item.get("resourceId")), str(item.get("appRoleId")))
        for item in assignments.get("value", [])
    }
    grants = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/oauth2PermissionGrants"
        f"?$filter=clientId eq '{quote(principal_id, safe='')}'&$select=resourceId,scope,consentType",
    )
    delegated_grants = {
        (str(grant.get("resourceId")), scope)
        for grant in grants.get("value", [])
        if grant.get("consentType") == "AllPrincipals"
        for scope in str(grant.get("scope") or "").split()
    }

    results: list[dict[str, Any]] = []
    for resource_name, requirements in permissions_by_resource().items():
        app_id = RESOURCE_APP_IDS[resource_name]
        filter_part = (
            f"appId eq '{app_id}'" if app_id else f"displayName eq '{resource_name}'"
        )
        resources = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter={filter_part}&$select=id,appId,appRoles,oauth2PermissionScopes",
        )
        resource = _select_contract_resource(resource_name, app_id, resources.get("value", []))
        role_ids = {
            str(role.get("value")): str(role.get("id"))
            for role in (resource or {}).get("appRoles", [])
            if role.get("value") and role.get("id")
        }
        scope_ids = {
            str(scope.get("value")): str(scope.get("id"))
            for scope in (resource or {}).get("oauth2PermissionScopes", [])
            if scope.get("value") and scope.get("id")
        }
        resource_id = str((resource or {}).get("id") or "")
        actual_app_id = str((resource or {}).get("appId") or app_id or "")
        permission_results = []
        for requirement in requirements:
            definitions = role_ids if requirement.permission_type == "Application" else scope_ids
            permission_id = definitions.get(requirement.name)
            manifest_type = "Role" if requirement.permission_type == "Application" else "Scope"
            is_configured = bool(permission_id and (actual_app_id, manifest_type, permission_id) in configured)
            is_consented = bool(
                permission_id
                and (
                    (resource_id, permission_id) in assigned
                    if requirement.permission_type == "Application"
                    else (resource_id, requirement.name) in delegated_grants
                )
            )
            if not permission_id:
                remediation = (
                    f"The {resource_name} service principal does not expose {requirement.name} as a "
                    f"{requirement.permission_type.lower()} permission. Confirm the resource is provisioned "
                    "and the permission is available in this tenant; contact the API owner if it is not."
                )
            elif not is_configured:
                remediation = (
                    f"Add {resource_name} > {requirement.permission_type} > {requirement.name} "
                    "to the MyPortal app registration, then grant tenant-wide admin consent."
                )
            elif not is_consented:
                remediation = (
                    f"Grant tenant-wide admin consent for {resource_name} > "
                    f"{requirement.name}; a configured permission alone is not an effective grant."
                )
            else:
                remediation = None
            permission_results.append({
                "name": requirement.name,
                "type": requirement.permission_type,
                "id": permission_id,
                "configured": is_configured,
                "consented": is_consented,
                "status": "pass" if is_configured and is_consented else ("unavailable" if not permission_id else "fail"),
                "remediation": remediation,
            })
        results.append({
            "name": resource_name,
            "app_id": actual_app_id,
            "permissions": permission_results,
            "all_ok": all(item["status"] == "pass" for item in permission_results),
        })

    role_assignments = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments"
        f"?$filter=principalId eq '{quote(principal_id, safe='')}'&$select=roleDefinitionId",
    )
    assigned_role_ids = {str(row.get("roleDefinitionId")) for row in role_assignments.get("value", [])}
    role_definitions = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/roleManagement/directory/roleDefinitions?$select=id,displayName",
    )
    definitions_by_name = {
        str(row.get("displayName")): str(row.get("id")) for row in role_definitions.get("value", [])
    }
    role_results = []
    for role_name in REQUIRED_DIRECTORY_ROLES:
        role_id = definitions_by_name.get(role_name)
        granted = bool(role_id and role_id in assigned_role_ids)
        role_results.append({
            "name": role_name,
            "status": "pass" if granted else "fail",
            "remediation": None if granted else (
                f"In Microsoft Entra admin center, open Roles and administrators > {role_name}, "
                "add an assignment for the MyPortal enterprise application at directory scope (/), then re-run diagnostics."
            ),
        })
    return {
        "resources": results,
        "directory_roles": role_results,
        "all_ok": all(resource["all_ok"] for resource in results)
        and all(role["status"] == "pass" for role in role_results),
    }


def is_azure_cli_pkce_fallback(client_id: str | None) -> bool:
    """Return ``True`` when ``client_id`` matches the Azure CLI fallback app ID."""
    return str(client_id or "").strip() == AZURE_CLI_CLIENT_ID


async def _get_sp_app_role_ids(access_token: str, app_id: str) -> tuple[str | None, set[str]]:
    """Return the object ID and set of appRole IDs for the service principal matching *app_id*.

    Queries Microsoft Graph for the service principal whose ``appId`` equals
    *app_id* and returns its object ID together with the set of role IDs exposed
    via its ``appRoles`` list.  Returns ``(None, set())`` when the service
    principal is not found in the tenant (e.g. the service is not provisioned).

    This is used to filter ``requiredResourceAccess`` and ``appRoleAssignments``
    so that permission GUIDs that do not exist in the tenant are silently skipped
    rather than causing admin-consent failures or noisy error logs.
    """
    try:
        resp = await _graph_get(
            access_token,
            f"https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter=appId eq '{app_id}'&$select=id,appRoles",
        )
        items = resp.get("value", [])
        if not items:
            return None, set()
        sp = items[0]
        role_ids = {r["id"] for r in sp.get("appRoles", []) if r.get("id")}
        return sp["id"], role_ids
    except M365Error:
        return None, set()


async def _resolve_eop_manage_as_app_role(access_token: str) -> tuple[str | None, str | None]:
    """Return the tenant's EOP service principal ID and its Exchange.ManageAsApp role ID.

    EOP does not publish Exchange.ManageAsApp under the Exchange Online role
    GUID, so the role is resolved by its ``value`` instead of a copied ID.
    Returns ``None`` for whichever part the tenant does not expose.
    """
    try:
        resp = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter=appId eq '{_SCC_APP_ID}'&$select=id,appId,appRoles",
        )
    except M365Error:
        return None, None
    sp = next(iter(resp.get("value") or []), None)
    if not isinstance(sp, dict) or not sp.get("id"):
        return None, None
    if sp.get("appId") and str(sp["appId"]).lower() != _SCC_APP_ID:
        return None, None
    role_id = next(
        (
            str(role.get("id"))
            for role in sp.get("appRoles") or []
            if isinstance(role, dict)
            and role.get("id")
            and str(role.get("value") or "") == "Exchange.ManageAsApp"
            and "Application" in (role.get("allowedMemberTypes") or ["Application"])
        ),
        None,
    )
    return str(sp["id"]), role_id


def _select_contract_resource(
    resource_name: str, app_id: str | None, items: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Resolve a resource without treating a tenant-owned display name as identity."""
    if app_id:
        matches = [item for item in items if str(item.get("appId") or "").lower() == app_id.lower()]
        if not matches and len(items) == 1 and not items[0].get("appId"):
            # The query itself is appId-filtered; tolerate projections/tests that omit appId.
            matches = items
    else:
        matches = [
            item for item in items
            if str(item.get("displayName") or "") == resource_name
            and _GRAPH_OBJECT_ID_PATTERN.fullmatch(str(item.get("appId") or ""))
        ]
    return matches[0] if len(matches) == 1 else None


async def _build_required_resource_access(
    access_token: str,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]], list[tuple[str, list[str]]]]:
    """Resolve the named baseline against this tenant's resource principals.

    Permission identifiers are owned by each Microsoft API and can change or be
    absent in sovereign/unlicensed tenants, so they are discovered rather than
    copied from an unrelated tenant.  Missing definitions remain visible as
    actionable ``unavailable`` diagnostics instead of silently changing type.
    """
    manifest: list[dict[str, Any]] = []
    application_grants: list[tuple[str, str]] = []
    delegated_grants: list[tuple[str, list[str]]] = []
    for resource_name, requirements in permissions_by_resource().items():
        app_id = RESOURCE_APP_IDS[resource_name]
        filter_part = f"appId eq '{app_id}'" if app_id else f"displayName eq '{resource_name}'"
        response = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter={filter_part}&$select=id,appId,appRoles,oauth2PermissionScopes",
        )
        resource = _select_contract_resource(resource_name, app_id, response.get("value", []))
        if not resource:
            log_warning("Required Microsoft 365 resource is unavailable or ambiguous", resource=resource_name)
            continue
        roles = {str(item.get("value")): str(item.get("id")) for item in resource.get("appRoles", [])}
        scopes = {str(item.get("value")): str(item.get("id")) for item in resource.get("oauth2PermissionScopes", [])}
        resource_access = []
        delegated_names = []
        for requirement in requirements:
            definitions = roles if requirement.permission_type == "Application" else scopes
            permission_id = definitions.get(requirement.name)
            if (
                not permission_id
                and requirement.permission_id
                and (
                    requirement.permission_id in definitions.values()
                    or (
                        resource_name == "Microsoft Graph"
                        and requirement.permission_id in _FORCE_GRANT_GRAPH_APP_ROLES
                    )
                )
            ):
                permission_id = requirement.permission_id
            if not permission_id:
                log_warning(
                    "Required Microsoft 365 permission is unavailable",
                    resource=resource_name,
                    permission=requirement.name,
                    permission_type=requirement.permission_type,
                )
                continue
            access_type = "Role" if requirement.permission_type == "Application" else "Scope"
            resource_access.append({"id": permission_id, "type": access_type})
            if access_type == "Role":
                application_grants.append((str(resource["id"]), permission_id))
            else:
                delegated_names.append(requirement.name)
        if resource_access:
            manifest.append({"resourceAppId": str(resource.get("appId") or app_id), "resourceAccess": resource_access})
        if delegated_names:
            delegated_grants.append((str(resource["id"]), delegated_names))
    return manifest, application_grants, delegated_grants


async def _grant_required_admin_consent(
    access_token: str,
    sp_object_id: str,
    application_grants: list[tuple[str, str]],
    delegated_grants: list[tuple[str, list[str]]],
) -> bool:
    """Grant every resolved application role and tenant-wide delegated scope.

    Microsoft Graph permits only one ``AllPrincipals`` OAuth grant for a given
    client/resource pair.  Existing grants therefore have to be updated with
    the union of old and required scopes; treating the resulting create-time
    conflict as success leaves newly requested scopes without admin consent.
    """
    changed = False
    assignments = await _graph_get_all(
        access_token,
        f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_path_segment(sp_object_id)}/appRoleAssignments",
    )
    assigned = {
        (str(item.get("resourceId")), str(item.get("appRoleId")))
        for item in assignments
    }
    for resource_id, role_id in set(application_grants):
        if (resource_id, role_id) in assigned:
            continue
        await _post_app_role_assignment_with_retry(
            access_token,
            f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_path_segment(sp_object_id)}/appRoleAssignments",
            {"principalId": sp_object_id, "resourceId": resource_id, "appRoleId": role_id},
        )
        changed = True

    existing_grants = await _graph_get_all(
        access_token,
        "https://graph.microsoft.com/v1.0/oauth2PermissionGrants"
        f"?$filter=clientId eq '{quote(sp_object_id, safe='')}' and consentType eq 'AllPrincipals'"
        "&$select=id,resourceId,scope",
    )
    existing_by_resource = {
        str(item.get("resourceId")): item
        for item in existing_grants
        if item.get("resourceId") and item.get("id")
    }
    for resource_id, required_scopes in delegated_grants:
        existing = existing_by_resource.get(resource_id)
        current_scopes = set(str((existing or {}).get("scope") or "").split())
        merged_scopes = current_scopes | set(required_scopes)
        if existing and merged_scopes == current_scopes:
            continue
        payload = {"scope": " ".join(sorted(merged_scopes))}
        if existing:
            await _graph_patch(
                access_token,
                "https://graph.microsoft.com/v1.0/oauth2PermissionGrants/"
                f"{_graph_path_segment(existing['id'])}",
                payload,
            )
        else:
            await _graph_post(
                access_token,
                "https://graph.microsoft.com/v1.0/oauth2PermissionGrants",
                {
                    "clientId": sp_object_id,
                    "consentType": "AllPrincipals",
                    "resourceId": resource_id,
                    **payload,
                },
            )
        changed = True
    return changed


async def grant_required_m365_admin_consent(
    company_id: int, access_token: str
) -> bool:
    """Resolve and grant the full baseline to an existing MyPortal app."""
    creds = await get_credentials(company_id)
    if not creds or not creds.get("client_id"):
        raise M365Error("No M365 credentials are configured for this company")
    client_id = str(creds["client_id"])
    principals = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/servicePrincipals"
        f"?$filter=appId eq '{quote(client_id, safe='')}'&$select=id",
    )
    if not principals.get("value"):
        raise M365Error("MyPortal service principal not found in tenant")
    _, application_grants, delegated_grants = await _build_required_resource_access(access_token)
    return await _grant_required_admin_consent(
        access_token,
        str(principals["value"][0]["id"]),
        application_grants,
        delegated_grants,
    )


def get_pkce_client_id() -> str:
    """Return the PKCE public-client app ID to use for the bootstrap provisioning flow.

    Prefers the operator-configured ``M365_PKCE_CLIENT_ID`` setting (a public
    client app registration created in the partner tenant).  Falls back to the
    well-known Azure CLI client ID when no custom value is configured.

    Some Azure AD tenants block external applications (e.g. via Conditional
    Access or tenant app-approval policies), which causes the Azure CLI fallback
    to fail with ``AADSTS700016``.  In those cases, create a new app registration
    in your Azure AD tenant, enable *Allow public client flows*, and set
    ``M365_PKCE_CLIENT_ID`` to its Application (client) ID.

    For most deployments, use :func:`get_effective_pkce_client_id` instead,
    which also checks the auto-provisioned PKCE client stored in the database
    before falling back to this env-var lookup.
    """
    configured = str(get_settings().m365_pkce_client_id or "").strip()
    return configured if configured else AZURE_CLI_CLIENT_ID


async def _auto_provision_and_get_pkce_client_id(
    *, redirect_uri: str | None = None
) -> str | None:
    """Create a PKCE public client app when none is configured.

    Uses the stored admin app credentials (``m365-admin`` module) to acquire an
    app-only token and create a fresh multi-tenant public client.  Falls back to
    the optional bootstrap credentials from environment variables when the
    module has not been configured yet.  Returns the new client ID or ``None``
    if provisioning cannot be performed.  A ``redirect_uri`` is required so the
    newly-created app has the correct OAuth redirect configured.
    """
    if not redirect_uri:
        return None

    settings = get_settings()

    try:
        admin_creds = await get_admin_m365_credentials()
    except Exception as exc:
        log_warning("Failed to load stored admin credentials for PKCE auto-provision", error=str(exc))
        admin_creds = None

    source: str | None = None
    if admin_creds:
        source = "module"
    elif (
        settings.m365_bootstrap_client_id
        and settings.m365_bootstrap_client_secret
        and settings.azure_tenant_id
    ):
        admin_creds = {
            "client_id": settings.m365_bootstrap_client_id,
            "client_secret": settings.m365_bootstrap_client_secret,
            "tenant_id": settings.azure_tenant_id,
            "app_object_id": None,
            "client_secret_key_id": None,
            "client_secret_expires_at": None,
        }
        source = "bootstrap"
    else:
        return None

    tenant_id = (
        str(admin_creds.get("tenant_id") or settings.azure_tenant_id or "").strip()
    )
    client_id = str(admin_creds.get("client_id") or "").strip()
    client_secret = str(admin_creds.get("client_secret") or "").strip()
    if not tenant_id or not client_id or not client_secret:
        return None

    try:
        access_token, _, _ = await _exchange_token(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=None,
        )
    except M365Error as exc:
        log_warning(
            "Failed to acquire token for PKCE auto-provisioning",
            error=str(exc),
        )
        return None

    try:
        pkce_client_id = await provision_pkce_public_client_app(
            access_token=access_token,
            redirect_uri=redirect_uri,
        )
    except Exception as exc:
        log_warning(
            "Failed to auto-provision PKCE public client app",
            error=str(exc),
        )
        return None

    if source == "module":
        try:
            expires_raw = admin_creds.get("client_secret_expires_at")
            expires_at = _parse_client_secret_expires(expires_raw)

            await update_admin_m365_credentials(
                client_id=client_id,
                client_secret=client_secret,
                tenant_id=admin_creds.get("tenant_id"),
                app_object_id=admin_creds.get("app_object_id"),
                client_secret_key_id=admin_creds.get("client_secret_key_id"),
                client_secret_expires_at=expires_at,
                pkce_client_id=pkce_client_id,
            )
        except (
            RuntimeError,
            M365Error,
            ValueError,
        ) as exc:  # pragma: no cover - defensive guard for rare persistence failures
            log_warning(
                "Failed to persist auto-provisioned PKCE client ID",
                error=str(exc),
            )

    return pkce_client_id


async def _auto_provision_company_pkce_client_id(
    company_id: int,
    *,
    redirect_uri: str | None = None,
    company_admin_creds: dict[str, Any] | None = None,
) -> str | None:
    """Auto-provision a dedicated PKCE public-client app for a company.

    Uses the company's stored admin app credentials to create a multi-tenant
    PKCE public client and persists its client ID to ``company_m365_credentials``.
    Falls back silently on any failure so the caller can continue with existing
    resolution logic.
    """
    # Internal helper so tests can patch the shared implementation while the
    # public wrapper remains stable for route handlers and backwards compatibility.
    if not redirect_uri:
        return None

    settings = get_settings()
    if company_admin_creds is None:
        try:
            company_admin_creds = await get_company_admin_credentials(company_id)
        except (RuntimeError, M365Error) as exc:  # pragma: no cover - defensive fallback when DB/module lookups fail
            log_warning(
                "Failed to load per-company admin credentials for PKCE auto-provision",
                company_id=company_id,
                error=str(exc),
            )
            company_admin_creds = None
        except Exception as exc:  # pragma: no cover - unexpected
            log_warning(
                "Unexpected error loading per-company admin credentials for PKCE auto-provision",
                company_id=company_id,
                error=str(exc),
            )
            company_admin_creds = None
    if not company_admin_creds:
        return None

    tenant_id = str(company_admin_creds.get("tenant_id") or settings.azure_tenant_id or "").strip()
    client_id = str(company_admin_creds.get("client_id") or "").strip()
    client_secret = str(company_admin_creds.get("client_secret") or "").strip()
    if not tenant_id or not client_id or not client_secret:
        return None

    try:
        access_token, _, _ = await _exchange_token(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=None,
        )
    except M365Error as exc:
        log_warning(
            "Failed to acquire token for per-company PKCE auto-provision",
            company_id=company_id,
            error=str(exc),
        )
        return None

    display_name = "MyPortal PKCE"
    try:
        company = await companies_repo.get_company_by_id(company_id)
        company_name = (company.get("name") or "").strip() if company else ""
        if company_name:
            display_name = f"MyPortal PKCE - {company_name}"
    except Exception as exc:  # pragma: no cover - best-effort company name lookup
        log_warning(
            "Failed to load company name for PKCE display name; using default",
            company_id=company_id,
            error=str(exc),
        )

    try:
        pkce_client_id = await provision_pkce_public_client_app(
            access_token=access_token,
            display_name=display_name,
            redirect_uri=redirect_uri,
        )
    except M365Error as exc:
        log_warning(
            "Failed to auto-provision per-company PKCE public client app",
            company_id=company_id,
            error=str(exc),
        )
        return None
    except Exception as exc:  # pragma: no cover - unexpected provisioning failure
        log_warning(
            "Unexpected error during per-company PKCE auto-provision",
            company_id=company_id,
            error=str(exc),
        )
        return None

    try:
        await m365_repo.update_pkce_client_id(company_id, pkce_client_id)
    except Exception as exc:  # pragma: no cover - defensive guard
        log_warning(
            "Failed to persist per-company PKCE client ID",
            company_id=company_id,
            error=str(exc),
        )

    return pkce_client_id


async def auto_provision_company_pkce_client_id(
    company_id: int,
    *,
    redirect_uri: str | None = None,
    company_admin_creds: dict[str, Any] | None = None,
) -> str | None:
    """Provision and persist a per-company PKCE public-client app ID.

    This is the public entry point used by /m365 flows to ensure each customer
    has their own PKCE registration. Returns the new client ID or ``None`` when
    auto-provisioning cannot be completed.
    """
    return await _auto_provision_company_pkce_client_id(
        company_id,
        redirect_uri=redirect_uri,
        company_admin_creds=company_admin_creds,
    )


def build_m365_redirect_uri(request: Request) -> str:
    """Return the absolute redirect URI for the M365 OAuth callback.

    Uses PORTAL_URL when configured so that the redirect URI is stable
    regardless of which host the request arrives on.  Falls back to
    request.url_for and forces the scheme to HTTPS (required by Azure AD).
    """
    portal_url = get_settings().portal_url
    if portal_url:
        base = str(portal_url).rstrip("/")
        return f"{base}/m365/callback"
    uri = str(request.url_for("m365_callback"))
    if uri.startswith("http://"):
        uri = "https://" + uri[len("http://"):]
    return uri


async def get_effective_pkce_client_id(
    *, redirect_uri: str | None = None, provision: bool = True
) -> str:
    """Return the best available PKCE public-client app ID.

    Resolution order:
    1. Auto-provisioned PKCE client stored in the ``m365-admin`` module settings.
    2. Operator-configured ``M365_PKCE_CLIENT_ID`` environment variable.
    3. A newly provisioned client, unless ``provision`` is False.
    4. Well-known Azure CLI public client (``AZURE_CLI_CLIENT_ID``).

    Using the auto-provisioned value ensures that the system always uses a
    freshly-created, valid app registration even when the previously configured
    PKCE client has been deleted from Azure AD.
    """
    # 1. Check the auto-provisioned value stored in module settings
    try:
        creds = await get_admin_m365_credentials()
    except Exception:
        creds = None
    if creds:
        stored = str(creds.get("pkce_client_id") or "").strip()
        if stored:
            return stored

    settings = get_settings()
    configured = str(settings.m365_pkce_client_id or "").strip()
    if configured:
        return configured

    # 2. Best-effort auto-provision using admin credentials before falling back
    if provision:
        provisioned = await _auto_provision_and_get_pkce_client_id(redirect_uri=redirect_uri)
        if provisioned:
            return provisioned

    # 3. Azure CLI fallback
    return AZURE_CLI_CLIENT_ID


class M365Error(RuntimeError):
    """Raised when Microsoft 365 operations fail.

    :param http_status: The HTTP status code from the Microsoft Graph API
        response that triggered this error, if applicable.  ``None`` for errors
        not associated with a specific HTTP response.
    :param graph_error_code: The ``error.code`` string from the Graph API JSON
        error body, when available.  Callers can use this to distinguish
        specific failure modes (e.g. ``Authentication_RequestFromNonPremiumTenantOrB2CTenant``)
        from generic permission errors.
    :param graph_error_detail_codes: Sanitized ``error.details[].code`` values
        returned by Graph.  Detail messages and other fields are deliberately
        not retained because they may contain tenant data.
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        graph_error_code: str | None = None,
        graph_error_detail_codes: tuple[str, ...] = (),
        failure_kind: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status: int | None = http_status
        self.graph_error_code: str | None = graph_error_code
        self.graph_error_detail_codes: tuple[str, ...] = graph_error_detail_codes
        self.failure_kind: str | None = failure_kind


def _safe_m365_error_fields(exc: M365Error) -> dict[str, Any]:
    """Return actionable Graph diagnostics without logging response payloads."""
    return {
        "http_status": exc.http_status,
        "graph_error_code": exc.graph_error_code,
        "graph_error_detail_codes": exc.graph_error_detail_codes,
    }


class M365NoDelegatedTokenError(M365Error):
    """Raised when a delegated admin token is required but not available.

    This occurs when :func:`repair_enterprise_app_permissions` is called
    but no refresh token has been stored (i.e. the admin has not yet
    completed the 'Authorize portal access' connect flow).  Callers can
    catch this specific subclass to redirect the user to the connect flow.
    """


class M365ReprovisionRequiredError(M365Error):
    """Raised when automatic secret renewal requires app re-provisioning first."""


def _compliance_role_error(exc: M365Error) -> M365Error:
    """Add safe, actionable guidance to delegated role-management failures."""
    if exc.http_status in {401, 403}:
        return M365Error(
            "Microsoft Graph denied the Compliance Administrator assignment. "
            "Grant delegated RoleManagement.ReadWrite.Directory consent and sign "
            "in with an administrator whose supported role is active, such as "
            "Privileged Role Administrator, then reconnect and retry.",
            http_status=exc.http_status,
            graph_error_code=exc.graph_error_code,
        )
    return M365Error(
        "Microsoft Graph could not configure Compliance Administrator: " + str(exc),
        http_status=exc.http_status,
        graph_error_code=exc.graph_error_code,
    )


async def ensure_compliance_administrator_role(
    company_id: int,
    access_token: str,
    *,
    verify_attempts: int = _COMPLIANCE_ROLE_VERIFY_ATTEMPTS,
    verify_delay_seconds: float = _COMPLIANCE_ROLE_VERIFY_DELAY_SECONDS,
) -> dict[str, Any]:
    """Idempotently assign Compliance Administrator to the configured app.

    ``access_token`` must be a delegated token obtained from an interactive
    administrator session.  No token or credential value is logged.  The
    authenticated Graph tenant is checked before any mutating request.
    """
    credentials = await get_credentials(company_id)
    if not credentials:
        raise M365Error("No Microsoft 365 credentials are configured for this company.")
    configured_tenant = str(credentials.get("tenant_id") or "").strip().lower()
    client_id = str(credentials.get("client_id") or "").strip()
    if not configured_tenant or not client_id:
        raise M365Error("The configured Microsoft 365 tenant ID or client ID is missing.")
    try:
        organizations = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/organization?$select=id",
        )
        organization_rows = organizations.get("value") or []
        authenticated_tenant = str(
            organization_rows[0].get("id") if organization_rows else ""
        ).strip().lower()
        if not authenticated_tenant:
            raise M365Error("Microsoft Graph did not return the authenticated tenant ID.")
        if authenticated_tenant != configured_tenant:
            raise M365Error(
                "The signed-in administrator belongs to tenant "
                f"{authenticated_tenant}, but this company is configured for tenant "
                f"{configured_tenant}. Sign out and reconnect with an administrator "
                "from the configured tenant.",
                http_status=409,
            )

        escaped_client_id = client_id.replace("'", "''")
        principals = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter=appId eq '{escaped_client_id}'&$select=id,appId",
        )
        principal_rows = principals.get("value") or []
        if len(principal_rows) != 1 or not principal_rows[0].get("id"):
            raise M365Error(
                "The enterprise application service principal could not be found "
                f"using the configured client ID {client_id}. Re-provision the "
                "Microsoft 365 connection in this tenant and retry.",
                http_status=404,
            )
        principal_id = str(principal_rows[0]["id"])

        definitions = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleDefinitions"
            "?$filter=displayName eq 'Compliance Administrator'"
            "&$select=id,displayName,isBuiltIn",
        )
        definition_rows = [
            row for row in (definitions.get("value") or [])
            if row.get("displayName") == _COMPLIANCE_ADMIN_ROLE_NAME
            and row.get("isBuiltIn", True) is not False
            and row.get("id")
        ]
        if len(definition_rows) != 1:
            raise M365Error(
                "Microsoft Graph did not return the built-in Compliance "
                "Administrator role definition. Confirm directory role access and retry.",
                http_status=404,
            )
        role_definition_id = str(definition_rows[0]["id"])
        assignment_url = (
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments"
            f"?$filter=principalId eq '{principal_id}' and roleDefinitionId eq "
            f"'{role_definition_id}' and directoryScopeId eq '/'&$select=id"
        )
        if (await _graph_get(access_token, assignment_url)).get("value"):
            return {"status": "existing", "verified": True}

        try:
            await _graph_post(
                access_token,
                "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments",
                {
                    "principalId": principal_id,
                    "roleDefinitionId": role_definition_id,
                    "directoryScopeId": "/",
                },
            )
        except M365Error as exc:
            # A concurrent remediation can win between the GET and POST.
            if exc.http_status != 409:
                raise

        attempts = max(1, min(int(verify_attempts), 10))
        for attempt in range(attempts):
            if (await _graph_get(access_token, assignment_url)).get("value"):
                log_info(
                    "Verified Compliance Administrator directory role assignment",
                    company_id=company_id,
                    principal_id=principal_id,
                )
                return {"status": "created", "verified": True, "attempts": attempt + 1}
            if attempt + 1 < attempts:
                await asyncio.sleep(max(0.0, min(verify_delay_seconds, 30.0)))
        raise M365Error(
            "Compliance Administrator was submitted but Microsoft Graph did not "
            f"confirm it after {attempts} checks. Wait for directory propagation, "
            "reconnect, and retry the Purview operation.",
            http_status=503,
        )
    except M365Error as exc:
        if exc.http_status in {404, 409, 503}:
            raise
        raise _compliance_role_error(exc) from exc


def _self_renewal_reprovision_message(*, admin_flow: bool) -> str:
    subject = (
        "MyPortal PKCE/bootstrap admin credential"
        if admin_flow
        else "Microsoft 365 client credential"
    )
    target = "managed admin app" if admin_flow else "managed app"
    return (
        f"Automatic {subject} renewal requires Application.ReadWrite.OwnedBy and "
        "the app to be registered as an owner of its own app registration. "
        f"Re-provision the {target} and retry."
    )


async def _add_password_credential(
    access_token: str,
    app_object_id: str,
    end_datetime: str,
    *,
    admin_flow: bool,
) -> dict[str, Any]:
    """Create an app secret and normalize 403 self-renewal failures."""
    try:
        return await _graph_post(
            access_token,
            f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(app_object_id)}/addPassword",
            {
                "passwordCredential": {
                    "displayName": _M365_SECRET_DISPLAY_NAME,
                    "endDateTime": end_datetime,
                }
            },
        )
    except M365Error as exc:
        if exc.http_status == 403:
            raise M365ReprovisionRequiredError(
                _self_renewal_reprovision_message(admin_flow=admin_flow)
            ) from exc
        raise


async def validate_microsoft_id_token(id_token: str, *, client_id: str) -> dict[str, Any]:
    """Cryptographically validate a Microsoft v2 ID token and return claims.

    Access tokens are intentionally not inspected: Graph access tokens are an
    opaque credential from this application's perspective.
    """
    if not id_token or not client_id:
        raise M365Error("Microsoft did not return a verifiable identity token")
    try:
        header = jwt.get_unverified_header(id_token)
        kid = str(header.get("kid") or "")
        async with monitored_client(httpx.AsyncClient, timeout=15) as client:
            response = await client.get(
                "https://login.microsoftonline.com/common/discovery/v2.0/keys"
            )
        response.raise_for_status()
        jwk = next(key for key in response.json().get("keys", []) if key.get("kid") == kid)
        public_key = jwt.algorithms.RSAAlgorithm.from_jwk(jwk)
        claims = jwt.decode(
            id_token,
            public_key,
            algorithms=["RS256"],
            audience=client_id,
            options={"require": ["exp", "iat", "aud", "iss", "tid"]},
        )
    except (jwt.PyJWTError, httpx.HTTPError, KeyError, StopIteration, TypeError, ValueError) as exc:
        raise M365Error("Microsoft returned an invalid identity token") from exc
    tenant_id = str(claims.get("tid") or "").strip()
    issuer = str(claims.get("iss") or "").rstrip("/")
    if issuer != f"https://login.microsoftonline.com/{tenant_id}/v2.0":
        raise M365Error("Microsoft identity issuer did not match its tenant")
    return claims


def generate_pkce_pair() -> tuple[str, str]:
    """Generate a PKCE ``code_verifier`` / ``code_challenge`` pair.

    Returns a tuple of ``(code_verifier, code_challenge)`` where the challenge
    is the URL-safe base64-encoded SHA-256 hash of the verifier (S256 method).
    The verifier is a 32-byte cryptographically random string.
    """
    code_verifier = (
        base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    )
    digest = hashlib.sha256(code_verifier.encode()).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return code_verifier, code_challenge


def extract_tenant_id_from_token(token: str) -> str:
    """Extract the Azure AD tenant ID (``tid`` claim) from a JWT token.

    The ``tid`` claim is present in both ``id_token`` and ``access_token``
    responses from Azure AD and uniquely identifies the tenant.

    The JWT signature is **not** verified here — we trust that the token was
    received directly from Microsoft's token endpoint over HTTPS.

    Raises :class:`M365Error` if the token is malformed or does not contain a
    ``tid`` claim.
    """
    try:
        parts = token.split(".")
        if len(parts) < 2:
            raise M365Error("Malformed JWT: expected at least two segments")
        # JWT uses base64url encoding without padding; restore padding before decoding
        payload_b64 = parts[1]
        payload_b64 += "=" * (4 - len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
    except M365Error:
        raise
    except Exception as exc:
        raise M365Error(f"Failed to decode JWT payload: {exc}") from exc

    tid = str(payload.get("tid") or "").strip()
    if not tid:
        raise M365Error("Tenant ID (tid) not found in token claims")
    return tid


def _decrypt(field: str | None) -> str | None:
    if not field:
        return None
    return decrypt_secret(field)


def _encrypt(field: str | None) -> str | None:
    if not field:
        return None
    return encrypt_secret(field)


def parse_graph_datetime(value: str | None) -> datetime | None:
    """Parse an ISO 8601 datetime string from Microsoft Graph into a UTC datetime.

    Accepts strings with ``Z`` or explicit UTC offsets (e.g. ``2024-01-02T03:04:05Z``).
    Returns a naive ``datetime`` normalised to UTC, or ``None`` when the value
    cannot be parsed.
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, AttributeError):
        return None


def _parse_client_secret_expires(value: Any) -> datetime | None:
    """Normalise a stored ``client_secret_expires_at`` value."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return parse_graph_datetime(value)
    return None


async def _lookup_application_object_id(access_token: str, client_id: str) -> str | None:
    """Return the Entra application object ID for an application (client) ID."""
    clean_client_id = str(client_id or "").strip()
    if not clean_client_id:
        return None
    if not _GRAPH_OBJECT_ID_PATTERN.fullmatch(clean_client_id):
        raise M365Error("Invalid Microsoft Entra application ID", http_status=400)
    data = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/applications"
        f"?$filter=appId eq '{clean_client_id}'&$select=id",
    )
    app = next(iter(data.get("value") or []), None)
    app_object_id = str((app or {}).get("id") or "").strip()
    return app_object_id or None


async def get_credentials(company_id: int) -> dict[str, Any] | None:
    record = await m365_repo.get_credentials(company_id)
    if not record:
        return None
    decrypted = record.copy()
    for key in (
        "client_secret",
        "refresh_token",
        "access_token",
        "app_access_token",
    ):
        decrypted[key] = _decrypt(decrypted.get(key))
    return decrypted


async def upsert_credentials(
    *,
    company_id: int,
    tenant_id: str,
    client_id: str,
    client_secret: str,
    app_object_id: str | None = None,
    client_secret_key_id: str | None = None,
    client_secret_expires_at: datetime | None = None,
) -> dict[str, Any]:
    await m365_repo.upsert_credentials(
        company_id=company_id,
        tenant_id=tenant_id,
        client_id=client_id,
        client_secret=_encrypt(client_secret),
        refresh_token=None,
        access_token=None,
        token_expires_at=None,
        app_object_id=app_object_id,
        client_secret_key_id=client_secret_key_id,
        client_secret_expires_at=client_secret_expires_at,
    )
    return await get_credentials(company_id)


async def delete_credentials(company_id: int) -> None:
    await m365_repo.delete_credentials(company_id)


async def stage_connection_candidate(
    company_id: int, tenant_id: str, provisioned: dict[str, Any]
) -> dict[str, Any]:
    """Persist a candidate and initialise credentials for a first connection.

    Existing complete credentials remain untouched until the verified cutover.
    During initial setup, however, there is no active connection to protect, so
    the compatibility row must be populated immediately.  The consent step and
    other existing consumers use that row to continue the setup journey.
    """
    current = await m365_repo.get_credentials(company_id)
    has_complete_current = bool(
        current
        and all(
            str(current.get(key) or "").strip()
            for key in ("tenant_id", "client_id", "client_secret")
        )
    )
    # Admin-only configuration creates a compatibility row with blank customer
    # credentials.  Such a placeholder is not a legacy connection and must not
    # be inventoried before the company's first managed connection is staged.
    if has_complete_current:
        # The repository returns the stored ciphertext.  Inventory it as-is so a
        # rollback restores the legacy secret exactly; encrypting it again would
        # leave the restored connection with an unusable secret.
        await connection_repo.ensure_legacy(company_id, current.copy())
    candidate = await connection_repo.stage_candidate(
        company_id=company_id,
        tenant_id=tenant_id,
        client_id=provisioned["client_id"],
        client_secret=_encrypt(provisioned["client_secret"]),
        app_object_id=provisioned.get("app_object_id"),
        service_principal_object_id=provisioned.get("service_principal_object_id"),
        client_secret_key_id=provisioned.get("client_secret_key_id"),
        client_secret_expires_at=provisioned.get("client_secret_expires_at"),
    )
    if not has_complete_current:
        await m365_repo.upsert_credentials(
            company_id=company_id,
            tenant_id=tenant_id,
            client_id=provisioned["client_id"],
            client_secret=_encrypt(provisioned["client_secret"]),
            refresh_token=None,
            access_token=None,
            token_expires_at=None,
            app_object_id=provisioned.get("app_object_id"),
            client_secret_key_id=provisioned.get("client_secret_key_id"),
            client_secret_expires_at=provisioned.get("client_secret_expires_at"),
        )
    return candidate


async def get_pending_connection(
    company_id: int, tenant_id: str | None = None
) -> dict[str, Any] | None:
    pending = await connection_repo.get_pending(company_id)
    if tenant_id and pending and str(pending.get("tenant_id", "")).lower() != tenant_id.lower():
        return None
    return pending


async def verify_connection_candidate(
    company_id: int, connection_id: int
) -> dict[str, Any]:
    """Verify tenant, workload access, and future secret-renewal access."""
    candidate = await connection_repo.get(connection_id)
    if not candidate or int(candidate["company_id"]) != company_id:
        raise M365Error("Microsoft 365 connection candidate not found", http_status=404)
    tenant_ok = workload_ok = renewal_ok = False
    error: str | None = None
    try:
        secret = _decrypt(candidate.get("client_secret"))
        token = await _exchange_new_connection_token(
            tenant_id=str(candidate["tenant_id"]),
            client_id=str(candidate["client_id"]),
            client_secret=secret,
        )
        organization = await _graph_get(
            token, "https://graph.microsoft.com/v1.0/organization?$select=id"
        )
        actual_tenant = str((organization.get("value") or [{}])[0].get("id") or "")
        tenant_ok = actual_tenant.lower() == str(candidate["tenant_id"]).lower()
        if not tenant_ok:
            raise M365Error("Candidate authenticated to a different Microsoft 365 tenant")
        await _graph_get(token, "https://graph.microsoft.com/v1.0/users?$top=1&$select=id")
        workload_ok = True
        app_object_id = str(candidate.get("app_object_id") or "")
        if not app_object_id:
            raise M365Error("Candidate has no stable application object identity")
        await _graph_get(
            token,
            f"https://graph.microsoft.com/v1.0/applications/"
            f"{_graph_object_id(app_object_id)}?$select=id",
        )
        renewal_ok = True
    except M365Error as exc:
        error = str(exc)
    await connection_repo.record_verification(
        connection_id, tenant=tenant_ok, workload=workload_ok,
        renewal=renewal_ok, error=error,
    )
    result = await connection_repo.get(connection_id)
    if not result:
        raise M365Error("Microsoft 365 connection candidate disappeared")
    return result


async def _exchange_new_connection_token(
    *, tenant_id: str, client_id: str, client_secret: str | None
) -> str:
    """Acquire a newly provisioned app token after Entra replication.

    ``addPassword`` can return successfully before the new credential is
    accepted by every Microsoft identity endpoint.  The setup page is shown
    immediately afterwards, so a single exchange made by *Complete setup* can
    otherwise reject a valid connection with ``invalid_client``.  Keep this
    retry local to candidate verification: normal authentication failures must
    continue to fail fast for established connections.
    """
    last_error: M365Error | None = None
    delay = 1.0
    for attempt in range(1, 6):
        try:
            token, _, _ = await _exchange_token(
                tenant_id=tenant_id,
                client_id=client_id,
                client_secret=client_secret or "",
                refresh_token=None,
            )
            return token
        except M365Error as exc:
            last_error = exc
            if attempt == 5:
                break
            log_info(
                "New M365 connection credential not yet available; retrying",
                tenant_id=tenant_id,
                client_id=client_id,
                attempt=attempt,
                delay_seconds=delay,
            )
            await asyncio.sleep(delay)
            delay *= 2
    assert last_error is not None
    raise last_error


async def activate_connection_candidate(company_id: int, connection_id: int) -> dict[str, Any]:
    active = await connection_repo.activate(company_id, connection_id)
    from app.services import m365_sync_schedule

    await m365_sync_schedule.ensure_sync_tasks_and_refresh(company_id)
    return active


async def rollback_connection(company_id: int) -> dict[str, Any]:
    return await connection_repo.rollback(company_id)


async def connection_dependency_inventory(connection_id: int) -> list[dict[str, Any]]:
    return await connection_repo.dependency_inventory(connection_id)


async def retire_connection(company_id: int, connection_id: int) -> None:
    connection = await connection_repo.get(connection_id)
    if not connection or int(connection["company_id"]) != company_id:
        raise M365Error("Microsoft 365 connection not found", http_status=404)
    await connection_repo.retire(connection_id)


async def _exchange_token(
    *,
    tenant_id: str,
    client_id: str,
    client_secret: str,
    refresh_token: str | None,
    scope: str | None = None,
) -> tuple[str, str | None, datetime | None]:
    token_endpoint = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    effective_scope = scope or _GRAPH_SCOPE
    data: dict[str, Any]
    if refresh_token:
        data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": f"{effective_scope} offline_access",
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
    else:
        data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": effective_scope,
            "grant_type": "client_credentials",
        }

    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.post(token_endpoint, data=data)
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Microsoft 365 token request timed out ({type(exc).__name__})",
            failure_kind="network",
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Microsoft 365 token request network error ({type(exc).__name__})",
            failure_kind="network",
        ) from exc
    if response.status_code != 200:
        try:
            error_code = str(response.json().get("error") or "")
        except (TypeError, ValueError):
            error_code = ""
        try:
            # The AADSTS code and first sentence say exactly why Entra refused
            # (consent missing, admin approval required, token revoked...).
            error_description = " ".join(
                str(response.json().get("error_description") or "").split()
            ).split(" Trace ID:")[0][:300]
        except (TypeError, ValueError):
            error_description = ""
        if error_code in {"invalid_grant", "interaction_required", "consent_required"}:
            failure_kind = "reauthentication_required"
        elif response.status_code == 429:
            failure_kind = "throttled"
        elif response.status_code >= 500:
            failure_kind = "transient"
        else:
            failure_kind = "permanent"
        grant_type = "refresh_token" if refresh_token else "client_credentials"
        log_error(
            "Failed to acquire Microsoft 365 token",
            tenant_id=tenant_id,
            client_id=client_id,
            grant_type=grant_type,
            status=response.status_code,
            body=response.text,
        )
        raise M365Error(
            "Unable to acquire Microsoft 365 access token"
            + (f" ({error_description})" if error_description else ""),
            http_status=response.status_code,
            graph_error_code=error_code or None,
            failure_kind=failure_kind,
        )

    payload = response.json()
    access_token = str(payload.get("access_token"))
    new_refresh = payload.get("refresh_token")
    expires_in = payload.get("expires_in")
    expires_at: datetime | None = None
    if isinstance(expires_in, (int, float)):
        expires_at = datetime.utcnow().replace(tzinfo=timezone.utc) + timedelta(
            seconds=float(expires_in)
        )
    return access_token, str(new_refresh) if new_refresh else None, expires_at


async def acquire_access_token(
    company_id: int,
    *,
    force_client_credentials: bool = False,
    force_refresh: bool = False,
) -> str:
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("Microsoft 365 credentials have not been configured")

    tenant_id = str(creds.get("tenant_id") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()

    # Resolve the customer boundary before consulting any token cache.  A CSP
    # remap therefore invalidates warm tokens instead of leaking the previous
    # customer's authorization into the new tenant.
    csp_tenant_id = await companies_repo.get_company_csp_tenant_id(company_id)
    effective_tenant_id = str(csp_tenant_id or tenant_id).strip()
    csp_mapping_applied = bool(csp_tenant_id)

    # Reuse a stored token that is still valid (with a 5-minute safety margin).
    # This avoids an unnecessary round-trip to Microsoft's token endpoint on
    # every call (e.g. after an app restart) and prevents transient failures
    # from breaking sync jobs when a perfectly valid token is already cached.
    #
    # For flows that explicitly require application permissions (for example
    # mailbox reporting APIs), callers can set ``force_client_credentials=True``
    # to bypass the cached delegated token and force an app-only token refresh.
    use_app_cache = force_client_credentials or not creds.get("refresh_token")
    token_prefix = "app_" if use_app_cache else ""
    stored_token = creds.get(token_prefix + "access_token")
    stored_expires_at = creds.get(token_prefix + "token_expires_at")
    cache_tenant = creds.get(token_prefix + "token_cache_tenant_id")
    cache_client = creds.get(token_prefix + "token_cache_client_id")
    cache_grant = creds.get("token_cache_grant_type")
    identity_matches = (
        str(cache_tenant or "").casefold() == effective_tenant_id.casefold()
        and str(cache_client or "").casefold() == client_id.casefold()
        and (use_app_cache or cache_grant == "refresh_token")
    )
    if not csp_mapping_applied and not cache_tenant and not cache_client:
        # Legacy records have reliable tenant/client evidence in the credential
        # row itself. Preserve their working cache until the first refresh
        # backfills the explicit cache identity.
        identity_matches = not use_app_cache
    if not force_refresh and stored_token and stored_expires_at and identity_matches:
        # token_expires_at is stored as a naive UTC datetime; compare likewise.
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        margin = timedelta(minutes=5)
        if (
            isinstance(stored_expires_at, datetime)
            and stored_expires_at - margin > now_utc
        ):
            log_info(
                "M365 using cached access token",
                company_id=company_id,
                tenant_id=tenant_id,
                client_id=client_id,
                token_expires_at=str(stored_expires_at),
            )
            return stored_token

    log_info(
        "M365 acquiring access token",
        company_id=company_id,
        tenant_id=tenant_id,
        client_id=client_id,
        effective_tenant_id=effective_tenant_id,
        csp_mapping_applied=csp_mapping_applied,
    )

    stored_refresh = None if force_client_credentials else creds.get("refresh_token")
    grant_type = "refresh_token" if stored_refresh else "client_credentials"
    access_token, refresh, expires_at = await _exchange_token(
        tenant_id=effective_tenant_id,
        client_id=client_id,
        client_secret=creds.get("client_secret") or "",
        refresh_token=stored_refresh,
    )

    log_info(
        "M365 access token acquired successfully",
        company_id=company_id,
        effective_tenant_id=effective_tenant_id,
        client_id=client_id,
        grant_type=grant_type,
    )

    expires_value = None
    if expires_at:
        expires_value = expires_at.astimezone(timezone.utc).replace(tzinfo=None)

    # When using the client_credentials grant (force_client_credentials), the
    # refresh token is not consumed or replaced.  Preserve the existing stored
    # value so that future delegated operations (e.g. auto-granting missing
    # permissions on a 403) can still use it.  Only overwrite when a real
    # refresh token was returned or when a stale one was explicitly cleared.
    refresh_to_store = _encrypt(refresh or creds.get("refresh_token"))

    if grant_type == "client_credentials":
        await m365_repo.update_app_token(
            company_id=company_id, access_token=_encrypt(access_token),
            token_expires_at=expires_value, cache_tenant_id=effective_tenant_id,
            cache_client_id=client_id,
        )
    else:
        await m365_repo.update_tokens(
            company_id=company_id, refresh_token=refresh_to_store,
            access_token=_encrypt(access_token), token_expires_at=expires_value,
            cache_tenant_id=effective_tenant_id, cache_client_id=client_id,
            cache_grant_type=grant_type,
        )
    return access_token


async def acquire_delegated_token(company_id: int) -> str | None:
    """Acquire a delegated token via the stored refresh token.

    Returns the access-token string when a valid refresh token is available,
    or ``None`` when no refresh token is stored or the exchange fails.  The
    resulting token is **not** cached – it is intended for one-shot operations
    such as auto-granting missing application permissions after a 403 error.
    The delegated token carries the scopes that were consented during the
    admin connect flow (including ``AppRoleAssignment.ReadWrite.All``).
    """
    creds = await get_credentials(company_id)
    if not creds:
        return None

    refresh_token = creds.get("refresh_token")
    if not refresh_token:
        return None

    tenant_id = str(creds.get("tenant_id") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()

    try:
        access_token, _, _ = await _exchange_token(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=creds.get("client_secret") or "",
            refresh_token=refresh_token,
        )
        return access_token
    except M365Error:
        return None


async def _acquire_exo_access_token(company_id: int) -> tuple[str, str]:
    """Acquire an app-only access token for the Exchange Online PowerShell REST API.

    Uses the ``client_credentials`` grant with the Exchange Online scope
    (``https://outlook.office365.com/.default``).  The provisioned app must have
    the ``Exchange.ManageAsApp`` application permission and be assigned an
    appropriate Exchange RBAC role (e.g. Exchange Administrator) in the tenant.

    :returns: A tuple of ``(access_token, tenant_id)``.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("Microsoft 365 credentials have not been configured")

    tenant_id = str(creds.get("tenant_id") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()

    access_token, _, _ = await _exchange_token(
        tenant_id=tenant_id,
        client_id=client_id,
        client_secret=creds.get("client_secret") or "",
        refresh_token=None,
        scope=_EXO_SCOPE,
    )
    return access_token, tenant_id


async def _acquire_teams_access_tokens(company_id: int) -> tuple[str, str, str]:
    """Acquire the two documented tokens used by ``Connect-MicrosoftTeams``.

    The returned order is Graph, Teams resource, tenant.  Tokens are neither
    persisted nor shared across company boundaries.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("Microsoft 365 credentials have not been configured")
    tenant_id = str(creds.get("tenant_id") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()
    secret = str(creds.get("client_secret") or "")
    graph_token, _, _ = await _exchange_token(
        tenant_id=tenant_id, client_id=client_id, client_secret=secret,
        refresh_token=None, scope=_GRAPH_SCOPE,
    )
    teams_token, _, _ = await _exchange_token(
        tenant_id=tenant_id, client_id=client_id, client_secret=secret,
        refresh_token=None, scope=_TEAMS_SCOPE,
    )
    return graph_token, teams_token, tenant_id


async def _post_with_redirect(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    max_redirects: int = 3,
) -> httpx.Response:
    """POST to *url* with manual redirect handling that forces port 443.

    Microsoft's SCC/EXO endpoints may 302-redirect to a regional host on a
    non-standard port (e.g. 446).  httpx's built-in ``follow_redirects`` converts
    POST→GET on 302, breaking the InvokeCommand API.  This helper intercepts
    the redirect, rewrites the target to the default HTTPS port (443), and
    preserves the POST method and body.
    """
    response = await client.post(url, headers=headers, json=payload)
    for _ in range(max_redirects):
        if response.status_code not in (301, 302, 303, 307, 308):
            break
        location = response.headers.get("location")
        if not location:
            break
        # Strip any non-default port so the client connects to 443 (the default
        # HTTPS port).  This avoids non-standard ports like 446 that some
        # network policies may not permit.
        parsed = urlsplit(location)
        redirect_url = urlunsplit((
            parsed.scheme,
            parsed.hostname or "",
            parsed.path,
            parsed.query,
            "",
        ))
        response = await client.post(redirect_url, headers=headers, json=payload)
    return response


async def _exo_invoke_command(
    exo_token: str,
    tenant_id: str,
    cmdlet_name: str,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call a single Exchange Online PowerShell cmdlet via the REST InvokeCommand API.

    POSTs to ``https://outlook.office365.com/adminapi/beta/{tenant_id}/InvokeCommand``
    using an app-only EXO access token.  The ``Exchange.ManageAsApp`` application
    permission and an appropriate Exchange RBAC role (e.g. Exchange Administrator)
    must already be granted.

    Returns the raw JSON response body on success.  Raises :exc:`M365Error` on any
    non-200 HTTP status and includes Exchange Online's safe error detail so callers
    can present an actionable remediation failure instead of a silent generic error.
    """
    safe_tenant = quote(str(tenant_id or "").strip(), safe="")
    url = f"https://outlook.office365.com/adminapi/beta/{safe_tenant}/InvokeCommand"
    payload: dict[str, Any] = {
        "CmdletInput": {
            "CmdletName": cmdlet_name,
            "Parameters": parameters or {},
        }
    }
    headers = {
        "Authorization": f"Bearer {exo_token}",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json; charset=utf-8",
    }
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30, follow_redirects=False) as client:
            response = await _post_with_redirect(client, url, headers, payload)
    except httpx.DecodingError as exc:
        raise M365Error(
            f"Exchange Online {cmdlet_name} request decode error: {exc}"
        ) from exc
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Exchange Online {cmdlet_name} request timed out ({type(exc).__name__})"
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Exchange Online {cmdlet_name} network error ({type(exc).__name__})"
        ) from exc
    if response.status_code not in (200, 201, 204):
        error_detail = _exo_error_detail(response)
        log_error(
            "Exchange Online InvokeCommand failed",
            cmdlet=cmdlet_name,
            status=response.status_code,
            error=error_detail,
        )
        detail_suffix = f": {error_detail}" if error_detail else ""
        hint = _EXO_AUTH_FAILURE_HINTS.get(response.status_code, "")
        raise M365Error(
            f"Exchange Online {cmdlet_name} failed ({response.status_code}){detail_suffix}{hint}",
            http_status=response.status_code,
        )
    if response.status_code == 204 or not response.text:
        return {}
    try:
        return response.json()
    except (ValueError, httpx.DecodingError) as exc:
        raise M365Error(
            f"Exchange Online {cmdlet_name} response parse error: {exc}"
        ) from exc


# Exchange Online answers authentication and authorisation failures with an
# empty body, so the status code alone says nothing about the fix.  These
# hints name the setting an administrator has to change.
_EXO_AUTH_FAILURE_HINTS: dict[int, str] = {
    401: (
        ". Exchange Online did not accept MyPortal's sign-in for this tenant. "
        "The MyPortal app needs the Exchange.ManageAsApp application permission "
        "(Office 365 Exchange Online) with admin consent, and the Exchange "
        "Administrator role in the customer's tenant. Reconnect or re-provision "
        "Microsoft 365 from the company's settings, wait a few minutes for the "
        "change to reach Exchange Online, then retry."
    ),
    403: (
        ". Exchange Online signed MyPortal in but refused this action. Assign "
        "the Exchange Administrator role to the MyPortal app in the customer's "
        "tenant (or reconnect Microsoft 365 from the company's settings), then retry."
    ),
}

_WWW_AUTHENTICATE_PARAM = re.compile(r'(\w+)="([^"]*)"')


def _www_authenticate_detail(response: httpx.Response) -> str:
    """Return the error description from a ``WWW-Authenticate`` header, if any."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    try:
        value = headers.get("www-authenticate") or ""
    except AttributeError:
        return ""
    params = dict(_WWW_AUTHENTICATE_PARAM.findall(str(value)))
    return params.get("error_description") or params.get("error") or ""


def _exo_error_detail(response: httpx.Response) -> str:
    """Extract a bounded, single-line error message from an EXO response."""
    candidates: list[Any] = []
    try:
        body = response.json()
    except (ValueError, httpx.DecodingError):
        body = None

    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            # InvokeCommand answers cmdlet failures with a generic message such
            # as "Invalid Operation" and puts the cmdlet's own error in
            # ``details`` / ``innererror``; append it so the cause is visible.
            reasons: list[str] = []
            details = error.get("details")
            inner = error.get("innererror") or error.get("innerError")
            for item in [*(details if isinstance(details, list) else []), inner]:
                message = item.get("message") if isinstance(item, dict) else None
                if isinstance(message, str) and message.strip():
                    reason = message.rsplit("|", 1)[-1].strip()
                    if reason and reason not in reasons:
                        reasons.append(reason)
            headline = error.get("message") or error.get("description")
            if isinstance(headline, str) and headline.strip():
                extra = [reason for reason in reasons if reason != headline.strip()]
                candidates.append(" - ".join([headline.strip(), *extra]))
            candidates.extend(reasons)
        elif isinstance(error, str):
            candidates.append(error)
        candidates.extend(
            (body.get("Message"), body.get("message"), body.get("error_description"))
        )
    candidates.append(getattr(response, "text", ""))
    candidates.append(_www_authenticate_detail(response))

    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        # Control characters make logs difficult to read and can permit log
        # injection. Keep the diagnostic useful while bounding what is exposed.
        return " ".join(candidate.split())[:500]
    return ""


def _scc_delegated_reconnect_error(reason: str) -> M365Error:
    """Build the actionable error raised when no delegated SCC token is available.

    Spam Search & Purge deliberately run under the *user's* delegated
    permissions rather than the MyPortal application, so the operator-facing
    fix is always the same: a Microsoft administrator who holds the Compliance
    Administrator role in the customer tenant must reconnect (which also
    captures the Security & Compliance consent).
    """
    return M365Error(
        "Spam search and purge run under the delegated permissions of the "
        "Microsoft admin who last reconnected this company, not the MyPortal "
        "application. " + reason +
        " Reconnect from Microsoft 365 settings (Grant Microsoft consent), "
        "sign in with an account that is a Compliance Administrator in the customer "
        "tenant (eDiscoveryManager membership for search; Search And Purge "
        "for purge), consent to the Security & Compliance permission when "
        "prompted, then retry the request.",
        http_status=503,
    )


_SCC_RESOURCE_URI = "https://ps.compliance.protection.outlook.com"


async def _merge_manifest_scopes(
    access_token: str, client_id: str, resource_app_id: str, scope_ids: list[str],
    *, access_type: str = "Scope",
) -> int:
    """Merge *scope_ids* for one resource into the app's manifest.

    *access_type* is ``"Scope"`` for delegated permissions or ``"Role"`` for
    application permissions.  Existing ``requiredResourceAccess`` entries are
    kept.  Returns how many entries were added; the manifest is only patched
    when that is non-zero.  Raises :class:`M365Error`.
    """
    applications = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/applications"
        f"?$filter=appId eq '{quote(client_id, safe='')}'&$select=id,requiredResourceAccess",
    )
    application = next(iter(applications.get("value") or []), None)
    if not application or not application.get("id"):
        return 0
    resource_app_id = resource_app_id.lower()
    required = [dict(entry) for entry in application.get("requiredResourceAccess") or []]
    entry = next(
        (
            item for item in required
            if str(item.get("resourceAppId") or "").lower() == resource_app_id
        ),
        None,
    )
    if entry is None:
        entry = {"resourceAppId": resource_app_id, "resourceAccess": []}
        required.append(entry)
    access = list(entry.get("resourceAccess") or [])
    present = {
        str(item.get("id") or "").lower()
        for item in access
        if str(item.get("type") or "").lower() == access_type.lower()
    }
    missing = list(dict.fromkeys(
        scope_id.lower() for scope_id in scope_ids if scope_id.lower() not in present
    ))
    if not missing:
        return 0
    entry["resourceAccess"] = access + [{"id": scope_id, "type": access_type} for scope_id in missing]
    await _graph_patch(
        access_token,
        f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(application['id'])}",
        {"requiredResourceAccess": required},
    )
    return len(missing)


async def _ensure_delegated_scope_on_manifest(
    company_id: int,
    access_token: str,
    *,
    resource_app_id: str,
    scope_name: str,
    create_service_principal: bool = False,
) -> bool:
    """Add one named delegated scope of *resource_app_id* to the app manifest.

    The scope identifier is resolved from the tenant's own resource service
    principal.  When *create_service_principal* is set and the resource has no
    service principal yet (first-party APIs are only instantiated on first
    use), it is created so the scope can be resolved and consented.  Returns
    ``True`` when the manifest was changed.  Failures are logged, never raised.
    """
    creds = await get_credentials(company_id)
    client_id = str((creds or {}).get("client_id") or "").strip()
    if not client_id:
        return False
    try:
        lookup = (
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter=appId eq '{resource_app_id}'&$select=id,appId,oauth2PermissionScopes"
        )
        resource = next(iter((await _graph_get(access_token, lookup)).get("value") or []), None)
        if resource is None and create_service_principal:
            await _graph_post(
                access_token,
                "https://graph.microsoft.com/v1.0/servicePrincipals",
                {"appId": resource_app_id},
            )
            resource = next(iter((await _graph_get(access_token, lookup)).get("value") or []), None)
        scope_id = next(
            (
                str(scope.get("id"))
                for scope in (resource or {}).get("oauth2PermissionScopes") or []
                if scope.get("value") == scope_name and scope.get("id")
            ),
            None,
        )
        if not scope_id:
            log_warning(
                "Delegated scope is not exposed in this tenant; app manifest left unchanged",
                company_id=company_id,
                resource_app_id=resource_app_id,
                scope=scope_name,
            )
            return False
        added = await _merge_manifest_scopes(access_token, client_id, resource_app_id, [scope_id])
    except M365Error as exc:
        log_warning(
            "Could not add delegated scope to the app manifest",
            company_id=company_id,
            scope=scope_name,
            error=str(exc),
        )
        return False
    if added:
        log_info("Added delegated scope to the app manifest", company_id=company_id, scope=scope_name)
    return bool(added)


async def ensure_graph_app_roles_on_manifest(company_id: int, access_token: str) -> int:
    """List every baseline Graph application permission on the app manifest.

    Re-authorisation grants missing roles directly (see
    :func:`try_grant_missing_permissions`), but apps provisioned before a
    permission joined the baseline never listed it in ``requiredResourceAccess``.
    Entra then shows it only under "Other permissions granted", and the
    ``/.default`` admin consent that follows the connect flow cannot grant it.
    Returns how many roles were added.  Failures are logged, never raised.
    """
    creds = await get_credentials(company_id)
    client_id = str((creds or {}).get("client_id") or "").strip()
    if not client_id:
        return 0
    try:
        # Listing a role the tenant's Graph resource does not define makes the
        # manifest invalid, so filter exactly as provisioning does.
        _, graph_sp_role_ids = await _get_sp_app_role_ids(access_token, _GRAPH_APP_ID)
        roles = [r for r in _PROVISION_APP_ROLES if _is_graph_role_grantable(r, graph_sp_role_ids)]
        roles.extend(await _get_dynamic_graph_app_role_ids(access_token))
        added = await _merge_manifest_scopes(
            access_token, client_id, _GRAPH_APP_ID, roles, access_type="Role",
        )
    except M365Error as exc:
        log_warning(
            "Could not add Graph application permissions to the app manifest",
            company_id=company_id,
            **_safe_m365_error_fields(exc),
        )
        return 0
    if added:
        log_info(
            "Added Graph application permissions to the app manifest",
            company_id=company_id, added=added,
        )
    return added


async def ensure_exchange_manage_as_app_on_manifest(company_id: int, access_token: str) -> bool:
    """List Office 365 Exchange Online ``Exchange.ManageAsApp`` on the app manifest.

    Provisioning grants the role directly, but without a manifest entry Entra
    does not show it under API permissions and Exchange cmdlets such as
    ``Set-MailboxMessageConfiguration`` (email signatures) can be refused.
    Returns ``True`` when the manifest was changed.  Failures are logged, never raised.
    """
    creds = await get_credentials(company_id)
    client_id = str((creds or {}).get("client_id") or "").strip()
    if not client_id:
        return False
    try:
        _, exo_sp_role_ids = await _get_sp_app_role_ids(access_token, _EXO_APP_ID)
        if _EXO_MANAGE_AS_APP_ROLE not in exo_sp_role_ids:
            log_warning(
                "Exchange.ManageAsApp is not exposed in this tenant; app manifest left unchanged",
                company_id=company_id,
            )
            return False
        added = await _merge_manifest_scopes(
            access_token, client_id, _EXO_APP_ID, [_EXO_MANAGE_AS_APP_ROLE], access_type="Role",
        )
    except M365Error as exc:
        log_warning(
            "Could not add Exchange.ManageAsApp to the app manifest",
            company_id=company_id,
            **_safe_m365_error_fields(exc),
        )
        return False
    if added:
        log_info("Added Exchange.ManageAsApp to the app manifest", company_id=company_id)
    return bool(added)


async def ensure_ediscovery_delegated_permission(company_id: int, access_token: str) -> bool:
    """Add Microsoft Graph ``eDiscovery.ReadWrite.All`` (delegated) to the app manifest.

    Spam Search & Purge exchanges the stored refresh token for this scope.
    Requesting it dynamically on the connect consent screen only records the
    administrator's personal consent when they tick "Consent on behalf of your
    organization"; without that the exchange fails with AADSTS65001.  Listing
    it statically lets the admin-consent step that follows the connect flow
    (``https://graph.microsoft.com/.default``) grant it tenant-wide, which is
    what granting admin consent in the Entra portal does.

    *access_token* is the administrator's delegated Graph token from the
    connect flow (``Application.ReadWrite.All``).
    """
    return await _ensure_delegated_scope_on_manifest(
        company_id, access_token,
        resource_app_id=_GRAPH_APP_ID, scope_name=EDISCOVERY_SCOPE_NAME,
    )


async def ensure_ediscovery_download_permission(company_id: int, access_token: str) -> bool:
    """Add Microsoft Purview eDiscovery ``eDiscovery.Download.Read`` to the app manifest.

    Search statistics reports (``reportFileMetadata.downloadUrl``) are served
    by the eDiscovery proxy, which only accepts a token for the
    MicrosoftPurviewEDiscovery resource carrying this scope.
    """
    return await _ensure_delegated_scope_on_manifest(
        company_id, access_token,
        resource_app_id=PURVIEW_EDISCOVERY_APP_ID,
        scope_name=EDISCOVERY_DOWNLOAD_SCOPE_NAME,
        create_service_principal=True,
    )


async def ensure_scc_delegated_permission(company_id: int, access_token: str) -> bool:
    """Add the Security & Compliance delegated scopes to the company's app manifest.

    The chained Security & Compliance consent requests
    ``https://ps.compliance.protection.outlook.com/.default``.  A ``/.default``
    request only resolves against resources listed in the app registration's
    ``requiredResourceAccess``; when the resource is absent Microsoft rejects
    the consent with AADSTS650057 ("Invalid resource") and any token it still
    issues carries no usable delegated permission, so Purview answers 401.

    Scope identifiers are resolved from the tenant's own resource service
    principal rather than copied.  Existing entries for the resource (such as
    an application role) are kept; only missing delegated scopes are merged in.
    *access_token* is the administrator's delegated Graph token from the
    connect flow (``Application.ReadWrite.All``).  Returns ``True`` when the
    manifest was changed.  Failures are logged, never raised: the connect flow
    must not be interrupted by this best-effort repair.
    """
    creds = await get_credentials(company_id)
    client_id = str((creds or {}).get("client_id") or "").strip()
    if not client_id:
        return False
    try:
        resources = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter=servicePrincipalNames/any(n:n eq '{_SCC_RESOURCE_URI}')"
            "&$select=id,appId,oauth2PermissionScopes",
        )
        resource = next(iter(resources.get("value") or []), None)
        if not resource:
            resources = await _graph_get(
                access_token,
                "https://graph.microsoft.com/v1.0/servicePrincipals"
                f"?$filter=appId eq '{_SCC_APP_ID}'&$select=id,appId,oauth2PermissionScopes",
            )
            resource = next(iter(resources.get("value") or []), None)
        resource_app_id = str((resource or {}).get("appId") or "").strip().lower()
        scope_ids = [
            str(scope.get("id")).lower()
            for scope in (resource or {}).get("oauth2PermissionScopes") or []
            if scope.get("id") and scope.get("isEnabled", True)
        ]
        if not resource_app_id or not scope_ids:
            log_warning(
                "Security & Compliance resource exposes no delegated scopes; "
                "app manifest left unchanged",
                company_id=company_id,
            )
            return False
        missing = await _merge_manifest_scopes(access_token, client_id, resource_app_id, scope_ids)
        if not missing:
            return False
    except M365Error as exc:
        log_warning(
            "Could not add Security & Compliance delegated scopes to the app manifest",
            company_id=company_id,
            error=str(exc),
        )
        return False
    log_info(
        "Added Security & Compliance delegated scopes to the app manifest",
        company_id=company_id,
        scopes=missing,
    )
    return True


async def _acquire_scc_access_token(company_id: int) -> tuple[str, str]:
    """Acquire a delegated Security & Compliance access token.

    The token is always acquired from the refresh token of the Microsoft
    administrator who last completed the connect flow.  That flow consents to
    :data:`CONNECT_SCOPE` and then chains a second authorization for
    :data:`SCC_CONNECT_SCOPE`
    (``https://ps.compliance.protection.outlook.com/.default``), so the stored
    refresh token covers both scope sets.  Purview then
    authorizes the call as that *user*, whose own Compliance Administrator /
    eDiscoveryManager / Search And Purge role membership is what grants
    access.

    There is intentionally **no** app-only ``client_credentials`` fallback:
    silently switching to the MyPortal application produced confusing 401
    errors ("Purview rejected the application's credentials") whenever the
    tenant had not separately granted the app Exchange.ManageAsApp, while the
    real gap was simply a missing delegated consent.  When the delegated path
    is unavailable we raise an actionable :class:`M365Error` (503) that tells
    the operator to reconnect as a Compliance Administrator.

    The rotated refresh token returned by the grant is persisted so the next
    exchange does not fail with a stale (already-rotated) token.

    :returns: A tuple of ``(access_token, tenant_id)``.
    """
    return await _acquire_delegated_access_token(
        company_id,
        scope=_SCC_SCOPE,
        missing_reason=(
            "The stored delegated sign-in can no longer issue a Security "
            "& Compliance token (it is expired, was revoked, or predates "
            "the Security & Compliance consent). "
        ),
        error_factory=_scc_delegated_reconnect_error,
        label="SCC",
    )


def _ediscovery_reconnect_error(reason: str) -> M365Error:
    """Actionable error raised when no delegated eDiscovery token is available."""
    return M365Error(
        "Spam search and purge run through the Microsoft Graph eDiscovery API "
        "under the delegated permissions of the Microsoft admin who last "
        "reconnected this company. " + reason +
        " Reconnect from Microsoft 365 settings as an admin who holds the "
        "eDiscovery Manager and Search And Purge roles in Microsoft Purview, "
        "consent to eDiscovery.ReadWrite.All when prompted, then retry.",
        http_status=503,
    )


async def _acquire_ediscovery_access_token(company_id: int) -> str:
    """Acquire a delegated Microsoft Graph token carrying eDiscovery.ReadWrite.All.

    Like :func:`_acquire_scc_access_token` this always uses the stored refresh
    token of the administrator who last connected the company, because the
    Graph eDiscovery API authorizes the signed-in user's Purview roles.
    """
    token, _ = await _acquire_delegated_access_token(
        company_id,
        scope=EDISCOVERY_SCOPE,
        missing_reason=(
            "The stored delegated sign-in can no longer issue an eDiscovery "
            "token (it is expired, was revoked, or predates the "
            "eDiscovery.ReadWrite.All consent). "
        ),
        error_factory=_ediscovery_reconnect_error,
        label="eDiscovery",
    )
    return token


async def _acquire_ediscovery_download_token(company_id: int) -> str:
    """Acquire a delegated token for downloading eDiscovery reports.

    The eDiscovery proxy behind ``reportFileMetadata.downloadUrl`` accepts a
    MicrosoftPurviewEDiscovery token with ``eDiscovery.Download.Read`` (sent
    with ``X-AllowWithAADToken: true``), not a Microsoft Graph token.
    """
    token, _ = await _acquire_delegated_access_token(
        company_id,
        scope=EDISCOVERY_DOWNLOAD_SCOPE,
        missing_reason=(
            "The stored delegated sign-in cannot download eDiscovery reports "
            "(eDiscovery.Download.Read has not been granted). "
        ),
        error_factory=_ediscovery_reconnect_error,
        label="eDiscovery download",
    )
    return token


async def _acquire_delegated_access_token(
    company_id: int,
    *,
    scope: str,
    missing_reason: str,
    error_factory: Any,
    label: str,
) -> tuple[str, str]:
    """Exchange the stored delegated refresh token for *scope*.

    The rotated refresh token returned by the grant is persisted so the next
    exchange does not fail with a stale (already-rotated) token.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("Microsoft 365 credentials have not been configured")

    tenant_id = str(creds.get("tenant_id") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()
    client_secret = creds.get("client_secret") or ""

    refresh_token = creds.get("refresh_token")
    if not refresh_token:
        raise error_factory(
            "No delegated administrator sign-in is stored for this company. "
        )

    try:
        access_token, new_refresh, _ = await _exchange_token(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            scope=scope,
        )
    except M365Error as exc:
        # ``reauthentication_required`` covers expired/revoked refresh tokens
        # *and* a refresh token issued before the scope was consented
        # (consent_required).  Both are fixed by the same reconnect.
        if getattr(exc, "failure_kind", None) == "reauthentication_required":
            raise error_factory(missing_reason + f"Microsoft reported: {exc} ") from exc
        raise

    if new_refresh:
        # Microsoft rotates refresh tokens on each grant; persist the new one
        # or the next delegated exchange fails with the stale token.
        await m365_repo.update_tokens(
            company_id=company_id,
            refresh_token=encrypt_secret(new_refresh),
            access_token=None,
            token_expires_at=None,
        )

    log_info(
        f"{label} access token acquired via delegated (refresh_token) grant",
        company_id=company_id,
        tenant_id=tenant_id,
    )
    return access_token, tenant_id


def _jwt_claims(token: str) -> dict[str, Any]:
    """Decode the payload of a JWT access token without verification.

    Returns an empty dict when the token is not a decodable JWT.  Used for
    ``X-AnchorMailbox`` routing hints and for 401/403 diagnostics: the claims
    (``adminconsenttoken``, ``scope``, ``upn``) are what tell an operator
    whether Purview rejected the *consent kind* of the token (missing admin
    consent) versus the administrator's *tenant role* (which the claims cannot
    show and must be checked in the tenant).
    """
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        padding = 4 - len(parts[1]) % 4
        payload_bytes = base64.urlsafe_b64decode(parts[1] + "=" * padding)
        claims = json.loads(payload_bytes)
        return claims if isinstance(claims, dict) else {}
    except Exception:  # noqa: BLE001 - best-effort; absence is non-fatal
        return {}


def _scc_token_claim_digest(token: str) -> str:
    """One-line diagnostic digest of the claims that determine Purview access.

    Entra v1 access tokens expose the client application as ``appid``; v2
    tokens use ``azp``.  Supporting both is important because the SCC endpoint
    requires the value in X-AnchorMailbox to establish the organization
    context before it runs a cmdlet.
    """
    claims = _jwt_claims(token)
    if not claims:
        return "token claims undecodable"
    app_id = str(claims.get("appid") or claims.get("azp") or "").strip()
    return (
        f"aud={claims.get('aud')!r} appid={app_id!r} "
        f"scp={claims.get('scp') or claims.get('scope')!r} "
        f"adminconsenttoken={claims.get('adminconsenttoken')!r} "
        f"upn={claims.get('preferred_username') or claims.get('upn')!r} "
        f"oid={claims.get('oid')!r}"
    )


def _jwt_appid(token: str) -> str | None:
    """Extract the ``appid`` claim from a JWT access token without verification.

    Used to build an ``X-AnchorMailbox`` routing hint for SCC REST API calls so
    that requests reach the correct Exchange/Purview forest rather than the
    Microsoft-internal FFO pre-production environment (DC=FFO,DC=extest).
    """
    claims = _jwt_claims(token)
    app_id = str(claims.get("appid") or claims.get("azp") or "").strip()
    return app_id or None


def _scc_anchor_mailbox(token: str, route_organization: str) -> str | None:
    """Return the ``X-AnchorMailbox`` routing hint matching the token kind.

    Purview authorizes the anchor identity together with the token, so the
    anchor must describe the same principal.  A delegated (user) token carries
    an ``scp`` claim and is anchored to the signed-in administrator's UPN, as
    ``Connect-IPPSSession -UserPrincipalName`` does.  Sending the app-style
    anchor with a delegated token makes Purview reject an otherwise valid
    Compliance Administrator with 401.  App-only tokens keep the app anchor.
    """
    claims = _jwt_claims(token)
    if claims.get("scp"):
        upn = str(claims.get("upn") or claims.get("preferred_username") or "").strip()
        if upn and "@" in upn:
            return f"UPN:{upn}"
    app_id = str(claims.get("appid") or claims.get("azp") or "").strip()
    if app_id and route_organization:
        return f"app:{app_id}@{route_organization}"
    return None


async def _scc_invoke_command(
    scc_token: str,
    tenant_id: str,
    cmdlet_name: str,
    parameters: dict[str, Any] | None = None,
    *,
    organization: str | None = None,
) -> dict[str, Any]:
    """Call a Security & Compliance PowerShell cmdlet via the Purview REST InvokeCommand API.

    POSTs to the Security & Compliance admin API. When *organization* is
    supplied, its initial ``*.onmicrosoft.com`` domain is used in both the URL
    route and the routing header, matching ``Connect-IPPSSession -Organization``.
    Other callers continue to use *tenant_id*. The request uses a Security &
    Compliance access token (delegated or app-only) that carries a Compliance
    Administrator (or Global Administrator) role so that cmdlets such as
    ``Get-ProtectionAlert`` and ``New-ProtectionAlert`` succeed.

    An ``X-AnchorMailbox`` header matching the token kind is included (the
    administrator's UPN for delegated tokens, the app for app-only tokens).
    Compliance-search callers must supply the tenant's initial domain because
    using the tenant GUID in the route can make Purview look for ``CN={tenant GUID}`` in the FFO test forest.

    Returns the raw JSON response body on success.  Raises :exc:`M365Error` on any
    non-200 HTTP status.
    """
    route_organization = str(organization or tenant_id or "").strip().lower()
    if organization and not _SCC_ORGANIZATION_PATTERN.fullmatch(route_organization):
        raise M365Error("Invalid Security & Compliance organization identifier")
    safe_organization = quote(route_organization, safe="")
    url = (
        "https://ps.compliance.protection.outlook.com/adminapi/beta/"
        f"{safe_organization}/InvokeCommand"
    )
    payload: dict[str, Any] = {
        "CmdletInput": {
            "CmdletName": cmdlet_name,
            "Parameters": parameters or {},
        }
    }
    headers = {
        "Authorization": f"Bearer {scc_token}",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json; charset=utf-8",
    }
    anchor = _scc_anchor_mailbox(scc_token, route_organization)
    if anchor:
        headers["X-AnchorMailbox"] = anchor
    for attempt in range(_SCC_CONNECT_RETRIES + 1):
        try:
            async with monitored_client(httpx.AsyncClient, timeout=_SCC_TIMEOUT, follow_redirects=False) as client:
                response = await _post_with_redirect(client, url, headers, payload)
            break
        except httpx.DecodingError as exc:
            raise M365Error(
                f"Security & Compliance {cmdlet_name} request decode error: {exc}"
            ) from exc
        except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
            if attempt < _SCC_CONNECT_RETRIES:
                wait = _SCC_CONNECT_RETRY_BASE_SECONDS * (2 ** attempt)
                log_warning(
                    "Security & Compliance connection failed; retrying",
                    cmdlet=cmdlet_name,
                    attempt=attempt + 1,
                    wait_seconds=wait,
                    error=type(exc).__name__,
                )
                await asyncio.sleep(wait)
                continue
            raise M365Error(
                f"Security & Compliance {cmdlet_name} request timed out "
                f"({type(exc).__name__}){_SCC_CONNECT_RETRY_HINT}"
            ) from exc
        except httpx.TimeoutException as exc:
            raise M365Error(
                f"Security & Compliance {cmdlet_name} request timed out ({type(exc).__name__})"
            ) from exc
        except httpx.NetworkError as exc:
            raise M365Error(
                f"Security & Compliance {cmdlet_name} network error ({type(exc).__name__})"
            ) from exc
    if response.status_code not in (200, 201, 204):
        error_detail = _exo_error_detail(response)
        raw_body = (getattr(response, "text", "") or "").split()
        raw_detail = " ".join(raw_body)[:2000]
        log_error(
            "Security & Compliance InvokeCommand failed",
            cmdlet=cmdlet_name,
            status=response.status_code,
            error=error_detail,
            # Purview 401 bodies are often empty or HTML the extractor cannot
            # parse, so keep the raw body too; without it the rejection reason
            # is lost entirely.
            raw_body=raw_detail or None,
        )
        claim_digest: str | None = None
        if response.status_code in (401, 403):
            claim_digest = _scc_token_claim_digest(scc_token)
            log_warning(
                "Security & Compliance call rejected; token claims recorded",
                cmdlet=cmdlet_name,
                status=response.status_code,
                claims=claim_digest,
            )
        detail_suffix = f": {error_detail}" if error_detail else ""
        if response.status_code in (401, 403):
            claims = _jwt_claims(scc_token)
            rbac_denied = "is not allowed to call" in f"{error_detail} {raw_detail}".lower()
            if response.status_code == 403 and rbac_denied:
                # Purview authenticated the caller and consent is in place;
                # the cmdlet is missing from the caller's Purview role groups.
                upn = claims.get("upn") or claims.get("preferred_username") or "the signed-in administrator"
                interpretation = (
                    f"Purview refused the cmdlet for {upn}: that account has no "
                    f"Microsoft Purview role that includes {cmdlet_name}. In the "
                    "Microsoft Purview portal (Settings → Roles and scopes → Role "
                    "groups) add the account to Organization Management or "
                    "Compliance Administrator, or reconnect the company as a "
                    "Global Administrator, then wait up to an hour for the role "
                    "to apply"
                )
            elif claims and claims.get("adminconsenttoken"):
                interpretation = (
                    "adminconsenttoken present = the consent is valid; the "
                    "rejection is the administrator's tenant-side role"
                )
            else:
                interpretation = (
                    "adminconsenttoken missing = the tenant granted user "
                    "consent, not admin consent; have a Global Administrator "
                    "reconnect the company or grant admin "
                    "consent for the app's Microsoft Exchange Online "
                    "Protection delegated permissions"
                )
            detail_suffix += f" Token claims: {claim_digest} ({interpretation})"
        raise M365Error(
            f"Security & Compliance {cmdlet_name} failed ({response.status_code}){detail_suffix}",
            http_status=response.status_code,
        )
    if response.status_code == 204 or not response.text:
        return {}
    try:
        return response.json()
    except (ValueError, httpx.DecodingError) as exc:
        raise M365Error(
            f"Security & Compliance {cmdlet_name} response parse error: {exc}"
        ) from exc


async def _graph_get(
    access_token: str,
    url: str,
    *,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    _validate_graph_url(url)
    req_headers: dict[str, str] = {"Authorization": f"Bearer {access_token}"}
    if extra_headers:
        req_headers.update(extra_headers)
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.get(url, headers=req_headers)
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Microsoft Graph request timed out ({type(exc).__name__})"
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Microsoft Graph network error ({type(exc).__name__})"
        ) from exc
    if response.status_code != 200:
        log_error(
            "Microsoft Graph request failed",
            url=url,
            status=response.status_code,
            body=response.text,
        )
        graph_error_code: str | None = None
        try:
            graph_error_code = (response.json().get("error") or {}).get("code")
        except Exception:  # noqa: BLE001
            graph_error_code = None
        raise M365Error(
            f"Microsoft Graph request failed ({response.status_code})",
            http_status=response.status_code,
            graph_error_code=graph_error_code,
        )
    return response.json()


_OFFBOARDED_STAFF_SITE_DISPLAY_NAME = "Offboarded Staff"
_OFFBOARDED_STAFF_SITE_ALIAS = "OffboardedStaff"


def _sharepoint_export_site_option(site: dict[str, Any], drive: dict[str, Any]) -> dict[str, Any] | None:
    site_id = str(site.get("id") or "").strip()
    drive_id = str(drive.get("id") or "").strip()
    if not site_id or not drive_id:
        return None
    display_name = str(site.get("displayName") or site.get("name") or site.get("webUrl") or site_id).strip()
    drive_name = drive.get("name") or "Documents"
    return {
        "site_id": site_id,
        "site_name": display_name,
        "site_web_url": site.get("webUrl"),
        "drive_id": drive_id,
        "drive_name": drive_name,
        "drive_web_url": drive.get("webUrl"),
        "label": f"{display_name} ({drive_name})",
    }


def _is_offboarded_staff_site(site: dict[str, Any]) -> bool:
    values = (site.get("site_name"), site.get("displayName"), site.get("name"))
    return any(str(value or "").strip().casefold() == _OFFBOARDED_STAFF_SITE_DISPLAY_NAME.casefold() for value in values)


async def list_sharepoint_export_sites(company_id: int) -> list[dict[str, Any]]:
    """Return SharePoint sites with their default document-library drive IDs for export selection."""

    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    try:
        sites = await _graph_get_all(
            access_token,
            "https://graph.microsoft.com/v1.0/sites?search=*&$select=id,displayName,name,webUrl&$top=200",
        )
    except M365Error as exc:
        if exc.http_status == 403:
            raise M365Error(
                "Microsoft Graph permission denied while loading SharePoint sites. "
                "Grant the Sites.Read.All application permission to the Microsoft 365 enterprise app, "
                "then reconnect the company from Microsoft 365 settings so MyPortal can repair missing permissions.",
                http_status=exc.http_status,
                graph_error_code=exc.graph_error_code,
            ) from exc
        raise
    options: list[dict[str, Any]] = []
    for site in sites:
        site_id = str(site.get("id") or "").strip()
        if not site_id:
            continue
        try:
            drive = await _graph_get(
                access_token,
                f"https://graph.microsoft.com/v1.0/sites/{quote(site_id, safe='')}/drive?$select=id,name,webUrl",
            )
        except M365Error as exc:
            log_warning(
                "Skipping SharePoint site without accessible default drive",
                company_id=company_id,
                site_id=site_id,
                http_status=exc.http_status,
                error=str(exc),
            )
            continue
        drive_id = str(drive.get("id") or "").strip()
        if not drive_id:
            continue
        option = _sharepoint_export_site_option(site, drive)
        if option:
            options.append(option)
    options.sort(key=lambda item: str(item.get("label") or "").lower())
    return options


async def create_offboarded_staff_export_site(company_id: int) -> dict[str, Any]:
    """Create the default Offboarded Staff SharePoint site and return its export option."""

    existing_sites = await list_sharepoint_export_sites(company_id)
    for option in existing_sites:
        if _is_offboarded_staff_site(option):
            return {"status": "exists", "site": option}

    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    payload = {
        "displayName": _OFFBOARDED_STAFF_SITE_DISPLAY_NAME,
        "description": "Default destination for staff OneDrive exports created by MyPortal.",
        "groupTypes": ["Unified"],
        "mailEnabled": True,
        "mailNickname": _OFFBOARDED_STAFF_SITE_ALIAS,
        "securityEnabled": False,
        "visibility": "Private",
    }
    try:
        group = await _graph_post(access_token, "https://graph.microsoft.com/v1.0/groups", payload)
    except M365Error as exc:
        if exc.http_status == 403:
            raise M365Error(
                "Microsoft Graph permission denied while creating the Offboarded Staff site. "
                "Grant Group.ReadWrite.All and Sites.ReadWrite.All application permissions, then reconnect the company.",
                http_status=exc.http_status,
                graph_error_code=exc.graph_error_code,
            ) from exc
        raise

    group_id = str(group.get("id") or "").strip()
    if not group_id:
        raise M365Error("Microsoft Graph did not return a group ID for the Offboarded Staff site")

    last_exc: M365Error | None = None
    for attempt in range(1, 7):
        try:
            site = await _graph_get(
                access_token,
                f"https://graph.microsoft.com/v1.0/groups/{quote(group_id, safe='')}/sites/root?$select=id,displayName,name,webUrl",
            )
            drive = await _graph_get(
                access_token,
                f"https://graph.microsoft.com/v1.0/sites/{quote(str(site.get('id') or ''), safe='')}/drive?$select=id,name,webUrl",
            )
            option = _sharepoint_export_site_option(site, drive)
            if option:
                return {"status": "created", "site": option}
        except M365Error as exc:
            last_exc = exc
            if exc.http_status not in (400, 404):
                raise
        await asyncio.sleep(min(attempt * 2, 10))

    raise M365Error(
        "Created the Offboarded Staff Microsoft 365 group, but its SharePoint site is not ready yet. Refresh sites again in a few minutes.",
        http_status=last_exc.http_status if last_exc else None,
        graph_error_code=last_exc.graph_error_code if last_exc else None,
    )


async def _graph_get_all(access_token: str, url: str) -> list[dict[str, Any]]:
    """GET a Microsoft Graph collection endpoint, following ``@odata.nextLink`` pagination.

    Many Graph list endpoints (e.g. conditionalAccessPolicies,
    deviceCompliancePolicies) return a single page of results with an
    ``@odata.nextLink`` property pointing to the next page.  Callers that only
    fetch the first page may miss resources and produce incorrect results.  This
    helper transparently fetches all pages and returns the combined ``value`` list.
    """
    items: list[dict[str, Any]] = []
    while url:
        data = await _graph_get(access_token, url)
        items.extend(data.get("value", []))
        url = data.get("@odata.nextLink")
    return items


def _graph_path_segment(value: Any) -> str:
    """Encode a dynamic Microsoft Graph path value as one safe URL segment."""
    return quote(str(value).strip(), safe="")


def _graph_object_id(value: Any) -> str:
    """Validate a Microsoft Entra directory object ID GUID for Graph paths."""
    candidate = str(value).strip()
    if not _GRAPH_OBJECT_ID_PATTERN.fullmatch(candidate):
        raise M365Error("Invalid Microsoft Graph object ID", http_status=400)
    return candidate


def _validate_graph_url(url: str) -> None:
    """Reject non-Microsoft Graph targets to prevent SSRF via forwarded URLs."""
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"

    if (
        scheme != "https"
        or host not in _GRAPH_ALLOWED_HOSTS
        or parsed.username
        or parsed.password
        or parsed.port is not None
        or parsed.fragment
    ):
        log_error("Rejected non-Graph URL in Microsoft Graph helper", url=url)
        raise M365Error("Invalid Microsoft Graph URL", http_status=400)

    segments = path.split("/")
    has_versioned_resource_path = (
        len(segments) >= _GRAPH_MIN_PATH_SEGMENTS
        and segments[0] == ""
        and segments[1] in _GRAPH_API_VERSIONS
    )
    if not has_versioned_resource_path:
        log_error("Rejected non-Graph URL in Microsoft Graph helper", url=url)
        raise M365Error("Invalid Microsoft Graph URL", http_status=400)

    resource_segments = segments[2:]
    contains_unsafe_resource_segments = not resource_segments
    for segment in resource_segments:
        if segment == "" or unquote(segment) in {".", ".."}:
            contains_unsafe_resource_segments = True
            break
    if contains_unsafe_resource_segments:
        log_error("Rejected unsafe Graph path in Microsoft Graph helper", url=url)
        raise M365Error("Invalid Microsoft Graph URL", http_status=400)


async def _graph_post(
    access_token: str,
    url: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    _validate_graph_url(url)
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Microsoft Graph POST timed out ({type(exc).__name__})"
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Microsoft Graph POST network error ({type(exc).__name__})"
        ) from exc
    if response.status_code not in (200, 201, 204):
        graph_error_code: str | None = None
        graph_error_message: str | None = None
        graph_error_detail_codes: tuple[str, ...] = ()
        try:
            err = (response.json().get("error") or {})
            code_value = err.get("code")
            message_value = err.get("message")
            if isinstance(code_value, str):
                graph_error_code = code_value
            if isinstance(message_value, str):
                graph_error_message = message_value
            details = err.get("details")
            if isinstance(details, list):
                graph_error_detail_codes = tuple(
                    code
                    for detail in details
                    if isinstance(detail, dict)
                    and isinstance((code := detail.get("code")), str)
                )
        except Exception:  # noqa: BLE001
            graph_error_code = None
            graph_error_message = None
            graph_error_detail_codes = ()
        # Role assignment creation is idempotent from MyPortal's perspective.
        # Although Graph commonly reports an existing assignment as 409, some
        # tenants return Request_BadRequest/InvalidUpdate instead.  Treat only
        # that precise response on a role-assignment collection as success so
        # a repeated tenant confirmation cannot fail on a grant it already has.
        if _is_app_role_assignment_already_exists_response(
            url=url,
            status=response.status_code,
            graph_error_code=graph_error_code,
            graph_error_message=graph_error_message,
            graph_error_detail_codes=graph_error_detail_codes,
        ):
            log_info("App role assignment already exists, skipping", url=url)
            return {}
        if _is_app_owner_already_exists_response(
            url=url,
            status=response.status_code,
            graph_error_code=graph_error_code,
            graph_error_message=graph_error_message,
        ):
            log_info("Application owner already exists, skipping", url=url)
            return {}
        log_error(
            "Microsoft Graph POST failed",
            url=url,
            status=response.status_code,
            body=response.text,
        )
        suffix = f": {graph_error_message}" if graph_error_message else ""
        raise M365Error(
            f"Microsoft Graph POST failed ({response.status_code}){suffix}",
            http_status=response.status_code,
            graph_error_code=graph_error_code,
            graph_error_detail_codes=graph_error_detail_codes,
        )
    if response.status_code == 204:
        return {}
    return response.json()


# Microsoft Graph occasionally returns a transient 400 / 404 immediately after a
# new service principal is created because the SP's role catalogue has not yet
# replicated across all Graph regions.  The error body looks like
# ``{"error":{"code":"Request_BadRequest","message":"Permission being assigned
# was not found on application"}}`` even though the requested ``appRoleId`` is a
# valid role on the resource SP (e.g. User.Read.All on Microsoft Graph).  The
# documented mitigation is to retry with backoff – the assignment succeeds
# within a few seconds once propagation completes.
_APP_ROLE_ASSIGN_TRANSIENT_MESSAGE = "permission being assigned was not found"
_APP_ROLE_ASSIGN_ALREADY_EXISTS_MESSAGE = "permission being assigned already exists on the object"
_APP_OWNER_ALREADY_EXISTS_MESSAGE = (
    "one or more added object references already exist for the following "
    "modified properties: 'owners'."
)


def _is_app_owner_already_exists_response(
    *,
    url: str,
    status: int,
    graph_error_code: str | None,
    graph_error_message: str | None,
) -> bool:
    """Recognize the precise Graph response for an existing app owner."""
    path = urlsplit(url).path.rstrip("/")
    return (
        path.endswith("/owners/$ref")
        and status == 400
        and graph_error_code == "Request_BadRequest"
        and (graph_error_message or "").strip().lower()
        == _APP_OWNER_ALREADY_EXISTS_MESSAGE
    )


def _is_app_owner_already_exists_error(exc: "M365Error") -> bool:
    """Recognize an existing-owner response after it has been wrapped."""
    return (
        exc.http_status == 400
        and exc.graph_error_code == "Request_BadRequest"
        and _APP_OWNER_ALREADY_EXISTS_MESSAGE in str(exc).strip().lower()
    )


def _is_app_role_assignment_already_exists_response(
    *,
    url: str,
    status: int,
    graph_error_code: str | None,
    graph_error_message: str | None,
    graph_error_detail_codes: tuple[str, ...],
) -> bool:
    """Recognize Graph's non-standard duplicate role-assignment response."""
    path = urlsplit(url).path.rstrip("/")
    is_assignment_collection = path.endswith("/appRoleAssignments") or path.endswith(
        "/appRoleAssignedTo"
    )
    return (
        is_assignment_collection
        and status == 400
        and graph_error_code == "Request_BadRequest"
        and "InvalidUpdate" in graph_error_detail_codes
        and (graph_error_message or "").strip().lower()
        == _APP_ROLE_ASSIGN_ALREADY_EXISTS_MESSAGE
    )


def _is_app_role_assignment_already_exists_error(exc: "M365Error") -> bool:
    """Recognize the duplicate response after it has been wrapped."""
    return (
        exc.http_status == 400
        and exc.graph_error_code == "Request_BadRequest"
        and "InvalidUpdate" in exc.graph_error_detail_codes
        and _APP_ROLE_ASSIGN_ALREADY_EXISTS_MESSAGE in str(exc).lower()
    )


def _is_app_role_assignment_propagation_error(exc: "M365Error") -> bool:
    if exc.http_status == 404:
        return True
    if exc.http_status == 400:
        # Graph can express the same newly-created-principal propagation race
        # as a generic Request_BadRequest with only an InvalidUpdate detail.
        # This predicate is used solely for app-role assignment POSTs, so the
        # bounded retry cannot turn unrelated application updates into retries.
        if (
            exc.graph_error_code == "Request_BadRequest"
            and "InvalidUpdate" in exc.graph_error_detail_codes
        ):
            return True
        message = (str(exc) or "").lower()
        if _APP_ROLE_ASSIGN_TRANSIENT_MESSAGE in message:
            return True
    return False


async def _post_app_role_assignment_with_retry(
    access_token: str,
    url: str,
    payload: dict[str, Any],
    *,
    max_attempts: int = 10,
    initial_delay_seconds: float = 2.0,
    max_delay_seconds: float = 30.0,
) -> dict[str, Any]:
    """POST an ``appRoleAssignments`` payload, retrying transient propagation errors.

    Microsoft Graph can take a substantial amount of time (occasionally well
    over a minute) after a new service principal is created before
    ``appRoleAssignments`` accepts role grants for it.  This helper retries
    with exponential backoff (capped at ``max_delay_seconds`` per sleep) on
    the well-known transient ``Request_BadRequest`` / 404 responses, and
    propagates any other error unchanged.

    The defaults give roughly three minutes of total wall-clock waiting
    (2 + 4 + 8 + 16 + 30 + 30 + 30 + 30 + 30 ≈ 180s across 10 attempts), which
    has been observed to be sufficient for tenants where Graph replication is
    slower than the Microsoft-documented "few seconds" mitigation window.
    """
    delay = initial_delay_seconds
    last_exc: M365Error | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await _graph_post(access_token, url, payload)
        except M365Error as exc:
            if _is_app_role_assignment_already_exists_error(exc):
                log_info("App role assignment already exists, skipping", url=url)
                return {}
            if not _is_app_role_assignment_propagation_error(exc):
                raise
            last_exc = exc
            if attempt == max_attempts:
                break
            log_info(
                "appRoleAssignment not yet visible, retrying after backoff",
                attempt=attempt,
                delay_seconds=delay,
                status=exc.http_status,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay_seconds)
    assert last_exc is not None  # for type-checkers; loop always assigns on failure
    raise last_exc


async def _graph_patch(
    access_token: str,
    url: str,
    payload: dict[str, Any],
    *,
    expected_error_statuses: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    """Issue a PATCH request to Microsoft Graph.  Raises :exc:`M365Error` on failure.

    Statuses in ``expected_error_statuses`` are still raised to the caller, but
    are not logged here as unexpected failures.  This lets recovery flows own
    the appropriate, sanitized log message for an anticipated response.
    """
    _validate_graph_url(url)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.patch(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Microsoft Graph PATCH timed out ({type(exc).__name__})"
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Microsoft Graph PATCH network error ({type(exc).__name__})"
        ) from exc
    if response.status_code not in (200, 204):
        if response.status_code not in expected_error_statuses:
            log_error(
                "Microsoft Graph PATCH failed",
                url=url,
                status=response.status_code,
                body=response.text,
            )
        graph_error_code: str | None = None
        graph_error_message: str | None = None
        try:
            err = response.json().get("error") or {}
            code_value = err.get("code")
            message_value = err.get("message")
            if isinstance(code_value, str):
                graph_error_code = code_value
            if isinstance(message_value, str):
                graph_error_message = message_value
        except Exception:  # noqa: BLE001
            graph_error_code = None
            graph_error_message = None
        suffix = f": {graph_error_message}" if graph_error_message else ""
        raise M365Error(
            f"Microsoft Graph PATCH failed ({response.status_code}){suffix}",
            http_status=response.status_code,
            graph_error_code=graph_error_code,
        )
    if response.status_code == 204:
        return {}
    return response.json()


async def _graph_put(
    access_token: str,
    url: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Issue a PUT request to Microsoft Graph.  Raises :exc:`M365Error` on failure.

    Some singleton policies (for example ``/policies/deviceRegistrationPolicy``)
    only support full replacement, so callers must send the complete object.
    """
    _validate_graph_url(url)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.put(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Microsoft Graph PUT timed out ({type(exc).__name__})"
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Microsoft Graph PUT network error ({type(exc).__name__})"
        ) from exc
    if response.status_code not in (200, 201, 204):
        log_error(
            "Microsoft Graph PUT failed",
            url=url,
            status=response.status_code,
            body=response.text,
        )
        graph_error_code: str | None = None
        graph_error_message: str | None = None
        try:
            err = response.json().get("error") or {}
            if isinstance(err.get("code"), str):
                graph_error_code = err["code"]
            if isinstance(err.get("message"), str):
                graph_error_message = err["message"]
        except Exception:  # noqa: BLE001
            pass
        suffix = f": {graph_error_message}" if graph_error_message else ""
        raise M365Error(
            f"Microsoft Graph PUT failed ({response.status_code}){suffix}",
            http_status=response.status_code,
            graph_error_code=graph_error_code,
        )
    if response.status_code == 204 or not response.text:
        return {}
    return response.json()


async def _graph_delete(access_token: str, url: str) -> None:
    """Issue a DELETE request to Microsoft Graph.  Raises :exc:`M365Error` on failure."""
    _validate_graph_url(url)
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.delete(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Microsoft Graph DELETE timed out ({type(exc).__name__})"
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Microsoft Graph DELETE network error ({type(exc).__name__})"
        ) from exc
    if response.status_code not in (200, 204):
        log_error(
            "Microsoft Graph DELETE failed",
            url=url,
            status=response.status_code,
            body=response.text,
        )
        raise M365Error(
            f"Microsoft Graph DELETE failed ({response.status_code})",
            http_status=response.status_code,
        )


async def provision_app_registration(
    *,
    access_token: str,
    display_name: str = "MyPortal Integration",
    redirect_uri: str | None = None,
    app_object_id: str | None = None,
    client_id: str | None = None,
    service_principal_object_id: str | None = None,
) -> dict[str, Any]:
    """Create a per-tenant app registration with required permissions.

    Uses a delegated *access_token* obtained via the admin-consent OAuth flow to:
    1. Validate which required Graph/Teams permissions actually exist in this tenant.
    2. Create an App Registration in the tenant with only the supported permissions.
    3. Create the corresponding Service Principal (Enterprise App).
    4. Grant admin consent for each required application permission.
    5. Make the service principal an owner of the app registration so it can
       renew its own client secret later (requires Application.ReadWrite.OwnedBy).
    6. Generate and return a client secret for the new app.

    The ``requiredResourceAccess`` manifest is filtered against the resource SPs'
    actual ``appRoles`` so that permission GUIDs that don't exist in this tenant
    (e.g. ``SharePointTenantSettings.Read.All`` on tenants whose Graph SP hasn't
    been updated yet) are never included.  Including an invalid GUID would cause
    the Azure portal "Grant admin consent" button to fail for the entire app.

    Returns a dict with ``client_id``, ``client_secret``, ``app_object_id``,
    ``client_secret_key_id`` and ``client_secret_expires_at``.  The client
    secret is returned in plain text exactly once and must be stored immediately.

    :param redirect_uri: The OAuth redirect URI to register on the app
        registration.  This must match the ``redirect_uri`` used in the
        connect flow so that Microsoft accepts the authorisation request.
        Should be an HTTPS URL.
    """
    settings = get_settings()
    secret_lifetime_days = settings.m365_client_secret_lifetime_days

    # Display names are not identities: two companies may deliberately use the
    # same name. Repair only an explicitly stored object, otherwise create a
    # side-by-side candidate and leave every existing registration untouched.

    # 1. Validate permissions against the tenant's actual resource SP app roles.
    #    Some permissions (e.g. SharePointTenantSettings.Read.All) are only
    #    available on tenants where the corresponding service has been updated.
    #    Including an invalid GUID in requiredResourceAccess causes the Azure
    #    portal "Grant admin consent" button to fail for the entire app.
    graph_sp_id, graph_sp_role_ids = await _get_sp_app_role_ids(access_token, _GRAPH_APP_ID)
    if not graph_sp_id:
        raise M365Error(
            "Unable to locate Microsoft Graph service principal in the tenant"
        )

    # Filter Graph roles to those present in this tenant's Graph SP, plus
    # explicitly force-granted roles whose availability lookup can be stale or
    # incomplete even though Graph accepts the assignment.
    valid_graph_roles: list[str] = [
        r for r in _PROVISION_APP_ROLES if _is_graph_role_grantable(r, graph_sp_role_ids)
    ]
    skipped_graph_roles: list[str] = [
        r for r in _PROVISION_APP_ROLES if not _is_graph_role_grantable(r, graph_sp_role_ids)
    ]
    if skipped_graph_roles:
        log_warning(
            "Some required Graph permissions are not available in this tenant's "
            "Microsoft Graph service principal and will be omitted from the app manifest. "
            "They can be granted later when the tenant's Graph SP is updated.",
            skipped_roles=skipped_graph_roles,
        )

    required_resource_access = [{
        "resourceAppId": _GRAPH_APP_ID,
        "resourceAccess": [
            {"id": role_id, "type": "Role"} for role_id in valid_graph_roles
        ],
    }]
    # List Exchange.ManageAsApp on the manifest as well as granting it, so
    # Entra shows it under API permissions and a repair PATCH (which replaces
    # requiredResourceAccess) does not drop a manually added entry.
    _, exo_sp_role_ids = await _get_sp_app_role_ids(access_token, _EXO_APP_ID)
    if _EXO_MANAGE_AS_APP_ROLE in exo_sp_role_ids:
        required_resource_access.append({
            "resourceAppId": _EXO_APP_ID,
            "resourceAccess": [{"id": _EXO_MANAGE_AS_APP_ROLE, "type": "Role"}],
        })

    # 2. Repair the known app in place or create a side-by-side registration.
    app_payload: dict[str, Any] = {
        "displayName": display_name,
        "signInAudience": "AzureADMyOrg",
        "requiredResourceAccess": required_resource_access,
    }
    if redirect_uri:
        app_payload["web"] = {"redirectUris": [redirect_uri]}
    if app_object_id and client_id:
        try:
            await _graph_patch(
                access_token,
                f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(app_object_id)}",
                app_payload,
                expected_error_statuses=frozenset({404}),
            )
            log_info("Repaired M365 app registration in place", client_id=client_id)
        except M365Error as exc:
            if exc.http_status != 404:
                raise
            # The object ID stored by an older deployment can be stale even
            # while the same application (identified by its immutable appId)
            # still exists.  Resolve by client ID before creating another app
            # registration; this repairs the stored object identity without
            # producing duplicate enterprise applications.
            applications = await _graph_get(
                access_token,
                "https://graph.microsoft.com/v1.0/applications"
                f"?$filter=appId eq '{quote(client_id, safe='')}'&$select=id",
            )
            matching_applications = applications.get("value") or []
            if matching_applications:
                recovered_app_object_id = str(
                    matching_applications[0].get("id") or ""
                ).strip()
                if not recovered_app_object_id:
                    raise M365Error(
                        "Microsoft Graph returned an application without an object ID"
                    )
                await _graph_patch(
                    access_token,
                    "https://graph.microsoft.com/v1.0/applications/"
                    f"{_graph_object_id(recovered_app_object_id)}",
                    app_payload,
                )
                app_object_id = recovered_app_object_id
                log_info(
                    "Recovered M365 app registration by client ID",
                    client_id=client_id,
                    app_object_id=app_object_id,
                )
            else:
                # A pending connection can outlive an app registration that an
                # administrator deleted directly in Entra.  The old service
                # principal identity is tied to that deleted registration and
                # must not be reused for its replacement.
                log_warning(
                    "Stored M365 app registration no longer exists; creating a replacement",
                    app_object_id=app_object_id,
                    client_id=client_id,
                )
                app_object_id = None
                client_id = None
                service_principal_object_id = None

    if not app_object_id or not client_id:
        app_data = await _graph_post(
            access_token,
            "https://graph.microsoft.com/v1.0/applications",
            app_payload,
        )
        app_object_id = app_data["id"]
        client_id = app_data["appId"]
        log_info("Provisioned M365 app registration candidate", client_id=client_id)

    # 3. Create a service principal (Enterprise App) for the registration
    if service_principal_object_id:
        sp_object_id = service_principal_object_id
    else:
        sp_data = await _graph_post(
            access_token,
            "https://graph.microsoft.com/v1.0/servicePrincipals",
            {"appId": client_id},
        )
        sp_object_id = sp_data["id"]
        log_info("Created M365 service principal", sp_object_id=sp_object_id)

    # 4. Create a client secret with a configurable lifetime (default: 730 days / 2 years).
    # This is done *before* the role-assignment step so that the HTTP callback
    # can return credentials to the caller immediately.  Role grants are
    # submitted as a background asyncio task to avoid blocking the HTTP request
    # for the full Graph propagation retry window (up to ~3 minutes on slow
    # tenants), which would cause 504 gateway timeouts.
    secret_expiry_date = date.today() + timedelta(days=secret_lifetime_days)
    secret_expiry_str = secret_expiry_date.isoformat() + "T00:00:00Z"
    secret_data = await _graph_post(
        access_token,
        f"https://graph.microsoft.com/v1.0/applications/{quote(str(app_object_id), safe='')}/addPassword",
        {
            "passwordCredential": {
                "displayName": _M365_SECRET_DISPLAY_NAME,
                "endDateTime": secret_expiry_str,
            }
        },
    )
    client_secret: str = secret_data["secretText"]
    client_secret_key_id: str | None = secret_data.get("keyId")
    client_secret_expires_at = datetime(
        secret_expiry_date.year,
        secret_expiry_date.month,
        secret_expiry_date.day,
    )
    log_info(
        "Created client secret for provisioned M365 app",
        client_id=client_id,
        expires_at=secret_expiry_str,
    )

    # 5. Schedule role assignments and SP owner setup as a background task so
    #    the HTTP callback response is not held open during Graph propagation
    #    retries.  The grants are best-effort: if they fail the app registration
    #    is still usable and the admin can re-provision to retry.
    asyncio.create_task(
        _grant_provisioned_roles(
            access_token,
            sp_object_id,
            graph_sp_id,
            app_object_id,
            valid_graph_roles=valid_graph_roles,
        ),
        name=f"provision_roles_{client_id}",
    )

    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "app_object_id": app_object_id,
        "service_principal_object_id": sp_object_id,
        "client_secret_key_id": client_secret_key_id,
        "client_secret_expires_at": client_secret_expires_at,
    }


async def _grant_provisioned_roles(
    access_token: str,
    sp_object_id: str,
    graph_sp_id: str,
    app_object_id: str,
    *,
    valid_graph_roles: list[str] | None = None,
) -> None:
    """Background task: grant all required role assignments for a newly-provisioned app.

    Runs after :func:`provision_app_registration` returns so the HTTP callback
    response is not blocked by Microsoft Graph propagation retries (which can
    take several minutes on slow tenants).  All failures are logged but never
    raised – the app registration is usable even if some grants fail initially,
    and the admin can re-provision to retry.

    Grants in order:
    1. All ``_PROVISION_APP_ROLES`` application permissions on Microsoft Graph
       (filtered to only those in *valid_graph_roles* when provided, to avoid
       granting role GUIDs that don't exist in the tenant's Graph SP).
    2. ``Exchange.ManageAsApp`` on Exchange Online (best-effort).
    3. Exchange Administrator directory role (best-effort).
    4. Service-principal as owner of the app registration (enables secret
       self-renewal via ``Application.ReadWrite.OwnedBy``).
    """
    # Use the pre-validated list when available; otherwise fall back to the
    # full list (callers that don't provide the filtered list accept the risk
    # of attempting grants for roles that may not exist in the tenant).
    roles_to_grant = valid_graph_roles if valid_graph_roles is not None else _PROVISION_APP_ROLES
    try:
        for role_name in REQUIRED_DIRECTORY_ROLES:
            await _ensure_directory_role_by_name(access_token, sp_object_id, role_name)

        # Confirmation may resume a partially (or fully) provisioned app.  Read
        # the assignee's current grants once and avoid submitting duplicate
        # creates: Graph reports duplicate appRoleAssignedTo POSTs as a 400
        # InvalidUpdate in some tenants rather than the documented conflict.
        existing_role_assignments: set[tuple[str, str]] = set()
        try:
            assignment_response = await _graph_get(
                access_token,
                "https://graph.microsoft.com/v1.0/servicePrincipals/"
                f"{_graph_path_segment(sp_object_id)}/appRoleAssignments"
                "?$select=resourceId,appRoleId",
            )
            existing_role_assignments = {
                (str(item["resourceId"]), str(item["appRoleId"]))
                for item in assignment_response.get("value", [])
                if isinstance(item, dict)
                and item.get("resourceId")
                and item.get("appRoleId")
            }
        except M365Error as exc:
            # Preserve the existing best-effort behaviour if Graph cannot list
            # assignments; individual creates still have their normal guards.
            log_info(
                "Could not preflight existing app role assignments",
                sp_object_id=sp_object_id,
                error=str(exc),
            )

        # 1. Grant each required Microsoft Graph application permission.
        # 409 Conflict means the assignment already exists – treat as success.
        # Any other error is logged and skipped so remaining roles still process.
        for role_id in roles_to_grant:
            if (graph_sp_id, role_id) in existing_role_assignments:
                log_info(
                    "App role assignment already exists, skipping",
                    role_id=role_id,
                    sp_object_id=sp_object_id,
                )
                continue
            try:
                await _post_app_role_assignment_with_retry(
                    access_token,
                    _app_role_assignment_url(graph_sp_id),
                    {
                        "principalId": sp_object_id,
                        "resourceId": graph_sp_id,
                        "appRoleId": role_id,
                    },
                )
            except M365Error as exc:
                if exc.http_status == 409:
                    log_info(
                        "App role assignment already exists, skipping",
                        role_id=role_id,
                        sp_object_id=sp_object_id,
                    )
                else:
                    log_error(
                        "Failed to grant app role assignment during provisioning",
                        role_id=role_id,
                        sp_object_id=sp_object_id,
                        error=str(exc),
                    )
        log_info(
            "Granted admin consent for provisioned M365 app",
            sp_object_id=sp_object_id,
        )

        # 2. Grant Exchange.ManageAsApp on Exchange Online. Do not attempt the
        # identically numbered role against Exchange Online Protection: EOP
        # does not expose that app role and Graph rejects it with InvalidUpdate.
        for resource_app_id, resource_name in (
            (_EXO_APP_ID, "Office 365 Exchange Online"),
        ):
            try:
                resource_response = await _graph_get(
                    access_token,
                    f"https://graph.microsoft.com/v1.0/servicePrincipals"
                    f"?$filter=appId eq '{resource_app_id}'&$select=id,appId",
                )
                resource_list = resource_response.get("value", [])
                if not resource_list:
                    log_info(
                        f"{resource_name} service principal not found in tenant; "
                        "skipping Exchange.ManageAsApp role grant",
                    )
                    continue
                resource_sp_id: str = resource_list[0]["id"]
                if (resource_sp_id, _EXO_MANAGE_AS_APP_ROLE) in existing_role_assignments:
                    log_info(
                        f"{resource_name} Exchange.ManageAsApp role already assigned, skipping",
                        sp_object_id=sp_object_id,
                    )
                    continue
                try:
                    await _post_app_role_assignment_with_retry(
                        access_token,
                        _app_role_assignment_url(resource_sp_id),
                        {
                            "principalId": sp_object_id,
                            "resourceId": resource_sp_id,
                            "appRoleId": _EXO_MANAGE_AS_APP_ROLE,
                        },
                    )
                    log_info(
                        f"Granted {resource_name} Exchange.ManageAsApp role",
                        sp_object_id=sp_object_id,
                    )
                except M365Error as exc:
                    if exc.http_status == 409:
                        log_info(
                            f"{resource_name} Exchange.ManageAsApp role already assigned, skipping",
                            sp_object_id=sp_object_id,
                        )
                    else:
                        log_error(
                            f"Failed to grant {resource_name} Exchange.ManageAsApp role",
                            error=str(exc),
                        )
            except M365Error as exc:
                log_error(f"Failed to look up {resource_name} service principal", error=str(exc))

        # Teams application authentication has no permission grant on the
        # Skype/Teams API. Existing legacy grants are intentionally left untouched.

        # 3. Assign Exchange Administrator directory role (best-effort).
        await _ensure_exchange_admin_role(access_token, sp_object_id)

        # 3b. Assign Teams Service Administrator directory role (best-effort).
        # Required for MicrosoftTeams application authentication.
        await _ensure_teams_service_admin_role(access_token, sp_object_id)

        # 4. Add the service principal as an owner of the app registration so it
        #    can call addPassword on itself (Application.ReadWrite.OwnedBy).
        try:
            owner_ids: set[str] = set()
            try:
                owners_response = await _graph_get(
                    access_token,
                    f"https://graph.microsoft.com/v1.0/applications/"
                    f"{_graph_path_segment(app_object_id)}/owners?$select=id",
                )
                owner_ids = {
                    str(owner["id"])
                    for owner in owners_response.get("value", [])
                    if isinstance(owner, dict) and owner.get("id")
                }
            except M365Error as exc:
                # A failed read must not prevent a first-time owner assignment.
                # Fall through to the idempotent POST and its duplicate guards.
                log_info(
                    "Could not preflight existing M365 app owners",
                    app_object_id=app_object_id,
                    error=str(exc),
                )
            if sp_object_id in owner_ids:
                log_info(
                    "Service principal is already an owner of M365 app registration",
                    app_object_id=app_object_id,
                    sp_object_id=sp_object_id,
                )
                return
            await _graph_post(
                access_token,
                f"https://graph.microsoft.com/v1.0/applications/{_graph_path_segment(app_object_id)}/owners/$ref",
                {
                    "@odata.id": (
                        f"https://graph.microsoft.com/v1.0/directoryObjects/{_graph_path_segment(sp_object_id)}"
                    )
                },
            )
            log_info(
                "Added service principal as owner of M365 app registration",
                app_object_id=app_object_id,
                sp_object_id=sp_object_id,
            )
        except M365Error as exc:
            if _is_app_owner_already_exists_error(exc):
                log_info(
                    "Service principal is already an owner of M365 app registration",
                    app_object_id=app_object_id,
                    sp_object_id=sp_object_id,
                )
            else:
                log_error(
                    "Failed to add SP as owner of M365 app registration; "
                    "automatic secret renewal will not be available",
                    app_object_id=app_object_id,
                    error=str(exc),
                )
    except Exception as exc:  # noqa: BLE001
        log_error(
            "_grant_provisioned_roles: unexpected error in background role grant",
            sp_object_id=sp_object_id,
            error=str(exc),
        )


def _credential_overlap_days() -> int:
    """Return a concrete overlap duration even for partial test/config objects."""
    value = getattr(get_settings(), "m365_client_secret_overlap_days", 7)
    return value if isinstance(value, int) and not isinstance(value, bool) else 7


async def _validate_replacement_secret(
    *, tenant_id: str, client_id: str, client_secret: str
) -> None:
    """Validate a candidate credential, allowing for Entra propagation delay."""
    last_error: M365Error | None = None
    for attempt in range(3):
        try:
            await _exchange_token(
                tenant_id=tenant_id,
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=None,
            )
            return
        except M365Error as exc:
            last_error = exc
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
    raise M365Error(
        "Replacement M365 credential failed validation; the previous credential remains active"
    ) from last_error


async def _remove_candidate_secret(
    access_token: str, app_object_id: str, key_id: str | None, *, company_id: int | None
) -> None:
    """Best-effort cleanup of a candidate which was never activated."""
    if not key_id:
        return
    try:
        await _graph_post(
            access_token,
            f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(app_object_id)}/removePassword",
            {"keyId": key_id},
        )
    except M365Error as exc:
        log_error(
            "Failed to remove inactive M365 replacement credential",
            company_id=company_id,
            key_id=key_id,
            error=str(exc),
        )


async def _create_and_validate_secret(
    *, access_token: str, tenant_id: str, client_id: str, app_object_id: str,
    expires_at: datetime, company_id: int | None, admin_flow: bool,
) -> tuple[str, str | None]:
    """Shared create -> validate portion of every secret rotation."""
    expiry = expires_at.date().isoformat() + "T00:00:00Z"
    secret_data = await _add_password_credential(
        access_token, app_object_id, expiry, admin_flow=admin_flow
    )
    new_secret = str(secret_data["secretText"])
    new_key_id = secret_data.get("keyId")
    try:
        await _validate_replacement_secret(
            tenant_id=tenant_id, client_id=client_id, client_secret=new_secret
        )
    except M365Error:
        await _remove_candidate_secret(
            access_token, app_object_id, new_key_id, company_id=company_id
        )
        raise
    return new_secret, new_key_id


async def renew_client_secret(company_id: int) -> dict[str, Any]:
    """Validate and atomically activate a replacement company credential.

    The previous key is deliberately retained for the configured overlap window.
    Retirement is a separate recovery-safe operation, so a failed validation or
    persistence never makes the working credential unavailable.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")
    tenant_id = str(creds.get("tenant_id") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()
    old_secret = str(creds.get("client_secret") or "")
    access_token, _, _ = await _exchange_token(
        tenant_id=tenant_id, client_id=client_id, client_secret=old_secret,
        refresh_token=None,
    )
    app_object_id = str(creds.get("app_object_id") or "").strip()
    if not app_object_id:
        try:
            app_object_id = await _lookup_application_object_id(access_token, client_id) or ""
        except M365Error as exc:
            raise M365ReprovisionRequiredError(
                "Application ID is missing and could not be safely discovered; "
                "verify the client ID, app ownership, and Application.ReadWrite.OwnedBy "
                "consent. Re-provisioning is not performed automatically."
            ) from exc
        if not app_object_id:
            raise M365ReprovisionRequiredError(
                "Application ID could not be discovered. Verify app ownership and "
                "Application.ReadWrite.OwnedBy consent, then retry adoption."
            )
        await m365_repo.update_application_metadata(
            company_id=company_id, app_object_id=app_object_id,
            key_id=creds.get("client_secret_key_id"),
            expires_at=_parse_client_secret_expires(creds.get("client_secret_expires_at")),
        )

    lock_name = f"m365_credential_rotation_{tenant_id}_{client_id}"
    async with m365_repo.db.acquire_lock(lock_name, timeout=10) as acquired:
        if not acquired:
            raise M365Error("Credential renewal is already running for this application")
        # Re-read inside the distributed lock so concurrent manual/scheduled runs
        # cannot activate or retire one another's key.
        current = await get_credentials(company_id)
        if not current:
            raise M365Error("M365 credentials were removed during renewal")
        lifetime = get_settings().m365_client_secret_lifetime_days
        expires_at = datetime.combine(date.today() + timedelta(days=lifetime), datetime.min.time())
        new_secret, new_key_id = await _create_and_validate_secret(
            access_token=access_token, tenant_id=tenant_id, client_id=client_id,
            app_object_id=app_object_id, expires_at=expires_at,
            company_id=company_id, admin_flow=False,
        )
        try:
            await m365_repo.update_client_secret(
                company_id=company_id, client_secret=_encrypt(new_secret),
                key_id=new_key_id, expires_at=expires_at,
            )
        except Exception:
            await _remove_candidate_secret(
                access_token, app_object_id, new_key_id, company_id=company_id
            )
            raise

    overlap_until = datetime.now(timezone.utc) + timedelta(
        days=_credential_overlap_days()
    )
    log_info(
        "Activated validated M365 client secret; previous key retained for overlap",
        company_id=company_id, new_key_id=new_key_id,
        previous_key_id=current.get("client_secret_key_id"),
        overlap_until=overlap_until.isoformat(),
    )
    return {"key_id": new_key_id, "expires_at": expires_at,
            "previous_key_id": current.get("client_secret_key_id"),
            "overlap_until": overlap_until}


async def renew_admin_client_secret(company_id: int | None = None) -> dict[str, Any]:
    """Validate then activate a bootstrap credential using the shared lifecycle."""
    creds = (await get_admin_m365_credentials() if company_id is None
             else await get_company_admin_credentials(company_id))
    if not creds:
        raise M365Error("No M365 admin credentials found")
    tenant_id = str(creds.get("tenant_id") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()
    client_secret = str(creds.get("client_secret") or "").strip()
    if not tenant_id or not client_id or not client_secret:
        raise M365Error("Incomplete M365 admin credentials")
    access_token, _, _ = await _exchange_token(
        tenant_id=tenant_id, client_id=client_id, client_secret=client_secret,
        refresh_token=None,
    )
    app_object_id = str(creds.get("app_object_id") or "").strip()
    if not app_object_id:
        app_object_id = await _lookup_application_object_id(access_token, client_id) or ""
        if not app_object_id:
            raise M365ReprovisionRequiredError(
                "Application ID could not be discovered. Verify app ownership and "
                "Application.ReadWrite.OwnedBy consent, then retry adoption."
            )
        await _persist_backfilled_admin_app_object_id(
            company_id=company_id, client_id=client_id, client_secret=client_secret,
            tenant_id=tenant_id, app_object_id=app_object_id,
            client_secret_key_id=creds.get("client_secret_key_id"),
            client_secret_expires_at=_parse_client_secret_expires(creds.get("client_secret_expires_at")),
            pkce_client_id=creds.get("pkce_client_id"),
        )

    lock_name = f"m365_credential_rotation_{tenant_id}_{client_id}"
    async with m365_repo.db.acquire_lock(lock_name, timeout=10) as acquired:
        if not acquired:
            raise M365Error("Credential renewal is already running for this application")
        lifetime = get_settings().m365_client_secret_lifetime_days
        expires_at = datetime.combine(date.today() + timedelta(days=lifetime), datetime.min.time())
        new_secret, new_key_id = await _create_and_validate_secret(
            access_token=access_token, tenant_id=tenant_id, client_id=client_id,
            app_object_id=app_object_id, expires_at=expires_at,
            company_id=company_id, admin_flow=True,
        )
        try:
            if company_id is None:
                await update_admin_m365_credentials(
                    client_id=client_id, client_secret=new_secret, tenant_id=tenant_id,
                    app_object_id=app_object_id, client_secret_key_id=new_key_id,
                    client_secret_expires_at=expires_at,
                    pkce_client_id=creds.get("pkce_client_id"),
                )
            else:
                await upsert_company_admin_credentials(
                    company_id=company_id, client_id=client_id,
                    client_secret=new_secret, tenant_id=tenant_id,
                    app_object_id=app_object_id, client_secret_key_id=new_key_id,
                    client_secret_expires_at=expires_at,
                    pkce_client_id=creds.get("pkce_client_id"),
                )
        except Exception:
            await _remove_candidate_secret(
                access_token, app_object_id, new_key_id, company_id=company_id
            )
            raise

    overlap_until = datetime.now(timezone.utc) + timedelta(
        days=_credential_overlap_days()
    )
    log_info(
        "Activated validated M365 admin secret; previous key retained for overlap",
        company_id=company_id, new_key_id=new_key_id,
        previous_key_id=creds.get("client_secret_key_id"),
        overlap_until=overlap_until.isoformat(),
    )
    return {"expires_at": expires_at, "had_previous_key": bool(creds.get("client_secret_key_id")),
            "key_id": new_key_id, "revoked_previous": False,
            "overlap_until": overlap_until}


async def renew_expiring_client_secrets() -> dict[str, Any]:
    """Check all stored M365 credentials and renew any secrets expiring soon.

    A secret is considered "expiring soon" if its ``client_secret_expires_at``
    is within the configured renewal window
    (``M365_CLIENT_SECRET_RENEWAL_DAYS``, default 30 days).

    Returns a summary dict with ``renewed``, ``skipped``, and ``failed`` counts.
    """
    settings = get_settings()
    renewal_days = settings.m365_client_secret_renewal_days
    cutoff = datetime.utcnow() + timedelta(days=renewal_days)

    expiring = await m365_repo.list_credentials_expiring_before(cutoff)

    renewed = 0
    skipped = 0
    failed = 0

    for cred in expiring:
        company_id = int(cred["company_id"])
        try:
            await renew_client_secret(company_id)
            renewed += 1
        except M365ReprovisionRequiredError as exc:
            log_error(
                "M365 credential adoption requires ownership or consent repair",
                company_id=company_id,
                action="Verify self-ownership and Application.ReadWrite.OwnedBy consent, then retry",
                error=str(exc),
            )
            skipped += 1
        except M365Error as exc:
            log_error(
                "Failed to renew M365 client secret",
                company_id=company_id,
                error=str(exc),
            )
            failed += 1

    # Global admin credentials used by PKCE/bootstrap flows
    try:
        admin_creds = await get_admin_m365_credentials()
    except Exception as exc:  # pragma: no cover - defensive fallback
        log_error("Failed to load global M365 admin credentials for renewal", error=str(exc))
        admin_creds = None
    if admin_creds:
        admin_expires = _parse_client_secret_expires(
            admin_creds.get("client_secret_expires_at")
        )
        if admin_expires and admin_expires <= cutoff:
            try:
                await renew_admin_client_secret()
                renewed += 1
            except M365ReprovisionRequiredError as exc:
                log_error(
                    "Skipping global M365 admin secret renewal",
                    error=str(exc),
                )
                skipped += 1
            except M365Error as exc:
                log_error("Failed to renew global M365 admin client secret", error=str(exc))
                failed += 1

    # Per-company admin credentials used for per-company PKCE provisioning
    try:
        provisioned_company_ids = await m365_repo.list_provisioned_company_ids()
    except Exception as exc:  # pragma: no cover - defensive fallback
        log_error("Failed to list company IDs for M365 admin renewal", error=str(exc))
        provisioned_company_ids = set()

    company_ids = sorted(provisioned_company_ids)
    if company_ids:
        company_admin_cred_pairs = await asyncio.gather(
            *[
                get_company_admin_credentials(company_id)
                for company_id in company_ids
            ],
            return_exceptions=True,
        )
    else:
        company_admin_cred_pairs = []

    for company_id, company_admin_creds in zip(company_ids, company_admin_cred_pairs):
        if isinstance(company_admin_creds, Exception):
            log_error(
                "Failed to load per-company M365 admin credentials for renewal",
                company_id=company_id,
                error=str(company_admin_creds),
            )
            continue
        if not company_admin_creds:
            continue
        admin_expires = _parse_client_secret_expires(
            company_admin_creds.get("client_secret_expires_at")
        )
        if not admin_expires or admin_expires > cutoff:
            continue
        try:
            await renew_admin_client_secret(company_id)
            renewed += 1
        except M365ReprovisionRequiredError as exc:
            log_error(
                "Skipping per-company M365 admin secret renewal",
                company_id=company_id,
                error=str(exc),
            )
            skipped += 1
        except M365Error as exc:
            log_error(
                "Failed to renew per-company M365 admin client secret",
                company_id=company_id,
                error=str(exc),
            )
            failed += 1

    return {"renewed": renewed, "skipped": skipped, "failed": failed}


# ---------------------------------------------------------------------------
# PKCE public-client app provisioning for tenant bootstrap flows
# ---------------------------------------------------------------------------


async def provision_pkce_public_client_app(
    *,
    access_token: str,
    display_name: str = "MyPortal Bootstrap",
    redirect_uri: str | None = None,
) -> str:
    """Create a multi-tenant public-client app registration for PKCE bootstrap flows.

    The resulting app is used as the OAuth client in the discover and provision
    flows so that the customer's Global Admin can authenticate without the app
    needing to be registered in every customer tenant.

    :param access_token: A delegated token with ``Application.ReadWrite.All``
        permission (obtained via the admin provision OAuth flow).
    :param display_name: Display name for the new app registration.
    :param redirect_uri: The redirect URI to register on the app.  Should match
        the ``redirect_uri`` used in the OAuth flows (i.e. the ``/m365/callback``
        endpoint of this MyPortal instance).
    :returns: The Application (client) ID of the newly created registration.
    """
    app_payload: dict[str, Any] = {
        "displayName": display_name,
        # AzureADMultipleOrgs enables sign-in for users from any Azure AD tenant
        # so that customer Global Admins can authenticate via /organizations endpoint
        # without the app needing to be registered in their tenant.
        "signInAudience": "AzureADMultipleOrgs",
        # Enable PKCE / device code / native-app flows (no client secret required).
        "isFallbackPublicClient": True,
    }
    if redirect_uri:
        app_payload["publicClient"] = {"redirectUris": [redirect_uri]}

    app_data = await _graph_post(
        access_token,
        "https://graph.microsoft.com/v1.0/applications",
        app_payload,
    )
    client_id: str = app_data["appId"]
    log_info("Provisioned M365 PKCE public client app", client_id=client_id)
    return client_id


async def get_admin_m365_credentials() -> dict[str, Any] | None:
    """Return the stored admin app credentials, or ``None``.

    Reads the ``m365-admin`` integration module settings.  The ``client_secret``
    field is decrypted if it was stored as ciphertext or
    returned as-is if it is already plain text (manually configured).
    """
    module = await modules_service.get_module(_M365_ADMIN_MODULE_SLUG, redact=False)
    if not module:
        return None
    settings = module.get("settings") or {}
    client_id = str(settings.get("client_id") or "").strip() or None
    raw_secret = str(settings.get("client_secret") or "").strip() or None
    if not client_id or not raw_secret:
        return None
    # decrypt_secret returns the value unchanged if it is not in ciphertext format,
    # giving backward-compatibility with manually-configured plaintext secrets.
    client_secret = decrypt_secret(raw_secret)
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "tenant_id": str(settings.get("tenant_id") or "").strip() or None,
        "app_object_id": str(settings.get("app_object_id") or "").strip() or None,
        "client_secret_key_id": str(settings.get("client_secret_key_id") or "").strip()
        or None,
        "client_secret_expires_at": settings.get("client_secret_expires_at") or None,
        "pkce_client_id": str(settings.get("pkce_client_id") or "").strip() or None,
    }


async def update_admin_m365_credentials(
    *,
    client_id: str,
    client_secret: str,
    tenant_id: str | None = None,
    app_object_id: str | None = None,
    client_secret_key_id: str | None = None,
    client_secret_expires_at: datetime | None = None,
    pkce_client_id: str | None = None,
) -> None:
    """Persist admin app credentials to the ``m365-admin`` module.

    The ``client_secret`` is encrypted before storage.  Any field that is
    ``None`` is omitted from the update so that existing values are preserved.
    """
    module = await modules_repo.get_module(_M365_ADMIN_MODULE_SLUG)
    existing_settings: dict[str, Any] = dict((module or {}).get("settings") or {})

    new_settings: dict[str, Any] = {
        **existing_settings,
        "client_id": client_id,
        "client_secret": encrypt_secret(client_secret),
    }
    if tenant_id is not None:
        new_settings["tenant_id"] = tenant_id
    if app_object_id is not None:
        new_settings["app_object_id"] = app_object_id
    if client_secret_key_id is not None:
        new_settings["client_secret_key_id"] = client_secret_key_id
    if client_secret_expires_at is not None:
        new_settings["client_secret_expires_at"] = client_secret_expires_at.isoformat()
    if pkce_client_id is not None:
        new_settings["pkce_client_id"] = pkce_client_id

    await modules_repo.update_module(
        _M365_ADMIN_MODULE_SLUG,
        enabled=True,
        settings=new_settings,
    )
    log_info(
        "Updated M365 admin credentials in integration module", client_id=client_id
    )


async def _persist_backfilled_admin_app_object_id(
    *,
    company_id: int | None,
    client_id: str,
    client_secret: str,
    tenant_id: str,
    app_object_id: str,
    client_secret_key_id: str | None,
    client_secret_expires_at: datetime | None,
    pkce_client_id: str | None,
) -> None:
    """Persist a recovered admin app object ID without changing the active secret."""
    if company_id is None:
        await update_admin_m365_credentials(
            client_id=client_id,
            client_secret=client_secret,
            tenant_id=tenant_id,
            app_object_id=app_object_id,
            client_secret_key_id=client_secret_key_id,
            client_secret_expires_at=client_secret_expires_at,
            pkce_client_id=pkce_client_id,
        )
        return
    await upsert_company_admin_credentials(
        company_id=company_id,
        client_id=client_id,
        client_secret=client_secret,
        tenant_id=tenant_id,
        app_object_id=app_object_id,
        client_secret_key_id=client_secret_key_id,
        client_secret_expires_at=client_secret_expires_at,
        pkce_client_id=pkce_client_id,
    )


async def clear_pkce_client_id() -> None:
    """Remove the stored PKCE public-client app ID from the m365-admin module settings.

    Called when the stored PKCE app registration has been deleted from Azure AD
    (indicated by an ``AADSTS700016`` error) so that subsequent flows fall back
    to the configured ``M365_PKCE_CLIENT_ID`` env var or the well-known Azure
    CLI public client.
    """
    module = await modules_repo.get_module(_M365_ADMIN_MODULE_SLUG)
    if not module:
        return
    existing_settings: dict[str, Any] = dict((module or {}).get("settings") or {})
    if "pkce_client_id" not in existing_settings:
        return
    new_settings = {k: v for k, v in existing_settings.items() if k != "pkce_client_id"}
    await modules_repo.update_module(
        _M365_ADMIN_MODULE_SLUG,
        settings=new_settings,
    )
    log_info("Cleared stale M365 PKCE client ID from admin settings")


async def get_company_admin_credentials(company_id: int) -> dict[str, Any] | None:
    """Return the per-company M365 admin app credentials, or ``None``.

    Reads admin credentials from the company_m365_credentials table.  The
    ``admin_client_secret`` field is decrypted if it was stored as ciphertext.

    Returns a dict with client_id, client_secret, tenant_id, app_object_id,
    client_secret_key_id, client_secret_expires_at, and pkce_client_id keys
    (matching the structure returned by get_admin_m365_credentials) or None
    if no per-company admin credentials are configured.
    """
    creds = await m365_repo.get_admin_credentials(company_id)
    if not creds:
        return None

    admin_client_id = str(creds.get("admin_client_id") or "").strip() or None
    raw_secret = str(creds.get("admin_client_secret") or "").strip() or None
    if not admin_client_id or not raw_secret:
        return None

    # decrypt_secret returns the value unchanged if not ciphertext
    client_secret = decrypt_secret(raw_secret)
    return {
        "client_id": admin_client_id,
        "client_secret": client_secret,
        "tenant_id": str(creds.get("admin_tenant_id") or "").strip() or None,
        "app_object_id": str(creds.get("admin_app_object_id") or "").strip() or None,
        "client_secret_key_id": str(creds.get("admin_secret_key_id") or "").strip()
        or None,
        "client_secret_expires_at": creds.get("admin_secret_expires_at") or None,
        "pkce_client_id": str(creds.get("pkce_client_id") or "").strip() or None,
    }


async def upsert_company_admin_credentials(
    *,
    company_id: int,
    client_id: str,
    client_secret: str,
    tenant_id: str | None = None,
    app_object_id: str | None = None,
    client_secret_key_id: str | None = None,
    client_secret_expires_at: datetime | None = None,
    pkce_client_id: str | None = None,
) -> None:
    """Store or update per-company M365 admin app credentials.

    The ``client_secret`` is encrypted before storage.
    """
    await m365_repo.upsert_admin_credentials(
        company_id=company_id,
        admin_client_id=client_id,
        admin_client_secret=encrypt_secret(client_secret),
        admin_tenant_id=tenant_id,
        admin_app_object_id=app_object_id,
        admin_secret_key_id=client_secret_key_id,
        admin_secret_expires_at=client_secret_expires_at,
        pkce_client_id=pkce_client_id,
    )
    log_info(
        "Updated per-company M365 admin credentials",
        company_id=company_id,
        client_id=client_id,
    )


async def delete_company_admin_credentials(company_id: int) -> None:
    """Remove per-company M365 admin app credentials."""
    await m365_repo.delete_admin_credentials(company_id)
    log_info("Deleted per-company M365 admin credentials", company_id=company_id)


async def get_effective_admin_credentials(company_id: int) -> dict[str, Any] | None:
    """Return the best available M365 admin app credentials.

    Resolution order:
    1. Per-company admin credentials from company_m365_credentials table.
    2. Global admin credentials from the m365-admin integration module.
    3. Environment variables (M365_ADMIN_CLIENT_ID, M365_ADMIN_CLIENT_SECRET).

    Returns a dict with client_id, client_secret, and other credential fields,
    or None if no admin credentials are configured at any level.
    """
    # 1. Per-company admin credentials
    company_creds = await get_company_admin_credentials(company_id)
    if company_creds and company_creds.get("client_id") and company_creds.get("client_secret"):
        return company_creds

    # 2. Global module credentials
    module_creds = await get_admin_m365_credentials()
    if module_creds and module_creds.get("client_id") and module_creds.get("client_secret"):
        return module_creds

    # 3. Environment variables
    settings = get_settings()
    env_client_id = settings.m365_admin_client_id
    env_client_secret = settings.m365_admin_client_secret
    if env_client_id and env_client_secret:
        return {
            "client_id": env_client_id,
            "client_secret": env_client_secret,
            "tenant_id": None,
            "app_object_id": None,
            "client_secret_key_id": None,
            "client_secret_expires_at": None,
            "pkce_client_id": None,
        }

    return None


async def get_effective_pkce_client_id_for_company(
    company_id: int, *, redirect_uri: str | None = None
) -> str:
    """Return the best available PKCE public-client app ID for a specific company.

    Resolution order:
    1. Per-company PKCE client stored in company_m365_credentials.
    2. Auto-provisioned PKCE client from the m365-admin module settings.
    3. Operator-configured M365_PKCE_CLIENT_ID environment variable.
    4. Well-known Azure CLI public client (AZURE_CLI_CLIENT_ID).
    """
    # 1. Per-company PKCE client
    company_creds = await get_company_admin_credentials(company_id)
    if company_creds:
        stored = str(company_creds.get("pkce_client_id") or "").strip()
        if stored:
            return stored
        # Best-effort auto-provision a dedicated PKCE public client using the
        # per-company admin credentials so each customer can sign in without
        # relying on the global PKCE app or Azure CLI fallback.
        provisioned = await auto_provision_company_pkce_client_id(
            company_id,
            redirect_uri=redirect_uri,
            company_admin_creds=company_creds,
        )
        if provisioned:
            return provisioned

    # 2+ falls through to existing function
    return await get_effective_pkce_client_id(redirect_uri=redirect_uri)


async def clear_company_pkce_client_id(company_id: int) -> None:
    """Remove the per-company PKCE client ID.

    Called when the stored PKCE app registration has been deleted from Azure AD.
    """
    await m365_repo.update_pkce_client_id(company_id, None)
    log_info("Cleared per-company M365 PKCE client ID", company_id=company_id)


async def _adopt_or_create_license_staff(
    *,
    company_id: int,
    user: dict[str, Any],
    email: str,
    account_enabled: bool,
    last_sign_in: datetime | None,
) -> dict[str, Any]:
    """Return the staff record for a licensed M365 user with no email match.

    A new staff request has no email until its account is created, so adopt
    that request (by name) and fill in the email instead of creating a
    duplicate that would lose the request's onboarding details.
    """
    first = (user.get("givenName") or "").strip() or "Unknown"
    last = (user.get("surname") or "").strip() or user.get("displayName") or ""
    pending = await staff_repo.get_pending_staff_request_by_name(
        company_id, first, last
    )
    if pending:
        await staff_repo.set_staff_email(int(pending["id"]), email)
        if last_sign_in is not None:
            await staff_repo.update_m365_last_sign_in(int(pending["id"]), last_sign_in)
        log_info(
            "M365 licence sync matched staff request by name",
            company_id=company_id,
            staff_id=pending["id"],
        )
        return {**pending, "email": email}
    return await staff_repo.create_staff(
        company_id=company_id,
        first_name=first,
        last_name=last,
        email=email,
        mobile_phone=None,
        date_onboarded=None,
        date_offboarded=None,
        enabled=account_enabled,
        is_ex_staff=not account_enabled,
        street=None,
        city=None,
        state=None,
        postcode=None,
        country=None,
        department=None,
        job_title=None,
        org_company=None,
        manager_name=None,
        account_action="Onboarded" if account_enabled else "Offboarded",
        syncro_contact_id=None,
        source="m365",
        m365_last_sign_in=last_sign_in,
    )


async def _store_on_premises_sid(
    staff: dict[str, Any], user: dict[str, Any]
) -> None:
    """Keep the staff record's on-premises SID in step with Microsoft 365."""
    sid = str(user.get("onPremisesSecurityIdentifier") or "").strip() or None
    if sid == (str(staff.get("m365_on_premises_sid") or "").strip() or None):
        return
    await staff_repo.update_m365_on_premises_sid(int(staff["id"]), sid)
    staff["m365_on_premises_sid"] = sid


async def _sync_staff_assignments(
    *,
    company_id: int,
    license_id: int,
    access_token: str,
    sku_id: str,
) -> None:
    # Filtering by assignedLicenses is an advanced OData query that requires
    # the ConsistencyLevel: eventual header and $count=true parameter.
    # Without these, Microsoft Graph returns a 400 Bad Request.
    # The ConsistencyLevel: eventual header must also be forwarded on every
    # @odata.nextLink paginated request, otherwise subsequent pages return 403.
    log_info(
        "M365 syncing staff assignments for license",
        company_id=company_id,
        license_id=license_id,
        sku_id=sku_id,
    )
    url: str | None = (
        "https://graph.microsoft.com/v1.0/users?"
        f"$filter=assignedLicenses/any(x:x/skuId eq {sku_id})&"
        "$select=id,displayName,mail,userPrincipalName,givenName,surname,signInActivity,accountEnabled,onPremisesSecurityIdentifier&"
        "$count=true"
    )
    consistency_headers = {"ConsistencyLevel": "eventual"}
    assigned_emails: set[str] = set()
    try:
        while url:
            payload = await _graph_get(
                access_token,
                url,
                extra_headers=consistency_headers,
            )
            for user in payload.get("value", []):
                email = (
                    (user.get("mail") or user.get("userPrincipalName") or "")
                    .strip()
                    .lower()
                )
                if not email:
                    continue
                sign_in_activity = user.get("signInActivity") or {}
                last_sign_in_str = sign_in_activity.get("lastSignInDateTime")
                last_sign_in = parse_graph_datetime(last_sign_in_str)
                account_enabled = bool(user.get("accountEnabled", True))
                staff = await staff_repo.get_staff_by_company_and_email(company_id, email)
                if not staff:
                    staff = await _adopt_or_create_license_staff(
                        company_id=company_id,
                        user=user,
                        email=email,
                        account_enabled=account_enabled,
                        last_sign_in=last_sign_in,
                    )
                elif last_sign_in is not None:
                    await staff_repo.update_m365_last_sign_in(
                        int(staff["id"]), last_sign_in
                    )
                await _store_on_premises_sid(staff, user)
                assigned_emails.add(email)
                await license_repo.link_staff_to_license(int(staff["id"]), license_id)
            url = payload.get("@odata.nextLink")
    except M365Error as exc:
        if exc.http_status == 403 and exc.graph_error_code == _NON_PREMIUM_ERROR_CODE:
            # signInActivity requires Azure AD Premium P1/P2.  Retry without it
            # so that non-premium tenants can still sync licence assignments.
            log_info(
                "M365 tenant does not have premium licence; "
                "retrying _sync_staff_assignments without signInActivity",
                company_id=company_id,
                license_id=license_id,
                sku_id=sku_id,
            )
            url = (
                "https://graph.microsoft.com/v1.0/users?"
                f"$filter=assignedLicenses/any(x:x/skuId eq {sku_id})&"
                "$select=id,displayName,mail,userPrincipalName,givenName,surname,accountEnabled,onPremisesSecurityIdentifier&"
                "$count=true"
            )
            assigned_emails = set()
            while url:
                payload = await _graph_get(
                    access_token,
                    url,
                    extra_headers=consistency_headers,
                )
                for user in payload.get("value", []):
                    email = (
                        (user.get("mail") or user.get("userPrincipalName") or "")
                        .strip()
                        .lower()
                    )
                    if not email:
                        continue
                    account_enabled = bool(user.get("accountEnabled", True))
                    staff = await staff_repo.get_staff_by_company_and_email(company_id, email)
                    if not staff:
                        staff = await _adopt_or_create_license_staff(
                            company_id=company_id,
                            user=user,
                            email=email,
                            account_enabled=account_enabled,
                            last_sign_in=None,
                        )
                    await _store_on_premises_sid(staff, user)
                    assigned_emails.add(email)
                    await license_repo.link_staff_to_license(int(staff["id"]), license_id)
                url = payload.get("@odata.nextLink")
        else:
            raise

    current_staff = await license_repo.list_staff_for_license(license_id)
    to_unlink = [
        int(member["id"])
        for member in current_staff
        if member.get("email") and member["email"].lower() not in assigned_emails
    ]
    await license_repo.bulk_unlink_staff(license_id, to_unlink)


def _coerce_optional_bool(value: Any) -> bool | None:
    """Convert Graph boolean-like values into a real bool while preserving None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalised = value.strip().lower()
        if normalised in {"true", "1", "yes", "y"}:
            return True
        if normalised in {"false", "0", "no", "n"}:
            return False
    return None


def _parse_subscription_date(value: str | None) -> date | None:
    """Parse an ISO 8601 datetime string returned by the Graph API into a date."""
    if not value:
        return None
    try:
        # Graph API returns strings like "2025-01-01T00:00:00Z"
        return datetime.fromisoformat(value.rstrip("Z")).date()
    except (ValueError, AttributeError):
        return None


async def sync_company_licenses(company_id: int) -> None:
    log_info("M365 starting license synchronisation", company_id=company_id)
    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    try:
        payload = await _graph_get(
            access_token, "https://graph.microsoft.com/v1.0/subscribedSkus"
        )
    except M365Error as exc:
        if exc.http_status != 403:
            raise
        # Attempt to self-heal: use the stored delegated token (from the
        # "Authorise portal access" connect flow) to re-apply any missing
        # appRoleAssignments, then retry with a fresh client_credentials
        # token.  This fixes cases where permissions were never granted
        # (manual setup without admin consent) as well as cases where
        # newly-provisioned grants haven't yet propagated across Azure AD.
        delegated_token = await acquire_delegated_token(company_id)
        if delegated_token:
            await try_grant_missing_permissions(company_id, access_token=delegated_token)
            # Re-acquire a fresh app-only token so the new grants are reflected.
            access_token = await acquire_access_token(company_id, force_client_credentials=True)
            try:
                payload = await _graph_get(
                    access_token, "https://graph.microsoft.com/v1.0/subscribedSkus"
                )
            except M365Error as retry_exc:
                if retry_exc.http_status == 403:
                    raise M365Error(
                        "License sync failed (403 Forbidden). Permissions have been "
                        "re-applied but may not yet be effective due to Azure AD propagation "
                        "delay. Please wait a few minutes and try again.",
                        http_status=403,
                    ) from retry_exc
                raise
        else:
            # No delegated token means "Authorise portal access" hasn't been
            # completed yet.  Instruct the admin to do so – this stores a
            # refresh token and calls try_grant_missing_permissions which will
            # apply the required appRoleAssignments.
            raise M365Error(
                "License sync failed (403 Forbidden). The enterprise app does not have the "
                "required permissions. To fix this: on the M365 settings page, click "
                "'Authorise portal access' to complete setup and grant the required "
                "permissions. If the app was just provisioned, completing 'Authorise portal "
                "access' will apply and confirm the required permissions.",
                http_status=403,
            ) from exc

    # Fetch subscription details (renewal date, auto-renew).
    # Indexed primarily by skuId (lowercase) with skuPartNumber as a fallback key so
    # that matches succeed even when one endpoint omits or uses a different skuId.
    # _graph_get_all is used to follow @odata.nextLink pagination and avoid missing
    # subscriptions on tenants with a large number of SKUs.
    # This endpoint may not be available on all tenants/permission sets so failures are
    # logged but do not abort the rest of the sync.
    subscription_by_sku_id: dict[str, dict[str, Any]] = {}
    subscription_by_sku_part: dict[str, dict[str, Any]] = {}
    _subs_url = "https://graph.microsoft.com/v1.0/directory/subscriptions"

    def _index_subscriptions(subs: list[dict[str, Any]]) -> None:
        for sub in subs:
            sku_id = sub.get("skuId")
            sku_part = sub.get("skuPartNumber")
            if sku_id:
                subscription_by_sku_id[str(sku_id).lower()] = sub
            if sku_part:
                subscription_by_sku_part[str(sku_part).upper()] = sub

    try:
        _index_subscriptions(await _graph_get_all(access_token, _subs_url))
    except M365Error as exc:
        if exc.http_status == 403:
            # The Organisation.Read.All permission may not be granted yet on this
            # app registration (e.g. provisioned before it was added to the required
            # role list).  Attempt a best-effort permission self-heal then retry.
            log_warning(
                "M365 directory/subscriptions returned 403; attempting permission self-heal",
                company_id=company_id,
            )
            try:
                delegated_token = await acquire_delegated_token(company_id)
                if delegated_token:
                    await try_grant_missing_permissions(company_id, access_token=delegated_token)
                    access_token = await acquire_access_token(
                        company_id, force_client_credentials=True
                    )
                    _index_subscriptions(await _graph_get_all(access_token, _subs_url))
                else:
                    log_warning(
                        "M365 could not retrieve subscription details (403 Forbidden); "
                        "re-authorise portal access to grant Organisation.Read.All permission",
                        company_id=company_id,
                    )
            except Exception as retry_exc:  # noqa: BLE001
                log_warning(
                    "M365 could not retrieve subscription details after permission self-heal; "
                    "auto-renew will not be updated",
                    company_id=company_id,
                    error=str(retry_exc),
                )
        else:
            log_warning(
                "M365 could not retrieve subscription details; auto-renew will not be updated",
                company_id=company_id,
                error=str(exc),
            )
    except Exception as exc:  # noqa: BLE001
        log_warning(
            "M365 could not retrieve subscription details; auto-renew will not be updated",
            company_id=company_id,
            error=str(exc),
        )

    synced_skus: set[str] = set()
    for sku in payload.get("value", []):
        part_number = str(sku.get("skuPartNumber") or "").strip()
        sku_id = sku.get("skuId")
        prepaid = sku.get("prepaidUnits", {})
        count = int(prepaid.get("enabled") or 0)
        app = None
        if part_number:
            app = await apps_repo.get_app_by_vendor_sku(part_number)
        friendly_name = (
            await sku_friendly_repo.get_friendly_name(part_number)
            if part_number
            else None
        )
        name = friendly_name or (app.get("name") if app else None) or part_number or "Unknown SKU"

        # Resolve subscription-level fields from /directory/subscriptions.
        # Try skuId first (case-insensitive), then fall back to skuPartNumber.
        sub_info = subscription_by_sku_id.get(str(sku_id).lower()) if sku_id else None
        if sub_info is None and part_number:
            sub_info = subscription_by_sku_part.get(str(part_number).upper())
        api_expiry_date: date | None = None
        api_auto_renew: bool | None = None
        if sub_info:
            api_expiry_date = _parse_subscription_date(sub_info.get("nextLifecycleDateTime"))
            raw_auto_renew = sub_info.get("autoRenew")
            if raw_auto_renew is None:
                # Some tenants expose this flag as autoRenewEnabled instead.
                raw_auto_renew = sub_info.get("autoRenewEnabled")
            api_auto_renew = _coerce_optional_bool(raw_auto_renew)

        existing = await license_repo.get_license_by_company_and_sku(
            company_id, part_number
        )
        if existing:
            # Use API expiry if retrieved, otherwise keep the manually-set value.
            final_expiry = api_expiry_date if api_expiry_date is not None else existing.get("expiry_date")
            updated = await license_repo.update_license(
                existing["id"],
                company_id=company_id,
                name=name,
                platform=part_number,
                count=count,
                expiry_date=final_expiry,
                contract_term=existing.get("contract_term"),
                auto_renew=api_auto_renew if api_auto_renew is not None else existing.get("auto_renew"),
            )
            license_id = existing["id"]
            await license_repo.record_usage_if_changed(
                license_id=int(license_id),
                count=int(updated["count"]),
                allocated=int(updated.get("allocated") or 0),
            )
        else:
            created = await license_repo.create_license(
                company_id=company_id,
                name=name,
                platform=part_number,
                count=count,
                expiry_date=api_expiry_date,
                contract_term=None,
                auto_renew=api_auto_renew,
            )
            license_id = created["id"]
            await license_repo.record_usage_if_changed(
                license_id=int(license_id),
                count=int(created["count"]),
                allocated=int(created.get("allocated") or 0),
            )
        if part_number:
            synced_skus.add(part_number)
        if sku_id:
            await _sync_staff_assignments(
                company_id=company_id,
                license_id=int(license_id),
                access_token=access_token,
                sku_id=str(sku_id),
            )
    today = date.today()
    m365_managed_sku_cache: dict[str, bool] = {}
    all_licenses = await license_repo.list_company_licenses(company_id)
    for lic in all_licenses:
        sku = lic.get("platform") or ""
        if sku not in m365_managed_sku_cache:
            app = await apps_repo.get_app_by_vendor_sku(sku) if sku else None
            m365_managed_sku_cache[sku] = bool(app and app.get("license_sku_id"))
        if not m365_managed_sku_cache.get(sku, False):
            continue
        expiry = lic.get("expiry_date")
        if isinstance(expiry, datetime):
            expiry_date_only = expiry.date()
        elif isinstance(expiry, date):
            expiry_date_only = expiry
        else:
            expiry_date_only = None
        is_stale = sku not in synced_skus
        is_expired = expiry_date_only is not None and expiry_date_only < today
        if is_stale or is_expired:
            reason = (
                "expired"
                if is_expired and not is_stale
                else (
                    "not_in_tenant"
                    if is_stale and not is_expired
                    else "stale_and_expired"
                )
            )
            await license_repo.delete_license(lic["id"])
            log_info(
                "M365 removed stale or expired license",
                company_id=company_id,
                license_id=lic["id"],
                platform=sku,
                reason=reason,
            )
    log_info("Microsoft 365 license synchronisation completed", company_id=company_id)


async def sync_email_domains(company_id: int) -> dict[str, Any]:
    """Fetch verified domains from Microsoft 365 and merge them into the company's email domains.

    Only domains that are verified in the tenant are added.  The built-in
    ``*.onmicrosoft.com`` domain is excluded because it is not a real
    email-routing domain.  Existing company email domains are preserved;
    new domains discovered in Microsoft 365 are appended.

    Returns a summary dict with ``added`` (list of new domains) and
    ``existing`` (domains already on the company record).
    """
    log_info("M365 starting email domain sync", company_id=company_id)
    access_token = await acquire_access_token(company_id)
    payload = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/domains?$select=id,isVerified",
    )
    tenant_domains: list[str] = []
    for domain in payload.get("value", []):
        domain_id = str(domain.get("id") or "").strip().lower()
        if not domain_id:
            continue
        if domain_id.endswith(".onmicrosoft.com"):
            continue
        if company_domains.is_blocked_email_domain(domain_id):
            continue
        if domain.get("isVerified"):
            tenant_domains.append(domain_id)

    existing_domains = await companies_repo.get_email_domains_for_company(company_id)
    existing_set = set(existing_domains)
    new_domains = [d for d in tenant_domains if d not in existing_set]

    if new_domains:
        merged = list(existing_set | set(new_domains))
        await companies_repo.replace_company_email_domains(company_id, merged)
        log_info(
            "M365 email domain sync added domains",
            company_id=company_id,
            added=new_domains,
        )
    else:
        log_info(
            "M365 email domain sync: no new domains to add",
            company_id=company_id,
        )

    return {"added": new_domains, "existing": existing_domains}


async def describe_signed_in_tenant(access_token: str, tenant_id: str) -> dict[str, str] | None:
    """Return the display name and default domain of the signed-in tenant.

    Guided setup shows these so the administrator can confirm the tenant by
    name rather than by ID.  Best-effort: ``None`` when Microsoft Graph cannot
    be read or returns a different tenant than the verified ID token.
    """
    try:
        payload = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/organization?$select=id,displayName,verifiedDomains",
        )
    except Exception as exc:  # noqa: BLE001 - display-only lookup
        log_warning(
            "Could not read the signed-in Microsoft 365 tenant name",
            tenant_id=tenant_id,
            error=str(exc),
        )
        return None
    organization = next(
        (
            row
            for row in payload.get("value") or []
            if isinstance(row, dict)
            and str(row.get("id") or "").strip().lower() == tenant_id.strip().lower()
        ),
        None,
    )
    if not organization:
        return None
    domains = [
        row for row in organization.get("verifiedDomains") or [] if isinstance(row, dict)
    ]
    domain = next(
        (str(row.get("name") or "") for row in domains if row.get("isDefault")), ""
    ) or next((str(row.get("name") or "") for row in domains if row.get("isInitial")), "")
    return {
        "name": " ".join(str(organization.get("displayName") or "").split())[:256],
        "domain": domain.strip()[:255],
    }


async def test_connectivity(company_id: int) -> dict[str, Any]:
    """Validate stored credentials can acquire a token and call Microsoft Graph."""
    access_token = await acquire_access_token(company_id)
    payload = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/organization?$select=id,displayName",
    )
    organization = (payload.get("value") or [{}])[0]
    return {
        "graph_access": True,
        "organization_id": str(organization.get("id") or "").strip() or None,
        "organization_name": str(organization.get("displayName") or "").strip() or None,
    }


async def get_all_users(
    company_id: int,
    *,
    force_client_credentials: bool = False,
) -> list[dict[str, Any]]:
    """Return all M365 users for the given company, including disabled accounts.

    Fetches members from the Microsoft Graph ``/users`` endpoint and handles
    ``@odata.nextLink`` pagination so that tenants with more than the default
    page size are fully returned.

    The returned user objects include ``accountEnabled`` so callers can
    distinguish active users from blocked/disabled (ex-staff) accounts, and a
    ``manager`` object (absent when no manager is set) for the org chart.

    Pass ``force_client_credentials=True`` to bypass any cached/delegated token
    and always acquire a fresh application-permission token.  This is recommended
    when the returned user IDs will be used in subsequent write operations (e.g.
    offboarding PATCH calls) so that both the lookup and the write use the same
    token and therefore the same tenant context.
    """
    access_token = await acquire_access_token(company_id, force_client_credentials=force_client_credentials)
    url: str | None = (
        "https://graph.microsoft.com/v1.0/users?"
        "$select=id,displayName,mail,userPrincipalName,givenName,surname,"
        "mobilePhone,businessPhones,streetAddress,city,state,postalCode,country,"
        "department,jobTitle,signInActivity,accountEnabled,onPremisesSecurityIdentifier&"
        "$expand=manager($select=id,displayName,givenName,surname,mail,userPrincipalName)"
    )
    users: list[dict[str, Any]] = []
    try:
        while url:
            payload = await _graph_get(access_token, url)
            users.extend(payload.get("value", []))
            url = payload.get("@odata.nextLink")
    except M365Error as exc:
        if exc.http_status == 403 and exc.graph_error_code in (
            _NON_PREMIUM_ERROR_CODE,
            _MISSING_PERMISSION_ERROR_CODE,
        ):
            # ``signInActivity`` requires both Azure AD Premium P1/P2 and the
            # ``AuditLog.Read.All`` application permission.  Either condition
            # (non-premium tenant or missing permission) produces a 403.  Retry
            # without ``signInActivity`` so that the contacts sync can still
            # complete without last-sign-in timestamps.
            log_info(
                "M365 signInActivity unavailable; retrying get_all_users without signInActivity",
                company_id=company_id,
                error_code=exc.graph_error_code,
            )
            url = (
                "https://graph.microsoft.com/v1.0/users?"
                "$select=id,displayName,mail,userPrincipalName,givenName,surname,"
                "mobilePhone,businessPhones,streetAddress,city,state,postalCode,country,"
                "department,jobTitle,accountEnabled,onPremisesSecurityIdentifier&"
                "$expand=manager($select=id,displayName,givenName,surname,mail,userPrincipalName)"
            )
            users = []
            while url:
                payload = await _graph_get(access_token, url)
                users.extend(payload.get("value", []))
                url = payload.get("@odata.nextLink")
        else:
            raise
    return users


def _generate_m365_password(length: int = 16) -> str:
    """Generate a cryptographically random password that meets M365 complexity requirements.

    The password contains at least one lowercase letter, one uppercase letter,
    one digit, and one symbol from the allowed set.  The *length* parameter must
    be at least 4 (one character from each required category); values below 4 are
    clamped to 4.
    """
    lower = string.ascii_lowercase
    upper = string.ascii_uppercase
    digits = string.digits
    symbols = "!@#$%^&*-_=+?"
    alphabet = lower + upper + digits + symbols
    length = max(4, length)
    required: list[str] = [
        secrets.choice(lower),
        secrets.choice(upper),
        secrets.choice(digits),
        secrets.choice(symbols),
    ]
    remaining = [secrets.choice(alphabet) for _ in range(length - len(required))]
    password_chars = required + remaining
    for i in range(len(password_chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        password_chars[i], password_chars[j] = password_chars[j], password_chars[i]
    return "".join(password_chars)


async def _lookup_user_by_email(access_token: str, email: str) -> dict[str, Any]:
    """Return the M365 user whose ``mail`` or ``userPrincipalName`` matches *email*.

    Raises :exc:`M365Error` if no matching user is found.
    """
    normalized = email.strip().lower()
    # Escape single quotes in the email to prevent OData filter injection.
    # OData escapes a single quote within a string literal by doubling it.
    escaped = normalized.replace("'", "''")
    # Try a direct filter first for efficiency
    filter_url = (
        "https://graph.microsoft.com/v1.0/users?"
        f"$filter=mail eq '{escaped}' or userPrincipalName eq '{escaped}'&"
        "$select=id,mail,userPrincipalName,accountEnabled"
    )
    try:
        result = await _graph_get(access_token, filter_url)
        users = result.get("value", [])
        matched = next(
            (
                u
                for u in users
                if str(u.get("mail") or u.get("userPrincipalName") or "").strip().lower()
                == normalized
            ),
            None,
        )
        if matched:
            return matched
    except M365Error:
        matched = None

    # Fall back to a full list scan (handles edge cases with filter support)
    all_users = await _graph_get_all(
        access_token,
        "https://graph.microsoft.com/v1.0/users?$select=id,mail,userPrincipalName,accountEnabled",
    )
    matched = next(
        (
            u
            for u in all_users
            if str(u.get("mail") or u.get("userPrincipalName") or "").strip().lower()
            == normalized
        ),
        None,
    )
    if not matched:
        raise M365Error(f"M365 user not found for email: {email}")
    return matched


async def reset_user_password(company_id: int, staff_email: str) -> str:
    """Reset the Microsoft 365 password for *staff_email* and return the new password.

    Generates a strong random password, PATCHes the user's ``passwordProfile``
    with ``forceChangePasswordNextSignIn`` set to ``True``, and returns the
    new password so the caller can display it to the admin.

    Raises :exc:`M365Error` if the tenant credentials are missing, the user
    cannot be located, or the Graph API call fails.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")

    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    user = await _lookup_user_by_email(access_token, staff_email.strip().lower())
    user_id = str(user["id"]).strip()

    new_password = _generate_m365_password()

    encoded_user_id = quote(user_id, safe="")
    try:
        await _graph_patch(
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}",
            {
                "passwordProfile": {
                    "forceChangePasswordNextSignIn": True,
                    "password": new_password,
                }
            },
        )
    except M365Error as exc:
        if exc.http_status == 403 and exc.graph_error_code == "Authorization_RequestDenied":
            raise M365Error(
                "The Microsoft 365 app does not have permission to reset this password. "
                "Grant admin consent for the User-PasswordProfile.ReadWrite.All application "
                "permission. Password resets are supported for ordinary cloud-only users; "
                "federated or synchronized identities must be reset at their identity source. "
                "For a privileged target, use an appropriately authorized Entra administrator "
                "rather than assigning MyPortal a broader directory role.",
                http_status=403,
                graph_error_code=exc.graph_error_code,
            ) from exc
        raise
    return new_password


async def set_user_sign_in_enabled(
    company_id: int,
    staff_email: str,
    *,
    enabled: bool,
) -> None:
    """Enable or disable sign-in for the M365 user matching *staff_email*.

    Sets ``accountEnabled`` to *enabled* via a PATCH to the Graph ``/users``
    endpoint.

    Raises :exc:`M365Error` if the tenant credentials are missing, the user
    cannot be located, or the Graph API call fails.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")

    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    user = await _lookup_user_by_email(access_token, staff_email.strip().lower())
    user_id = str(user["id"]).strip()

    await set_user_account_enabled(access_token, user_id, enabled=enabled)


async def set_user_account_enabled(
    access_token: str, user_id: str, *, enabled: bool
) -> None:
    """Shared accountEnabled command for standalone and workflow actions."""
    encoded_user_id = quote(user_id, safe="")
    try:
        await _graph_patch(
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}",
            {"accountEnabled": enabled},
        )
    except M365Error as exc:
        if exc.http_status == 403:
            raise M365Error(
                "The Microsoft 365 app cannot change accountEnabled. Grant admin consent "
                "for User.EnableDisableAccount.All and User.Read.All. Privileged targets "
                "can require an appropriate Entra role; do not broaden the app role automatically.",
                http_status=403,
                graph_error_code=exc.graph_error_code,
            ) from exc
        raise


async def revoke_user_sign_in_sessions(company_id: int, staff_email: str) -> None:
    """Invalidate a user's refresh tokens independently of account disabling.

    Graph documents a propagation delay for this operation, so success is never
    described as immediate termination of every active application session.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")
    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    user = await _lookup_user_by_email(access_token, staff_email.strip().lower())
    await revoke_sign_in_sessions(access_token, str(user["id"]).strip())


async def revoke_sign_in_sessions(access_token: str, user_id: str) -> None:
    """Shared revokeSignInSessions command for standalone and workflows."""
    encoded_user_id = quote(user_id, safe="")
    try:
        await _graph_post(
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/revokeSignInSessions",
            {},
        )
    except M365Error as exc:
        if exc.http_status == 403:
            raise M365Error(
                "The Microsoft 365 app cannot revoke sign-in sessions. Grant admin "
                "consent for User.RevokeSessions.All. Disabling sign-in is a separate "
                "operation and does not prove all existing sessions have ended.",
                http_status=403,
                graph_error_code=exc.graph_error_code,
            ) from exc
        raise


async def verify_tenant_permissions(
    company_id: int,
) -> dict[str, Any]:
    """Verify that the provisioned M365 app has all required permissions.

    Uses the company's stored credentials (client_credentials grant) to check
    the current app role assignments on the service principal.

    Returns a dict with:

    - ``all_ok`` – ``True`` if all required permissions are present
    - ``missing`` – list of role IDs that are missing
    - ``present`` – list of role IDs that are present
    - ``updated`` – ``True`` if missing permissions were successfully granted (always False now)
    - ``error``   – human-readable error message if the check failed
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")

    tenant_id = creds["tenant_id"]
    client_id = creds["client_id"]
    client_secret = creds.get("client_secret") or ""

    # Acquire a client_credentials access token for the tenant
    access_token, _, _ = await _exchange_token(
        tenant_id=tenant_id,
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=None,
    )

    # Find the service principal for this app in the tenant
    sp_response = await _graph_get(
        access_token,
        f"https://graph.microsoft.com/v1.0/servicePrincipals"
        f"?$filter=appId eq '{client_id}'&$select=id",
    )
    sp_list = sp_response.get("value", [])
    if not sp_list:
        raise M365Error("Service principal not found in tenant")
    sp_object_id: str = sp_list[0]["id"]

    # Credential renewal needs both the Graph application role and ownership
    # of the application object.  Treat ownership as a first-class diagnostic
    # prerequisite; checking only appRoleAssignments can otherwise report a
    # healthy integration that cannot rotate its own secret.
    app_object_id = str(creds.get("app_object_id") or "").strip()
    if not app_object_id and _GRAPH_OBJECT_ID_PATTERN.fullmatch(client_id):
        app_object_id = await _lookup_application_object_id(access_token, client_id) or ""
    self_owner_ok = False
    if app_object_id:
        owners_response = await _graph_get(
            access_token,
            f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(app_object_id)}/owners?$select=id",
        )
        self_owner_ok = any(
            str(owner.get("id") or "").lower() == sp_object_id.lower()
            for owner in owners_response.get("value", [])
        )

    # Retrieve current app role assignments for the service principal
    assignments_response = await _graph_get(
        access_token,
        f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(sp_object_id)}/appRoleAssignments",
    )
    assigned_roles: set[str] = {
        str(a.get("appRoleId") or "") for a in assignments_response.get("value", [])
    }

    required_roles: set[str] = set(_PROVISION_APP_ROLES)
    present: list[str] = sorted(required_roles & assigned_roles)
    missing: list[str] = sorted(required_roles - assigned_roles)
    if self_owner_ok:
        present.append(_APP_SELF_OWNER_CHECK_ID)
    else:
        missing.append(_APP_SELF_OWNER_CHECK_ID)

    if not missing:
        return {"all_ok": True, "missing": [], "present": present, "updated": False}

    # Missing permissions require manual granting via the Azure Portal
    return {
        "all_ok": False,
        "missing": missing,
        "present": present,
        "updated": False,
    }


def _purview_check(
    key: str,
    label: str,
    status: str,
    detail: str,
    remediation: str | None = None,
) -> dict[str, str]:
    result = {"key": key, "label": label, "status": status, "detail": detail}
    if remediation:
        result["remediation"] = remediation
    return result


async def run_purview_preflight(
    company_id: int,
    *,
    repair: bool = False,
) -> dict[str, Any]:
    """Check whether the app-only Purview route can reach the compliance organization.

    Graph is authoritative for the EOP resource assignment.  The similarly named
    Office 365 Exchange Online assignment is deliberately never accepted here.
    The enterprise application's supported Entra administrator role is checked
    through Graph. Purview-native registration and role membership are checked
    through the SCC session because those objects are not represented by Entra
    directory roles.
    Microsoft explicitly excludes Purview compliance/eDiscovery cmdlets from
    app-only authentication support, so a ready result is best-effort: Purview
    can still reject an individual cmdlet, and that error is surfaced verbatim.
    When ``repair`` is True and the SCC session is reachable, the preflight
    will register the service principal in Purview and add it to the
    eDiscoveryManager role group if either is missing, then re-verify.
    """
    checked_at = datetime.now(timezone.utc)
    correlation_id = str(uuid.uuid4())
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")
    tenant_id = str(creds.get("tenant_id") or "")
    client_id = str(creds.get("client_id") or "")
    graph_token = await acquire_access_token(company_id, force_client_credentials=True)
    domain_payload = await _graph_get(
        graph_token, "https://graph.microsoft.com/v1.0/domains?$select=id,isInitial"
    )
    tenant_domain = next(
        (
            str(item.get("id") or "")
            for item in domain_payload.get("value", [])
            if isinstance(item, dict) and item.get("isInitial")
        ),
        "",
    )
    sp_payload = await _graph_get(
        graph_token,
        "https://graph.microsoft.com/v1.0/servicePrincipals"
        f"?$filter=appId eq '{client_id}'&$select=id,appId",
    )
    enterprise_sp = next(iter(sp_payload.get("value") or []), {})
    object_id = str(enterprise_sp.get("id") or "")
    checks: list[dict[str, str]] = []
    repaired: list[str] = []

    admin_role_ok = False
    admin_role_name = ""
    admin_role_error = ""
    if object_id:
        try:
            role_payload = await _graph_get(
                graph_token,
                f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(object_id)}"
                "/transitiveMemberOf/microsoft.graph.directoryRole"
                "?$select=displayName,roleTemplateId",
            )
            supported_roles = {
                _EXO_ADMIN_ROLE_TEMPLATE_ID: "Exchange Administrator",
                _COMPLIANCE_ADMIN_ROLE_TEMPLATE_ID: _COMPLIANCE_ADMIN_ROLE_NAME,
            }
            for role in role_payload.get("value") or []:
                template_id = str(role.get("roleTemplateId") or "").lower()
                if template_id in supported_roles:
                    admin_role_ok = True
                    admin_role_name = str(role.get("displayName") or supported_roles[template_id])
                    break
        except M365Error as exc:
            admin_role_error = str(exc)

    permission_configured = False
    # EOP publishes Exchange.ManageAsApp under its own role ID; accept it as
    # well as the historical constant so a correctly granted role is seen.
    eop_sp_id, eop_role_id = await _resolve_eop_manage_as_app_role(graph_token)
    eop_role_ids = {_SCC_MANAGE_AS_APP_ROLE} | ({eop_role_id.lower()} if eop_role_id else set())
    app_object_id = str(creds.get("app_object_id") or "")
    try:
        if app_object_id:
            application = await _graph_get(
                graph_token,
                f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(app_object_id)}"
                "?$select=requiredResourceAccess",
            )
        else:
            application_response = await _graph_get(
                graph_token,
                "https://graph.microsoft.com/v1.0/applications"
                f"?$filter=appId eq '{client_id}'&$select=requiredResourceAccess",
            )
            application = next(iter(application_response.get("value") or []), {})
        permission_configured = any(
            str(resource.get("resourceAppId") or "").lower() == _SCC_APP_ID
            and any(
                str(access.get("id") or "").lower() in eop_role_ids
                and str(access.get("type") or "").lower() == "role"
                for access in resource.get("resourceAccess") or []
            )
            for resource in application.get("requiredResourceAccess") or []
        )
    except M365Error:
        # Some least-privilege app tokens can inspect assignments but cannot read
        # the app-registration manifest.  Report this independently, not as pass.
        pass
    consent_granted = False
    if object_id:
        try:
            assignments = await _graph_get(
                graph_token,
                f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(object_id)}/appRoleAssignments",
            )
        except M365Error:
            # A least-privilege Graph token may be unable to enumerate role
            # assignments even though Entra can issue a working Purview token.
            # The live SCC probe below is authoritative in that situation.
            assignments = {}
        resource_ids = {
            str(item.get("resourceId") or "")
            for item in assignments.get("value") or []
            if str(item.get("appRoleId") or "").lower() in eop_role_ids
        }
        if eop_sp_id and eop_sp_id in resource_ids:
            consent_granted = True
        for resource_id in resource_ids if not consent_granted else ():
            resource = await _graph_get(
                graph_token,
                f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(resource_id)}?$select=appId",
            )
            if str(resource.get("appId") or "").lower() == _SCC_APP_ID:
                consent_granted = True
                break
    registration_command = (
        'New-ServicePrincipal `\n'
        f'  -AppId "{client_id}" `\n'
        f'  -ObjectId "{object_id}" `\n'
        '  -DisplayName "MyPortal Purview eDiscovery"'
    )
    membership_command = (
        'Add-RoleGroupMember `\n  -Identity "eDiscoveryManager" `\n'
        f'  -Member "{object_id}"'
    )
    org_ok = registration_ok = membership_ok = False
    scc_error = ""
    if tenant_domain:
        try:
            scc_token, _ = await _acquire_scc_access_token(company_id)
            # Probe the role group itself. Purview's REST front end can throw
            # ArgumentNullException for Get-RoleGroupMember even when Identity
            # is supplied, which used to prevent every search from starting.
            role_groups = await _scc_invoke_command(
                scc_token, tenant_id, "Get-RoleGroup",
                {"Identity": "eDiscoveryManager"}, organization=tenant_domain,
            )
            # A successful app-only Purview command proves the EOP application
            # permission, tenant consent, and organization routing directly.
            # Do not gate this probe on Graph metadata: manually granted roles
            # can be usable before (or without permission for) Graph enumeration.
            permission_configured = consent_granted = org_ok = True
            principals = await _scc_invoke_command(
                scc_token, tenant_id, "Get-ServicePrincipal",
                {"Identity": object_id}, organization=tenant_domain,
            )
            principal_rows = principals.get("value") or principals.get("Value") or []
            if isinstance(principal_rows, dict):
                principal_rows = [principal_rows]
            principal_identities = {object_id.lower(), client_id.lower()}
            for row in principal_rows if isinstance(principal_rows, list) else []:
                if not isinstance(row, dict):
                    continue
                principal_identities.update(
                    str(row.get(key) or "").lower()
                    for key in ("ObjectId", "ExternalDirectoryObjectId", "AppId", "Identity", "Name")
                    if row.get(key)
                )
            registration_ok = any(
                str(row.get("ObjectId") or row.get("ExternalDirectoryObjectId") or row.get("Identity") or "").lower()
                == object_id.lower()
                or str(row.get("AppId") or "").lower() == client_id.lower()
                for row in principal_rows if isinstance(row, dict)
            )
            # Get-RoleGroup exposes the group's Members property without using
            # the broken Get-RoleGroupMember REST binding seen in affected
            # tenants. Match all identities returned for the registered app.
            role_rows = role_groups.get("value") or role_groups.get("Value") or []
            if isinstance(role_rows, dict):
                role_rows = [role_rows]
            for row in role_rows if isinstance(role_rows, list) else []:
                if not isinstance(row, dict):
                    continue
                members = row.get("Members") or row.get("members") or []
                if not isinstance(members, list):
                    members = [members]
                member_identities = {
                    str(value).lower()
                    for member in members
                    for value in (
                        member.values() if isinstance(member, dict) else (member,)
                    )
                    if value
                }
                if principal_identities & member_identities:
                    membership_ok = True
                    break
            # When repair is requested and the SCC session is reachable,
            # register the service principal and add it to the role group
            # if either is missing, then re-verify.
            if repair and not (registration_ok and membership_ok):
                if not registration_ok:
                    try:
                        await _scc_invoke_command(
                            scc_token, tenant_id, "New-ServicePrincipal",
                            {"AppId": client_id, "ObjectId": object_id,
                             "DisplayName": "MyPortal Purview eDiscovery"},
                            organization=tenant_domain,
                        )
                        repaired.append("Registered service principal in Purview")
                    except M365Error as exc:
                        log_error(
                            "Purview preflight repair: New-ServicePrincipal failed",
                            error=str(exc),
                        )
                if not membership_ok:
                    try:
                        await _scc_invoke_command(
                            scc_token, tenant_id, "Add-RoleGroupMember",
                            {"Identity": "eDiscoveryManager", "Member": object_id},
                            organization=tenant_domain,
                        )
                        repaired.append("Added to eDiscoveryManager role group")
                    except M365Error as exc:
                        log_error(
                            "Purview preflight repair: Add-RoleGroupMember failed",
                            error=str(exc),
                        )
                # Re-verify after repair attempts
                if repaired:
                    try:
                        recheck_principals = await _scc_invoke_command(
                            scc_token, tenant_id, "Get-ServicePrincipal",
                            {"Identity": object_id}, organization=tenant_domain,
                        )
                        recheck_rows = recheck_principals.get("value") or recheck_principals.get("Value") or []
                        if isinstance(recheck_rows, dict):
                            recheck_rows = [recheck_rows]
                        registration_ok = any(
                            str(row.get("ObjectId") or row.get("ExternalDirectoryObjectId") or row.get("Identity") or "").lower() == object_id.lower()
                            or str(row.get("AppId") or "").lower() == client_id.lower()
                            for row in recheck_rows if isinstance(row, dict)
                        )
                    except M365Error:
                        # Registration recheck not authoritative on error; keep prior result.
                        pass
                    try:
                        recheck_roles = await _scc_invoke_command(
                            scc_token, tenant_id, "Get-RoleGroup",
                            {"Identity": "eDiscoveryManager"}, organization=tenant_domain,
                        )
                        recheck_role_rows = recheck_roles.get("value") or recheck_roles.get("Value") or []
                        if isinstance(recheck_role_rows, dict):
                            recheck_role_rows = [recheck_role_rows]
                        for row in recheck_role_rows if isinstance(recheck_role_rows, list) else []:
                            if not isinstance(row, dict):
                                continue
                            members = row.get("Members") or row.get("members") or []
                            if not isinstance(members, list):
                                members = [members]
                            member_identities = {
                                str(value).lower()
                                for member in members
                                for value in (
                                    member.values() if isinstance(member, dict) else (member,)
                                )
                                if value
                            }
                            if {object_id.lower(), client_id.lower()} & member_identities:
                                membership_ok = True
                                break
                    except M365Error:
                        # Role-membership recheck not authoritative on error; keep prior result.
                        pass
        except M365Error as exc:
            scc_error = str(exc)
            correlation_id = getattr(exc, "correlation_id", None) or correlation_id
    # Either an exact Graph assignment or a successful live SCC command proves
    # both configuration and consent. The live command is the stronger signal.
    permission_configured = permission_configured or consent_granted
    checks.extend([
        _purview_check(
            "eop_permission", "EOP Exchange.ManageAsApp application permission",
            "Passed" if permission_configured else "Requires Admin Action",
            "Configured on Microsoft Exchange Online Protection." if permission_configured else
            "The application permission is absent or its app-registration manifest could not be read. Office 365 Exchange Online Exchange.ManageAsApp is not sufficient for Purview.",
            None if permission_configured else PURVIEW_ADMIN_CONSENT_STEPS,
        ),
        _purview_check(
            "admin_consent", "Tenant-wide admin consent",
            "Passed" if consent_granted else "Requires Admin Action",
            "The EOP application role is usable by the enterprise application." if consent_granted else
            "Tenant-wide consent for the EOP permission has not been verified.",
            None if consent_granted else PURVIEW_ADMIN_CONSENT_STEPS,
        ),
        _purview_check(
            "administrator_role", "Purview administrator directory role",
            "Passed" if admin_role_ok else "Requires Admin Action",
            (f"The enterprise application has the {admin_role_name} role."
             if admin_role_ok else
             "The enterprise application is not assigned Exchange Administrator or "
             "Compliance Administrator."
             + (f" Role lookup failed: {admin_role_error}" if admin_role_error else "")),
            None if admin_role_ok else
            "Microsoft Entra admin center → Roles and administrators → Compliance "
            "Administrator → Add assignments → select the MyPortal enterprise application.",
        ),
    ])
    org_help = (
        "Confirm https://purview.microsoft.com loads, including Settings → Role groups "
        "and eDiscovery, then retry after Microsoft has completed provisioning."
    )
    checks.extend([
        _purview_check("organization", "Purview compliance organization availability",
                       "Passed" if org_ok else "Failed",
                       "The compliance organization loaded successfully." if org_ok else
                       ("The compliance organization could not be loaded. " + (scc_error or "It may not be provisioned yet.")),
                       None if org_ok else org_help),
        _purview_check("service_principal", "Purview/Exchange service-principal registration",
                       "Passed" if registration_ok else "Requires Admin Action",
                       "The enterprise application is registered in Purview." if registration_ok else
                       "Purview does not expose this enterprise application service principal.",
                       None if registration_ok else registration_command),
        _purview_check("ediscovery_manager", "eDiscoveryManager role-group membership",
                       "Passed" if membership_ok else "Requires Admin Action",
                       "The enterprise application is an eDiscoveryManager member." if membership_ok else
                       "The enterprise application object ID is not a verified role-group member.",
                       None if membership_ok else membership_command + '\n\nGet-RoleGroupMember -Identity "eDiscoveryManager"'),
    ])
    checks.insert(0, _purview_check(
        "provider_support", "Microsoft-supported execution route", "Warning",
        "The configured route uses app-only Security & Compliance PowerShell. "
        "Microsoft documents app-only eDiscovery cmdlets as best-effort rather than "
        "supported, so Purview may reject a search or purge even when every probe passes.",
        "If Purview rejects the request, use an appropriately licensed administrator "
        "in an interactive Exchange Online PowerShell session, run Connect-IPPSSession "
        "with -EnableSearchOnlySession, and perform the reviewed search and purge in "
        "Microsoft Purview. Keep the query and remote action name with this request.",
    ))
    checks.extend([
        _purview_check(
            "tenant_license", "Tenant eDiscovery/search-and-purge licensing",
            "Not Verified",
            "Application permissions do not prove that every searched custodian and "
            "operator has the Microsoft licensing required for the selected Purview workflow.",
            "Verify the current Microsoft Purview licensing requirements for the tenant "
            "and the users in scope before running the interactive workflow.",
        ),
        _purview_check(
            "search_rbac", "Purview search authorization", "Not Verified",
            "Legacy eDiscoveryManager membership does not independently prove the "
            "interactive operator can create and run this search.",
            "In Purview, assign the interactive operator the least-privilege search role "
            "and verify the intended Exchange locations are in scope.",
        ),
        _purview_check(
            "purge_rbac", "Purview Search And Purge authorization", "Not Verified",
            "Search authorization does not grant the separate Search And Purge role.",
            "After review, have an administrator separately assign the Search And Purge "
            "role to the interactive operator; do not add it to the application.",
        ),
    ])
    # A successful live SCC command proves the token, EOP permission and
    # organization routing. Role-group and registration checks stay advisory:
    # their parsing can miss valid memberships, and Purview itself returns an
    # actionable authorization error if the application lacks a role.
    return {
        "ready": org_ok,
        "execution_route": "legacy_app_only_scc_invokecommand",
        "provider_supported": False,
        "tenant_domain": tenant_domain,
        "tenant_id": tenant_id,
        "client_id": client_id,
        "enterprise_application_object_id": object_id,
        "timestamp": checked_at.isoformat(),
        "correlation_id": correlation_id,
        "checks": checks,
        "repaired": repaired,
    }


async def check_enterprise_app_permissions(
    company_id: int,
) -> list[dict[str, Any]]:
    """Check permissions for all expected enterprise apps and persist results.

    For each app in :data:`ENTERPRISE_APP_CATALOG`, queries the company's
    service principal's ``appRoleAssignments`` to determine whether each
    required permission is granted.

    Results are saved to ``m365_permission_check_results`` (one row per
    app/role combination) and also returned as a list of app dicts:

    .. code-block:: python

        [
            {
                "name": "Microsoft Graph",
                "app_id": "00000003-...",
                "permissions": [
                    {"id": "<role_id>", "name": "User.Read.All", "status": "pass"},
                    ...
                ],
                "all_ok": True,
            },
            ...
        ]

    Raises :class:`M365Error` if credentials are missing or the Graph API
    call fails.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials found for company")

    tenant_id = creds["tenant_id"]
    client_id = creds["client_id"]
    client_secret = creds.get("client_secret") or ""

    access_token, _, _ = await _exchange_token(
        tenant_id=tenant_id,
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=None,
    )

    # Locate the service principal for the company's app registration.
    sp_response = await _graph_get(
        access_token,
        f"https://graph.microsoft.com/v1.0/servicePrincipals"
        f"?$filter=appId eq '{client_id}'&$select=id",
    )
    sp_list = sp_response.get("value", [])
    if not sp_list:
        raise M365Error("Service principal not found in tenant")
    sp_object_id: str = sp_list[0]["id"]

    app_object_id = str(creds.get("app_object_id") or "").strip()
    if not app_object_id and _GRAPH_OBJECT_ID_PATTERN.fullmatch(client_id):
        app_object_id = await _lookup_application_object_id(access_token, client_id) or ""
    self_owner_ok = False
    if app_object_id:
        owners_response = await _graph_get(
            access_token,
            f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(app_object_id)}/owners?$select=id",
        )
        self_owner_ok = any(
            str(owner.get("id") or "").lower() == sp_object_id.lower()
            for owner in owners_response.get("value", [])
        )

    # Fetch all app role assignments for this service principal.
    # Each assignment has appRoleId and resourceId (the resource SP object ID).
    assignment_list = await _graph_get_all(
        access_token,
        f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(sp_object_id)}/appRoleAssignments",
    )

    # Build a set of (appRoleId, resourceAppId) tuples for precise matching.
    # Exchange.ManageAsApp and Teams.ManageAsApp share the same appRoleId GUID
    # but target different resource service principals, so we must resolve the
    # resource SP's appId to distinguish them.
    assigned_pairs: set[tuple[str, str]] = set()
    resource_id_to_app_id: dict[str, str] = {}
    for a in assignment_list:
        role_id = str(a.get("appRoleId") or "")
        resource_id = str(a.get("resourceId") or "")
        assigned_pairs.add((role_id, resource_id))
        resource_id_to_app_id[resource_id] = ""  # placeholder for lookup

    # Resolve resource SP object IDs → appIds for the EXO and Teams resources
    # (we only need to look up SPs we haven't already resolved).
    for resource_id in list(resource_id_to_app_id):
        if not resource_id:
            continue
        try:
            sp_info = await _graph_get(
                access_token,
                (
                    f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(resource_id)}"
                    "?$select=appId"
                ),
            )
            resource_id_to_app_id[resource_id] = str(sp_info.get("appId") or "")
        except M365Error:
            resource_id_to_app_id[resource_id] = ""

    # Build a set of (appRoleId, resourceAppId) tuples for quick membership test.
    assigned_by_app: set[tuple[str, str]] = {
        (role_id, resource_id_to_app_id.get(resource_id, ""))
        for role_id, resource_id in assigned_pairs
    }

    # Look up each resource SP's available appRoles so we can distinguish
    # 'fail' (role exists but not assigned) from 'not_supported' (role GUID not
    # present in this tenant's resource SP at all, e.g. SharePointTenantSettings
    # .Read.All on a tenant whose Graph SP hasn't been updated).
    resource_sp_role_ids: dict[str, set[str]] = {}
    for app_entry in ENTERPRISE_APP_CATALOG:
        catalog_app_id: str = app_entry["app_id"]
        if catalog_app_id not in resource_sp_role_ids:
            _sp_obj_id, role_id_set = await _get_sp_app_role_ids(access_token, catalog_app_id)
            resource_sp_role_ids[catalog_app_id] = role_id_set

    checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    result_apps: list[dict[str, Any]] = []

    for app_entry in ENTERPRISE_APP_CATALOG:
        app_id: str = app_entry["app_id"]
        app_name: str = app_entry["name"]
        perm_results: list[dict[str, str]] = []
        app_all_ok = True

        for perm in app_entry["permissions"]:
            role_id: str = perm["id"]
            role_name: str = perm["name"]
            if role_id in (_APP_SELF_OWNER_CHECK_ID, _EXO_ADMIN_ROLE_CHECK_ID):
                if role_id == _APP_SELF_OWNER_CHECK_ID:
                    check_ok = self_owner_ok
                else:
                    check_ok = await _has_exchange_admin_role(access_token, sp_object_id)
                perm_status = "pass" if check_ok else "fail"
                app_all_ok = app_all_ok and check_ok
                perm_results.append(
                    {"id": role_id, "name": role_name, "status": perm_status}
                )
                await m365_repo.upsert_permission_check_result(
                    company_id=company_id,
                    app_id=app_id,
                    app_name=app_name,
                    role_id=role_id,
                    role_name=role_name,
                    status=perm_status,
                    checked_at=checked_at,
                )
                continue
            granted = (role_id, app_id) in assigned_by_app
            # Determine whether the role GUID exists at all on the resource SP.
            # When it doesn't, the permission can never be granted via admin
            # consent and we mark it 'not_supported' rather than 'fail'.
            available = role_id in resource_sp_role_ids.get(app_id, set())
            # SharePointTenantSettings.Read.All is now expected to be available
            # and required for diagnostics/remediation flows. If a tenant lookup
            # does not surface the role GUID, treat it as a missing permission
            # so diagnostics show an actionable failure.
            if app_id == _GRAPH_APP_ID and role_id == _SHAREPOINT_TENANT_SETTINGS_ROLE:
                available = True
            # Teams.ManageAsApp is required for Teams PowerShell cmdlet checks.
            # The Skype/Teams SP may not be present in every tenant, but the
            # role is always actionable: treat it as a reportable failure so
            # diagnostics show Pass/Fail rather than "Not Supported".
            if app_id == _TEAMS_APP_ID and role_id == _TEAMS_MANAGE_AS_APP_ROLE:
                available = True
            if granted:
                perm_status = "pass"
            elif not available:
                perm_status = "not_supported"
            else:
                perm_status = "fail"

            # Unavailable permissions remain distinct from denied consent, but
            # cannot make a partial repair appear complete.
            app_all_ok = app_all_ok and perm_status == "pass"

            perm_results.append({"id": role_id, "name": role_name, "status": perm_status})

            await m365_repo.upsert_permission_check_result(
                company_id=company_id,
                app_id=app_id,
                app_name=app_name,
                role_id=role_id,
                role_name=role_name,
                status=perm_status,
                checked_at=checked_at,
            )

        result_apps.append(
            {
                "name": app_name,
                "app_id": app_id,
                "permissions": perm_results,
                "all_ok": app_all_ok,
            }
        )

    return result_apps


async def get_last_enterprise_app_permissions(
    company_id: int,
) -> list[dict[str, Any]]:
    """Return the last stored permission check results for ``company_id``.

    Groups repository rows by app and returns a list in the same shape as
    :func:`check_enterprise_app_permissions`.  Returns an empty list when no
    check has been run yet.
    """
    rows = await m365_repo.list_permission_check_results(company_id)
    if not rows:
        return []

    # Only current contract entries can determine connection health.  Permission
    # GUIDs occasionally change upstream, and the result table is intentionally
    # upserted by GUID so that an interrupted check cannot erase the last known
    # state.  That also means rows written by an older contract can remain in
    # the table.  Do not let those obsolete rows keep an otherwise repaired
    # tenant degraded (or make a removed permission appear to be required).
    catalog_permissions = {
        (str(app["app_id"]), str(permission["id"]))
        for app in ENTERPRISE_APP_CATALOG
        for permission in app["permissions"]
    }

    # Group rows by app_id, preserving the catalog order.
    by_app: dict[str, dict[str, Any]] = {}
    for row in rows:
        app_id = str(row["app_id"])
        if (app_id, str(row["role_id"])) not in catalog_permissions:
            continue
        if app_id not in by_app:
            by_app[app_id] = {
                "name": row["app_name"],
                "app_id": app_id,
                "permissions": [],
                "all_ok": True,
                "checked_at": row.get("checked_at"),
            }
        perm_status = row["status"]
        # Preserve unsupported/unavailable as a distinct status while ensuring
        # a partial setup is never represented as complete.
        if perm_status != "pass":
            by_app[app_id]["all_ok"] = False
        by_app[app_id]["permissions"].append(
            {"id": row["role_id"], "name": row["role_name"], "status": perm_status}
        )
        # Use the most recent checked_at across all rows for this app.
        row_checked_at = row.get("checked_at")
        if row_checked_at and (
            not by_app[app_id]["checked_at"]
            or row_checked_at > by_app[app_id]["checked_at"]
        ):
            by_app[app_id]["checked_at"] = row_checked_at

    # Return in catalog order where possible, then any extras.
    catalog_order = [app["app_id"] for app in ENTERPRISE_APP_CATALOG]
    ordered = [by_app[aid] for aid in catalog_order if aid in by_app]
    extras = [v for aid, v in by_app.items() if aid not in set(catalog_order)]
    return ordered + extras


async def repair_enterprise_app_permissions(
    company_id: int,
) -> dict[str, Any]:
    """Attempt to grant any missing enterprise app permissions and re-check results.

    Uses the stored delegated refresh token (acquired during the admin
    "Authorize portal access" connect flow) to call
    :func:`try_grant_missing_permissions`.  After the grant attempt the
    permission check is re-run and the fresh results are returned.

    Returns a dict with keys:

    * ``granted`` – ``True`` if at least one permission was newly granted.
    * ``results`` – the updated permission check results (same shape as
      :func:`check_enterprise_app_permissions`).

    Raises :class:`M365Error` when:

    * No M365 credentials are configured for the company.
    * No delegated refresh token is available (admin has not yet run the
      "Authorize portal access" flow, so there is no token to use).
    * The Graph API call to check permissions fails.
    """
    creds = await get_credentials(company_id)
    if not creds:
        raise M365Error("No M365 credentials are configured for this company")

    access_token = await acquire_delegated_token(company_id)
    if not access_token:
        raise M365NoDelegatedTokenError(
            "No delegated admin token is available. "
            "Please use 'Authorize portal access' on the Office 365 page first."
        )

    # Diagnostics checks the app registration as well as the grant, so list
    # every baseline permission on it before granting.
    await ensure_graph_app_roles_on_manifest(company_id, access_token)
    await ensure_exchange_manage_as_app_on_manifest(company_id, access_token)
    granted = await try_grant_missing_permissions(
        company_id=company_id,
        access_token=access_token,
        raise_on_consent_error=True,
    )
    role_result = await ensure_compliance_administrator_role(
        company_id=company_id,
        access_token=access_token,
    )
    results = await check_enterprise_app_permissions(company_id)
    purview = await run_purview_preflight(company_id, repair=True)
    unavailable = [
        {"app_id": app["app_id"], "permission": permission["name"]}
        for app in results
        for permission in app["permissions"]
        if permission["status"] == "not_supported"
    ]
    complete = (
        all(app["all_ok"] for app in results)
        and bool(purview.get("ready"))
        and not unavailable
    )
    return {
        "granted": granted,
        "complete": complete,
        "unavailable": unavailable,
        "compliance_role": role_result,
        "results": results,
        "purview": purview,
        "purview_repaired": bool(purview["repaired"]),
    }


async def _ensure_directory_role_by_name(
    access_token: str, sp_object_id: str, role_name: str
) -> bool:
    """Assign a verified built-in directory role at tenant scope."""
    try:
        definitions = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleDefinitions"
            f"?$filter=displayName eq '{quote(role_name, safe='')}'&$select=id,displayName,isBuiltIn",
        )
        matching = [
            row for row in definitions.get("value", [])
            if row.get("displayName") == role_name and row.get("isBuiltIn") is not False
        ]
        if len(matching) != 1:
            log_error("Could not uniquely resolve required built-in directory role", role_name=role_name)
            return False
        role_id = str(matching[0]["id"])
        existing = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments"
            f"?$filter=principalId eq '{quote(sp_object_id, safe='')}' and roleDefinitionId eq '{quote(role_id, safe='')}'",
        )
        if existing.get("value"):
            return False
        await _graph_post(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments",
            {"principalId": sp_object_id, "roleDefinitionId": role_id, "directoryScopeId": "/"},
        )
        return True
    except M365Error as exc:
        log_error(
            "Failed to assign required directory role; assign it in Microsoft Entra Roles and administrators",
            role_name=role_name,
            error=str(exc),
        )
        return False


async def _has_exchange_admin_role(access_token: str, sp_object_id: str) -> bool:
    """Return ``True`` when *sp_object_id* holds a directory role Exchange Online accepts.

    Exchange Online rejects app-only cmdlet calls (401) when the service
    principal has ``Exchange.ManageAsApp`` but no Exchange RBAC role, so the
    permission check must verify this assignment alongside the app role.
    """
    try:
        response = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments"
            f"?$filter=principalId eq '{quote(sp_object_id, safe='')}'&$select=roleDefinitionId",
        )
    except M365Error as exc:
        log_error(
            "Could not read directory role assignments for the M365 app",
            sp_object_id=sp_object_id,
            error=str(exc),
        )
        return False
    accepted = {_EXO_ADMIN_ROLE_TEMPLATE_ID, _GLOBAL_ADMIN_ROLE_TEMPLATE_ID}
    return any(
        str(row.get("roleDefinitionId") or "").lower() in accepted
        for row in response.get("value", [])
    )


async def _ensure_exchange_admin_role(
    access_token: str,
    sp_object_id: str,
) -> bool:
    """Best-effort: assign the Exchange Administrator directory role to *sp_object_id*.

    The Exchange Online PowerShell REST API requires the calling service
    principal to hold both the ``Exchange.ManageAsApp`` app role **and** an
    Exchange RBAC role (e.g. Exchange Administrator).  This helper assigns the
    built-in Exchange Administrator directory role so that cmdlets like
    ``Get-MailboxPermission`` succeed.

    Returns ``True`` if the role was newly assigned, ``False`` otherwise.
    Failures are logged but never raised.
    """
    try:
        # Check whether the role is already assigned to this service principal.
        safe_sp_id = quote(sp_object_id, safe="")
        existing = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments"
            f"?$filter=principalId eq '{safe_sp_id}' "
            f"and roleDefinitionId eq '{_EXO_ADMIN_ROLE_TEMPLATE_ID}'",
        )
        if existing.get("value"):
            return False  # already assigned

        await _graph_post(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments",
            {
                "principalId": sp_object_id,
                "roleDefinitionId": _EXO_ADMIN_ROLE_TEMPLATE_ID,
                "directoryScopeId": "/",
            },
        )
        log_info(
            "Assigned Exchange Administrator directory role",
            sp_object_id=sp_object_id,
        )
        return True
    except M365Error as exc:
        log_error(
            "Failed to assign Exchange Administrator directory role; "
            "Get-MailboxPermission may return 403. Assign the role manually "
            "via Microsoft Entra ID > Roles and administrators > Exchange Administrator.",
            sp_object_id=sp_object_id,
            error=str(exc),
        )
        return False


async def _ensure_teams_service_admin_role(
    access_token: str,
    sp_object_id: str,
) -> bool:
    """Best-effort: assign the Teams Service Administrator directory role to *sp_object_id*.

    Teams PowerShell cmdlets (e.g. ``Get-CsTeamsMeetingPolicy``) invoked via the
    Exchange Online InvokeCommand REST endpoint require the calling service principal
    to hold both the ``Teams.ManageAsApp`` app role **and** a Teams admin role
    (Teams Service Administrator).  This helper assigns the built-in Teams Service
    Administrator directory role.

    Returns ``True`` if the role was newly assigned, ``False`` otherwise.
    Failures are logged but never raised.
    """
    try:
        safe_sp_id = quote(sp_object_id, safe="")
        existing = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments"
            f"?$filter=principalId eq '{safe_sp_id}' "
            f"and roleDefinitionId eq '{_TEAMS_ADMIN_ROLE_TEMPLATE_ID}'",
        )
        if existing.get("value"):
            return False  # already assigned

        await _graph_post(
            access_token,
            "https://graph.microsoft.com/v1.0/roleManagement/directory/roleAssignments",
            {
                "principalId": sp_object_id,
                "roleDefinitionId": _TEAMS_ADMIN_ROLE_TEMPLATE_ID,
                "directoryScopeId": "/",
            },
        )
        log_info(
            "Assigned Teams Service Administrator directory role",
            sp_object_id=sp_object_id,
        )
        return True
    except M365Error as exc:
        log_error(
            "Failed to assign Teams Service Administrator directory role; "
            "Teams PowerShell cmdlets may return 403. Assign the role manually "
            "via Microsoft Entra ID > Roles and administrators > Teams Administrator.",
            sp_object_id=sp_object_id,
            error=str(exc),
        )
        return False


async def _get_dynamic_graph_app_role_ids(access_token: str) -> set[str]:
    """Resolve named additions without treating a fallback GUID as authority."""
    response = await _graph_get(
        access_token,
        "https://graph.microsoft.com/v1.0/servicePrincipals"
        f"?$filter=appId eq '{_GRAPH_APP_ID}'&$select=id,appRoles",
    )
    return {
        str(role["id"])
        for principal in response.get("value", [])
        for role in principal.get("appRoles", [])
        if role.get("id") and role.get("value") in GRAPH_APPLICATION_DYNAMIC_PERMISSIONS
        and role.get("isEnabled", True) and "Application" in role.get("allowedMemberTypes", ["Application"])
    }


async def try_grant_missing_permissions(
    company_id: int,
    access_token: str,
    *,
    raise_on_consent_error: bool = False,
    failures: list[str] | None = None,
) -> bool:
    """Best-effort: grant any missing ``_PROVISION_APP_ROLES`` to the company's
    enterprise app service principal using the provided *access_token*.

    This is called from the "Authorize portal access" (``/m365/connect``)
    callback so that when an administrator re-authorises, any application
    permissions that were added after the app was originally provisioned (e.g.
    ``Reports.Read.All`` and ``MailboxSettings.Read`` for mailbox sync) are
    automatically added to the app's ``appRoleAssignments``.

    Returns ``True`` if one or more previously-missing permissions were
    successfully granted, ``False`` otherwise (no grants needed, or all
    attempts failed).  Failures are logged but never raised – the connect flow
    must not be interrupted by a permission-grant error.  When *failures* is
    given, a readable entry is appended for each Graph role that could not be
    granted so the caller can show it to the administrator.
    """
    creds = await get_credentials(company_id)
    if not creds:
        return False

    client_id = str(creds.get("client_id") or "").strip()
    if not client_id:
        return False

    try:
        # Find the service principal for the company's app
        sp_response = await _graph_get(
            access_token,
            "https://graph.microsoft.com/v1.0/servicePrincipals"
            f"?$filter=appId eq '{client_id}'&$select=id",
        )
        sp_list = sp_response.get("value", [])
        if not sp_list:
            log_info(
                "try_grant_missing_permissions: service principal not found",
                company_id=company_id,
                client_id=client_id,
            )
            return False
        sp_object_id: str = sp_list[0]["id"]

        # Retrieve current appRoleAssignments.
        # Track (appRoleId, resourceId) pairs to distinguish Exchange.ManageAsApp
        # (assigned to EXO SP) from Teams.ManageAsApp (assigned to Teams SP) – both
        # share the same appRoleId GUID so we must check by resourceId as well.
        assignments_response = await _graph_get(
            access_token,
            f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(sp_object_id)}/appRoleAssignments",
        )
        assignment_list = assignments_response.get("value", [])
        assigned_roles: set[str] = {
            str(a.get("appRoleId") or "") for a in assignment_list
        }
        # Resource SP object IDs that already have the ManageAsApp role granted.
        manage_as_app_resource_ids: set[str] = {
            str(a.get("resourceId") or "")
            for a in assignment_list
            if str(a.get("appRoleId") or "") == _EXO_MANAGE_AS_APP_ROLE
        }

        required_roles: set[str] = set(_PROVISION_APP_ROLES)
        required_roles.update(await _get_dynamic_graph_app_role_ids(access_token))
        missing: list[str] = sorted(required_roles - assigned_roles)

        # Look up the Exchange Online service principal so its ManageAsApp
        # assignment can be checked independently from Microsoft Graph roles.
        exo_sp_id: str | None = None
        try:
            exo_sp_resp = await _graph_get(
                access_token,
                "https://graph.microsoft.com/v1.0/servicePrincipals"
                f"?$filter=appId eq '{_EXO_APP_ID}'&$select=id",
            )
            exo_sp_list = exo_sp_resp.get("value", [])
            if exo_sp_list:
                exo_sp_id = exo_sp_list[0]["id"]
        except M365Error as exc:
            log_warning(
                "M365 permission repair could not discover Exchange service principal",
                company_id=company_id,
                **_safe_m365_error_fields(exc),
            )

        exo_needed = exo_sp_id is not None and exo_sp_id not in manage_as_app_resource_ids

        granted: list[str] = []

        # Grant each missing Graph role assignment
        if missing:
            # Locate the Microsoft Graph service principal in this tenant and
            # retrieve its appRoles to filter out any permission GUIDs that
            # don't exist in this tenant (e.g. SharePointTenantSettings.Read.All
            # on tenants where the Graph SP hasn't been updated to include it).
            # Attempting to grant a non-existent role would always fail with a
            # 400 error and produce misleading log entries.
            graph_sp_id, graph_sp_role_ids = await _get_sp_app_role_ids(
                access_token, _GRAPH_APP_ID
            )
            if not graph_sp_id:
                log_info(
                    "try_grant_missing_permissions: Graph SP not found",
                    company_id=company_id,
                )
            else:
                grantable = [
                    r for r in missing if _is_graph_role_grantable(r, graph_sp_role_ids)
                ]
                not_in_tenant = [
                    r for r in missing if not _is_graph_role_grantable(r, graph_sp_role_ids)
                ]
                if not_in_tenant:
                    log_info(
                        "try_grant_missing_permissions: skipping roles not present "
                        "on the tenant's Microsoft Graph service principal",
                        company_id=company_id,
                        skipped_roles=not_in_tenant,
                    )
                for role_id in grantable:
                    try:
                        await _graph_post(
                            access_token,
                            f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(sp_object_id)}/appRoleAssignments",
                            {
                                "principalId": sp_object_id,
                                "resourceId": graph_sp_id,
                                "appRoleId": role_id,
                            },
                        )
                        granted.append(role_id)
                    except M365Error as exc:
                        log_error(
                            "try_grant_missing_permissions: failed to grant role",
                            company_id=company_id,
                            role_id=role_id,
                            **_safe_m365_error_fields(exc),
                        )
                        if failures is not None:
                            failures.append(
                                f"{_GRAPH_ROLE_NAMES.get(role_id, role_id)} ({exc})"
                            )

            if granted:
                log_info(
                    "Granted missing M365 permissions via connect flow",
                    company_id=company_id,
                    granted_roles=granted,
                )
                # App-only tokens carry the roles granted when they were
                # issued.  Drop the cached one so the next call picks up the
                # new permissions instead of failing for up to an hour.
                try:
                    await m365_repo.update_app_token(
                        company_id=company_id, access_token=None, token_expires_at=None,
                        cache_tenant_id="", cache_client_id="",
                    )
                except Exception as exc:  # noqa: BLE001 - grants already succeeded
                    log_warning(
                        "Could not clear cached app token after granting permissions",
                        company_id=company_id, error=str(exc),
                    )

        # Best-effort: also grant Exchange.ManageAsApp if not already assigned.
        if exo_needed:
            try:
                if exo_sp_id:
                    try:
                        await _graph_post(
                            access_token,
                            f"https://graph.microsoft.com/v1.0/servicePrincipals/{_graph_object_id(sp_object_id)}/appRoleAssignments",
                            {
                                "principalId": sp_object_id,
                                "resourceId": exo_sp_id,
                                "appRoleId": _EXO_MANAGE_AS_APP_ROLE,
                            },
                        )
                        granted.append(_EXO_MANAGE_AS_APP_ROLE)
                        log_info(
                            "Granted Exchange.ManageAsApp via connect flow",
                            company_id=company_id,
                        )
                    except M365Error as exc:
                        if exc.http_status != 409:
                            log_error(
                                "try_grant_missing_permissions: "
                                "failed to grant Exchange.ManageAsApp",
                                company_id=company_id,
                                **_safe_m365_error_fields(exc),
                            )
            except M365Error as exc:
                log_error(
                    "try_grant_missing_permissions: unexpected Exchange grant failure",
                    company_id=company_id,
                    **_safe_m365_error_fields(exc),
                )

        # Purview (Security & Compliance) tokens are authorized by the EOP
        # resource, not Exchange Online. Grant its ManageAsApp role by the ID
        # the tenant actually publishes so spam search/purge can authenticate.
        eop_sp_id, eop_role_id = await _resolve_eop_manage_as_app_role(access_token)
        if eop_sp_id and eop_role_id and not any(
            str(a.get("resourceId") or "") == eop_sp_id
            and str(a.get("appRoleId") or "").lower() == eop_role_id.lower()
            for a in assignment_list
        ):
            try:
                await _post_app_role_assignment_with_retry(
                    access_token,
                    _app_role_assignment_url(eop_sp_id),
                    {
                        "principalId": sp_object_id,
                        "resourceId": eop_sp_id,
                        "appRoleId": eop_role_id,
                    },
                    max_attempts=3,
                )
                granted.append(f"eop:{eop_role_id}")
                log_info("Granted EOP Exchange.ManageAsApp via connect flow", company_id=company_id)
            except M365Error as exc:
                log_error(
                    "try_grant_missing_permissions: failed to grant EOP Exchange.ManageAsApp",
                    company_id=company_id,
                    **_safe_m365_error_fields(exc),
                )

        # Do not add or revoke legacy Teams.ManageAsApp assignments. Supported
        # Teams authentication uses resource tokens and Teams RBAC.

        # Best-effort: assign the Exchange Administrator directory role so that
        # Exchange Online PowerShell cmdlets (Get-MailboxPermission) succeed.
        # This is required in addition to Exchange.ManageAsApp.
        if await _ensure_exchange_admin_role(access_token, sp_object_id):
            granted.append("exchange-admin-role")

        # Best-effort: assign the Teams Service Administrator directory role so
        # that Teams PowerShell cmdlets succeed via the InvokeCommand endpoint.
        # This is required in addition to Teams.ManageAsApp.
        if await _ensure_teams_service_admin_role(access_token, sp_object_id):
            granted.append("teams-admin-role")

        for role_name in REQUIRED_DIRECTORY_ROLES:
            if await _ensure_directory_role_by_name(access_token, sp_object_id, role_name):
                granted.append(f"directory-role:{role_name}")

        # Repair the second half of the self-renewal contract as well as the
        # Application.ReadWrite.OwnedBy assignment.  Existing installations
        # may have the role but predate registration of their own service
        # principal as an application owner.
        app_object_id = str(creds.get("app_object_id") or "").strip()
        if not app_object_id and _GRAPH_OBJECT_ID_PATTERN.fullmatch(client_id):
            app_object_id = await _lookup_application_object_id(access_token, client_id) or ""
        if app_object_id:
            try:
                await _graph_post(
                    access_token,
                    f"https://graph.microsoft.com/v1.0/applications/{_graph_object_id(app_object_id)}/owners/$ref",
                    {
                        "@odata.id": (
                            "https://graph.microsoft.com/v1.0/directoryObjects/"
                            f"{_graph_object_id(sp_object_id)}"
                        )
                    },
                )
                granted.append(_APP_SELF_OWNER_CHECK_ID)
            except M365Error as exc:
                # Graph returns 400 when the owner reference already exists.
                # It is safe to leave it in place; diagnostics will verify it.
                if exc.http_status not in (400, 409):
                    log_error(
                        "try_grant_missing_permissions: failed to register app self-owner",
                        company_id=company_id,
                        **_safe_m365_error_fields(exc),
                    )

        return bool(granted)
    except Exception as exc:  # noqa: BLE001
        log_error(
            "try_grant_missing_permissions: unexpected error",
            company_id=company_id,
            exception_type=type(exc).__name__,
        )
        if raise_on_consent_error and isinstance(exc, M365Error):
            raise
        return False


async def ensure_service_principal_for_app(
    access_token: str, app_id: str
) -> dict[str, Any]:
    """Ensure an enterprise application (service principal) exists for ``app_id``.

    This is used by onboarding helpers so a Global Admin can bootstrap the
    enterprise app in a tenant without manual portal navigation.
    """
    clean_app_id = str(app_id or "").strip()
    if not clean_app_id:
        raise M365Error("Application ID is required")

    existing = await _graph_get(
        access_token,
        f"https://graph.microsoft.com/v1.0/servicePrincipals"
        f"?$filter=appId eq '{clean_app_id}'&$select=id,appId,displayName",
    )
    existing_items = existing.get("value", [])
    if existing_items:
        return {
            "created": False,
            "service_principal": existing_items[0],
        }

    created = await _graph_post(
        access_token,
        "https://graph.microsoft.com/v1.0/servicePrincipals",
        {"appId": clean_app_id},
    )
    return {
        "created": True,
        "service_principal": created,
    }


async def _count_forwarding_rules(access_token: str, user_id: str) -> int:
    """Return the number of inbox message rules that forward or redirect mail.

    Queries the ``/mailFolders/inbox/messageRules`` endpoint for the given user
    and counts rules that have ``forwardTo``, ``redirectTo``, or
    ``forwardAsAttachmentTo`` actions populated.  Returns 0 if the endpoint is
    unavailable (e.g. the mailbox does not exist).

    A 403 (access denied) response is **re-raised** so that the caller can
    detect a missing ``MailboxSettings.Read`` permission and skip remaining
    users instead of repeating failing requests for every mailbox.
    """
    url = (
        f"https://graph.microsoft.com/v1.0/users/{_graph_path_segment(user_id)}"
        "/mailFolders/inbox/messageRules"
    )
    try:
        rules = await _graph_get_all(access_token, url)
    except M365Error as exc:
        if exc.http_status == 403:
            raise
        return 0
    count = 0
    for rule in rules:
        actions = rule.get("actions") or {}
        if (
            actions.get("forwardTo")
            or actions.get("redirectTo")
            or actions.get("forwardAsAttachmentTo")
        ):
            count += 1
    return count


async def _get_user_mail_enabled_groups(
    access_token: str, user_id: str
) -> list[dict[str, Any]]:
    """Return mail-enabled group memberships for a user.

    Queries ``/users/{id}/memberOf`` and filters to objects that have a
    non-empty ``mail`` property and ``mailEnabled == True``.  Returns an empty
    list if the request fails so callers can treat any failure as *no groups*.
    """
    url = (
        f"https://graph.microsoft.com/v1.0/users/{_graph_path_segment(user_id)}/memberOf"
        "?$select=id,displayName,mail,mailEnabled"
    )
    try:
        groups = await _graph_get_all(access_token, url)
    except M365Error:
        return []
    return [g for g in groups if g.get("mailEnabled") and g.get("mail")]


def _mail_group_kind(group: dict[str, Any]) -> str:
    group_types = [str(t).lower() for t in (group.get("groupTypes") or [])]
    if "unified" in group_types:
        return "Microsoft 365 group"
    if group.get("securityEnabled"):
        return "Mail-enabled security group"
    return "Distribution list"


async def list_mail_forward_groups(company_id: int) -> list[dict[str, Any]]:
    """Return the tenant's mail-enabled groups that mail can be forwarded to.

    Covers distribution lists, mail-enabled security groups and Microsoft 365
    groups. Each entry has ``id``, ``display_name``, ``mail`` (lower-cased)
    and a plain-language ``kind``; entries are unique by address and sorted
    by display name. Raises :class:`M365Error` when Graph cannot be read.
    """

    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    groups = await _graph_get_all(
        access_token,
        "https://graph.microsoft.com/v1.0/groups"
        "?$filter=mailEnabled eq true"
        "&$select=id,displayName,mail,groupTypes,securityEnabled&$top=999",
    )
    results: dict[str, dict[str, Any]] = {}
    for group in groups:
        mail = str(group.get("mail") or "").strip().lower()
        if not mail or "@" not in mail or mail in results:
            continue
        results[mail] = {
            "id": str(group.get("id") or ""),
            "display_name": str(group.get("displayName") or "").strip() or mail,
            "mail": mail,
            "kind": _mail_group_kind(group),
        }
    return sorted(results.values(), key=lambda g: (g["display_name"].lower(), g["mail"]))


async def _get_mailbox_group_members(
    access_token: str, mailbox_email: str
) -> list[dict[str, Any]]:
    """Return user members of the M365 group backing the given mailbox.

    Looks up the unified group whose ``mail`` address matches *mailbox_email*,
    then fetches the direct members of that group.  Only ``#microsoft.graph.user``
    objects are returned; nested groups, service principals and other non-user
    member types are excluded.

    Returns an empty list when no backing group is found or when any request
    fails, so callers can treat any failure as *no members*.
    """
    # Find the unified group whose primary SMTP matches the mailbox address.
    group_filter_url = (
        "https://graph.microsoft.com/v1.0/groups"
        f"?$filter=mail eq '{mailbox_email}'&$select=id,displayName"
    )
    try:
        groups = await _graph_get_all(access_token, group_filter_url)
    except M365Error:
        return []

    if not groups:
        return []

    group_id = groups[0].get("id")
    if not group_id:
        return []

    # Fetch the direct members of the backing group.
    members_url = (
        f"https://graph.microsoft.com/v1.0/groups/{_graph_path_segment(group_id)}/members"
        "?$select=id,displayName,userPrincipalName,mail"
    )
    try:
        members = await _graph_get_all(access_token, members_url)
    except M365Error:
        return []

    # Return only user objects (exclude nested groups, service principals, etc.).
    return [m for m in members if m.get("userPrincipalName")]


async def _fetch_mailbox_usage_report(access_token: str) -> list[dict[str, Any]]:
    """Return mailbox usage entries from Microsoft Graph Reports API.

    Always uses the CSV export of ``getMailboxUsageDetail`` because the JSON
    projection (``$format=application/json``) omits the
    ``archiveMailboxStorageUsedInBytes`` field — archive mailbox size is only
    present in the CSV download.
    """

    def _normalise_report_item(item: dict[str, Any]) -> dict[str, Any] | None:
        def _normalise_key(key: str) -> str:
            return " ".join(
                str(key or "").replace("\ufeff", "").strip().lower().split()
            )

        def _parse_int(raw: Any, default: int = 0) -> int:
            value = str(raw or "").replace(",", "").strip()
            if not value:
                return default
            try:
                # Use float() as an intermediate step so that values returned
                # by the Graph CSV in floating-point notation
                # (e.g. "5368709120.0" or "5.37E+09") are handled correctly.
                # Plain integer strings are unaffected.
                return int(float(value))
            except (TypeError, ValueError):
                return default

        normalised_item = {_normalise_key(k): v for k, v in item.items()}

        def _first_normalised_value(*keys: str) -> Any:
            for key in keys:
                if key in normalised_item:
                    return normalised_item.get(key)
            return None

        upn = (
            str(
                item.get("userPrincipalName")
                or normalised_item.get("user principal name")
                or ""
            )
            .strip()
            .lower()
        )
        if not upn:
            return None

        display_name = str(
            item.get("displayName") or normalised_item.get("display name") or upn
        ).strip()
        storage_bytes = _parse_int(
            item.get("storageUsedInBytes")
            if "storageUsedInBytes" in item
            else normalised_item.get("storage used (byte)")
        )
        archive_bytes = _parse_int(
            item.get("archiveMailboxStorageUsedInBytes")
            if "archiveMailboxStorageUsedInBytes" in item
            else (
                _first_normalised_value(
                    "archive mailbox storage used (byte)",
                    "archive storage used (byte)",
                    "archive mailbox size (byte)",
                )
            )
        )
        is_deleted_raw = (
            str(
                item.get("isDeleted")
                if "isDeleted" in item
                else normalised_item.get("is deleted") or "false"
            )
            .strip()
            .lower()
        )
        # "Has Archive" (True/False) is a dedicated column in the Graph CSV
        # report that indicates whether an online archive is provisioned,
        # regardless of whether it currently holds any data.
        has_archive_raw = (
            str(
                item.get("hasArchive")
                if "hasArchive" in item
                else _first_normalised_value(
                    "has archive",
                    "has archive mailbox",
                )
                or "false"
            )
            .strip()
            .lower()
        )
        # "Archive Status" is an additional column Microsoft includes in the
        # getMailboxUsageDetail CSV.  Values include "Active", "Inactive", and
        # empty.  When present and "active", this confirms that an archive is
        # provisioned even when the "Has Archive" boolean column is absent or
        # returns False (which can occur for shared mailboxes or when the
        # archive is empty).
        archive_status_raw = (
            str(
                item.get("archiveStatus")
                if "archiveStatus" in item
                else _first_normalised_value(
                    "archive status",
                    "in-place archive status",
                )
                or ""
            )
            .strip()
            .lower()
        )
        has_archive = has_archive_raw in {"true", "1", "yes"} or archive_status_raw == "active"
        return {
            "userPrincipalName": upn,
            "displayName": display_name,
            "storageUsedInBytes": storage_bytes,
            "archiveMailboxStorageUsedInBytes": archive_bytes,
            "hasArchive": has_archive,
            "isDeleted": is_deleted_raw in {"true", "1", "yes"},
        }

    # Use D180 (the maximum supported period) rather than D7.  The
    # ``Archive Storage Used (Byte)`` column in the Microsoft Graph CSV
    # report is only populated for mailboxes whose *archive* had archiving
    # activity within the reporting window.  A 7-day window therefore
    # returns 0 for the vast majority of archives — which are not
    # actively receiving new items every week — even though the archive
    # contains gigabytes of older data.  D180 covers archives that had
    # activity in the past six months and produces accurate sizes for
    # virtually all real-world deployments.
    csv_report_url = (
        "https://graph.microsoft.com/v1.0/reports/" "getMailboxUsageDetail(period='D180')"
    )
    headers = {
        "Authorization": f"Bearer {access_token}",
        # Reports endpoints normally return a temporary CSV download URL via
        # redirect. Handle the redirect manually so we can log and parse
        # deterministically.
        "Accept": "text/csv",
    }
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30, follow_redirects=False) as client:
            response = await client.get(csv_report_url, headers=headers)
            if response.status_code not in (302, 303, 307, 308):
                log_error(
                    "Mailbox usage CSV export request failed",
                    url=csv_report_url,
                    status=response.status_code,
                    body=response.text,
                )
                raise M365Error(
                    f"Microsoft Graph request failed ({response.status_code})",
                    http_status=response.status_code,
                )

            download_url = str(response.headers.get("Location") or "").strip()
            if not download_url:
                raise M365Error("Mailbox usage CSV export missing download URL")

            csv_response = await client.get(download_url)
            if csv_response.status_code != 200:
                log_error(
                    "Mailbox usage CSV download failed",
                    status=csv_response.status_code,
                    body=csv_response.text,
                )
                raise M365Error(
                    f"Microsoft Graph request failed ({csv_response.status_code})",
                    http_status=csv_response.status_code,
                )
    except M365Error:
        raise
    except httpx.TimeoutException as exc:
        raise M365Error(
            f"Mailbox usage report request timed out ({type(exc).__name__})"
        ) from exc
    except httpx.NetworkError as exc:
        raise M365Error(
            f"Mailbox usage report network error ({type(exc).__name__})"
        ) from exc

    csv_text = csv_response.text
    # Graph report downloads can be UTF-16 encoded without an explicit
    # charset. httpx then decodes as UTF-8 and leaves NUL bytes in-place,
    # which causes DictReader to miss headers/rows. Re-decode from raw bytes
    # when that pattern is detected.
    if "\x00" in csv_text:
        for encoding in ("utf-16", "utf-16-le", "utf-16-be"):
            try:
                csv_text = csv_response.content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue

    parsed_rows: list[dict[str, Any]] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        filtered_row = {key: value for key, value in row.items() if key is not None}
        if not filtered_row:
            continue
        # Excel-style CSVs may include a dialect prefix row: "sep=,"
        if "sep=" in next(iter(filtered_row)).lower() and len(filtered_row) == 1:
            continue
        normalised_row = _normalise_report_item(filtered_row)
        if normalised_row is not None:
            parsed_rows.append(normalised_row)
    return parsed_rows


_DIRECT_MAILBOX_PERMISSION_SELF = "nt authority\\self"


def _normalise_direct_mailbox_permission_principal(user_value: str) -> tuple[str, str]:
    """Convert a mailboxPermission user value into display/upn fields."""
    candidate = str(user_value or "").strip()
    if not candidate:
        return "", ""

    match = re.search(
        r"([A-Z0-9._%+\-']+@[A-Z0-9.\-]+\.[A-Z]{2,})", candidate, re.IGNORECASE
    )
    if match:
        upn = match.group(1).lower()
        display_name = candidate.replace(match.group(1), "").strip(" <>()[]-	") or upn
        return display_name, upn

    lower_candidate = candidate.lower()
    return candidate, lower_candidate


def _coerce_exo_bool(value: Any) -> bool:
    """Coerce an Exchange Online REST API value to a Python bool.

    The InvokeCommand endpoint may serialize booleans as JSON booleans, as
    strings (``"True"``/``"False"``), or as nested objects
    (``{"value": true}``).  Plain ``bool(val)`` would treat the non-empty
    string ``"False"`` as truthy, so explicit handling is required.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        value = value.get("value", False)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _coerce_exo_string(value: Any) -> str:
    """Coerce an Exchange Online REST API value to a plain string.

    The InvokeCommand endpoint may serialize simple string properties as a
    plain JSON string or as a nested object (for example
    ``{"value": "..."}``, ``{"RawIdentity": "..."}``, or principal-like
    objects that expose ``UserPrincipalName``/``PrimarySmtpAddress``).
    """
    if isinstance(value, dict):
        value = (
            value.get("value")
            or value.get("RawIdentity")
            or value.get("UserPrincipalName")
            or value.get("userPrincipalName")
            or value.get("PrimarySmtpAddress")
            or value.get("primarySmtpAddress")
            or value.get("WindowsLiveID")
            or value.get("windowsLiveID")
            or value.get("Name")
            or value.get("name")
            or ""
        )
    return str(value or "").strip()


def _parse_exo_mailbox_permission_records(
    mailbox_email: str,
    records: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Parse Get-MailboxPermission response records into member dicts.

    Filters to FullAccess, non-deny, non-self entries and returns a list of
    ``{"member_display_name": ..., "member_upn": ...}`` dicts.
    """
    members: dict[str, dict[str, str]] = {}

    for record in records:
        access_rights_raw = record.get("AccessRights")
        if access_rights_raw is None:
            access_rights_raw = record.get("accessRights")
        if access_rights_raw is None:
            access_rights_raw = record.get("access_rights")
        # Handle nested object format: {"value": [...]} or {"@odata.type": ..., "value": [...]}
        if isinstance(access_rights_raw, dict):
            access_rights_raw = access_rights_raw.get("value") or []
        if isinstance(access_rights_raw, str):
            access_rights = [access_rights_raw]
        elif isinstance(access_rights_raw, list):
            access_rights = []
            for item in access_rights_raw:
                if isinstance(item, dict):
                    item = item.get("value", "")
                access_rights.append(str(item or "").strip())
        else:
            access_rights = []
        if not any(
            right.strip("{}").lower() == "fullaccess" for right in access_rights
        ):
            continue

        deny_raw = record.get("Deny") if record.get("Deny") is not None else record.get("deny")
        if _coerce_exo_bool(deny_raw):
            continue

        user_raw = record.get("User") or record.get("user") or ""
        user_value = _coerce_exo_string(user_raw)
        if not user_value or user_value.lower() == _DIRECT_MAILBOX_PERMISSION_SELF:
            continue

        display_name, member_upn = _normalise_direct_mailbox_permission_principal(
            user_value
        )
        if not member_upn:
            continue

        members[member_upn] = {
            "member_display_name": display_name or member_upn,
            "member_upn": member_upn,
        }

    return sorted(members.values(), key=lambda item: item["member_display_name"].lower())


# PowerShell script executed by _pwsh_get_mailbox_permission.  Parameters
# (token, organization, identity) are passed via stdin as JSON so that the
# access token never appears on the process command line.
#
# Warning, verbose and progress preferences are silenced so that module-loading
# chatter (e.g. PowerShellGet / NuGet resource strings) is not written to
# stderr or the system journal.
_PWSH_EXO_SCRIPT = """\
$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
$VerbosePreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$d = [System.Console]::In.ReadToEnd() | ConvertFrom-Json
Import-Module ExchangeOnlineManagement -ErrorAction Stop -WarningAction SilentlyContinue
$s = ConvertTo-SecureString -String $d.token -AsPlainText -Force
Connect-ExchangeOnline -AccessToken $s -Organization $d.organization -ShowBanner:$false -CommandName Get-MailboxPermission
try {
    $perms = Get-MailboxPermission -Identity $d.identity -ErrorAction Stop
    if ($perms) {
        $out = @($perms | ForEach-Object {
            [ordered]@{
                Identity     = $_.Identity.ToString()
                User         = $_.User.ToString()
                AccessRights = @($_.AccessRights)
                Deny         = [bool]$_.Deny
                IsInherited  = [bool]$_.IsInherited
            }
        })
        ConvertTo-Json -InputObject $out -Compress -Depth 3
    }
} finally {
    Disconnect-ExchangeOnline -Confirm:$false 2>$null
}
"""

# Lazily-created path to a temporary ``powershell.config.json`` file that
# disables ScriptBlock Logging.  Without this, ``Import-Module
# ExchangeOnlineManagement`` causes PowerShell to write thousands of lines
# of ScriptBlock compilation detail to the system journal at *Warning*
# level – the noise reported in the "Errors when loading mailbox
# permissions" issue.
_pwsh_settings_path: str | None = None


def _get_pwsh_settings_path() -> str:
    """Return (creating if needed) a ``powershell.config.json`` temp file.

    The file sets ``LogLevel`` to ``Error`` and disables ScriptBlock and
    Module Logging so that the pwsh subprocess does not flood the system
    journal with module-compilation detail warnings.

    Only one file is created per application lifetime and is cached in the
    module-level ``_pwsh_settings_path`` variable.
    """
    global _pwsh_settings_path  # noqa: PLW0603
    if _pwsh_settings_path and os.path.isfile(_pwsh_settings_path):
        return _pwsh_settings_path

    settings = {
        "LogLevel": "Error",
        "ScriptBlockLogging": {
            "EnableScriptBlockLogging": False,
            "EnableScriptBlockInvocationLogging": False,
        },
        "ModuleLogging": {
            "EnableModuleLogging": False,
        },
    }
    fd, path = tempfile.mkstemp(suffix=".json", prefix="myportal-pwsh-")
    with os.fdopen(fd, "w") as fh:
        json.dump(settings, fh)
    _pwsh_settings_path = path
    return path


async def _pwsh_get_mailbox_permission(
    exo_token: str,
    tenant_id: str,
    mailbox_email: str,
) -> list[dict[str, Any]] | None:
    """Run ``Get-MailboxPermission`` via a PowerShell subprocess fallback.

    Launches ``pwsh`` (PowerShell Core) with the ``ExchangeOnlineManagement``
    module, connects using the supplied app-only access token, and executes
    ``Get-MailboxPermission -Identity <mailbox_email>``.

    Parameters are passed securely via *stdin* as JSON so that the access token
    never appears on the command line.

    Returns the permission records as a list of dicts compatible with
    :func:`_parse_exo_mailbox_permission_records`, ``None`` when PowerShell is
    not installed, or an empty list when the module is missing or the cmdlet
    fails.
    """
    pwsh_path = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh_path:
        log_info(
            "PowerShell (pwsh) not found – skipping Get-MailboxPermission fallback"
        )
        return None

    stdin_payload = json.dumps({
        "token": exo_token,
        "organization": tenant_id,
        "identity": mailbox_email,
    })

    settings_file = _get_pwsh_settings_path()

    try:
        process = await asyncio.create_subprocess_exec(
            pwsh_path, "-NoProfile", "-NonInteractive",
            "-SettingsFile", settings_file,
            "-Command", _PWSH_EXO_SCRIPT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            process.communicate(input=stdin_payload.encode()),
            timeout=120,
        )
    except asyncio.TimeoutError:
        log_warning(
            "PowerShell Get-MailboxPermission timed out",
            mailbox_email=mailbox_email,
        )
        return []
    except OSError as exc:
        log_warning(
            "PowerShell Get-MailboxPermission subprocess failed to start",
            mailbox_email=mailbox_email,
            error=str(exc),
        )
        return []

    if process.returncode != 0:
        stderr_text = (stderr.decode(errors="replace").strip()[:500]) if stderr else ""
        log_warning(
            "PowerShell Get-MailboxPermission exited with error",
            mailbox_email=mailbox_email,
            exit_code=process.returncode,
            stderr=stderr_text,
        )
        return []

    stdout_text = (stdout.decode(errors="replace").strip()) if stdout else ""
    if not stdout_text:
        return []

    try:
        data = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        log_warning(
            "PowerShell Get-MailboxPermission JSON parse failed",
            mailbox_email=mailbox_email,
            error=str(exc),
        )
        return []

    # PowerShell ConvertTo-Json returns a single object for single results
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []

    log_info(
        "PowerShell Get-MailboxPermission returned records",
        mailbox_email=mailbox_email,
        record_count=len(data),
    )
    return data


async def _exo_get_mailbox_permission(
    exo_token: str,
    tenant_id: str,
    mailbox_email: str,
) -> list[dict[str, Any]]:
    """Call Get-MailboxPermission for a single mailbox via Exchange Online REST API.

    Uses the Exchange Online PowerShell REST ``InvokeCommand`` endpoint to run
    ``Get-MailboxPermission -Identity <mailbox_email>``.  If the REST API
    returns 403, a PowerShell subprocess fallback is attempted via
    :func:`_pwsh_get_mailbox_permission` before raising.

    Returns the raw ``value`` list from the response, or an empty list on
    failure.
    """
    url = (
        f"https://outlook.office365.com/adminapi/beta/"
        f"{quote(tenant_id, safe='')}/InvokeCommand"
    )
    payload = {
        "CmdletInput": {
            "CmdletName": "Get-MailboxPermission",
            "Parameters": {"Identity": mailbox_email},
        }
    }
    headers = {
        "Authorization": f"Bearer {exo_token}",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json; charset=utf-8",
    }
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.post(url, headers=headers, json=payload)
    except httpx.DecodingError as exc:
        log_warning(
            "Exchange Online Get-MailboxPermission request decode failed",
            mailbox_email=mailbox_email,
            error=str(exc),
        )
        return []
    if response.status_code != 200:
        if response.status_code == 403:
            # REST API returned 403 – try PowerShell subprocess fallback.
            log_warning(
                "Exchange Online REST API returned 403 for Get-MailboxPermission "
                "– attempting PowerShell subprocess fallback",
                mailbox_email=mailbox_email,
            )
            pwsh_records = await _pwsh_get_mailbox_permission(
                exo_token, tenant_id, mailbox_email
            )
            # pwsh_records is None when PowerShell is not installed –
            # degrade gracefully instead of raising an error.
            if pwsh_records is None:
                return []
            if pwsh_records:
                return pwsh_records
            raise M365Error(
                f"Exchange Online Get-MailboxPermission returned 403 for "
                f"{mailbox_email}. Ensure the app has the Exchange.ManageAsApp "
                f"permission and an Exchange RBAC role (e.g. Exchange Administrator).",
                http_status=403,
            )
        try:
            body = response.text[:500] if response.text else ""
        except httpx.DecodingError:
            body = "(decompression failed)"
        log_warning(
            "Exchange Online Get-MailboxPermission failed",
            mailbox_email=mailbox_email,
            status=response.status_code,
            body=body,
        )
        return []
    try:
        data = response.json()
    except (ValueError, httpx.DecodingError) as exc:
        log_warning(
            "Exchange Online Get-MailboxPermission response parse failed",
            mailbox_email=mailbox_email,
            error=str(exc),
        )
        return []
    records = data.get("value") or []
    if records:
        log_info(
            "Exchange Online Get-MailboxPermission returned records",
            mailbox_email=mailbox_email,
            record_count=len(records),
        )
    return records


def _parse_exo_total_item_size(value: Any) -> int | None:
    """Parse an Exchange Online ``ByteQuantifiedSize`` value into bytes.

    The Exchange Online ``InvokeCommand`` REST API can serialize the
    ``TotalItemSize`` property in several shapes:

    * A display string such as ``"1.5 GB (1,610,612,736 bytes)"`` – the value
      inside the parentheses is the authoritative byte count.
    * A nested object exposing ``Value``/``value``/``ToBytes`` keys, sometimes
      with a further nested ``Value`` integer.
    * A plain numeric string or integer representing bytes directly.

    Returns ``None`` when the value cannot be interpreted (including ``None``
    / empty inputs).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        # ``bool`` is a subclass of ``int``; treat it as not-a-size to avoid
        # accidentally returning 0/1.
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        try:
            return int(value) if value >= 0 else None
        except (OverflowError, ValueError):
            return None
    if isinstance(value, dict):
        for key in (
            "Value",
            "value",
            "ToBytes",
            "toBytes",
            "TotalBytes",
            "totalBytes",
        ):
            if key in value:
                parsed = _parse_exo_total_item_size(value.get(key))
                if parsed is not None:
                    return parsed
        return None
    candidate = str(value or "").strip()
    if not candidate:
        return None
    # "1.5 GB (1,610,612,736 bytes)" – pull the bytes out of the parens.
    match = re.search(r"\(([\d,\s]+)\s*bytes?\)", candidate, re.IGNORECASE)
    if match:
        digits = match.group(1).replace(",", "").replace(" ", "")
        if digits.isdigit():
            return int(digits)
    # Plain integer string ("1610612736") or float string.
    cleaned = candidate.replace(",", "").replace(" ", "")
    try:
        return int(float(cleaned))
    except (TypeError, ValueError):
        return None


# Exchange Online error codes / phrases returned by ``Get-MailboxStatistics
# -Archive`` when the target mailbox does not have an in-place archive
# provisioned.  These are treated as "no archive" rather than hard failures.
_EXO_NO_ARCHIVE_PHRASES = (
    "no archive",
    "archive does not exist",
    "isn't enabled for archive",
    "is not enabled for archive",
    "archive is not enabled",
    "archive mailbox isn't enabled",
)


def _exo_response_indicates_no_archive(body: str) -> bool:
    """Return True when an EXO error response indicates the mailbox has no archive."""
    lowered = (body or "").lower()
    return any(phrase in lowered for phrase in _EXO_NO_ARCHIVE_PHRASES)


async def _exo_get_archive_mailbox_size(
    exo_token: str,
    tenant_id: str,
    mailbox_email: str,
) -> int | None:
    """Return the archive mailbox size in bytes for ``mailbox_email``.

    Uses the Exchange Online ``InvokeCommand`` REST API to run
    ``Get-MailboxStatistics -Identity <mailbox_email> -Archive``.  Microsoft
    Graph's ``getMailboxUsageDetail`` report does not expose the archive
    mailbox size, so this is the only reliable way to retrieve it.

    Returns the archive size in bytes when available, ``None`` when the
    mailbox has no archive provisioned, and re-raises :class:`M365Error`
    (with ``http_status`` preserved) for genuine API/permission failures so
    callers can stop the loop early on systemic errors (e.g. 403).
    """
    url = (
        f"https://outlook.office365.com/adminapi/beta/"
        f"{quote(tenant_id, safe='')}/InvokeCommand"
    )
    payload = {
        "CmdletInput": {
            "CmdletName": "Get-MailboxStatistics",
            "Parameters": {"Identity": mailbox_email, "Archive": True},
        }
    }
    headers = {
        "Authorization": f"Bearer {exo_token}",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json; charset=utf-8",
    }
    try:
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.post(url, headers=headers, json=payload)
    except httpx.DecodingError as exc:
        log_warning(
            "Exchange Online Get-MailboxStatistics request decode failed",
            mailbox_email=mailbox_email,
            error=str(exc),
        )
        return None
    if response.status_code != 200:
        try:
            body = response.text[:500] if response.text else ""
        except httpx.DecodingError:
            body = "(decompression failed)"
        if _exo_response_indicates_no_archive(body):
            return None
        if response.status_code == 403:
            raise M365Error(
                f"Exchange Online Get-MailboxStatistics returned 403 for "
                f"{mailbox_email}. Ensure the app has the Exchange.ManageAsApp "
                f"permission and an Exchange RBAC role (e.g. Exchange Administrator).",
                http_status=403,
            )
        log_warning(
            "Exchange Online Get-MailboxStatistics failed",
            mailbox_email=mailbox_email,
            status=response.status_code,
            body=body,
        )
        return None
    try:
        data = response.json()
    except (ValueError, httpx.DecodingError) as exc:
        log_warning(
            "Exchange Online Get-MailboxStatistics response parse failed",
            mailbox_email=mailbox_email,
            error=str(exc),
        )
        return None
    records = data.get("value") or []
    if not records:
        return None
    record = records[0] if isinstance(records[0], dict) else {}
    for key in ("TotalItemSize", "totalItemSize"):
        if key in record:
            parsed = _parse_exo_total_item_size(record.get(key))
            if parsed is not None:
                return parsed
            break
    return None


async def _fetch_exo_archive_mailbox_sizes(
    company_id: int,
    mailbox_emails: set[str],
) -> dict[str, int]:
    """Fetch archive mailbox sizes for ``mailbox_emails`` via Exchange Online.

    Microsoft Graph's mailbox usage report does not expose the size of
    in-place archive mailboxes, so this helper falls back to the Exchange
    Online ``Get-MailboxStatistics -Archive`` cmdlet.  Returns a dict mapping
    lower-cased mailbox emails to archive size in bytes (only mailboxes that
    have an archive are included).

    The function is best-effort: when the Exchange Online token cannot be
    acquired (e.g. ``Exchange.ManageAsApp`` not granted) it returns an empty
    dict so the caller falls back to the (zero) values from the Graph report.
    A 403 from any individual lookup short-circuits the remaining mailboxes
    because the same permission failure will repeat for every entry.
    """
    if not mailbox_emails:
        return {}

    try:
        exo_token, effective_tenant_id = await _acquire_exo_access_token(company_id)
    except M365Error:
        return {}

    sizes_by_mailbox: dict[str, int] = {}
    for mailbox_email in mailbox_emails:
        normalised = str(mailbox_email or "").strip().lower()
        if not normalised:
            continue
        try:
            size_bytes = await _exo_get_archive_mailbox_size(
                exo_token, effective_tenant_id, normalised
            )
        except M365Error as exc:
            if exc.http_status == 403:
                log_warning(
                    "Exchange Online Get-MailboxStatistics returned 403 – "
                    "skipping archive size lookups for remaining mailboxes. "
                    "Ensure the app has the Exchange.ManageAsApp permission "
                    "and an Exchange RBAC role.",
                    mailbox_email=normalised,
                )
                break
            raise
        if size_bytes is not None:
            sizes_by_mailbox[normalised] = size_bytes

    return sizes_by_mailbox


class _PermissionSnapshot(dict[str, list[dict[str, str]]]):
    """Permission rows plus whether every requested mailbox was read."""

    def __init__(self, *args: Any, complete: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.complete = complete


async def _fetch_exo_mailbox_permissions(
    company_id: int,
    mailbox_emails: set[str],
) -> dict[str, list[dict[str, str]]]:
    """Fetch FullAccess mailbox permissions via Exchange Online Get-MailboxPermission.

    Acquires an Exchange Online app-only token and calls
    ``Get-MailboxPermission`` for each mailbox via the Exchange Online
    PowerShell REST API.  This is the reliable method for retrieving direct
    FullAccess assignments, as Microsoft Graph does not expose this data.

    Returns a dict mapping lowercase mailbox emails to lists of member dicts
    (``member_display_name``, ``member_upn``).  The function is best-effort:
    if the Exchange Online token cannot be acquired or individual mailbox
    queries fail, those mailboxes are silently skipped.
    """
    if not mailbox_emails:
        return _PermissionSnapshot(complete=True)

    try:
        exo_token, effective_tenant_id = await _acquire_exo_access_token(company_id)
    except M365Error:
        return _PermissionSnapshot(complete=False)

    members_by_mailbox: dict[str, list[dict[str, str]]] = {}
    complete = True
    for mailbox_email in mailbox_emails:
        normalised = str(mailbox_email or "").strip().lower()
        if not normalised:
            continue
        try:
            records = await _exo_get_mailbox_permission(
                exo_token, effective_tenant_id, normalised
            )
        except M365Error as exc:
            if exc.http_status == 403:
                log_warning(
                    "Exchange Online Get-MailboxPermission returned 403 – "
                    "skipping remaining mailboxes. Ensure the app has the "
                    "Exchange.ManageAsApp permission and an Exchange RBAC role.",
                    mailbox_email=normalised,
                )
                complete = False
                break
            raise
        parsed = _parse_exo_mailbox_permission_records(normalised, records)
        if parsed:
            members_by_mailbox[normalised] = parsed

    return _PermissionSnapshot(members_by_mailbox, complete=complete)


async def _fetch_exo_recipient_types(company_id: int) -> dict[str, str]:
    """Return the authoritative Exchange recipient type for every mailbox.

    Usage reports are intentionally not used for classification: they are
    delayed telemetry and do not distinguish shared, room, and equipment
    mailboxes reliably.
    """
    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    data = await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Get-Mailbox",
        {"ResultSize": "Unlimited"},
    )
    rows = data.get("value") or []
    if isinstance(rows, dict):
        rows = [rows]
    result: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        address = _coerce_exo_string(
            row.get("UserPrincipalName") or row.get("PrimarySmtpAddress")
        ).lower()
        recipient_type = _coerce_exo_string(row.get("RecipientTypeDetails"))
        if address and recipient_type:
            result[address] = recipient_type
    return result


async def sync_mailboxes(company_id: int) -> int:
    """Sync mailbox data for all users and shared mailboxes in the tenant.

    Uses the Microsoft Graph Reports API (``getMailboxUsageDetail``) to fetch
    primary and archive mailbox sizes for every mailbox in the tenant.  Enabled
    user accounts (from ``get_all_users``) are classified as ``UserMailbox``
    entries; all other active mailboxes in the report are classified as
    ``SharedMailbox`` entries (which typically covers shared mailboxes, room
    mailboxes and equipment mailboxes).

    For each user mailbox, inbox message rules are queried to count forwarding
    rules set up by the owner.  This requires the ``MailboxSettings.Read``
    application permission.  Forwarding rule counts default to 0 for shared
    mailboxes (and for user mailboxes where the rules endpoint is unavailable).

    For each enabled user, their mail-enabled M365 group memberships are fetched
    and stored in ``m365_mailbox_members`` (keyed by the group's primary SMTP
    address).  This builds a reverse index – for each group-backed mailbox, who
    are its members – so that ``get_mailbox_permissions()`` can report who can
    access a given mailbox without a live Graph round-trip.  Run a mailbox sync
    to refresh the data.

    Direct FullAccess mailbox permissions (assigned outside of group membership)
    are fetched via the Exchange Online PowerShell REST API using
    ``Get-MailboxPermission``.  This requires the ``Exchange.ManageAsApp``
    application permission and an appropriate Exchange RBAC role (e.g. Exchange
    Administrator) assigned to the provisioned service principal.  If Exchange
    Online access is unavailable, group-membership-based permissions are still
    synced.

    Requires the ``Reports.Read.All`` and ``MailboxSettings.Read`` application
    permissions granted to the provisioned enterprise app.  Re-provision the
    enterprise app to pick up these permissions if they were added after initial
    provisioning.

    :returns: The total number of mailboxes synced.
    """
    access_token = await acquire_access_token(company_id, force_client_credentials=True)

    try:
        report_items = await _fetch_mailbox_usage_report(access_token)
    except M365Error as exc:
        if exc.http_status == 401:
            # A cached app-only token can be revoked before its recorded expiry
            # (or may have been written incorrectly by an older deployment).
            # Evict it by forcing a client-credentials exchange and retry the
            # idempotent report request once.  Do not enter permission repair:
            # invalid authentication is distinct from a missing Graph role.
            access_token = await acquire_access_token(
                company_id,
                force_client_credentials=True,
                force_refresh=True,
            )
            report_items = await _fetch_mailbox_usage_report(access_token)
        elif exc.http_status != 403:
            raise
        else:
            # Attempt to self-heal using the same pattern as sync_company_licenses.
            delegated_token = await acquire_delegated_token(company_id)
            if delegated_token:
                await try_grant_missing_permissions(company_id, access_token=delegated_token)
                access_token = await acquire_access_token(
                    company_id,
                    force_client_credentials=True,
                    force_refresh=True,
                )
                try:
                    report_items = await _fetch_mailbox_usage_report(access_token)
                except M365Error as retry_exc:
                    if retry_exc.http_status == 403:
                        raise M365Error(
                            "Mailbox sync failed (403 Forbidden). Permissions have been "
                            "re-applied but may not yet be effective due to Azure AD propagation "
                            "delay. Please wait a few minutes and try again.",
                            http_status=403,
                        ) from retry_exc
                    raise
            else:
                raise M365Error(
                    "Mailbox sync failed (403 Forbidden). The enterprise app does not have the "
                    "required permissions (e.g. Reports.Read.All). To fix this: on the M365 "
                    "settings page, click 'Authorise portal access' to complete setup and grant "
                    "the required permissions.",
                    http_status=403,
                ) from exc

    def _looks_obfuscated_identifier(value: str) -> bool:
        """Return True for report identifiers that look privacy-obfuscated.

        Microsoft 365 usage reports can conceal mailbox/user identifiers using
        deterministic hashes when the tenant privacy option "Display concealed
        user, group, and site names in all reports" is enabled.  Those values
        are typically long hex strings without an ``@`` sign and cannot be
        reliably mapped back to real mailbox addresses.
        """
        candidate = str(value or "").strip().lower()
        if not candidate or "@" in candidate:
            return False
        if len(candidate) < 24:
            return False
        return bool(re.fullmatch(r"[0-9a-f]+", candidate))

    # Build a lookup: lower-case UPN -> report entry (skip deleted mailboxes).
    report_by_identifier: dict[str, dict[str, Any]] = {}
    report_primary_upns: set[str] = set()
    report_obfuscated_identifiers = 0
    for item in report_items:
        upn = (item.get("userPrincipalName") or "").lower().strip()
        if upn and not item.get("isDeleted"):
            report_by_identifier[upn] = item
            report_primary_upns.add(upn)
            if _looks_obfuscated_identifier(upn):
                report_obfuscated_identifiers += 1

    if report_primary_upns and report_obfuscated_identifiers >= max(
        1, int(len(report_primary_upns) * 0.8)
    ):
        raise M365Error(
            "Mailbox sync failed because Microsoft 365 reports are concealing mailbox identifiers. "
            "Disable the Microsoft 365 admin center privacy option 'Display concealed user, group, and "
            "site names in all reports', then run mailbox sync again."
        )

    def _user_identifiers(user: dict[str, Any]) -> list[str]:
        identifiers: list[str] = []
        for raw in (user.get("userPrincipalName"), user.get("mail")):
            value = str(raw or "").strip().lower()
            if value and value not in identifiers:
                identifiers.append(value)
        return identifiers

    # Account state is not a mailbox type.  Disabled ordinary users remain user
    # mailboxes, while Exchange recipient details identify shared/resource types.
    users = await get_all_users(company_id)
    users_with_identifiers = [
        (u, _user_identifiers(u)) for u in users
    ]
    users_with_identifiers = [
        (user, identifiers)
        for user, identifiers in users_with_identifiers
        if identifiers
    ]

    rows_to_upsert: list[dict[str, Any]] = []
    matched_report_upns: set[str] = set()
    # Record the time before any member upserts so we can purge rows that
    # were not touched in this sync run using a simple timestamp comparison
    # (avoids building a large NOT IN clause for big tenants).
    # Truncate microseconds so the value stored in MySQL's DATETIME column
    # (which has only second precision) matches the value used in the stale
    # cleanup comparison.  Without this, MySQL may round the inserted value
    # down while comparing against the full-precision Python datetime,
    # causing freshly inserted rows to be deleted.
    member_sync_start = datetime.utcnow().replace(microsecond=0)

    # In-memory cache of group_email → list of (member_upn, member_display_name)
    # built alongside the user-centric sync so that we can cross-reference
    # shared mailbox UPNs with group members without extra API calls.
    group_member_cache: dict[str, list[tuple[str, str]]] = {}

    # Track whether the messageRules endpoint returned 403, which means the
    # MailboxSettings.Read permission is missing.  Once detected on the first
    # user, skip forwarding-rule checks for all remaining users to avoid
    # repeating N failing API calls (they would all fail identically).
    rules_permission_denied = False

    recipient_types: dict[str, str] = {}
    recipient_inventory_complete = False
    try:
        recipient_types = await _fetch_exo_recipient_types(company_id)
        recipient_inventory_complete = True
    except Exception as exc:
        log_info(
            "Preserving mailbox classification; Exchange recipient inventory unavailable",
            company_id=company_id,
            error=str(exc),
        )

    # --- User mailboxes ---
    for user, identifiers in users_with_identifiers:
        preferred_upn = identifiers[0]
        report_entry = next(
            (
                report_by_identifier.get(key)
                for key in identifiers
                if key in report_by_identifier
            ),
            {},
        )
        report_upn = str(report_entry.get("userPrincipalName") or "").strip().lower()
        if report_upn:
            matched_report_upns.add(report_upn)
        storage_bytes = (
            int(report_entry.get("storageUsedInBytes") or 0) if report_entry else None
        )
        archive_raw = report_entry.get("archiveMailboxStorageUsedInBytes")
        archive_bytes = int(archive_raw) if archive_raw else 0
        # Use the dedicated "Has Archive" flag from the report when present;
        # fall back to inferring from bytes > 0 so that non-zero archive
        # storage is always captured even if the column is absent.
        has_archive = bool(report_entry.get("hasArchive")) or archive_bytes > 0
        display_name = (
            user.get("displayName") or report_entry.get("displayName") or preferred_upn
        )

        fw_count: int | None = None
        if not rules_permission_denied:
            try:
                fw_count = await _count_forwarding_rules(access_token, user["id"])
            except M365Error as exc:
                if exc.http_status == 403:
                    rules_permission_denied = True
                    log_warning(
                        "Skipping forwarding-rule checks for all mailboxes – "
                        "the enterprise app is missing the MailboxSettings.Read "
                        "permission. Re-provision the enterprise app to grant "
                        "the required permissions.",
                    )
                else:
                    raise

        # Sync which mailbox groups this user has access to via group membership.
        # For each mail-enabled group the user belongs to, record a member row
        # so that get_mailbox_permissions() can show who can access a mailbox
        # without a live Graph round-trip.
        user_groups = await _get_user_mail_enabled_groups(access_token, user["id"])
        for group in user_groups:
            group_email = (group.get("mail") or "").strip().lower()
            if group_email:
                await m365_repo.upsert_mailbox_member(
                    company_id=company_id,
                    mailbox_email=group_email,
                    member_upn=preferred_upn,
                    member_display_name=user.get("displayName") or preferred_upn,
                    synced_at=member_sync_start,
                )
                group_member_cache.setdefault(group_email, []).append(
                    (preferred_upn, user.get("displayName") or preferred_upn)
                )

        rows_to_upsert.append(
            {
                "user_principal_name": preferred_upn,
                "display_name": display_name,
                "mailbox_type": recipient_types.get(preferred_upn, "UserMailbox"),
                "storage_used_bytes": storage_bytes,
                "archive_storage_used_bytes": (
                    archive_bytes if archive_raw is not None else None
                ),
                "has_archive": (
                    has_archive
                    if "hasArchive" in report_entry or archive_raw is not None
                    else None
                ),
                "forwarding_rule_count": fw_count,
            }
        )

    # --- Shared / non-user mailboxes ---
    for upn_lower in report_primary_upns:
        if upn_lower in matched_report_upns:
            continue  # already handled above
        entry = report_by_identifier.get(upn_lower, {})
        storage_bytes = int(entry.get("storageUsedInBytes") or 0)
        archive_raw = entry.get("archiveMailboxStorageUsedInBytes")
        archive_bytes = int(archive_raw) if archive_raw else 0
        has_archive = bool(entry.get("hasArchive")) or archive_bytes > 0
        display_name = entry.get("displayName") or upn_lower

        rows_to_upsert.append(
            {
                "user_principal_name": upn_lower,
                "display_name": display_name,
                "mailbox_type": recipient_types.get(upn_lower, "SharedMailbox"),
                "storage_used_bytes": storage_bytes,
                "archive_storage_used_bytes": (
                    archive_bytes if archive_raw is not None else None
                ),
                "has_archive": (
                    has_archive if "hasArchive" in entry or archive_raw is not None else None
                ),
                "forwarding_rule_count": None,
            }
        )

    # --- Cross-reference shared mailbox UPNs with group member cache ---
    # Group membership rows were stored above keyed by the group's primary SMTP
    # address (group_email).  When a shared mailbox UPN differs from the group
    # email (e.g. an onmicrosoft.com UPN vs. a custom-domain group address),
    # get_mailbox_permissions() needs to find those rows via proxy-address
    # resolution – which requires a live Graph API call that can fail.
    #
    # To make the data available under the shared mailbox UPN without depending
    # on a live call at query time, resolve each shared mailbox's email aliases
    # now and copy matching group-member entries to the mailbox UPN.
    if group_member_cache:
        for row in rows_to_upsert:
            if row["mailbox_type"] not in {"SharedMailbox", "RoomMailbox", "EquipmentMailbox"}:
                continue
            mb_upn = row["user_principal_name"]
            if mb_upn in group_member_cache:
                # Already stored under the correct key – nothing to do.
                continue

            # Resolve the shared mailbox's email aliases.
            try:
                mb_user = await _graph_get(
                    access_token,
                    (
                        f"https://graph.microsoft.com/v1.0/users/"
                        f"{quote(mb_upn, safe='')}"
                        "?$select=mail,proxyAddresses"
                    ),
                )
            except M365Error:
                mb_user = {}

            aliases: set[str] = set()
            mb_mail = (mb_user.get("mail") or "").strip().lower()
            if mb_mail and mb_mail != mb_upn:
                aliases.add(mb_mail)
            for proxy in mb_user.get("proxyAddresses") or []:
                proxy_str = str(proxy or "")
                if proxy_str.lower().startswith("smtp:"):
                    alias = proxy_str[5:].strip().lower()
                    if alias and alias != mb_upn:
                        aliases.add(alias)

            for alias in aliases:
                cached_members = group_member_cache.get(alias)
                if not cached_members:
                    continue
                for member_upn, member_display in cached_members:
                    await m365_repo.upsert_mailbox_member(
                        company_id=company_id,
                        mailbox_email=mb_upn,
                        member_upn=member_upn,
                        member_display_name=member_display,
                        synced_at=member_sync_start,
                    )

    mailbox_emails = {
        str(row["user_principal_name"] or "").strip().lower()
        for row in rows_to_upsert
        if str(row["user_principal_name"] or "").strip()
    }
    direct_members_by_mailbox: dict[str, list[dict[str, str]]] = {}
    permission_inventory_complete = False
    if mailbox_emails:
        try:
            direct_members_by_mailbox = await _fetch_exo_mailbox_permissions(
                company_id, mailbox_emails
            )
            permission_inventory_complete = bool(
                getattr(direct_members_by_mailbox, "complete", False)
            )
        except Exception as exc:
            log_info(
                "Skipping direct mailbox permission sync; "
                "Exchange Online PowerShell unavailable",
                company_id=company_id,
                error=str(exc),
            )

    for mailbox_email, members in direct_members_by_mailbox.items():
        for member in members:
            await m365_repo.upsert_mailbox_member(
                company_id=company_id,
                mailbox_email=mailbox_email,
                member_upn=member["member_upn"],
                member_display_name=member["member_display_name"],
                synced_at=member_sync_start,
            )

    # Microsoft Graph's getMailboxUsageDetail report does not include the
    # archive mailbox size, so the values copied from the report above are
    # always 0.  Query Exchange Online's Get-MailboxStatistics -Archive
    # cmdlet for the real size and overlay it onto the rows.  This is
    # best-effort: when Exchange Online is unavailable, the report-derived
    # values (and hasArchive flag) are kept as a fallback.
    archive_sizes_by_mailbox: dict[str, int] = {}
    if mailbox_emails:
        try:
            archive_sizes_by_mailbox = await _fetch_exo_archive_mailbox_sizes(
                company_id, mailbox_emails
            )
        except Exception as exc:
            log_info(
                "Skipping archive mailbox size sync; "
                "Exchange Online PowerShell unavailable",
                company_id=company_id,
                error=str(exc),
            )

    if archive_sizes_by_mailbox:
        for row in rows_to_upsert:
            mb_key = str(row.get("user_principal_name") or "").strip().lower()
            if not mb_key or mb_key not in archive_sizes_by_mailbox:
                continue
            size_bytes = archive_sizes_by_mailbox[mb_key]
            row["archive_storage_used_bytes"] = size_bytes
            row["has_archive"] = True

    # Upsert all rows into the database.
    for row in rows_to_upsert:
        await m365_repo.upsert_mailbox(company_id=company_id, **row)

    # Remove stale entries (mailboxes that no longer exist in the tenant).
    current_upns = [r["user_principal_name"] for r in rows_to_upsert]
    # Absence is authoritative only when Exchange supplied a complete mailbox
    # inventory.  Empty/delayed Graph reports must never purge real mailboxes.
    if recipient_inventory_complete:
        await m365_repo.delete_stale_mailboxes(company_id, current_upns)

    # Purge mailbox-member rows that were not touched in this sync run.
    # Rows written above have synced_at == member_sync_start; older rows belong
    # to previous syncs and should be removed.
    if permission_inventory_complete:
        await m365_repo.delete_stale_mailbox_members(company_id, member_sync_start)

    # Completeness is persisted independently for each authority.  A failed
    # attempt updates freshness/staleness without destroying last_success_at.
    category_states = {
        "usage_report": True,
        "recipient_inventory": recipient_inventory_complete,
        "direct_permissions": permission_inventory_complete,
        "archive_metrics": bool(mailbox_emails) and mailbox_emails.issubset(
            archive_sizes_by_mailbox
        ),
        "forwarding_rules": not rules_permission_denied,
    }
    for category, complete in category_states.items():
        try:
            await m365_repo.set_mailbox_sync_state(
                company_id,
                category,
                complete=complete,
                attempted_at=member_sync_start,
            )
        except Exception as exc:
            # State metadata is additive during rollout and must not make an
            # otherwise safe mailbox sync destructive or unavailable.
            log_warning(
                "Unable to record mailbox source completeness",
                company_id=company_id,
                category=category,
                error=str(exc),
            )

    synced_staff_custom_fields = await sync_staff_custom_fields_from_m365_mailboxes(
        company_id
    )

    log_info(
        "M365 mailbox sync complete",
        company_id=company_id,
        total=len(rows_to_upsert),
        staff_custom_fields_synced=synced_staff_custom_fields,
        user_mailboxes=sum(
            1 for r in rows_to_upsert if r["mailbox_type"] == "UserMailbox"
        ),
        shared_mailboxes=sum(
            1 for r in rows_to_upsert if r["mailbox_type"] == "SharedMailbox"
        ),
    )
    return len(rows_to_upsert)


async def check_report_privacy(company_id: int) -> bool:
    """Check whether Microsoft 365 reports are concealing mailbox identifiers.

    Fetches the mailbox usage detail report and inspects the ``userPrincipalName``
    fields.  When the tenant-level privacy setting *Display concealed user, group,
    and site names in all reports* is enabled, Microsoft replaces real UPNs with
    deterministic hex hashes so they cannot be mapped back to real accounts.

    :returns: ``True`` if the report identifiers appear to be concealed, ``False``
        if they look like normal UPN / e-mail addresses.
    :raises M365Error: If the Graph API call fails (e.g. missing credentials or
        a 403 permission error).
    """
    access_token = await acquire_access_token(company_id, force_client_credentials=True)
    report_items = await _fetch_mailbox_usage_report(access_token)

    def _looks_obfuscated(value: str) -> bool:
        candidate = str(value or "").strip().lower()
        if not candidate or "@" in candidate:
            return False
        if len(candidate) < 24:
            return False
        return bool(re.fullmatch(r"[0-9a-f]+", candidate))

    primary_upns: set[str] = set()
    obfuscated_count = 0
    for item in report_items:
        upn = (item.get("userPrincipalName") or "").lower().strip()
        if upn and not item.get("isDeleted"):
            primary_upns.add(upn)
            if _looks_obfuscated(upn):
                obfuscated_count += 1

    if not primary_upns:
        return False
    return obfuscated_count >= max(1, int(len(primary_upns) * 0.8))


def _normalise_m365_upn(value: Any) -> str:
    return str(value or "").strip().lower()


def _m365_mapping_identifiers(value: Any) -> set[str]:
    """Return configured M365 mailbox/group identifiers for a custom-field map.

    Values may contain ``|`` separated alternatives so admins can keep the
    MyPortal field/option label user-friendly while matching a different M365
    display name or address, e.g. ``Netsuite|Netsuite Users``.
    """
    return {
        identifier
        for part in str(value or "").split("|")
        if (identifier := _normalise_m365_upn(part))
    }


def _m365_mapping_matches(value: Any, accessible_identifiers: set[str]) -> bool:
    identifiers = _m365_mapping_identifiers(value)
    return bool(identifiers and identifiers.intersection(accessible_identifiers))


def _yes_no_select_value(options: list[dict[str, Any]], is_member: bool) -> str | None:
    wanted = "yes" if is_member else "no"
    for option in options:
        value = str(option.get("value") or "").strip()
        label = str(option.get("label") or "").strip()
        if value.lower() == wanted or label.lower() == wanted:
            return value
    return wanted


async def sync_staff_custom_fields_from_m365_mailboxes(company_id: int) -> int:
    """Update M365-mapped staff custom fields from synced mailbox memberships.

    This is intentionally one-way from Microsoft 365 into MyPortal. Manual staff
    edits still follow the normal change-request/ticket flow and are never
    pushed back to M365 by this sync.
    """
    definitions = await staff_custom_fields_repo.list_field_definitions(company_id)
    mapped_definitions = []
    for definition in definitions:
        field_type = str(definition.get("field_type") or "text").lower()
        if field_type == "multiselect":
            options = [
                option
                for option in (definition.get("options") or [])
                if _m365_mapping_identifiers(option.get("m365_upn"))
            ]
            if options:
                mapped = dict(definition)
                mapped["options"] = options
                mapped_definitions.append(mapped)
        elif field_type in {"checkbox", "select"} and _m365_mapping_identifiers(
            definition.get("m365_upn")
        ):
            mapped_definitions.append(definition)
    if not mapped_definitions:
        return 0

    staff_rows = await staff_repo.list_all_staff_for_import(company_id)
    updated = 0
    for staff in staff_rows:
        staff_id = staff.get("id")
        staff_upns = {
            _normalise_m365_upn(staff.get("email")),
        }
        staff_upns.discard("")
        if not staff_id or not staff_upns:
            continue
        accessible: set[str] = set()
        for row in await m365_repo.get_mailboxes_accessible_by_member(
            company_id, list(staff_upns)
        ):
            accessible.update(_m365_mapping_identifiers(row.get("mailbox_email")))
            accessible.update(_m365_mapping_identifiers(row.get("display_name")))
        values: dict[str, Any] = {}
        for definition in mapped_definitions:
            name = str(definition.get("name") or "").strip()
            field_type = str(definition.get("field_type") or "text").lower()
            if not name:
                continue
            if field_type == "multiselect":
                selected = [
                    str(option.get("value") or "").strip()
                    for option in (definition.get("options") or [])
                    if _m365_mapping_matches(option.get("m365_upn"), accessible)
                    and str(option.get("value") or "").strip()
                ]
                values[name] = ",".join(selected) if selected else None
            else:
                is_member = _m365_mapping_matches(definition.get("m365_upn"), accessible)
                if field_type == "checkbox":
                    values[name] = is_member
                elif field_type == "select":
                    values[name] = _yes_no_select_value(
                        definition.get("options") or [], is_member
                    )
        if values:
            await staff_custom_fields_repo.set_staff_field_values_by_name(
                company_id=company_id,
                staff_id=int(staff_id),
                values=values,
            )
            updated += 1
    return updated


async def get_user_mailboxes(company_id: int) -> list[dict[str, Any]]:
    """Return stored user mailbox rows for the given company, excluding package mailboxes."""
    rows = await m365_repo.get_mailboxes(company_id, "UserMailbox")
    return [
        r for r in rows if not _PACKAGE_MAILBOX_RE.match(r.get("display_name") or "")
    ]


async def get_shared_mailboxes(company_id: int) -> list[dict[str, Any]]:
    """Return stored shared mailbox rows for the given company, excluding package mailboxes."""
    rows = await m365_repo.get_mailboxes(company_id, "SharedMailbox")
    return [
        r for r in rows if not _PACKAGE_MAILBOX_RE.match(r.get("display_name") or "")
    ]


_SHARED_MAILBOX_TYPE = "SharedMailbox"


_ENTRA_OBJECT_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _first_exo_row(data: Any) -> dict[str, Any]:
    rows = data.get("value") if isinstance(data, dict) else None
    if isinstance(rows, list):
        row = rows[0] if rows else {}
    elif isinstance(rows, dict):
        row = rows
    else:
        row = data if isinstance(data, dict) else {}
    return row if isinstance(row, dict) else {}


async def _get_mailbox_recipient_type(exo_token: str, tenant_id: str, upn: str) -> str:
    data = await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Get-Mailbox",
        {"Identity": upn},
    )
    return _coerce_exo_string(_first_exo_row(data).get("RecipientTypeDetails")).strip()


async def _find_mailbox_by_object_id(
    exo_token: str, tenant_id: str, object_id: str | None
) -> dict[str, Any]:
    """Look a mailbox up by its Entra object ID, or return ``{}``.

    Exchange Online can fail to resolve a mailbox by UPN (for example when the
    Entra UPN and the mailbox's identity differ) even though Microsoft Graph
    finds the user.  ``ExternalDirectoryObjectId`` is the Entra object ID, so
    it matches the user offboarding has already resolved through Graph.
    """
    candidate = str(object_id or "").strip()
    if not _ENTRA_OBJECT_ID_RE.fullmatch(candidate):
        return {}
    data = await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Get-Mailbox",
        {"Filter": f"ExternalDirectoryObjectId -eq {_opath_quote(candidate)}"},
    )
    return _first_exo_row(data)


def _mailbox_row_identity(row: Mapping[str, Any]) -> str:
    for key in ("Guid", "ExchangeGuid", "DistinguishedName", "PrimarySmtpAddress"):
        value = _coerce_exo_string(row.get(key)).strip()
        if value:
            return value
    return ""


async def _resolve_mailbox_identity(
    exo_token: str, tenant_id: str, upn: str, object_id: str | None
) -> str:
    """Return an identity Exchange Online accepts for the mailbox of *upn*.

    Raises :exc:`M365Error` (404) when no mailbox can be found by either the
    UPN or the Entra object ID.
    """
    row = await _find_mailbox_by_object_id(exo_token, tenant_id, object_id)
    identity = _mailbox_row_identity(row) if row else ""
    if identity:
        log_info(
            "M365 mailbox resolved by Entra object ID after UPN lookup failed",
            upn=upn,
            identity=identity,
        )
        return identity
    raise M365Error(
        f"Exchange Online has no mailbox for {upn}"
        + (" (also looked up by its Entra object ID)" if object_id else "")
        + ". Check the user still has an Exchange Online mailbox and that the "
        "MyPortal app is connected to this customer's tenant.",
        http_status=404,
    )


async def convert_mailbox_to_shared(
    company_id: int,
    upn: str,
    *,
    object_id: str | None = None,
    verify_attempts: int = 12,
    verify_delay_seconds: float = 5.0,
) -> None:
    """Convert a user mailbox to a shared mailbox and confirm it took effect.

    Issues ``Set-Mailbox -Identity <upn> -Type Shared`` via the Exchange Online
    PowerShell REST ``InvokeCommand`` API, then polls ``Get-Mailbox`` until
    ``RecipientTypeDetails`` reports ``SharedMailbox``.  Offboarding removes
    licences straight after this call, and a mailbox that is still a user
    mailbox when its licence goes is deprovisioned by Microsoft, so the
    conversion must be confirmed rather than assumed.  A mailbox that is
    already shared is left as it is, which keeps retries safe.  When Exchange
    cannot find the mailbox by UPN, it is looked up by *object_id* (the Entra
    object ID) before giving up.

    Raises :exc:`M365Error` when the conversion cannot be confirmed.
    """
    normalised = str(upn or "").strip()
    if not normalised:
        raise M365Error("A user principal name is required", http_status=400)

    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    identity = normalised
    try:
        current_type = await _get_mailbox_recipient_type(exo_token, tenant_id, identity)
    except M365Error as exc:
        if exc.http_status != 404:
            raise
        identity = await _resolve_mailbox_identity(
            exo_token, tenant_id, normalised, object_id
        )
        current_type = await _get_mailbox_recipient_type(exo_token, tenant_id, identity)
    if current_type == _SHARED_MAILBOX_TYPE:
        log_info(
            "M365 mailbox already shared for offboarded user",
            company_id=company_id,
            upn=normalised,
        )
        return

    await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Set-Mailbox",
        {"Identity": identity, "Type": "Shared"},
    )

    attempts = max(1, int(verify_attempts))
    for attempt in range(attempts):
        current_type = await _get_mailbox_recipient_type(
            exo_token, tenant_id, identity
        )
        if current_type == _SHARED_MAILBOX_TYPE:
            log_info(
                "M365 mailbox converted to shared for offboarded user",
                company_id=company_id,
                upn=normalised,
            )
            return
        if attempt < attempts - 1:
            await asyncio.sleep(max(0.0, verify_delay_seconds))

    raise M365Error(
        "Exchange Online accepted the request but the mailbox still reports as "
        f"{current_type or 'an unknown type'}, not a shared mailbox. Licences were "
        "left in place so the mailbox is not deleted; retry once the conversion "
        "has completed."
    )


async def set_mailbox_forwarding(
    company_id: int,
    upn: str,
    forwarding_address: str,
    *,
    deliver_to_mailbox: bool = True,
    object_id: str | None = None,
) -> None:
    """Forward a mailbox's mail to an SMTP address using Exchange Online.

    Microsoft Graph's ``mailboxSettings`` resource has no forwarding
    properties (a PATCH carrying them is rejected with 400), so forwarding is
    set with ``Set-Mailbox -ForwardingSmtpAddress`` via the Exchange Online
    PowerShell REST ``InvokeCommand`` API.
    """
    normalised_upn = str(upn or "").strip()
    if not normalised_upn:
        raise M365Error("A user principal name is required", http_status=400)
    address = str(forwarding_address or "").strip()
    if address.lower().startswith("smtp:"):
        address = address[5:].strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
        raise M365Error("A valid forwarding email address is required", http_status=400)

    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    parameters: dict[str, Any] = {
        "Identity": normalised_upn,
        "ForwardingSmtpAddress": f"smtp:{address}",
        "DeliverToMailboxAndForward": bool(deliver_to_mailbox),
    }
    try:
        await _exo_invoke_command(exo_token, tenant_id, "Set-Mailbox", parameters)
    except M365Error as exc:
        if exc.http_status != 404:
            raise
        parameters["Identity"] = await _resolve_mailbox_identity(
            exo_token, tenant_id, normalised_upn, object_id
        )
        await _exo_invoke_command(exo_token, tenant_id, "Set-Mailbox", parameters)
    log_info(
        "M365 mailbox forwarding set for offboarded user",
        company_id=company_id,
        upn=normalised_upn,
    )


async def set_mailbox_hidden_from_address_lists(
    company_id: int,
    upn: str,
    *,
    hidden: bool,
    object_id: str | None = None,
) -> None:
    """Hide a mailbox from, or show it in, the organisation's address lists.

    Raises :exc:`M365Error` (404) when the user has no Exchange Online mailbox.
    """
    normalised = str(upn or "").strip()
    if not normalised:
        raise M365Error("A user principal name is required", http_status=400)
    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    parameters: dict[str, Any] = {
        "Identity": normalised,
        "HiddenFromAddressListsEnabled": bool(hidden),
    }
    try:
        await _exo_invoke_command(exo_token, tenant_id, "Set-Mailbox", parameters)
    except M365Error as exc:
        if exc.http_status != 404:
            raise
        parameters["Identity"] = await _resolve_mailbox_identity(
            exo_token, tenant_id, normalised, object_id
        )
        await _exo_invoke_command(exo_token, tenant_id, "Set-Mailbox", parameters)


_EMAIL_ADDRESS_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


async def grant_mailbox_full_access(
    company_id: int,
    upn: str,
    delegates: Iterable[str],
    *,
    object_id: str | None = None,
    auto_mapping: bool = True,
) -> list[str]:
    """Give each delegate FullAccess to the mailbox of *upn*.

    Runs ``Add-MailboxPermission -AccessRights FullAccess -InheritanceType All``
    via the Exchange Online PowerShell REST ``InvokeCommand`` API.  The mailbox
    is resolved first (by UPN, then by Entra *object_id*) so a missing mailbox
    is reported as such rather than blamed on a delegate.  Every delegate is
    attempted; if any fail, :exc:`M365Error` names them.  Exchange accepts a
    permission that is already present, so retries are safe.

    Returns the delegates that were granted access.
    """
    normalised = str(upn or "").strip()
    if not normalised:
        raise M365Error("A user principal name is required", http_status=400)
    addresses: list[str] = []
    for raw in delegates:
        address = str(raw or "").strip()
        if address.lower().startswith("smtp:"):
            address = address[5:].strip()
        if not address:
            continue
        if not _EMAIL_ADDRESS_RE.fullmatch(address):
            raise M365Error(
                f"{address} is not a valid email address for mailbox access",
                http_status=400,
            )
        if address.lower() not in {a.lower() for a in addresses}:
            addresses.append(address)
    if not addresses:
        return []

    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    identity = normalised
    try:
        await _get_mailbox_recipient_type(exo_token, tenant_id, identity)
    except M365Error as exc:
        if exc.http_status != 404:
            raise
        identity = await _resolve_mailbox_identity(
            exo_token, tenant_id, normalised, object_id
        )

    granted: list[str] = []
    failures: list[str] = []
    for address in addresses:
        try:
            await _exo_invoke_command(
                exo_token,
                tenant_id,
                "Add-MailboxPermission",
                {
                    "Identity": identity,
                    "User": address,
                    "AccessRights": ["FullAccess"],
                    "InheritanceType": "All",
                    "AutoMapping": bool(auto_mapping),
                },
            )
        except M365Error as exc:
            failures.append(f"{address} ({exc})")
            continue
        granted.append(address)
        log_info(
            "M365 mailbox FullAccess granted for offboarded user",
            company_id=company_id,
            upn=normalised,
            delegate=address,
        )
    if failures:
        granted_note = (
            f" Access was granted to {', '.join(granted)}." if granted else ""
        )
        raise M365Error(
            "Granting FullAccess to the mailbox failed for "
            + "; ".join(failures)
            + "."
            + granted_note
        )
    return granted


def _exo_rows(data: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    rows = (data or {}).get("value") or []
    if isinstance(rows, dict):
        rows = [rows]
    return [row for row in rows if isinstance(row, dict)]


def _exo_address_set(value: Any) -> set[str]:
    """Normalise Exchange address values (``SMTP:a@b``, lists) to bare lowercase addresses."""
    values = value if isinstance(value, list) else [value]
    addresses: set[str] = set()
    for item in values:
        text = _coerce_exo_string(item).strip().lower()
        if ":" in text:
            prefix, _, rest = text.partition(":")
            if prefix != "smtp":
                continue
            text = rest
        if "@" in text:
            addresses.add(text)
    return addresses


def _opath_quote(value: str) -> str:
    """Quote a value for an Exchange OPATH ``-Filter`` string literal."""
    return "'" + str(value).replace("'", "''") + "'"


async def acquire_exchange_session(company_id: int) -> tuple[str, str]:
    """Return ``(exo_token, tenant_id)`` for reuse across several Exchange cmdlets."""
    return await _acquire_exo_access_token(company_id)


async def find_mail_contacts_for_addresses(
    company_id: int,
    addresses: Iterable[str],
    *,
    exo_session: tuple[str, str] | None = None,
) -> list[dict[str, str]]:
    """Return Exchange mail contacts whose email matches any of ``addresses``."""
    wanted = {str(address).strip().lower() for address in addresses if str(address).strip()}
    if not wanted:
        return []
    exo_token, tenant_id = exo_session or await _acquire_exo_access_token(company_id)
    data = await _exo_invoke_command(
        exo_token, tenant_id, "Get-MailContact", {"ResultSize": "Unlimited"}
    )
    contacts: list[dict[str, str]] = []
    for row in _exo_rows(data):
        contact_addresses = (
            _exo_address_set(row.get("ExternalEmailAddress"))
            | _exo_address_set(row.get("PrimarySmtpAddress"))
            | _exo_address_set(row.get("EmailAddresses"))
        )
        distinguished_name = _coerce_exo_string(row.get("DistinguishedName")).strip()
        if not distinguished_name or not (contact_addresses & wanted):
            continue
        contacts.append(
            {
                "distinguished_name": distinguished_name,
                "display_name": _coerce_exo_string(
                    row.get("DisplayName") or row.get("Name")
                ).strip(),
                "email": sorted(contact_addresses & wanted)[0],
            }
        )
    return contacts


async def list_distribution_groups_with_member(
    company_id: int,
    member_distinguished_name: str,
    *,
    exo_session: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """List distribution lists and mail-enabled security groups containing a recipient."""
    exo_token, tenant_id = exo_session or await _acquire_exo_access_token(company_id)
    data = await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Get-DistributionGroup",
        {
            "ResultSize": "Unlimited",
            "Filter": "Members -eq " + _opath_quote(member_distinguished_name),
        },
    )
    groups: list[dict[str, Any]] = []
    for row in _exo_rows(data):
        identity = _coerce_exo_string(
            row.get("PrimarySmtpAddress") or row.get("DistinguishedName")
        ).strip()
        if not identity:
            continue
        groups.append(
            {
                "identity": identity,
                "display_name": _coerce_exo_string(
                    row.get("DisplayName") or row.get("Name")
                ).strip(),
                "recipient_type": _coerce_exo_string(row.get("RecipientTypeDetails")).strip(),
                "synced": _coerce_exo_bool(row.get("IsDirSynced")),
            }
        )
    return groups


async def remove_distribution_group_member(
    company_id: int,
    group_identity: str,
    member_identity: str,
    *,
    exo_session: tuple[str, str] | None = None,
) -> None:
    """Remove a member from a distribution list or mail-enabled security group."""
    group = str(group_identity or "").strip()
    member = str(member_identity or "").strip()
    if not group or not member:
        raise M365Error("A group and member are required", http_status=400)
    exo_token, tenant_id = exo_session or await _acquire_exo_access_token(company_id)
    await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Remove-DistributionGroupMember",
        {
            "Identity": group,
            "Member": member,
            "BypassSecurityGroupManagerCheck": True,
            "Confirm": False,
        },
    )


async def enable_user_archive(company_id: int, upn: str) -> None:
    """Enable the in-place (online) archive mailbox for ``upn``.

    Issues ``Enable-Mailbox -Identity <upn> -Archive`` and then
    ``Enable-Mailbox -Identity <upn> -AutoExpandingArchive`` via the Exchange
    Online PowerShell REST ``InvokeCommand`` API. On success, updates the
    cached ``m365_mailboxes`` row so the UI reflects the new state immediately.

    The caller is responsible for verifying that ``upn`` belongs to a known
    mailbox in the given company.
    """
    normalised = str(upn or "").strip()
    if not normalised:
        raise M365Error("A user principal name is required", http_status=400)

    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Enable-Mailbox",
        {"Identity": normalised, "Archive": True},
    )
    await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Enable-Mailbox",
        {"Identity": normalised, "AutoExpandingArchive": True},
    )
    await m365_repo.set_mailbox_archive_enabled(company_id, normalised)
    log_info(
        "M365 in-place archive and auto-expanding archive enabled",
        company_id=company_id,
        upn=normalised,
    )


def _normalise_inbox_rule(rule: dict[str, Any], index: int) -> dict[str, Any]:
    """Convert an Exchange Online inbox rule response into UI-friendly fields."""
    name = str(rule.get("Name") or rule.get("DisplayName") or "").strip()
    if not name:
        name = f"Rule {index + 1}"
    return {
        "id": str(
            rule.get("Identity")
            or rule.get("RuleIdentity")
            or rule.get("Guid")
            or name
        ),
        "title": name,
        "enabled": bool(rule.get("Enabled", True)),
        "priority": rule.get("Priority"),
        "description": str(rule.get("Description") or "").strip(),
        "raw": rule,
    }


async def get_mailbox_rules(company_id: int, upn: str) -> list[dict[str, Any]]:
    """Return inbox rules configured for a mailbox using Exchange Online."""
    normalised = str(upn or "").strip()
    if not normalised:
        raise M365Error("A user principal name is required", http_status=400)

    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    data = await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Get-InboxRule",
        {"Mailbox": normalised},
    )
    rows = data.get("value") or []
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        rows = []
    rules = [
        _normalise_inbox_rule(row, index)
        for index, row in enumerate(rows)
        if isinstance(row, dict)
    ]
    rules.sort(
        key=lambda r: (
            r.get("priority") is None,
            r.get("priority") or 0,
            str(r.get("title") or "").lower(),
        )
    )
    return rules


async def start_managed_folder_assistant(company_id: int, upn: str) -> None:
    """Start Managed Folder Assistant for a specific mailbox ``upn``."""
    normalised = str(upn or "").strip()
    if not normalised:
        raise M365Error("A user principal name is required", http_status=400)

    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Start-ManagedFolderAssistant",
        {"Identity": normalised},
    )
    log_info(
        "M365 managed folder assistant started",
        company_id=company_id,
        upn=normalised,
    )


async def start_managed_folder_assistant_all_mailboxes(company_id: int) -> dict[str, int]:
    """Start Managed Folder Assistant for every mailbox returned by Get-Mailbox."""
    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    data = await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Get-Mailbox",
        {"ResultSize": "Unlimited"},
    )
    rows = data.get("value") or []
    started = 0
    failed = 0

    for mailbox in rows:
        if not isinstance(mailbox, dict):
            continue
        upn = str(mailbox.get("UserPrincipalName") or "").strip()
        if not upn:
            continue
        try:
            await _exo_invoke_command(
                exo_token,
                tenant_id,
                "Start-ManagedFolderAssistant",
                {"Identity": upn},
            )
            started += 1
        except M365Error as exc:
            failed += 1
            log_error(
                "M365 managed folder assistant start failed",
                company_id=company_id,
                upn=upn,
                error=str(exc),
            )

    log_info(
        "M365 managed folder assistant all-mailbox run completed",
        company_id=company_id,
        started=started,
        failed=failed,
    )
    return {"started": started, "failed": failed}


async def remove_calendar_events(company_id: int, upn: str) -> None:
    """Cancel organized meetings for ``upn`` using Exchange Online cmdlets.

    Uses ``Remove-CalendarEvents`` with ``-CancelOrganizedMeetings`` and an
    explicit ``QueryWindowInDays`` value so future meetings owned by the
    departing user are cancelled as part of offboarding. Exchange Online treats
    ``QueryWindowInDays`` as required for this cmdlet; omitting it causes the
    REST InvokeCommand API to reject the request with HTTP 400.
    """
    normalised = str(upn or "").strip()
    if not normalised:
        raise M365Error("A user principal name is required", http_status=400)

    exo_token, tenant_id = await _acquire_exo_access_token(company_id)
    await _exo_invoke_command(
        exo_token,
        tenant_id,
        "Remove-CalendarEvents",
        {
            "Identity": normalised,
            "CancelOrganizedMeetings": True,
            # Maximum supported window: five years of future events.
            "QueryWindowInDays": 1825,
        },
    )
    log_info(
        "M365 calendar events removed for offboarded user",
        company_id=company_id,
        upn=normalised,
    )


async def get_mailbox_permissions(company_id: int, upn: str) -> dict[str, Any]:
    """Return mailbox permission details for a given UPN.

    **Mailboxes I can access** – populated entirely from the pre-synced
    ``m365_mailbox_members`` table written by ``sync_mailboxes``.  The table
    stores both group-based access (mail-enabled M365 group membership) and
    direct FullAccess assignments collected via Exchange Online during the
    scheduled sync.  No live Graph or Exchange Online call is made for this
    direction; run a mailbox sync to refresh the data.

    **Users that can access me** – users who have been assigned full access
    to this mailbox.  Data is gathered from three sources:

    1. Pre-synced ``m365_mailbox_members`` rows written by ``sync_mailboxes``
       (group memberships and previous Exchange Online sync results).
    2. A live lookup of the M365 group backing the mailbox (if any).
    3. A live Exchange Online ``Get-MailboxPermission`` call that returns
       direct FullAccess assignments.  This ensures results appear even
       when a mailbox sync has not run or Exchange Online was unavailable
       during the last sync.

    Requires the ``Directory.Read.All`` application permission (already in
    ``_PROVISION_APP_ROLES``).

    :returns: A dict with keys ``can_access`` (list of dicts with
        ``display_name`` and ``email``) and ``accessible_by`` (list of dicts
        with ``display_name`` and ``upn``).
    """
    access_token = await acquire_access_token(company_id, force_client_credentials=True)

    raw_mailbox_email = upn.lower().strip()
    accessible_by_map: dict[str, dict[str, Any]] = {}

    def _store_accessible_member(display_name: str | None, member_upn: str | None) -> None:
        normalised_upn = str(member_upn or "").strip().lower()
        if not normalised_upn:
            return
        accessible_by_map[normalised_upn] = {
            "display_name": str(display_name or "").strip() or normalised_upn,
            "upn": normalised_upn,
        }

    def _store_accessible_members(members: list[dict[str, Any]]) -> None:
        for member in members:
            _store_accessible_member(
                member.get("member_display_name"),
                member.get("member_upn"),
            )

    def _store_group_members(members: list[dict[str, Any]]) -> None:
        for member in members:
            _store_accessible_member(
                member.get("displayName") or member.get("mail"),
                member.get("userPrincipalName") or member.get("mail"),
            )

    # Start with the mailbox identifier requested by the UI so shared mailboxes
    # can still show synced access data even when they are not resolvable via
    # the /users Graph endpoint.
    _store_accessible_members(
        await m365_repo.get_mailbox_members(company_id, raw_mailbox_email)
    )

    # Look up the user/mailbox directory object to get its stable ID and, when
    # available, its primary SMTP address. The primary SMTP address (mail) is
    # used for a second DB member lookup because some tenants store a different
    # UPN in Exchange usage reports than the M365 group's primary email (e.g.
    # an onmicrosoft.com UPN vs a custom-domain group email address).
    encoded_upn = quote(upn, safe="")
    try:
        user_data = await _graph_get(
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_upn}?$select=id,displayName,mail,proxyAddresses",
        )
    except M365Error:
        user_data = {}

    mailbox_email = (user_data.get("mail") or raw_mailbox_email).lower().strip()

    # Build a de-duplicated, ordered collection of every known email alias for
    # this mailbox.  proxyAddresses include all SMTP aliases (primary +
    # secondary) so the DB and live lookups can match even when the group email
    # used during sync differs from the UPN shown in usage reports.
    all_emails: dict[str, None] = dict.fromkeys([raw_mailbox_email, mailbox_email])
    for proxy in user_data.get("proxyAddresses") or []:
        proxy_str = str(proxy or "")
        if proxy_str.lower().startswith("smtp:"):
            alias = proxy_str[5:].strip().lower()
            if alias:
                all_emails[alias] = None

    for candidate_email in all_emails:
        if candidate_email == raw_mailbox_email:
            continue  # initial DB lookup above already covered this email
        _store_accessible_members(
            await m365_repo.get_mailbox_members(company_id, candidate_email)
        )

    # Supplement cached data with a live lookup of the mailbox's backing M365
    # group so mailbox-centric views stay accurate even when a mailbox sync has
    # not run since the latest permission change.
    for candidate_email in all_emails:
        if not candidate_email:
            continue
        _store_group_members(
            await _get_mailbox_group_members(access_token, candidate_email)
        )

    # Supplement with a live Exchange Online Get-MailboxPermission lookup so
    # that direct FullAccess assignments appear even when a mailbox sync has
    # not run or the sync's Exchange Online step was unavailable.
    try:
        exo_token, effective_tenant_id = await _acquire_exo_access_token(company_id)
        records = await _exo_get_mailbox_permission(
            exo_token, effective_tenant_id, raw_mailbox_email
        )
        for member in _parse_exo_mailbox_permission_records(raw_mailbox_email, records):
            _store_accessible_member(member["member_display_name"], member["member_upn"])
    except Exception as exc:
        log_warning(
            "Live Exchange Online mailbox permission lookup failed",
            mailbox_email=raw_mailbox_email,
            error=str(exc),
        )

    # Fallback: if all previous sources yielded nothing and the Graph API
    # user lookup failed (so proxy-address resolution was unavailable), try a
    # local-part-based DB search.  This catches the common case where group
    # membership data was synced under a different domain variant of the same
    # mailbox (e.g. group email is sales@contoso.com but the report UPN is
    # sales@contoso.onmicrosoft.com).
    if not accessible_by_map and "@" in raw_mailbox_email:
        local_part = raw_mailbox_email.split("@", 1)[0]
        if local_part:
            _store_accessible_members(
                await m365_repo.get_mailbox_members_by_local_part(
                    company_id, local_part
                )
            )

    # ------------------------------------------------------------------
    # "Mailboxes I can access": from pre-synced DB data
    # ------------------------------------------------------------------
    # The sync_mailboxes scheduled job stores both group-based access
    # (mail-enabled M365 group membership) and direct FullAccess assignments
    # from Exchange Online in m365_mailbox_members, keyed by the mailbox
    # email with member_upn pointing to the user who has access.
    # Query the reverse index (member_upn = this user) to find all mailboxes
    # the given UPN has been granted access to without any live API call.
    # Include the Graph-resolved mail address as a second lookup key in the
    # same query so mailboxes stored under a different address variant (e.g.
    # group primary SMTP vs. onmicrosoft.com UPN) are also returned.
    upn_keys: list[str] = list(dict.fromkeys(
        k for k in [raw_mailbox_email, mailbox_email] if k
    ))
    can_access_rows = await m365_repo.get_mailboxes_accessible_by_member(
        company_id, upn_keys
    )

    can_access: list[dict[str, Any]] = [
        {"display_name": row["display_name"], "email": row["mailbox_email"]}
        for row in can_access_rows
    ]
    can_access.sort(key=lambda x: x["display_name"].lower())

    # ------------------------------------------------------------------
    # "Users that can access me": from synced data, live group members,
    # and live Exchange Online Get-MailboxPermission results
    # ------------------------------------------------------------------
    accessible_by = list(accessible_by_map.values())
    accessible_by.sort(key=lambda x: x["display_name"].lower())

    return {"can_access": can_access, "accessible_by": accessible_by}
