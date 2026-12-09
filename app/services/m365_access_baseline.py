"""Authoritative Microsoft 365 access baseline for the MyPortal enterprise app."""

from __future__ import annotations

from dataclasses import dataclass


CONTRACT_VERSION = "2026-10-02.3"


@dataclass(frozen=True)
class RequiredPermission:
    """One versioned permission requirement used by every M365 workflow.

    ``permission_id`` is populated for stable, verified identifiers and otherwise
    resolved from the tenant resource service principal.  This is intentional:
    sovereign and tenant-owned APIs need not expose the same identifier.
    """

    resource: str
    permission_type: str
    name: str
    permission_id: str | None = None
    feature: str = "legacy_baseline"
    operation: str = "Existing MyPortal Microsoft 365 integration operation"
    access: str = "read"
    licensing: str = "Microsoft 365 workload/API availability"
    consent_authority: str = "Microsoft Entra administrator"
    authentication_modes: tuple[str, ...] = ("delegated",)
    disposition: str = "legacy"


RESOURCE_APP_IDS = {
    "Microsoft Graph": "00000003-0000-0000-c000-000000000000",
}

REQUIRED_DIRECTORY_ROLES: tuple[str, ...] = ()

# Do not add ``SecuritySecureScore.Read.All`` or
# ``LicenseManager.AccessAsUser`` here. Microsoft Graph documents
# ``SecurityEvents.Read.All`` for the Secure Score endpoints, while the latter
# is not exposed by a Microsoft 365 resource service principal. Requesting
# either unavailable permission makes the Entra provisioning manifest invalid.

# Stable Graph IDs already used by provisioning before this contract existed.
# Keeping this snapshot here prevents provisioning and diagnostics drifting apart.
GRAPH_APPLICATION_PERMISSION_IDS = {
    "User.Read.All": "df021288-bdef-4463-88db-98f22de89214",
    "User.ReadWrite.All": "741f803b-c850-494e-b5df-cde7c675a1ca",
    # Staff lifecycle permissions are additive.  User.ReadWrite.All remains in
    # the legacy baseline for compatibility, but it is not presented as the
    # least-privileged permission for these property-specific operations.
    "User-PasswordProfile.ReadWrite.All": "cc117bb9-00cf-4eb8-b580-ea2a878fe8f7",
    "User.EnableDisableAccount.All": "3011c876-62b7-4ada-afa2-506cbbecc68c",
    "User.RevokeSessions.All": "77f3a031-c388-4f99-b373-dc68676a979e",
    "LicenseAssignment.ReadWrite.All": "5facf0c1-8979-4e95-abcf-ff3d079771c0",
    "RoleManagement.ReadWrite.Directory": "9e3f62cf-ca93-4989-b6ce-bf83c28f9fe8",
    "Directory.Read.All": "7ab1d382-f21e-4acd-a863-ba3e13f7da61",
    "Application.ReadWrite.OwnedBy": "18a4783c-866b-4cc7-a460-3d5e5662c884",
    "Policy.Read.All": "246dd0d5-5bd0-4def-940b-0421030a5b68",
    "Policy.ReadWrite.AuthenticationMethod": "29c18626-4985-4dcd-85c0-193eef327366",
    "Policy.ReadWrite.Authorization": "fb221be6-99f2-473f-bd32-01c6a0e9ca3b",
    "Organization.Read.All": "498476ce-e0fe-48b0-b801-37ba7e2685c6",
    "Domain.Read.All": "dbb9058a-0e50-45d7-ae91-66909b5d4664",
    "DeviceManagementConfiguration.Read.All": "dc377aa6-52d8-4e23-b271-2a7ae04cedf3",
    "DeviceManagementManagedDevices.Read.All": "2f51be20-0bb4-4fed-bf7b-db946066c75e",
    "AuditLog.Read.All": "b0afded3-3588-46d8-8b3d-9842eff778da",
    "Reports.Read.All": "230c1aed-a721-4c5d-9cb4-a90514e508ef",
    "MailboxSettings.Read": "40f97065-369a-49f4-947c-6a255697ae91",
    "MailboxSettings.ReadWrite": "6931bccd-447a-43d1-b442-00a195474933",
    # Do not confuse this with ReportSettings.Read.All
    # (ee353f83-55ef-4b78-82da-555bfa2b4b95).  The read-only role cannot
    # authorize the report-settings remediation PATCH.
    "ReportSettings.ReadWrite.All": "2a60023f-3219-47ad-baa4-40e17cd02a1d",
    "Mail.ReadWrite": "e2a3a72e-5f79-4c64-b1b1-878b674786c9",
    # 798ee544-9d2d-430c-a058-570e29e34338 is Calendars.Read, not Mail.Send.
    # Using it granted the wrong role, so diagnostics (which resolve the role
    # by name in the tenant) kept reporting Mail.Send as missing.
    "Mail.Send": "b633e1c5-b582-4048-a93e-9f11b44c7e96",
    "GroupMember.ReadWrite.All": "dbaae8cf-10b5-4b86-a4a1-f871c94c6695",
    "IdentityRiskyUser.Read.All": "dc5007c0-2d7d-4c42-879c-2dab87571379",
    "Application.Read.All": "9a5d68dd-52b0-4cc2-bd40-abcf44ac3a30",
    "SecurityEvents.Read.All": "bf394140-e372-4bf9-a898-299cfc7564e5",
    # Reported Emails page: reads Defender "Email reported by user as ..."
    # alerts and their message evidence from /security/alerts_v2.
    "SecurityAlert.Read.All": "472e4a4d-bb4a-4026-98d1-0b0d74cb74a5",
    # Reported Emails page on Defender for Office 365 Plan 1 tenants, whose
    # user-reported alerts never reach alerts_v2: reads the users' threat
    # submissions from /security/threatSubmission/emailThreats.
    "ThreatSubmission.Read.All": "86632667-cd15-4845-ad89-48a88e8412e1",
    "SharePointTenantSettings.ReadWrite.All": "19b94e34-907c-4f43-bde9-38b1909ed408",
    "Sites.Read.All": "332a536c-c7ef-4017-ab91-336970924f0d",
    "Sites.ReadWrite.All": "9492366f-7969-46a4-8d15-ed1a20078fff",
    "Group.ReadWrite.All": "62a82d76-70ea-41e2-9197-370581804d09",
    "UserAuthenticationMethod.Read.All": "38d9df27-64da-44fd-b7c5-a6fbac20248f",
    "OrgSettings-Forms.ReadWrite.All": "2cb92fee-97a3-4034-8702-24a6f5d0d1e9",
    # Best-practice remediations: Conditional Access / Security Defaults,
    # domain password-expiry policy and the tenant LAPS switch.
    "Policy.ReadWrite.ConditionalAccess": "01c0a623-fc9b-48e9-b794-0756f8e8f067",
    "Domain.ReadWrite.All": "7e05723c-0bb0-42da-be95-ae9f08a6e53c",
    "Policy.ReadWrite.DeviceConfiguration": "230fb2d5-aa21-49c1-bfa7-ae1be179d867",
    # Microsoft 365 policy templates: create and assign Intune compliance policies.
    "DeviceManagementConfiguration.ReadWrite.All": "9241abd9-d0e6-425a-bd4f-47ba86e767a4",
    # Admin consent request policy (best-practice check and remediation).
    # Identifier from the Microsoft Graph permissions reference.
    "Policy.ReadWrite.ConsentRequest": "999f8c63-0a38-4f1b-91fd-ed1947bdd1a9",
    # User consent best practice: classify Microsoft Graph delegated
    # permissions as low impact (delegatedPermissionClassifications).
    "Policy.ReadWrite.PermissionGrant": "a402ca1c-2696-4531-972d-6e5ee4aa11ea",
}

# Permissions from the legacy provisioning inventory that the named baseline
# omitted. They remain explicit and additive for compatibility.
_PROVISION_ONLY = {
    "Policy.ReadWrite.ConsentRequest": ("admin_consent_requests", "GET/PUT /policies/adminConsentRequestPolicy", "write", "required"),
    "Policy.ReadWrite.PermissionGrant": ("user_consent_settings", "GET/POST/DELETE /servicePrincipals/{id}/delegatedPermissionClassifications", "write", "required"),
    "Application.ReadWrite.OwnedBy": ("credential_rotation", "POST /applications/{id}/addPassword", "write", "bootstrap-only"),
    "Organization.Read.All": ("tenant_inventory", "GET /organization", "read", "required"),
    "MailboxSettings.Read": ("mailbox_reporting", "GET /users/{id}/mailboxSettings", "read", "required"),
    "Mail.ReadWrite": ("mail_import", "GET/PATCH /users/{id}/messages", "write", "optional"),
    "Mail.Send": ("m365_notification_send", "POST /users/{sender}/sendMail", "write", "optional"),
    "IdentityRiskyUser.Read.All": ("security_monitoring", "GET /identityProtection/riskyUsers", "read", "optional"),
    "Application.Read.All": ("application_monitoring", "GET /applications", "read", "required"),
    "SecurityAlert.Read.All": ("reported_email_alerts", "GET /security/alerts_v2", "read", "optional"),
    "ThreatSubmission.Read.All": ("reported_email_alerts", "GET /security/threatSubmission/emailThreats", "read", "optional"),
    "Sites.ReadWrite.All": ("offboarding_export", "PUT /sites/{id}/drive/items", "write", "optional"),
}

_STAFF_LIFECYCLE = {
    "User-PasswordProfile.ReadWrite.All": ("password_reset", "PATCH /users/{id} passwordProfile", "write", "required"),
    "User.EnableDisableAccount.All": ("account_status", "PATCH /users/{id} accountEnabled (with User.Read.All)", "write", "required"),
    "User.RevokeSessions.All": ("session_revocation", "POST /users/{id}/revokeSignInSessions", "write", "required"),
    "LicenseAssignment.ReadWrite.All": ("license_assignment", "POST /users/{id}/assignLicense (with User.Read.All)", "write", "required"),
}


# Graph application permissions that some tenants' Microsoft Graph resource
# does not expose yet.  These are only requested where the tenant lists them;
# every other baseline ID is a long-standing global Graph role.
TENANT_OPTIONAL_GRAPH_PERMISSIONS = frozenset(_STAFF_LIFECYCLE)


def _metadata(resource: str, permission_type: str, name: str) -> tuple[str, str, str, str, tuple[str, ...]]:
    feature = "legacy_baseline"
    operation = {
        "Microsoft Graph": "Microsoft Graph endpoint documented by the permission name",
        "Office 365 Exchange Online": "Exchange Online PowerShell cmdlet / Outlook workload API",
        "Office 365 SharePoint Online": "SharePoint site API operation",
        "Office 365 Management APIs": "GET /api/v1.0/{tenant}/activity/feed/subscriptions/content",
        "Skype and Teams Tenant Admin API": "Teams PowerShell tenant administration cmdlet",
        "WindowsDefenderATP": "GET /api/vulnerabilities",
    }[resource]
    access = "write" if any(token in name for token in ("Write", "Manage", "Create", "Send", "Command", "Edit", "Delete", "FullControl")) else "read"
    disposition = "legacy"
    modes = ("application",) if permission_type == "Application" else ("delegated",)
    if resource == "M365 License Manager":
        feature, disposition = "license_management", "optional"
    return feature, operation, access, disposition, modes


def _entry(resource: str, permission_type: str, name: str) -> RequiredPermission:
    feature, operation, access, disposition, modes = _metadata(resource, permission_type, name)
    if resource == "Microsoft Graph" and permission_type == "Application" and name in _PROVISION_ONLY:
        feature, operation, access, disposition = _PROVISION_ONLY[name]
    if resource == "Microsoft Graph" and permission_type == "Application" and name in _STAFF_LIFECYCLE:
        feature, operation, access, disposition = _STAFF_LIFECYCLE[name]
    permission_id = GRAPH_APPLICATION_PERMISSION_IDS.get(name) if resource == "Microsoft Graph" and permission_type == "Application" else None
    return RequiredPermission(resource, permission_type, name, permission_id, feature, operation, access,
                              "Workload licence required when the endpoint is licensed",
                              "Tenant administrator/admin consent", modes, disposition)


# Permissions resolved only by name from the tenant's Graph service principal
# because no verified static role ID is known.  Policy.ReadWrite.ConsentRequest
# used to be here, which left it off newly provisioned app registrations.
GRAPH_APPLICATION_DYNAMIC_PERMISSIONS: frozenset[str] = frozenset()

_named_baseline = [
    _entry("Microsoft Graph", "Application", name)
    for name in GRAPH_APPLICATION_PERMISSION_IDS
]
# Resolve this role by name from the tenant's Graph service principal during
# provisioning/repair rather than hard-coding an unverified role identifier.
_named_baseline.extend(
    _entry("Microsoft Graph", "Application", name)
    for name in sorted(GRAPH_APPLICATION_DYNAMIC_PERMISSIONS)
)

# Purview compliance/eDiscovery cmdlets do not support this app-only execution
# route.  In particular, Microsoft Exchange Online Protection does not expose
# an Exchange.ManageAsApp role that can be assigned through Microsoft Graph.
# Keep the legacy Purview probes as diagnostics, but do not put an invalid EOP
# permission into a new application's consent manifest.

REQUIRED_PERMISSIONS = tuple(_named_baseline)
PERMISSION_CONTRACT = REQUIRED_PERMISSIONS


@dataclass(frozen=True)
class WorkloadRbacRequirement:
    feature: str
    resource: str
    role: str
    operation: str
    disposition: str = "required"


WORKLOAD_RBAC_REQUIREMENTS = (
    WorkloadRbacRequirement("provisioning", "Microsoft Entra", "Cloud Application Administrator", "Create app and grant consent", "bootstrap-only"),
    WorkloadRbacRequirement("reporting", "Microsoft Entra", "Reports Reader", "Read tenant reports"),
    WorkloadRbacRequirement("exchange_administration", "Exchange Online", "Exchange Administrator", "Exchange Online PowerShell cmdlets"),
    WorkloadRbacRequirement("teams_administration", "Microsoft Teams", "Teams Service Administrator", "Teams PowerShell cmdlets"),
    WorkloadRbacRequirement("purview", "Microsoft Purview", "Compliance Administrator/eDiscoveryManager", "Protection and compliance cmdlets"),
)


def permissions_by_resource(*, features: set[str] | None = None, include_legacy: bool = True) -> dict[str, list[RequiredPermission]]:
    """Return the contract inventory, optionally narrowed to enabled features."""
    grouped: dict[str, list[RequiredPermission]] = {}
    for permission in PERMISSION_CONTRACT:
        if features is not None and permission.feature not in features and not (include_legacy and permission.disposition == "legacy"):
            continue
        grouped.setdefault(permission.resource, []).append(permission)
    return grouped


def permission_contract_snapshot() -> tuple[dict[str, object], ...]:
    """Stable serialisable inventory used by manifest, diagnostics and tests."""
    return tuple({field: getattr(item, field) for field in item.__dataclass_fields__} for item in PERMISSION_CONTRACT)


def consent_delta(
    configured: set[tuple[str, str, str]], *, features: set[str] | None = None
) -> tuple[RequiredPermission, ...]:
    """Return only contract permissions absent from a manifest snapshot."""
    return tuple(
        permission
        for permissions in permissions_by_resource(features=features).values()
        for permission in permissions
        if (permission.resource, permission.permission_type, permission.name) not in configured
    )


def setup_explanation(*, features: set[str] | None = None) -> tuple[dict[str, object], ...]:
    """Generate guided consent/resource/RBAC steps from the same contract."""
    steps: list[dict[str, object]] = []
    for resource, permissions in permissions_by_resource(features=features).items():
        steps.append({
            "kind": "admin_consent",
            "resource": resource,
            "resource_app_id": RESOURCE_APP_IDS[resource],
            "permissions": tuple(permission.name for permission in permissions),
            "authority": tuple(sorted({permission.consent_authority for permission in permissions})),
        })
    selected = features
    for requirement in WORKLOAD_RBAC_REQUIREMENTS:
        if selected is None or requirement.feature in selected:
            steps.append({
                "kind": "workload_rbac",
                "resource": requirement.resource,
                "role": requirement.role,
                "operation": requirement.operation,
            })
    return tuple(steps)
