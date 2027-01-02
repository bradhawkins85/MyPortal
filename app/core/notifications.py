from __future__ import annotations

from collections.abc import Iterable

DEFAULT_NOTIFICATION_EVENTS: dict[str, dict[str, object]] = {
    "general": {
        "display_name": "General updates",
        "description": "Announcements and broad system messages shared with all users.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "shop.order_submitted": {
        "display_name": "Shop order submitted",
        "description": "Created whenever a customer successfully submits an order.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "shop.order_cancelled": {
        "display_name": "Shop order cancelled",
        "description": "Issued when a submitted shop order is cancelled or voided.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "shop.quote_response": {
        "display_name": "Quote accepted or declined",
        "description": "Sent to a quote's creator and assignee when the customer accepts, declines or asks about it.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "shop.shipping_status_updated": {
        "display_name": "Shop shipping status updated",
        "description": "Alerts on changes to shipping status or tracking milestones.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "shop.stock_notification": {
        "display_name": "Shop stock notifications",
        "description": "Signals when product stock moves between in-stock and out-of-stock states.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "m365.standard_drift": {
        "display_name": "Microsoft 365 standard drift",
        "description": "Raised when a tenant drifts from a policy standard in alert mode, or remediation fails.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "m365.out_of_office_failed": {
        "display_name": "Scheduled out-of-office reply not set",
        "description": "Sent to the person who scheduled an out-of-office reply when it could not be set for everyone in Microsoft 365.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "assets.power_on": {
        "display_name": "Device came online",
        "description": (
            "Sent when a device with a power-on alert comes back online. "
            "Who is told, and how, is chosen on each asset's page, not here."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": True,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": False,
        "module_actions": [],
    },
    "tickets.created": {
        "display_name": "Ticket created",
        "description": "Sent to the requester when a new support ticket is opened.",
        "message_template": "Your ticket #{{ ticket.ticket_number }} has been created: {{ ticket.subject }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "staff.onboarding.approval_requested": {
        "display_name": "Staff onboarding approval requested",
        "description": "Sent to onboarding approvers when a staff onboarding request needs approval.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "staff.m365.onedrive_export.completed": {
        "display_name": "OneDrive export completed",
        "description": "Sent when a background OneDrive export finishes successfully.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "staff.m365.onedrive_export.failed": {
        "display_name": "OneDrive export failed",
        "description": "Sent when a background OneDrive export cannot complete.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "oncall.page": {
        "display_name": "On-call page",
        "description": "Sent to the technicians an escalation policy pages when a ticket needs a response out of hours, until someone replies, acknowledges it or the ticket closes.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": True,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "ai.report": {
        "display_name": "AI report needs attention",
        "description": "Sent to super admins when a scheduled AI report finds something of high importance.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "staff.offboarding.approval_requested": {
        "display_name": "Staff offboarding approval requested",
        "description": "Sent to offboarding approvers when a staff offboarding request needs approval.",
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "security.super_admin_added": {
        "display_name": "Security: new super admin",
        "description": (
            "Sent to super admins when someone is given super admin access."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": True,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "security.impersonation_started": {
        "display_name": "Security: someone signed in as another user",
        "description": (
            "Sent to super admins when a super admin starts impersonating another user."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": True,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "security.api_key_created": {
        "display_name": "Security: new API key",
        "description": (
            "Sent to super admins when an API key is created or replaced."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": True,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "security.access_refused": {
        "display_name": "Security: many records refused",
        "description": (
            "Sent to super admins when a person or API key is refused many different records in a short time, which can mean they are trying to open another company's data."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": True,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "email_security.check_dropped": {
        "display_name": "Email security: a domain got worse",
        "description": (
            "Sent to super admins when an email domain security check gets worse and no ticket was opened for it."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "access_review.update": {
        "display_name": "Access review: update",
        "description": (
            "Sent to super admins when a customer's access review is overdue, couldn't start, or finished with nothing "
            "to remove. Anything to remove opens a ticket instead."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "m365_sign_in.alert": {
        "display_name": "Microsoft 365: sign-in alert",
        "description": (
            "Sent to super admins when Microsoft 365 activity looks like an account takeover and no ticket was "
            "opened for it."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "m365_apps.alert": {
        "display_name": "Microsoft 365: app alert",
        "description": (
            "Sent to super admins when an app is added to a customer's Microsoft 365, or one on the app alert list is "
            "found there, and no ticket was opened for it."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "email_security.lookalike_found": {
        "display_name": "Email security: new lookalike domain",
        "description": (
            "Sent to super admins when someone registers a domain that looks like a company's own and can receive email."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": False,
        "default_channel_in_app": True,
        "default_channel_email": False,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
    "security.rmm_volume": {
        "display_name": "Security: unusual RMM activity",
        "description": (
            "Sent to super admins when one person runs scripts or commands on many devices within an hour."
        ),
        "message_template": "{{ message }}",
        "allow_channel_in_app": True,
        "allow_channel_email": True,
        "allow_channel_sms": True,
        "default_channel_in_app": True,
        "default_channel_email": True,
        "default_channel_sms": False,
        "is_user_visible": True,
        "module_actions": [],
    },
}

DEFAULT_NOTIFICATION_EVENT_TYPES: list[str] = list(DEFAULT_NOTIFICATION_EVENTS.keys())


def merge_event_types(*collections: Iterable[str] | None) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for collection in collections:
        if not collection:
            continue
        for raw in collection:
            if not raw:
                continue
            value = str(raw).strip()
            if not value or value in seen:
                continue
            seen.add(value)
            ordered.append(value)
    return sorted(ordered)
