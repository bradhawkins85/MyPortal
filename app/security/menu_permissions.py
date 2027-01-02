"""Tri-state menu permission catalogue and compatibility helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

AccessLevel = Literal["none", "read", "write"]
ACCESS_LEVELS: tuple[AccessLevel, ...] = ("none", "read", "write")
COMMERCE_MENU_PERMISSIONS = frozenset({"menu.quotes", "menu.orders", "menu.invoices"})
BOOLEAN_MENU_PERMISSIONS: frozenset[str] = frozenset({"menu.admin.technician"})

# Opens tickets, staff and other records of every company, so it comes only
# from the Technician switch or from an explicitly stored grant. Never list it
# on a permission that customer roles hold, such as Tickets or Reporting.
HELPDESK_TECHNICIAN_PERMISSION = "helpdesk.technician"

# Sparse role payloads written before the feature-specific catalogue existed
# inherit only access they already had through the old owning permission.  The
# Roles editor submits every key, so an explicit ``none`` always wins and new
# or reviewed roles never gain access implicitly.
COMPATIBILITY_PERMISSION_MAP: dict[str, str] = {
    "menu.documentation_search": "menu.assets",
    "menu.asset_photos": "menu.assets",
    "menu.asset_relationships": "menu.assets",
    "menu.processes": "menu.assets",
    "menu.expirations": "menu.assets",
    "menu.websites": "menu.assets",
    "menu.applications": "menu.assets",
    "menu.ipam": "menu.network_devices",
    "menu.racks": "menu.network_devices",
    "menu.network_map": "menu.network_devices",
    "menu.bcp_asset_links": "menu.continuity",
    "menu.credentials": "menu.admin.company",
    "menu.credential_sharing": "menu.admin.company",
}


@dataclass(frozen=True)
class MenuPermission:
    key: str
    label: str
    group: str
    description: str
    legacy_permissions: tuple[str, ...] = ()
    legacy_boolean: str | None = None
    admin_only: bool = False


MENU_PERMISSIONS: tuple[MenuPermission, ...] = (
    MenuPermission("menu.service_status", "Service status", "General", "View service status dashboards."),
    MenuPermission("menu.notifications", "Notifications", "General", "View and manage notification settings.", admin_only=True),
    MenuPermission("menu.knowledge_base", "Knowledge base", "General", "View knowledge base articles."),
    MenuPermission("content.knowledge_base", "Published articles & runbooks", "Customer Portal content", "Open published knowledge-base articles, runbooks, their search results, attachments, and exports."),
    MenuPermission("content.assets", "Published assets", "Customer Portal content", "Open customer-published assets, linked records, downloads, and exports."),
    MenuPermission("menu.help", "Help", "General", "View help and support documentation."),
    MenuPermission("menu.chat", "Chat", "General", "Access the chat interface.", ("chat.access",), "can_access_chat"),
    MenuPermission("menu.tickets", "Tickets", "Company", "No Access blocks tickets, Own opens /tickets for the user, All opens /tickets for company tickets, and technicians can use /admin/tickets across customers."),
    MenuPermission("menu.issues", "Issue tracker", "Company", "View or manage issue tracker items.", ("issues.manage",), "can_manage_issues"),
    MenuPermission("menu.marketing", "Marketing", "Company", "View or manage marketing pages and contacts.", ("marketing.access",), None),
    MenuPermission("menu.shop", "Shop", "Commerce", "Browse shop products; write access allows cart actions.", ("shop.access",), "can_access_shop"),
    MenuPermission("menu.quotes", "Quotes", "Commerce", "None hides quotes, Mine shows quotes created by or assigned to the user, and All shows company quotes. Company admins and technicians retain company-wide access.", (), "can_access_quotes"),
    MenuPermission("menu.orders", "Orders", "Commerce", "None hides orders, Mine shows orders created by or assigned to the user, and All shows company orders. Company admins and technicians retain company-wide access.", ("orders.access",), "can_access_orders"),
    MenuPermission("menu.forms", "Forms", "Company", "View forms; write access allows submissions.", ("forms.access",), "can_access_forms"),
    MenuPermission("menu.documentation_search", "Documentation search", "Documentation", "Search only documentation sources the role can already open. This permission never grants access to a search result by itself."),
    MenuPermission("menu.assets", "Assets", "Company", "View assets; write access allows asset changes.", ("assets.manage",), "can_manage_assets"),
    MenuPermission("menu.asset_photos", "Asset photos", "Asset actions", "View and download photos for accessible assets; write access allows uploads, captions, visibility changes, ordering, and deletion."),
    MenuPermission("menu.asset_relationships", "Asset relationships", "Asset actions", "View links between accessible records; write access allows relationship creation and removal."),
    MenuPermission("menu.processes", "Processes", "Documentation", "View process templates and runs; write access allows templates, runs, and workflow steps to be changed."),
    MenuPermission("menu.expirations", "Expirations", "Documentation", "View accessible expiry and review dates; write access allows reminder settings and workflow actions."),
    MenuPermission("menu.websites", "Website monitoring", "Documentation", "View documented websites and monitoring results; write access allows website changes and on-demand checks."),
    MenuPermission("menu.applications", "Applications", "Documentation", "View the company's application register; write access allows applications and application types to be changed. Revealing a product key is audited."),
    MenuPermission("menu.network_devices", "Network Devices", "Company", "View discovered network devices; write access allows device actions and subnet scanner management."),
    MenuPermission("menu.ipam", "IP address management", "Infrastructure", "View networks and addresses; write access allows network and address changes."),
    MenuPermission("menu.racks", "Rack management", "Infrastructure", "View racks and placements; write access allows rack and equipment changes."),
    MenuPermission("menu.network_map", "Network map", "Infrastructure", "View and export the network map built from racks, IPAM and assets; write access allows asset interfaces and network links to be documented."),
    MenuPermission("menu.backups", "Backups", "Infrastructure", "View the backup register of tracked and manual backup jobs; write access allows backup entries and their details to be changed. Linked vault credentials are only listed for roles with Credential vault access."),
    MenuPermission("menu.rmm_scripts", "Scripts", "RMM", "View the RMM script library and the scripts run on the company's devices, including their output; write access allows scripts to be run on devices."),
    MenuPermission("menu.rmm_script_editing", "Script editing", "RMM", "Sign in to the script repository in Gitea with MyPortal. Read access can view scripts in Gitea; write access can change them. Granted by any of the user's company roles, and applies to the whole repository.", admin_only=True),
    MenuPermission("menu.defender", "Windows Defender", "Company", "View endpoint protection status; write access allows Defender configuration, exclusions, and ticket creation."),
    MenuPermission("menu.m365.configuration", "Office 365 Configuration", "Office 365", "View or manage Microsoft 365 tenant configuration.", ("licenses.manage",), "can_manage_licenses"),
    MenuPermission("menu.m365.best_practices", "Office 365 Best Practices", "Office 365", "View or run Microsoft 365 best-practice checks.", ("m365_best_practices.access",), "can_view_m365_best_practices"),
    MenuPermission("menu.m365.user_mailboxes", "User Mailboxes", "Office 365", "View user mailboxes; write access allows mailbox actions.", ("m365_user_mailboxes.access",), "can_view_m365_user_mailboxes"),
    MenuPermission("menu.m365.shared_mailboxes", "Shared Mailboxes", "Office 365", "View shared mailboxes; write access allows mailbox actions.", ("m365_shared_mailboxes.access",), "can_view_m365_shared_mailboxes"),
    MenuPermission("menu.m365.signatures", "Signature Management", "Office 365", "View or manage tenant-scoped Microsoft 365 signature templates, previews, and publication state."),
    MenuPermission("menu.m365.out_of_office", "Out of Office", "Office 365", "View user mailboxes and manage their automatic reply messages and schedules."),
    MenuPermission("menu.m365.org_chart", "Org Chart", "Office 365", "View the company org chart built from active staff and their managers; write access allows people to be hidden from or shown on the chart."),
    MenuPermission("menu.m365.sign_in_alerts", "Sign-in alerts", "Office 365", "View signs that a Microsoft 365 account may have been taken over; write access allows alerts to be reviewed, checks to be run and alert settings to be changed."),
    MenuPermission("menu.m365.apps", "Apps", "Office 365", "View the apps connected to the company's Microsoft 365 tenant; write access allows checks to be run and new app alerts to be changed."),
    MenuPermission("menu.m365.group_cleanup", "Group Cleanup", "Office 365", "View groups and distribution lists that still contain disabled accounts or ex-staff; write access allows scanning and removing those members.", admin_only=True),
    MenuPermission("menu.m365.spam_purge", "Spam Search & Purge", "Office 365", "Search for and permanently remove malicious email from Microsoft 365 mailboxes.", admin_only=True),
    MenuPermission("menu.m365.licenses", "Licenses", "Office 365", "View licenses; write access allows license changes.", ("licenses.manage", "licenses.order"), "can_manage_licenses"),
    MenuPermission("menu.m365.diagnostics", "Office 365 Diagnostics", "Office 365", "View or repair Microsoft 365 diagnostics.", admin_only=True),
    MenuPermission("menu.subscriptions", "Subscriptions", "Commerce", "View subscriptions; write access allows subscription change/order actions.", ("billing.manage", "licenses.manage", "cart.access"), None),
    MenuPermission("menu.voice_monitor", "Voice monitor", "Company", "View subscribed monitoring numbers; write access allows monitoring preferences and test calls."),
    MenuPermission("menu.invoices", "Invoices", "Commerce", "None hides invoices, Mine shows invoices created by or assigned to the user, and All shows company invoices. Company admins and technicians retain company-wide access.", ("billing.manage", "invoices.manage"), "can_manage_invoices"),
    MenuPermission("menu.staff", "Staff", "Company", "View staff; write access allows staff management.", ("staff.manage",), "can_manage_staff"),
    MenuPermission("menu.compliance", "SMB1001", "Compliance", "View or manage SMB1001 compliance (and legacy Essential 8 records).", ("compliance.access",), "can_view_compliance"),
    MenuPermission("menu.reports", "Reports", "Reporting", "View generated company reports."),
    MenuPermission("menu.reporting", "Reporting", "Reporting", "View or build reporting dashboards."),
    MenuPermission(
        "menu.dmarc",
        "DMARC reports",
        "Reporting",
        "View DMARC and TLS reports; write access allows reporting-address management.",
        ("dmarc.view", "dmarc.manage"),
    ),
    MenuPermission("menu.email_security", "Email domain security", "Compliance", "View whether the company's email domains have working SPF, DKIM, DMARC, MTA-STS and TLS-RPT, and the DNS records to publish; write access allows checks to be run and alert settings to be changed."),
    MenuPermission("menu.access_reviews", "Access reviews", "Compliance", "View reviews of who has access to the company's accounts, groups and shared mailboxes; write access allows reviews to be started, cancelled and sent, settings to be changed and removals to be marked as done."),
    MenuPermission("menu.compliance_checks", "Compliance Checks", "Compliance", "View assigned compliance checks.", ("compliance_checks.access",), "can_view_compliance_checks"),
    MenuPermission("menu.compliance_checks.library", "Compliance Checks Library", "Compliance", "Manage compliance check library items.", ("compliance_checks.manage",), "can_manage_compliance_checks", admin_only=True),
    MenuPermission("menu.continuity", "Continuity", "Compliance", "View or manage business continuity plans.", ("continuity.access", "bcp:view", "bcp:edit"), "can_view_bcp"),
    MenuPermission("menu.bcp_asset_links", "BCP asset links", "Compliance", "View asset links only when the role can also view both BCP and Assets; write access allows links to be changed subject to BCP plan permissions."),
    MenuPermission("menu.credentials", "Credential vault", "Credentials", "View company credential metadata; write access allows credential creation, rotation, and lifecycle management. Secret reveal still requires its existing strong-authentication and grant checks."),
    MenuPermission("menu.credential_sharing", "Credential sharing", "Credentials", "View grant metadata; write access allows credentials to be shared or grants revoked. Recipient, grant, strong-authentication, and company checks always remain in force."),
    MenuPermission("menu.admin.profile", "My Profile", "Administration", "View and update the user's administration profile."),
    MenuPermission("menu.admin.impersonation", "Impersonation", "Administration", "Access impersonation administration.", admin_only=True),
    MenuPermission("menu.admin.users", "Users", "Administration", "View and manage portal user accounts.", admin_only=True),
    MenuPermission("menu.admin.sessions", "Sessions", "Administration", "View and revoke authenticated user sessions.", admin_only=True),
    MenuPermission("menu.admin.benchmarking", "Benchmarking", "Administration", "View cross-company benchmark data.", admin_only=True),
    MenuPermission("menu.admin.rag", "RAG index", "Administration", "View retrieval index diagnostics and relationship metrics.", admin_only=True),
    MenuPermission("menu.admin.call_recordings", "Call Recordings", "Administration", "Access call recordings administration.", admin_only=True),
    MenuPermission("menu.admin.calls", "Calls", "Administration", "Access phone call webhook logs.", admin_only=True),
    MenuPermission("menu.admin.voice_monitor", "Voice monitor", "Administration", "Provision and diagnose voice monitoring.", admin_only=True),
    MenuPermission("menu.admin.scheduled_tasks", "Scheduled Tasks", "Administration", "Access scheduled task administration.", admin_only=True),
    MenuPermission("menu.admin.cron_calendar", "Cron Calendar", "Administration", "View the scheduled task calendar.", admin_only=True),
    MenuPermission("menu.admin.backup_history", "Backup History", "Administration", "Access backup history.", admin_only=True),
    MenuPermission("menu.admin.backup_summary", "Backup Summary", "Administration", "Access backup summary.", admin_only=True),
    MenuPermission("menu.admin.message_templates", "Message Templates", "Administration", "Manage message templates.", admin_only=True),
    MenuPermission("menu.admin.holidays", "Holidays", "Administration", "Manage holiday closure periods used by message templates and bookings.", admin_only=True),
    MenuPermission("menu.admin.forms", "Forms administration", "Administration", "Manage forms and their company and user assignments.", admin_only=True),
    MenuPermission("menu.admin.tag_exclusions", "AI tag exclusions", "Administration", "Manage ticket and knowledge-base AI tag exclusions.", admin_only=True),
    MenuPermission("menu.admin.tag_synonyms", "AI tag synonyms", "Administration", "Merge variant ticket and knowledge-base AI tags into canonical tags.", admin_only=True),
    MenuPermission("menu.admin.tray", "Tray administration", "Administration", "View and manage tray devices, installers, branding, diagnostics, and ticket questions.", admin_only=True),
    MenuPermission("menu.admin.webhooks", "Webhooks", "Administration", "Monitor and manage webhooks.", admin_only=True),
    MenuPermission("menu.admin.api_keys", "API Keys", "Administration", "Manage API keys.", admin_only=True),
    MenuPermission("menu.admin.modules", "Modules", "Administration", "Manage integration modules.", admin_only=True),
    MenuPermission("menu.admin.feature_packs", "Feature Packs", "Administration", "Manage feature packs.", admin_only=True),
    MenuPermission("menu.admin.roles", "Roles", "Administration", "Manage roles and permissions.", admin_only=True),
    MenuPermission(
        "menu.admin.technician",
        "Technician",
        "Administration",
        "Switch between all companies, and open tickets, staff and other helpdesk records of every company. Only give this to your own technicians.",
        ("company.switch_all", HELPDESK_TECHNICIAN_PERMISSION),
        None,
        True,
    ),
    MenuPermission("menu.admin.change_log", "Change Log", "Administration", "View application change logs.", admin_only=True),
    MenuPermission("menu.admin.audit_trail", "Audit Trail", "Administration", "View audit logs.", ("audit.view",), None, True),
    MenuPermission("menu.admin.company", "Company admin", "Administration", "Manage company administration settings.", ("company.admin", "company.manage", "membership.manage"), "is_admin"),
)

MENU_PERMISSION_MAP = {item.key: item for item in MENU_PERMISSIONS}
LEGACY_TO_MENU: dict[str, list[tuple[str, AccessLevel]]] = {}
for item in MENU_PERMISSIONS:
    for legacy in item.legacy_permissions:
        level: AccessLevel = "write" if any(part in legacy for part in ("manage", "order", "admin", "edit")) else "read"
        LEGACY_TO_MENU.setdefault(legacy, []).append((item.key, level))

# Roles stored as an old permission list keep the menus this grant always gave
# them. Mapping it to the Technician switch would add company switching.
LEGACY_TO_MENU[HELPDESK_TECHNICIAN_PERMISSION] = [("menu.tickets", "read"), ("menu.reporting", "read")]

# The former cart permission grants purchasing, which now belongs to Shop write access.
LEGACY_TO_MENU.setdefault("cart.access", []).append(("menu.shop", "write"))


def catalogue_for_api() -> list[dict[str, Any]]:
    return [
        asdict(item) | {"levels": list(_access_levels_for_permission(item.key))}
        for item in MENU_PERMISSIONS
    ]


def _access_levels_for_permission(key: str) -> tuple[AccessLevel, ...]:
    if key in BOOLEAN_MENU_PERMISSIONS:
        return ("none", "write")
    return ACCESS_LEVELS


def normalize_access_level(value: Any) -> AccessLevel:
    value_str = str(value or "none").strip().lower().replace("-", "_")
    aliases = {
        "no_access": "none",
        "no access": "none",
        "readonly": "read",
        "read_only": "read",
        "read only": "read",
        "read/write": "write",
        "read_write": "write",
        "read write": "write",
        "rw": "write",
    }
    value_str = aliases.get(value_str, value_str)
    if value_str not in ACCESS_LEVELS:
        raise ValueError(f"Invalid menu permission level: {value}")
    return value_str  # type: ignore[return-value]


def normalize_menu_permission_level(key: str, value: Any) -> AccessLevel:
    if key in COMMERCE_MENU_PERMISSIONS:
        value = {"mine": "read", "all": "write"}.get(str(value).strip().lower(), value)
    level = normalize_access_level(value)
    if key in BOOLEAN_MENU_PERMISSIONS and level == "read":
        return "write"
    return level


def merge_access(existing: AccessLevel, new: AccessLevel) -> AccessLevel:
    rank = {"none": 0, "read": 1, "write": 2}
    return new if rank[new] > rank[existing] else existing


def normalize_menu_permissions(raw: Any) -> dict[str, AccessLevel]:
    """Normalize dict or legacy list permissions into a full menu permission map."""
    normalized: dict[str, AccessLevel] = {item.key: "none" for item in MENU_PERMISSIONS}
    if not raw:
        return normalized

    if isinstance(raw, dict):
        source = raw.get("menu") if isinstance(raw.get("menu"), dict) else raw
        for key, value in source.items():
            if key in MENU_PERMISSION_MAP:
                normalized[key] = normalize_menu_permission_level(key, value)
        for target_key, former_key in COMPATIBILITY_PERMISSION_MAP.items():
            if target_key not in source and former_key in source:
                normalized[target_key] = normalized[former_key]
        # Also accept a legacy list nested under permissions for compatibility.
        legacy = raw.get("legacy") or raw.get("permissions")
        if isinstance(legacy, list):
            legacy_map = normalize_menu_permissions(legacy)
            for key, level in legacy_map.items():
                if key == "menu.shop" and key in source:
                    continue
                normalized[key] = merge_access(normalized[key], normalize_menu_permission_level(key, level))
        return normalized

    if isinstance(raw, list):
        for permission in raw:
            if not isinstance(permission, str):
                continue
            if permission in MENU_PERMISSION_MAP:
                normalized[permission] = merge_access(normalized[permission], normalize_menu_permission_level(permission, "write"))
                continue
            mapped_items = LEGACY_TO_MENU.get(permission, [])
            for key, level in mapped_items:
                normalized[key] = merge_access(normalized[key], normalize_menu_permission_level(key, level))
        return normalized

    return normalized


def compact_menu_permissions(raw: Any) -> dict[str, AccessLevel]:
    return {key: level for key, level in normalize_menu_permissions(raw).items() if level != "none"}


def _stores_explicit_permission(raw: Any, permission: str) -> bool:
    """Return whether an old permission list, bare or nested, names *permission*."""
    if isinstance(raw, dict):
        raw = raw.get("legacy") or raw.get("permissions")
    return isinstance(raw, list) and permission in raw


def menu_permissions_to_legacy(menu_permissions: Any) -> list[str]:
    normalized = normalize_menu_permissions(menu_permissions)
    legacy: set[str] = set()
    for item in MENU_PERMISSIONS:
        level = normalized.get(item.key, "none")
        if level == "none":
            continue
        if item.legacy_permissions:
            if level == "write":
                legacy.update(item.legacy_permissions)
            else:
                legacy.update(p for p in item.legacy_permissions if not any(part in p for part in ("manage", "order", "admin", "edit")))
    if _stores_explicit_permission(menu_permissions, HELPDESK_TECHNICIAN_PERMISSION):
        legacy.add(HELPDESK_TECHNICIAN_PERMISSION)
    return sorted(legacy)


def menu_has_access(menu_access: dict[str, Any] | None, key: str, *, write: bool = False) -> bool:
    if not menu_access:
        return False
    level = normalize_menu_permission_level(key, menu_access.get(key, "none"))
    return level == "write" if write else level in {"read", "write"}


def menu_permission_is_explicit_no_access(raw: Any, key: str) -> bool:
    """Return whether a menu permission payload explicitly denies a menu key."""
    if isinstance(raw, dict):
        source = raw.get("menu") if isinstance(raw.get("menu"), dict) else raw
        if key in source:
            return normalize_menu_permission_level(key, source.get(key)) == "none"
    return False


def build_menu_access_map(
    *,
    is_super_admin: bool,
    membership_data: dict[str, Any],
    is_helpdesk_technician: bool = False,
    has_issue_tracker_access: bool = False,
    has_marketing_access: bool = False,
) -> dict[str, str]:
    if is_super_admin:
        return {item.key: "write" for item in MENU_PERMISSIONS}

    raw_menu_permissions = membership_data.get("menu_permissions")
    role_menu_permissions = normalize_menu_permissions(raw_menu_permissions)
    menu_access = {item.key: role_menu_permissions.get(item.key, "none") for item in MENU_PERMISSIONS}
    explicitly_denied_menu_keys = {
        item.key
        for item in MENU_PERMISSIONS
        if menu_permission_is_explicit_no_access(raw_menu_permissions, item.key)
    }
    for key in explicitly_denied_menu_keys:
        menu_access[key] = "none"

    def promote(key: str, level: str = "write") -> None:
        if key in explicitly_denied_menu_keys:
            return
        rank = {"none": 0, "read": 1, "write": 2}
        if rank[level] > rank[menu_access.get(key, "none")]:
            menu_access[key] = level

    # Baseline authenticated pages remain readable unless explicitly controlled by a role.
    for key in ("menu.service_status", "menu.knowledge_base", "menu.admin.profile"):
        promote(key, "read")

    legacy_boolean_to_menu = {
        "can_access_shop": "menu.shop",
        "can_access_cart": "menu.shop",
        "can_access_orders": "menu.orders",
        "can_access_quotes": "menu.quotes",
        "can_access_forms": "menu.forms",
        "can_manage_assets": "menu.assets",
        "can_manage_licenses": "menu.m365.licenses",
        "can_manage_invoices": "menu.invoices",
        "can_manage_staff": "menu.staff",
        "can_view_compliance": "menu.compliance",
        "can_view_bcp": "menu.continuity",
        "can_view_m365_best_practices": "menu.m365.best_practices",
        "can_view_compliance_checks": "menu.compliance_checks",
        "can_manage_compliance_checks": "menu.compliance_checks.library",
        "can_view_m365_user_mailboxes": "menu.m365.user_mailboxes",
        "can_view_m365_shared_mailboxes": "menu.m365.shared_mailboxes",
        "can_access_chat": "menu.chat",
        "is_admin": "menu.admin.company",
    }
    for boolean_key, menu_key in legacy_boolean_to_menu.items():
        if menu_key in COMMERCE_MENU_PERMISSIONS and isinstance(raw_menu_permissions, dict):
            continue
        if membership_data.get(boolean_key):
            if menu_key == "menu.shop":
                # A role's Shop level is authoritative over stale membership flags.
                source = raw_menu_permissions or {}
                if isinstance(source, dict):
                    source = source["menu"] if isinstance(source.get("menu"), dict) else source
                    if "menu.shop" in source:
                        continue
                promote(menu_key, "write" if boolean_key == "can_access_cart" else "read")
                continue
            promote(menu_key, "write" if boolean_key.startswith("can_manage") or boolean_key == "is_admin" else "read")

    # Pre-catalogue membership booleans receive the same compatibility-only
    # preservation as sparse role payloads. Explicit feature denials still win
    # through ``promote`` and newly saved roles contain every feature key.
    if membership_data.get("can_manage_assets"):
        for key in (
            "menu.documentation_search", "menu.asset_photos",
            "menu.asset_relationships", "menu.processes", "menu.expirations",
            "menu.websites", "menu.applications",
        ):
            promote(key, "write")
    if membership_data.get("is_admin"):
        promote("menu.credentials", "write")
        promote("menu.credential_sharing", "write")

    if membership_data.get("can_manage_licenses"):
        promote("menu.m365.configuration", "write")
    if membership_data.get("can_manage_licenses") and membership_data.get("can_access_cart"):
        promote("menu.subscriptions", "write")
    if is_helpdesk_technician:
        promote("menu.reporting", "write")
    if has_issue_tracker_access:
        promote("menu.issues", "write")
    if has_marketing_access:
        promote("menu.marketing", "write")
    if int(membership_data.get("staff_permission") or 0) > 0:
        promote("menu.staff", "write")
    else:
        # Staff role permissions control what a member may do, but the company
        # membership scope controls whether they may see any staff at all.
        # Never let a role's Read/Write setting grant staff access when the
        # member has neither Department nor All staff access.
        menu_access["menu.staff"] = "none"

    return menu_access


def membership_menu_can(
    user: dict[str, Any],
    membership: dict[str, Any] | None,
    key: str,
    *,
    write: bool = False,
) -> bool:
    if user.get("is_super_admin"):
        return True
    menu_access = build_menu_access_map(
        is_super_admin=False,
        membership_data=membership or {},
    )
    return menu_has_access(menu_access, key, write=write)
