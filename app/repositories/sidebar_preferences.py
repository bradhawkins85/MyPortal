from __future__ import annotations

import json
from typing import Any

from app.core.database import db

PROTECTED_MENU_KEYS: set[str] = {"/admin/profile"}
ALLOWED_GROUP_ICONS: set[str] = {
    "folder",
    "shop",
    "briefcase",
    "grid",
    "star",
    "users",
    "support",
    "server",
    "shield",
    "chart",
    "settings",
    "automation",
    "phone",
    "history",
    "calendar",
    "monitor",
}

# Bumped whenever the shipped default layout changes shape. Saved preferences
# carry the version they were written against so legacy (pre-grouping) rows
# can be upgraded to the grouped default instead of staying a flat list.
SIDEBAR_LAYOUT_VERSION = 1

# The default left menu. Keys are the sidebar hrefs (or ``data-menu-key``
# values). Items a user cannot access are simply absent from their sidebar, and
# groups left with no accessible items are not rendered, so one layout serves
# every role. Menu entries not listed here fall to the bottom, ungrouped.
_DEFAULT_LAYOUT: tuple[tuple[str, ...] | tuple[str, str, str, tuple[str, ...]], ...] = (
    ("/",),
    ("/notifications",),
    # Opens a dialog rather than a page, so layout.js keys it by its label.
    ("label:find anything",),
    ("/chat",),
    (
        "__group__:default-support",
        "Support",
        "support",
        (
            "/tickets",
            "/admin/tickets",
            "/service-catalog",
            "/admin/service-catalog",
            "/admin/issues",
            "/admin/sms",
            "/admin/csat",
            "/service-status",
            "/knowledge-base",
            "/downloads",
            "/documentation-search",
            "/forms",
            "/help",
        ),
    ),
    (
        "__group__:default-delivery",
        "Scheduling & Projects",
        "calendar",
        (
            "/admin/schedule",
            "/admin/on-call",
            "/admin/projects",
            "/admin/changes",
            "/admin/utilisation",
        ),
    ),
    (
        "__group__:default-commerce",
        "Sales & Billing",
        "shop",
        (
            "/shop",
            "/quotes",
            "/orders",
            "/invoices",
            "/prepaid-hours",
            "/subscriptions",
            "/admin/agreements",
            "/admin/marketing",
        ),
    ),
    ("/m365",),
    (
        "__group__:default-infrastructure",
        "Assets & Network",
        "server",
        (
            "/assets",
            "/applications",
            "/devices",
            "/ipam",
            "/racks",
            "/network-map",
            "/backups",
            "/websites",
            "/expirations",
        ),
    ),
    (
        "__group__:default-monitoring",
        "Monitoring",
        "monitor",
        (
            "/rmm/findings",
            "/rmm/wallboard",
            "/rmm/wallboard/links",
            "/health-checks",
            "/health-checks/detections",
            "/rmm/checks",
            "/rmm/availability",
            "/rmm/disk-space",
            "/rmm/recovery-keys",
            "/rmm/admin-passwords",
            "/rmm/event-logs",
            "/rmm/patching",
            "/rmm/software",
            "/rmm/vulnerabilities",
            "/rmm/scripts",
            "/rmm/remote-control",
            "/rmm/maintenance",
        ),
    ),
    (
        "__group__:default-company",
        "Company",
        "briefcase",
        (
            "/staff",
            "/processes",
            "/talk-contacts",
            "/shared-credentials",
            "/voice-monitor",
        ),
    ),
    (
        "__group__:default-security",
        "Security & Compliance",
        "shield",
        (
            "/compliance",
            "/compliance-checks",
            "/access-reviews",
            "/bcp",
            "/defender",
            "/shodan",
            "/dmarc",
            "/email-security",
        ),
    ),
    (
        "__group__:default-reports",
        "Reports",
        "chart",
        (
            "/reports/company-overview",
            "/reporting",
            "/admin/backup-summary",
        ),
    ),
    ("/admin/profile",),
    (
        "__group__:default-admin",
        "Administration",
        "settings",
        (
            "/admin/companies",
            "/admin/tags",
            "/admin/client-onboarding",
            "/admin/users",
            "/admin/roles",
            "/admin/sessions",
            "/admin/impersonation",
            "/admin/anonymisation",
            "/admin/approvals",
            "/admin/custom-forms",
            "/admin/api-keys",
            "/admin/modules",
            "/admin/feature-packs",
            "/admin/system-updates",
            "/admin/fail2ban",
            "/admin/shodan",
            "/admin/env-checker",
            "/admin/tray",
        ),
    ),
    (
        "__group__:default-automation",
        "Automation & AI",
        "automation",
        (
            "/admin/scheduled-tasks",
            "/admin/webhooks",
            "/admin/message-templates",
            "/admin/holidays",
            "/admin/rag",
            "/admin/ai-insights",
            "/admin/ai-tuning",
            "/admin/ai-quality",
            "/admin/llm-usage",
            "/admin/chat/ai-tag-synonyms",
        ),
    ),
    (
        "__group__:default-calls",
        "Calls & Voice",
        "phone",
        (
            "/admin/calls",
            "/admin/call-recordings",
            "/admin/voice-monitor",
        ),
    ),
    (
        "__group__:default-logs",
        "Logs & History",
        "history",
        (
            "/admin/required-logs",
            "/admin/backup-jobs",
            "/admin/change-log",
            "/admin/audit-logs",
        ),
    ),
)


ROLE_SWITCHER_DISPLAY_MODES = ("full", "icon", "hidden")
# Top-menu label modes. "always" (the default) keeps the labels visible at
# every resolution. "fit" collapses the top menu to icons only (with hover
# tooltips) when the labelled menu would overflow the screen. "auto" was the
# old default and was saved for every user, so it cannot be told apart from a
# deliberate choice: it is read as the new default, "always".
TOP_MENU_LABEL_MODES = ("always", "fit")
DEFAULT_TOP_MENU_LABELS = "always"
# The left menu suits every role: the full set of links does not fit across a
# single row. The top menu stays available as a choice in My Profile.
DEFAULT_NAVIGATION_STYLE = "sidebar"


def build_default_sidebar_preferences() -> dict[str, Any]:
    """Return a fresh copy of the default, logically grouped left menu."""

    order: list[str] = []
    groups: list[dict[str, Any]] = []
    for entry in _DEFAULT_LAYOUT:
        order.append(entry[0])
        if len(entry) == 4:
            group_id, label, icon, items = entry  # type: ignore[misc]
            groups.append({"id": group_id, "label": label, "icon": icon, "items": list(items)})
    return {
        "version": SIDEBAR_LAYOUT_VERSION,
        "navigation_style": DEFAULT_NAVIGATION_STYLE,
        "role_switcher_display": "full",
        "top_menu_labels": DEFAULT_TOP_MENU_LABELS,
        "order": order,
        "hidden": [],
        "groups": groups,
    }


def default_group_ids() -> list[str]:
    return [group["id"] for group in build_default_sidebar_preferences()["groups"]]


def _normalise_menu_key(value: Any) -> str:
    key = str(value or "").strip()
    if not key:
        return ""
    return key[:120]


def _coerce_preferences(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {
            "version": SIDEBAR_LAYOUT_VERSION,
            "navigation_style": DEFAULT_NAVIGATION_STYLE,
            "role_switcher_display": "full",
            "top_menu_labels": DEFAULT_TOP_MENU_LABELS,
            "order": [],
            "hidden": [],
            "groups": [],
        }

    navigation_style = "top" if payload.get("navigation_style") == "top" else DEFAULT_NAVIGATION_STYLE
    # Only super admins see the role switcher: a full selector, a compact icon
    # drop-down, or hidden entirely.
    role_switcher_display = payload.get("role_switcher_display")
    if role_switcher_display not in ROLE_SWITCHER_DISPLAY_MODES:
        role_switcher_display = "full"
    # Labels show at every resolution unless the user chose to fit the menu
    # to the available space.
    top_menu_labels = payload.get("top_menu_labels")
    if top_menu_labels not in TOP_MENU_LABEL_MODES:
        top_menu_labels = DEFAULT_TOP_MENU_LABELS

    order_values = payload.get("order") if isinstance(payload.get("order"), list) else []
    hidden_values = payload.get("hidden") if isinstance(payload.get("hidden"), list) else []

    order: list[str] = []
    hidden: list[str] = []
    seen_order: set[str] = set()
    seen_hidden: set[str] = set()

    for entry in order_values:
        key = _normalise_menu_key(entry)
        if key and key not in seen_order:
            seen_order.add(key)
            order.append(key)

    for entry in hidden_values:
        key = _normalise_menu_key(entry)
        if key and key not in seen_hidden:
            seen_hidden.add(key)
            hidden.append(key)

    hidden = [key for key in hidden if key not in PROTECTED_MENU_KEYS]

    groups: list[dict[str, Any]] = []
    seen_groups: set[str] = set()
    assigned_items: set[str] = set()
    raw_groups = payload.get("groups") if isinstance(payload.get("groups"), list) else []
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            continue
        group_id = _normalise_menu_key(raw_group.get("id"))
        if not group_id.startswith("__group__:") or group_id in seen_groups:
            continue
        label = str(raw_group.get("label") or "").strip()[:60]
        if not label:
            continue
        icon = str(raw_group.get("icon") or "folder").strip().lower()
        if icon not in ALLOWED_GROUP_ICONS:
            icon = "folder"
        items: list[str] = []
        raw_items = raw_group.get("items") if isinstance(raw_group.get("items"), list) else []
        for raw_item in raw_items:
            item = _normalise_menu_key(raw_item)
            if (
                item
                and item not in assigned_items
                and item not in PROTECTED_MENU_KEYS
                and not item.startswith("__group__:")
                and not item.startswith("__divider__:")
                and not item.startswith("__spacer__:")
            ):
                items.append(item)
                assigned_items.add(item)
        seen_groups.add(group_id)
        groups.append({"id": group_id, "label": label, "icon": icon, "items": items})

    # Group markers are useful in the order even if a client omitted them.
    for group in groups:
        if group["id"] not in seen_order:
            order.append(group["id"])

    return {
        "version": SIDEBAR_LAYOUT_VERSION,
        "navigation_style": navigation_style,
        "role_switcher_display": role_switcher_display,
        "top_menu_labels": top_menu_labels,
        "order": order,
        "hidden": hidden,
        "groups": groups,
    }


def resolve_stored_preferences(payload: Any) -> dict[str, Any]:
    """Turn a stored preferences document into the layout the sidebar uses.

    Users who never customised the menu get the grouped default. Rows saved
    before grouping existed (no ``version`` and no groups) were only ever a
    flat order plus hidden items, so they are upgraded to the default layout
    while keeping the links the user chose to hide.
    """

    if not isinstance(payload, dict) or not payload:
        return build_default_sidebar_preferences()
    coerced = _coerce_preferences(payload)
    if "version" not in payload and not coerced["groups"]:
        defaults = build_default_sidebar_preferences()
        defaults["hidden"] = coerced["hidden"]
        return defaults
    _place_new_default_items(coerced)
    return coerced


def _place_new_default_items(preferences: dict[str, Any]) -> None:
    """Put menu entries added to the default layout into their default group.

    A key absent from a saved layout's order, hidden list and groups was
    added after the user saved it. When the user still has the default group
    that owns it, it joins that group after its default predecessor instead
    of falling to the bottom of the menu ungrouped. A whole group added to
    the default layout is added too, unless the user removed the default
    groups or already placed one of its links.
    """

    known = set(preferences["order"]) | set(preferences["hidden"])
    groups_by_id = {group["id"]: group for group in preferences["groups"]}
    for group in groups_by_id.values():
        known.update(group["items"])
    previous_group: str | None = None
    for default_group in build_default_sidebar_preferences()["groups"]:
        target = groups_by_id.get(default_group["id"])
        if target is None:
            if previous_group is not None and known.isdisjoint([default_group["id"], *default_group["items"]]):
                order = preferences["order"]
                order.insert(order.index(previous_group) + 1, default_group["id"])
                preferences["groups"].append(default_group)
                groups_by_id[default_group["id"]] = default_group
                known.update([default_group["id"], *default_group["items"]])
                previous_group = default_group["id"]
            continue
        previous_group = default_group["id"]
        previous: str | None = None
        for item in default_group["items"]:
            if item not in known:
                index = target["items"].index(previous) + 1 if previous in target["items"] else len(target["items"])
                target["items"].insert(index, item)
                known.add(item)
            previous = item


async def get_user_sidebar_preferences(user_id: int) -> dict[str, Any]:
    row = await db.fetch_one(
        """
        SELECT preferences_json
        FROM user_sidebar_preferences
        WHERE user_id = %s
        """,
        (user_id,),
    )
    if not row:
        return build_default_sidebar_preferences()

    raw_preferences = row.get("preferences_json")
    parsed: Any
    if isinstance(raw_preferences, str):
        try:
            parsed = json.loads(raw_preferences)
        except json.JSONDecodeError:
            parsed = {}
    else:
        parsed = raw_preferences

    return resolve_stored_preferences(parsed)


async def reset_user_sidebar_preferences(user_id: int) -> dict[str, Any]:
    """Drop the user's saved layout so they follow the shipped default again.

    Deleting (rather than saving a copy of the default) means later changes to
    the default layout reach this user too.
    """

    await db.execute(
        "DELETE FROM user_sidebar_preferences WHERE user_id = %s",
        (user_id,),
    )
    return build_default_sidebar_preferences()


async def upsert_user_sidebar_preferences(
    user_id: int,
    preferences: dict[str, Any],
) -> dict[str, Any]:
    safe_preferences = _coerce_preferences(preferences)
    payload = json.dumps(safe_preferences)

    await db.execute(
        """
        INSERT INTO user_sidebar_preferences (user_id, preferences_json)
        VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE
            preferences_json = VALUES(preferences_json),
            updated_at = CURRENT_TIMESTAMP
        """,
        (user_id, payload),
    )

    return safe_preferences
