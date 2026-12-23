"""SMTP2Go API service for enhanced email delivery and tracking.

Provides functionality for:
- Sending emails via SMTP2Go API
- Processing webhooks for delivery, open, and click events
- Tracking email status and events
- Pre-defined email templates for common use cases
"""

from __future__ import annotations

import asyncio
import base64
from collections import Counter, deque
from email.utils import formataddr, getaddresses
from html import escape as html_escape
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from app.services.monitored_http import monitored_client
from app.services.module_gate import require_module_enabled
from loguru import logger

from app.core.config import get_settings
from app.services.email_sender import resolve_sender
from app.services import module_runtime as module_runtime_service
from app.core.database import db


class SMTP2GoError(Exception):
    """Raised when SMTP2Go API request fails."""


# These in-memory observability stores intentionally trade durability for the
# smallest possible implementation surface. They expose recent retry / follow-up
# state in the local worker process for operators, but they are not used for
# correctness and are not shared across multiple workers or restarts.
_DELIVERY_QUEUE_EVENTS: deque[dict[str, Any]] = deque(maxlen=100)
_PENDING_NOT_ENGAGED_KEYS: set[str] = set()


# Email payload templates for common use cases
EmailTemplateType = Literal[
    "password_reset",
    "invoice",
    "alert",
    "notification",
    "ticket_reply",
    "welcome",
]

EMAIL_TEMPLATES: dict[EmailTemplateType, dict[str, Any]] = {
    "password_reset": {
        "subject_template": "Password Reset Request",
        "recommended_fields": ["recipient_name", "reset_link", "expiry_time"],
        "example_payload": {
            "recipients": ["user@example.com"],
            "subject": "Password Reset Request",
            "html": "<p>Hello {recipient_name},</p><p>Click here to reset your password: <a href='{reset_link}'>Reset Password</a></p><p>This link expires in {expiry_time}.</p>",
            "text": "Hello {recipient_name},\n\nClick here to reset your password: {reset_link}\n\nThis link expires in {expiry_time}.",
        },
        "description": "Template for password reset emails with secure reset link",
    },
    "invoice": {
        "subject_template": "Invoice #{invoice_number} - {company_name}",
        "recommended_fields": ["invoice_number", "company_name", "amount", "due_date", "invoice_link"],
        "example_payload": {
            "recipients": ["customer@example.com"],
            "subject": "Invoice #{invoice_number} - {company_name}",
            "html": "<p>Dear Customer,</p><p>Please find your invoice #{invoice_number} for ${amount}.</p><p>Due date: {due_date}</p><p><a href='{invoice_link}'>View Invoice</a></p>",
            "text": "Dear Customer,\n\nPlease find your invoice #{invoice_number} for ${amount}.\n\nDue date: {due_date}\n\nView Invoice: {invoice_link}",
        },
        "description": "Template for invoice notification emails",
    },
    "alert": {
        "subject_template": "Alert: {alert_type}",
        "recommended_fields": ["alert_type", "alert_message", "severity", "timestamp", "action_link"],
        "example_payload": {
            "recipients": ["admin@example.com"],
            "subject": "Alert: {alert_type}",
            "html": "<p><strong>{alert_type}</strong></p><p>Severity: {severity}</p><p>{alert_message}</p><p>Time: {timestamp}</p><p><a href='{action_link}'>Take Action</a></p>",
            "text": "{alert_type}\n\nSeverity: {severity}\n\n{alert_message}\n\nTime: {timestamp}\n\nTake Action: {action_link}",
        },
        "description": "Template for system alerts and notifications",
    },
    "notification": {
        "subject_template": "Notification: {title}",
        "recommended_fields": ["title", "message", "action_text", "action_link"],
        "example_payload": {
            "recipients": ["user@example.com"],
            "subject": "Notification: {title}",
            "html": "<p><strong>{title}</strong></p><p>{message}</p><p><a href='{action_link}'>{action_text}</a></p>",
            "text": "{title}\n\n{message}\n\n{action_text}: {action_link}",
        },
        "description": "General purpose notification template",
    },
    "ticket_reply": {
        "subject_template": "Re: Ticket #{ticket_id} - {ticket_subject}",
        "recommended_fields": ["ticket_id", "ticket_subject", "reply_content", "reply_author", "ticket_link"],
        "example_payload": {
            "recipients": ["customer@example.com"],
            "subject": "Re: Ticket #{ticket_id} - {ticket_subject}",
            "html": "<p>{reply_author} replied to your ticket:</p><div>{reply_content}</div><p><a href='{ticket_link}'>View Ticket</a></p>",
            "text": "{reply_author} replied to your ticket:\n\n{reply_content}\n\nView Ticket: {ticket_link}",
        },
        "description": "Template for support ticket reply notifications",
    },
    "welcome": {
        "subject_template": "Welcome to {company_name}!",
        "recommended_fields": ["recipient_name", "company_name", "login_link", "support_email"],
        "example_payload": {
            "recipients": ["newuser@example.com"],
            "subject": "Welcome to {company_name}!",
            "html": "<p>Hello {recipient_name},</p><p>Welcome to {company_name}!</p><p><a href='{login_link}'>Get Started</a></p><p>Need help? Contact us at {support_email}</p>",
            "text": "Hello {recipient_name},\n\nWelcome to {company_name}!\n\nGet Started: {login_link}\n\nNeed help? Contact us at {support_email}",
        },
        "description": "Template for new user welcome emails",
    },
}


def generate_tracking_id() -> str:
    """Generate a unique tracking ID for email tracking.
    
    Returns a URL-safe random token.
    """
    return secrets.token_urlsafe(32)


def coerce_int(value: Any, default: int, *, minimum: int = 0) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        resolved = default
    return max(minimum, resolved)


def _record_delivery_queue_event(
    *,
    status: str,
    subject: str,
    recipients: list[str],
    attempt: int,
    retry_after_seconds: int | None = None,
    error: str | None = None,
) -> None:
    _DELIVERY_QUEUE_EVENTS.appendleft(
        {
            "status": status,
            "subject": subject,
            "recipients": list(recipients),
            "attempt": attempt,
            "retry_after_seconds": retry_after_seconds,
            "error": error,
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        }
    )


def get_delivery_queue_status() -> dict[str, Any]:
    """Return a lightweight recent-delivery queue summary for the admin UI."""

    recent = list(_DELIVERY_QUEUE_EVENTS)
    counts = Counter(str(item.get("status") or "unknown") for item in recent)
    return {
        "summary": {
            "recent_total": len(recent),
            "sent": counts.get("sent", 0),
            "retry_wait": counts.get("retry_wait", 0),
            "failed": counts.get("failed", 0),
            "queued_not_engaged_checks": len(_PENDING_NOT_ENGAGED_KEYS),
        },
        "recent": recent[:25],
    }


def _extract_nested_mapping(data: dict[str, Any], key: str) -> dict[str, Any]:
    nested = data.get(key)
    return nested if isinstance(nested, dict) else {}


def _extract_geo_value(event_data: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if "." in key:
            head, _, tail = key.partition(".")
            nested = _extract_nested_mapping(event_data, head)
            value = nested.get(tail)
        else:
            value = event_data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _classify_device_type(user_agent: str | None) -> str | None:
    text = str(user_agent or "").strip().lower()
    if not text:
        return None
    if any(token in text for token in ("ipad", "tablet")):
        return "tablet"
    if any(token in text for token in ("iphone", "android", "mobile")):
        return "mobile"
    return "desktop"


def _classify_email_client(user_agent: str | None) -> str | None:
    text = str(user_agent or "").strip().lower()
    if not text:
        return None
    client_patterns = (
        ("outlook", "Outlook"),
        ("gmail", "Gmail"),
        ("googleimageproxy", "Gmail"),
        ("applewebkit", "Apple Mail"),
        ("thunderbird", "Thunderbird"),
        ("yahoo", "Yahoo Mail"),
        ("postbox", "Postbox"),
        ("spark", "Spark"),
    )
    for token, label in client_patterns:
        if token in text:
            return label
    return "Other"


def extract_engagement_dimensions(
    event_data: dict[str, Any] | None,
    *,
    user_agent: str | None = None,
) -> dict[str, str | None]:
    """Return geo/device/client engagement dimensions from webhook data."""

    payload = event_data if isinstance(event_data, dict) else {}
    resolved_user_agent = (
        user_agent
        or payload.get("user-agent")
        or payload.get("user_agent")
        or payload.get("ua")
    )
    country = _extract_geo_value(payload, "country", "geo.country", "geoip_country")
    region = _extract_geo_value(payload, "region", "geo.region", "state", "geoip_region")
    city = _extract_geo_value(payload, "city", "geo.city", "geoip_city")
    geo = ", ".join(part for part in (city, region, country) if part) or None
    return {
        "device": (
            _extract_geo_value(payload, "device", "device_type")
            or _classify_device_type(resolved_user_agent)
        ),
        "client": (
            _extract_geo_value(payload, "client", "client_name", "mail_client")
            or _classify_email_client(resolved_user_agent)
        ),
        "geo": geo,
        "country": country,
        "region": region,
        "city": city,
    }


def _parse_smtp2go_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def select_ab_test_winner(campaign: dict[str, Any] | None) -> dict[str, Any]:
    """Choose the current winner for an SMTP2Go A/B campaign definition."""

    campaign_data = campaign if isinstance(campaign, dict) else {}
    variants = campaign_data.get("variants")
    if not isinstance(variants, list):
        variants = []
    metric = str(campaign_data.get("winner_metric") or "click_rate").strip() or "click_rate"
    minimum_sample_size = coerce_int(
        campaign_data.get("minimum_sample_size"), 25, minimum=1
    )
    scored_variants: list[dict[str, Any]] = []

    for raw_variant in variants:
        if not isinstance(raw_variant, dict):
            continue
        variant = dict(raw_variant)
        delivered = coerce_int(variant.get("delivered"), 0)
        sent = coerce_int(variant.get("sent"), delivered)
        opens = coerce_int(variant.get("opened"), 0)
        clicks = coerce_int(variant.get("clicked"), 0)
        bounces = coerce_int(variant.get("bounced"), 0)
        sample_size = max(delivered, sent)
        variant_metrics = {
            "open_rate": round((opens / sample_size) * 100, 2) if sample_size else 0.0,
            "click_rate": round((clicks / sample_size) * 100, 2) if sample_size else 0.0,
            "bounce_rate": round((bounces / sample_size) * 100, 2) if sample_size else 0.0,
        }
        variant["metrics"] = variant_metrics
        variant["sample_size"] = sample_size
        variant["eligible"] = sample_size >= minimum_sample_size
        scored_variants.append(variant)

    eligible = [variant for variant in scored_variants if variant.get("eligible")]
    winner = None
    if len(eligible) >= 2:
        winner = max(
            eligible,
            key=lambda variant: (
                float(variant.get("metrics", {}).get(metric, 0.0) or 0.0),
                int(variant.get("sample_size") or 0),
                -float(variant.get("metrics", {}).get("bounce_rate", 0.0) or 0.0),
            ),
        )

    return {
        "campaign_name": str(campaign_data.get("name") or "").strip(),
        "winner_metric": metric,
        "minimum_sample_size": minimum_sample_size,
        "winner": winner,
        "status": "winner_selected" if winner else "collecting_data",
        "variants": scored_variants,
    }


def evaluate_ab_campaigns(campaigns: Any) -> list[dict[str, Any]]:
    if not isinstance(campaigns, list):
        return []
    return [select_ab_test_winner(campaign) for campaign in campaigns if isinstance(campaign, dict)]


def build_engagement_automation_context(
    event_type: str,
    *,
    tracking_id: str,
    smtp2go_message_id: str | None,
    reply_id: int | None,
    recipient: str | None,
    event_data: dict[str, Any] | None,
    occurred_at: datetime,
    delay_seconds: int | None = None,
) -> dict[str, Any]:
    dimensions = extract_engagement_dimensions(event_data)
    return {
        "smtp2go": {
            "event": event_type,
            "tracking_id": tracking_id,
            "message_id": smtp2go_message_id,
            "reply_id": reply_id,
            "recipient": recipient,
            "occurred_at": occurred_at.isoformat(),
            "delay_seconds": delay_seconds,
            "dimensions": dimensions,
            "payload": dict(event_data or {}),
        }
    }


async def _trigger_engagement_automation(
    event_type: str,
    *,
    tracking_id: str,
    smtp2go_message_id: str | None,
    reply_id: int | None,
    recipient: str | None,
    event_data: dict[str, Any] | None,
    occurred_at: datetime,
    delay_seconds: int | None = None,
) -> list[dict[str, Any]]:
    from app.services import automations

    event_name = f"smtp2go.{event_type}"
    return await automations.handle_event(
        event_name,
        build_engagement_automation_context(
            event_type,
            tracking_id=tracking_id,
            smtp2go_message_id=smtp2go_message_id,
            reply_id=reply_id,
            recipient=recipient,
            event_data=event_data,
            occurred_at=occurred_at,
            delay_seconds=delay_seconds,
        ),
    )


async def _has_recent_engagement(
    *,
    tracking_id: str,
    occurred_after: datetime,
) -> bool:
    row = await db.fetch_one(
        """
        SELECT id
        FROM email_tracking_events
        WHERE tracking_id = :tracking_id
          AND event_type IN ('open', 'click')
          AND occurred_at >= :occurred_after
        LIMIT 1
        """,
        {"tracking_id": tracking_id, "occurred_after": occurred_after},
    )
    return row is not None


async def _schedule_not_engaged_follow_up(
    *,
    tracking_id: str,
    smtp2go_message_id: str | None,
    reply_id: int | None,
    recipient: str | None,
    event_data: dict[str, Any] | None,
    occurred_at: datetime,
    delay_seconds: int,
) -> bool:
    from app.services import background as background_service

    if not tracking_id or delay_seconds <= 0:
        return False

    task_key = f"{tracking_id}:{str(recipient or '').strip().lower()}"
    if task_key in _PENDING_NOT_ENGAGED_KEYS:
        return False

    async def _runner() -> dict[str, Any]:
        await asyncio.sleep(delay_seconds)
        if await _has_recent_engagement(
            tracking_id=tracking_id,
            occurred_after=occurred_at,
        ):
            return {"status": "engaged"}
        await _trigger_engagement_automation(
            "not_engaged",
            tracking_id=tracking_id,
            smtp2go_message_id=smtp2go_message_id,
            reply_id=reply_id,
            recipient=recipient,
            event_data=event_data,
            occurred_at=occurred_at,
            delay_seconds=delay_seconds,
        )
        return {"status": "not_engaged"}

    def _cleanup(_: Any) -> None:
        _PENDING_NOT_ENGAGED_KEYS.discard(task_key)

    try:
        _PENDING_NOT_ENGAGED_KEYS.add(task_key)
        background_service.queue_background_task(
            lambda: _runner(),
            task_id=f"smtp2go-not-engaged-{tracking_id}-{hash(task_key)}",
            description=f"smtp2go-not-engaged-{tracking_id}",
            on_complete=_cleanup,
            on_error=lambda exc: _cleanup(exc),
        )
    except Exception:
        _PENDING_NOT_ENGAGED_KEYS.discard(task_key)
        raise
    return True


def _extract_tracking_identifier(event_data: dict[str, Any] | None) -> str | None:
    """Extract a best-effort tracking identifier from webhook data.

    SMTP2Go may send different identifier keys depending on the webhook event
    type. This helper looks for the most common keys, including mixed-case
    variants, and returns a truncated value that fits within the database
    column limits.
    """
    if not isinstance(event_data, dict):
        return None

    candidate_keys = (
        "email_id",
        "emailid",
        "message-id",
        "Message-Id",
        "message_id",
        "Message-ID",
        "id",
    )

    for key in candidate_keys:
        value = event_data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:64]

    return None


def _normalise_inline_payloads(
    inlines: list[dict[str, Any]] | None,
) -> list[dict[str, str]] | None:
    """Return SMTP2Go ``inlines`` payloads for ``cid:`` referenced images."""
    if not inlines:
        return None

    normalised: list[dict[str, str]] = []
    for inline in inlines:
        if not isinstance(inline, dict):
            continue
        filename = str(inline.get("content_id") or inline.get("filename") or "").strip()
        content = inline.get("content")
        if isinstance(content, str) and content.strip():
            encoded = content.strip()
        elif isinstance(content, (bytes, bytearray)):
            encoded = base64.b64encode(bytes(content)).decode("ascii")
        else:
            continue
        if not filename:
            continue
        normalised.append(
            {
                "filename": filename,
                "fileblob": encoded,
                "mimetype": str(inline.get("mime_type") or "application/octet-stream"),
            }
        )
    return normalised or None


def _normalise_attachment_payloads(
    attachments: list[dict[str, Any]] | None,
) -> list[dict[str, str]] | None:
    """Return SMTP2Go-compatible attachment payloads.

    SMTP2Go's email/send endpoint requires each attachment to include either
    ``fileblob`` (base64 file content) or ``url``.  Other parts of MyPortal and
    legacy automation payloads use ``content`` for base64/bytes content, so
    normalise that field before sending to avoid API model-validation errors.
    """
    if not attachments:
        return None

    normalised: list[dict[str, str]] = []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue

        filename = str(
            attachment.get("filename")
            or attachment.get("name")
            or "attachment"
        ).strip() or "attachment"

        raw_url = attachment.get("url")
        if isinstance(raw_url, str):
            url = raw_url.strip()
            if url:
                parsed = urlparse(url)
                if parsed.scheme in {"http", "https"} and parsed.netloc:
                    normalised.append({"filename": filename, "url": url})
                    continue
                logger.warning(
                    "Skipping SMTP2Go attachment with invalid url; expected absolute http(s) URL",
                    filename=filename,
                    url=url,
                )

        fileblob = attachment.get("fileblob")
        if isinstance(fileblob, str) and fileblob.strip():
            normalised.append({"filename": filename, "fileblob": fileblob.strip()})
            continue

        content = attachment.get("content")
        if isinstance(content, str) and content.strip():
            encoded = content.strip()
        elif isinstance(content, bytes):
            encoded = base64.b64encode(content).decode("ascii")
        elif isinstance(content, bytearray):
            encoded = base64.b64encode(bytes(content)).decode("ascii")
        else:
            logger.warning(
                "Skipping SMTP2Go attachment without url, fileblob, or content",
                filename=filename,
            )
            continue

        normalised.append({"filename": filename, "fileblob": encoded})

    return normalised or None


def _normalise_email_address_list(addresses: list[str] | str | None) -> list[str]:
    """Return a flat list of SMTP2Go-compatible RFC 5322 addresses.

    Some callers and form payloads provide multiple recipients as a single
    comma-separated string (for example, ``["a@example.com, b@example.com"]``).
    SMTP2Go validates each list item as one RFC 5322 mailbox, so split those
    combined entries before the API request while preserving display-name
    address formatting where possible.
    """
    if not addresses:
        return []

    raw_addresses: list[str]
    if isinstance(addresses, str):
        raw_addresses = [addresses]
    else:
        raw_addresses = [str(address) for address in addresses if address is not None]

    parsed_addresses = getaddresses(raw_addresses)
    normalised: list[str] = []
    for display_name, email_address in parsed_addresses:
        email_address = email_address.strip()
        if not email_address:
            continue

        if display_name:
            normalised.append(formataddr((display_name.strip(), email_address)))
        else:
            normalised.append(email_address)

    return normalised

def get_email_template(template_type: EmailTemplateType) -> dict[str, Any]:
    """Get an email template by type.
    
    Args:
        template_type: The type of email template to retrieve
        
    Returns:
        Dict containing template information including example payload
        
    Raises:
        ValueError: If template_type is not recognized
    """
    if template_type not in EMAIL_TEMPLATES:
        valid_types = ", ".join(EMAIL_TEMPLATES.keys())
        raise ValueError(
            f"Unknown template type: {template_type}. "
            f"Valid types are: {valid_types}"
        )
    
    return EMAIL_TEMPLATES[template_type].copy()


def list_email_templates() -> list[dict[str, Any]]:
    """List all available email templates.
    
    Returns:
        List of template information dicts with type, description, and fields
    """
    return [
        {
            "type": template_type,
            "description": template_info["description"],
            "subject_template": template_info["subject_template"],
            "recommended_fields": template_info["recommended_fields"],
        }
        for template_type, template_info in EMAIL_TEMPLATES.items()
    ]


def _substitute_variables(template_str: str, variables: dict[str, Any]) -> str:
    """Safely substitute variables in a template string.
    
    Args:
        template_str: Template string with {variable_name} placeholders
        variables: Dictionary of variable values to substitute
        
    Returns:
        String with variables substituted
        
    Note:
        This is a simple string replacement. For complex templates,
        consider using Jinja2 template engine instead.
    """
    result = template_str
    for key, value in variables.items():
        # Escape HTML in variable values to prevent XSS
        safe_value = html_escape(str(value))
        placeholder = "{" + key + "}"
        result = result.replace(placeholder, safe_value)
    return result


def format_template_payload(
    template_type: EmailTemplateType,
    variables: dict[str, Any],
    recipients: list[str],
    sender: str | None = None,
) -> dict[str, Any]:
    """Format an email payload using a template.
    
    Args:
        template_type: The type of template to use
        variables: Dictionary of variables to substitute in the template
        recipients: List of recipient email addresses
        sender: Optional sender email address
        
    Returns:
        Dict containing formatted email payload ready for send_email_via_api
        
    Raises:
        ValueError: If template_type is not recognized
        
    Example:
        >>> payload = format_template_payload(
        ...     "password_reset",
        ...     {
        ...         "recipient_name": "John Doe",
        ...         "reset_link": "https://example.com/reset/token123",
        ...         "expiry_time": "1 hour",
        ...     },
        ...     ["user@example.com"],
        ... )
        >>> result = await send_email_via_api(**payload)
    """
    template = get_email_template(template_type)
    example = template["example_payload"]
    
    # Format subject with variables
    subject = _substitute_variables(template["subject_template"], variables)
    
    # Format HTML body with variables
    html_body = _substitute_variables(example.get("html", ""), variables)
    
    # Format text body with variables
    text_body = _substitute_variables(example.get("text", ""), variables)
    
    # Build payload
    payload: dict[str, Any] = {
        "to": recipients,
        "subject": subject,
        "html_body": html_body,
    }
    
    if text_body:
        payload["text_body"] = text_body
    
    if sender:
        payload["sender"] = sender
    
    return payload


async def send_email_via_api(
    *,
    to: list[str],
    subject: str,
    html_body: str,
    text_body: str | None = None,
    sender: str | None = None,
    reply_to: str | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    custom_headers: dict[str, str] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    template_id: str | None = None,
    template_data: dict[str, Any] | None = None,
    tracking_id: str | None = None,
    inlines: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Send an email using SMTP2Go API.
    
    Args:
        to: List of recipient email addresses
        subject: Email subject line
        html_body: HTML content of the email
        text_body: Plain text version of the email (optional)
        sender: Sender email address (optional, but highly recommended)
        reply_to: Reply-to email address (optional)
        cc: List of CC recipient email addresses (optional)
        bcc: List of BCC recipient email addresses (optional)
        custom_headers: Additional email headers (optional)
        attachments: List of attachment dicts with 'filename' plus 'fileblob', 'url', or legacy 'content' (optional)
        template_id: SMTP2Go template ID to use (optional)
        template_data: Template variables for SMTP2Go template (optional)
        tracking_id: Internal tracking ID to associate with this email (optional)
        inlines: Inline images referenced from ``html_body`` as ``cid:<content_id>``.
            Each dict needs ``content`` (bytes or base64), ``mime_type`` and
            ``content_id`` (or ``filename``) (optional)
        
    Returns:
        Dict containing the API response with message_id and status
        
    Raises:
        SMTP2GoError: If the API request fails
    """
    settings = get_settings()
    
    attempt = 0
    try:
        module_settings = await module_runtime_service.get_module_settings("smtp2go")
        if not module_settings:
            raise SMTP2GoError("SMTP2Go module not configured")
        
        api_key = module_settings.get('api_key')
        if not api_key:
            raise SMTP2GoError("SMTP2Go API key not configured")
        
        # Normalise recipient fields before validation and blocklist checks so
        # SMTP2Go receives one RFC 5322 address per list item.
        to = _normalise_email_address_list(to)
        cc = _normalise_email_address_list(cc)
        bcc = _normalise_email_address_list(bcc)
        # Enforce the operational audit copy at the transport boundary.  Doing
        # this here also covers automation/module calls which bypass email.py.
        audit_bcc = str(settings.outbound_audit_bcc or "").strip()
        if audit_bcc and audit_bcc.casefold() not in {
            address.casefold() for address in bcc
        }:
            bcc.append(audit_bcc)

        # Suppress blocklisted recipients before any SMTP2Go API attempt.
        try:
            from app.repositories import email_blocklist as email_blocklist_repo

            to, blocked_to = await email_blocklist_repo.filter_allowed(to)
            if cc:
                cc, blocked_cc = await email_blocklist_repo.filter_allowed(cc)
            else:
                blocked_cc = []
            if bcc:
                bcc, blocked_bcc = await email_blocklist_repo.filter_allowed(bcc)
            else:
                blocked_bcc = []
            blocked_addresses = blocked_to + blocked_cc + blocked_bcc
            if blocked_addresses:
                logger.info("SMTP2Go send suppressed blocklisted recipients", subject=subject, blocked_recipients=blocked_addresses)
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.warning("SMTP2Go email blocklist check failed; continuing with original recipients", subject=subject, error=str(exc))

        # Validate required fields
        if not to or len(to) == 0:
            raise SMTP2GoError("At least one recipient email address is required")
        
        if not subject:
            raise SMTP2GoError("Email subject is required")
        
        if not html_body and not text_body:
            raise SMTP2GoError("Email body (html_body or text_body) is required")
        
        # Determine sender - REQUIRED by SMTP2Go API
        sender_address = resolve_sender(settings, sender)
        if not sender_address:
            raise SMTP2GoError(
                "Sender email address is required. "
                "Provide 'sender' parameter or configure SMTP_FROM or SMTP_USER in settings."
            )
        
        # Build request payload
        payload = {
            "api_key": api_key,
            "to": to,
            "sender": sender_address,
            "subject": subject,
            "html_body": html_body,
        }
        
        # Add optional fields
        if text_body:
            payload["text_body"] = text_body
        
        # Add CC recipients
        if cc and len(cc) > 0:
            payload["cc"] = cc
        
        # Add BCC recipients
        if bcc and len(bcc) > 0:
            payload["bcc"] = bcc
        
        # Add attachments
        normalised_attachments = _normalise_attachment_payloads(attachments)
        if normalised_attachments:
            payload["attachments"] = normalised_attachments

        # SMTP2Go references inline images by filename (``cid:<filename>``).
        normalised_inlines = _normalise_inline_payloads(inlines)
        if normalised_inlines:
            payload["inlines"] = normalised_inlines
        
        # Add SMTP2Go template fields
        if template_id:
            payload["template_id"] = template_id
        
        if template_data:
            payload["template_data"] = template_data
        
        if reply_to:
            payload["custom_headers"] = payload.get("custom_headers", [])
            payload["custom_headers"].append({
                "header": "Reply-To",
                "value": reply_to
            })
        
        # Add custom headers
        if custom_headers:
            payload["custom_headers"] = payload.get("custom_headers", [])
            for header, value in custom_headers.items():
                payload["custom_headers"].append({
                    "header": header,
                    "value": value
                })
        
        # Add tracking ID as custom header for internal correlation
        if tracking_id:
            payload["custom_headers"] = payload.get("custom_headers", [])
            payload["custom_headers"].append({
                "header": "X-Tracking-ID",
                "value": tracking_id
            })
        
        max_retries = coerce_int(module_settings.get("rate_limit_max_retries"), 3)
        retry_backoff_seconds = coerce_int(
            module_settings.get("retry_backoff_seconds"), 60, minimum=1
        )

        # Send request to SMTP2Go API
        api_url = "https://api.smtp2go.com/v3/email/send"

        try:
            await require_module_enabled("smtp2go")
        except Exception as exc:  # pragma: no cover - service tests often bypass module persistence
            logger.debug(
                "SMTP2Go module enablement check unavailable; proceeding with resolved settings",
                error=str(exc),
            )
        response = None
        retry_history: list[dict[str, Any]] = []
        async with monitored_client(httpx.AsyncClient, timeout=30.0) as client:
            while True:
                attempt += 1
                response = await client.post(api_url, json=payload)

                if response.status_code == 429 and attempt <= max_retries + 1:
                    retry_after = coerce_int(
                        response.headers.get("Retry-After"),
                        retry_backoff_seconds,
                        minimum=1,
                    )
                    retry_history.append(
                        {
                            "attempt": attempt,
                            "status": "rate_limited",
                            "retry_after_seconds": retry_after,
                        }
                    )
                    _record_delivery_queue_event(
                        status="retry_wait",
                        subject=subject,
                        recipients=to,
                        attempt=attempt,
                        retry_after_seconds=retry_after,
                        error="SMTP2Go rate limit reached",
                    )
                    logger.warning(
                        "SMTP2Go API rate limited request; retrying",
                        subject=subject,
                        recipients=to,
                        attempt=attempt,
                        retry_after_seconds=retry_after,
                    )
                    if attempt > max_retries:
                        break
                    await asyncio.sleep(retry_after)
                    continue

                if response.status_code >= 500 and attempt <= max_retries + 1:
                    retry_history.append(
                        {
                            "attempt": attempt,
                            "status": f"http_{response.status_code}",
                            "retry_after_seconds": retry_backoff_seconds,
                        }
                    )
                    _record_delivery_queue_event(
                        status="retry_wait",
                        subject=subject,
                        recipients=to,
                        attempt=attempt,
                        retry_after_seconds=retry_backoff_seconds,
                        error=f"SMTP2Go HTTP {response.status_code}",
                    )
                    logger.warning(
                        "SMTP2Go API transient failure; retrying",
                        subject=subject,
                        recipients=to,
                        attempt=attempt,
                        status_code=response.status_code,
                        retry_after_seconds=retry_backoff_seconds,
                    )
                    await asyncio.sleep(retry_backoff_seconds)
                    continue

                break

            # Log detailed error information for 400 Bad Request
            if response.status_code == 400:
                try:
                    error_detail = response.json()
                except Exception:
                    error_detail = response.text

                logger.error(
                    "SMTP2Go API returned 400 Bad Request",
                    subject=subject,
                    recipients=to,
                    sender=sender_address,
                    status_code=response.status_code,
                    error_response=error_detail,
                    payload_keys=list(payload.keys()),
                )
                _record_delivery_queue_event(
                    status="failed",
                    subject=subject,
                    recipients=to,
                    attempt=attempt,
                    error=str(error_detail),
                )
                raise SMTP2GoError(
                    f"API request failed with 400 Bad Request. "
                    f"Response: {error_detail}. "
                    f"Check that all required fields are present and valid."
                )

            response.raise_for_status()
            result = response.json()

        # SMTP2Go responses may include the data directly at the top level or
        # within a "data" envelope. Normalise this so downstream logic has a
        # consistent dict to work with.
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            data = result if isinstance(result, dict) else {}

        # Some responses further nest identifiers under a "response" object
        # inside the "data" envelope. Flatten these so message/tracking IDs are
        # available for storage.
        nested_response = data.get("response") if isinstance(data, dict) else None
        if isinstance(nested_response, dict):
            # Preserve any top-level keys already present on data
            merged_data = {**nested_response, **data}
            data = merged_data

        # Normalise message ID field for downstream tracking logic
        message_id = (
            data.get("smtp2go_message_id")
            or data.get("email_id")
            or data.get("message_id")
            or data.get("messageid")
            or data.get("request_id")
        )
        if message_id and not data.get("email_id"):
            data["email_id"] = message_id
        if message_id and not data.get("smtp2go_message_id"):
            data["smtp2go_message_id"] = message_id

        # Normalise tracking ID so callers can persist it
        response_tracking_id = data.get("tracking_id") or tracking_id
        if response_tracking_id and not data.get("tracking_id"):
            data["tracking_id"] = response_tracking_id

        # Check if request was successful. SMTP2Go returns different shapes for
        # successful responses: some include error_code="SUCCESS", others just
        # return succeeded/failed counts with no error_code field. Treat any 200
        # response without explicit errors or failures as success.
        error_code = data.get("error_code")
        error_msg = data.get("error")
        errors_list = data.get("errors")
        failed_count = data.get("failed")
        result_status = data.get("result")

        success_response = (
            (error_code is None or error_code == "SUCCESS")
            and not error_msg
            and (not errors_list or len(errors_list) == 0)
            and (failed_count is None or failed_count == 0)
            and (result_status is None or str(result_status).lower() == "success")
        )

        if not success_response:
            error_msg = error_msg or (
                errors_list[0] if isinstance(errors_list, list) and errors_list else "Unknown error"
            )
            error_code = error_code or "UNKNOWN"
            logger.error(
                "SMTP2Go API returned error",
                subject=subject,
                recipients=to,
                error_code=error_code,
                error_message=error_msg,
            )
            raise SMTP2GoError(f"SMTP2Go API error [{error_code}]: {error_msg}")

        logger.info(
            "Email sent via SMTP2Go API",
            subject=subject,
            recipients=to,
            sender=sender_address,
            message_id=data.get("email_id"),
            tracking_id=response_tracking_id,
            attempt=attempt,
        )

        _record_delivery_queue_event(
            status="sent",
            subject=subject,
            recipients=to,
            attempt=attempt,
        )
        data["delivery_queue"] = {
            "status": "sent",
            "attempt_count": attempt,
            "max_retries": max_retries,
            "retry_history": retry_history,
        }

        return data
        
    except SMTP2GoError:
        # Re-raise SMTP2GoError exceptions without wrapping
        raise
    except httpx.HTTPError as exc:
        # Enhanced error logging for HTTP errors
        response_text = None
        status_code = None
        if hasattr(exc, 'response') and exc.response is not None:
            status_code = exc.response.status_code
            try:
                response_text = exc.response.text
            except Exception:
                response_text = None
        
        logger.error(
            "SMTP2Go API HTTP error",
            subject=subject,
            recipients=to,
            sender=sender_address,
            status_code=status_code,
            error=str(exc),
            response_text=response_text,
        )
        _record_delivery_queue_event(
            status="failed",
            subject=subject,
            recipients=to,
            attempt=attempt,
            error=str(exc),
        )
        raise SMTP2GoError(f"API request failed: {str(exc)}") from exc
    except Exception as exc:
        logger.error(
            "Failed to send email via SMTP2Go",
            subject=subject,
            recipients=to,
            error=str(exc),
        )
        _record_delivery_queue_event(
            status="failed",
            subject=subject,
            recipients=to,
            attempt=attempt,
            error=str(exc),
        )
        raise SMTP2GoError(f"Send failed: {str(exc)}") from exc


async def record_smtp2go_message_id(
    *,
    ticket_reply_id: int,
    tracking_id: str,
    smtp2go_message_id: str,
) -> None:
    """Record the SMTP2Go message ID for webhook correlation.
    
    This function stores the smtp2go_message_id and tracking_id immediately after
    the API send succeeds, so that webhooks can correlate events back to the
    ticket reply. The email_sent_at timestamp is NOT set here - it will be set
    when the 'processed' webhook event arrives, confirming SMTP2Go accepted the email.
    
    Args:
        ticket_reply_id: ID of the ticket reply that was sent
        tracking_id: Unique tracking ID for this email
        smtp2go_message_id: SMTP2Go message ID returned from API
    """
    query = """
        UPDATE ticket_replies
        SET email_tracking_id = :tracking_id,
            smtp2go_message_id = :smtp2go_message_id
        WHERE id = :reply_id
    """
    params = {
        'tracking_id': tracking_id,
        'smtp2go_message_id': smtp2go_message_id,
        'reply_id': ticket_reply_id,
    }
    
    try:
        await db.execute(query, params)
        logger.info(
            "Recorded SMTP2Go message ID for webhook correlation",
            reply_id=ticket_reply_id,
            tracking_id=tracking_id,
            smtp2go_message_id=smtp2go_message_id,
        )
    except Exception as exc:
        logger.opt(exception=True).error(
            "Failed to record SMTP2Go message ID",
            reply_id=ticket_reply_id,
            tracking_id=tracking_id,
            smtp2go_message_id=smtp2go_message_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )


async def record_email_sent(
    *,
    ticket_reply_id: int,
    tracking_id: str,
    smtp2go_message_id: str | None = None,
) -> None:
    """Record that an email was sent with SMTP2Go tracking enabled.
    
    This is called when the 'processed' webhook event is received, confirming
    that SMTP2Go accepted the email for delivery. This sets the email_sent_at
    timestamp.
    
    Args:
        ticket_reply_id: ID of the ticket reply that was sent
        tracking_id: Unique tracking ID for this email
        smtp2go_message_id: SMTP2Go message ID returned from API (optional)
    """
    query = """
        UPDATE ticket_replies
        SET email_tracking_id = :tracking_id,
            email_sent_at = COALESCE(email_sent_at, :sent_at),
            smtp2go_message_id = COALESCE(smtp2go_message_id, :smtp2go_message_id)
        WHERE id = :reply_id
    """
    params = {
        'tracking_id': tracking_id,
        'sent_at': datetime.now(timezone.utc),
        'smtp2go_message_id': smtp2go_message_id,
        'reply_id': ticket_reply_id,
    }
    
    try:
        await db.execute(query, params)
        logger.info(
            "Recorded SMTP2Go email metadata",
            reply_id=ticket_reply_id,
            tracking_id=tracking_id,
            smtp2go_message_id=smtp2go_message_id,
        )
    except Exception as exc:
        logger.opt(exception=True).error(
            "Failed to record SMTP2Go email metadata",
            reply_id=ticket_reply_id,
            tracking_id=tracking_id,
            smtp2go_message_id=smtp2go_message_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )


async def process_webhook_event(
    event_type: str | None,
    event_data: dict[str, Any],
) -> dict[str, Any] | None:
    """Process a webhook event from SMTP2Go.
    
    Args:
        event_type: Type of event (delivered, opened, clicked, bounced, etc.)
        event_data: Event payload from SMTP2Go
        
    Returns:
        Event record as a dict, or None if processing failed
    """
    normalized_event_type = (event_type or "").lower()

    # Extract relevant fields from webhook
    smtp2go_message_id = _extract_tracking_identifier(event_data)
    # SMTP2Go uses different keys depending on event type:
    #   * delivered/open/click/bounce → "rcpt" (single address)
    #   * processed                   → "recipients" (list)
    # Older payloads (and our existing tests) use "recipient".
    recipient = (
        event_data.get("rcpt")
        or event_data.get("recipient")
    )
    if not recipient:
        recipients_list = event_data.get("recipients")
        if isinstance(recipients_list, list) and recipients_list:
            recipient = recipients_list[0]
    # Opens/deliveries caused by an administrator inspecting the configured
    # audit BCC are not customer engagement and must not alter ticket status.
    # A processed event can describe several recipients, so it is retained and
    # its audit address is filtered from the per-recipient updates below.
    from app.services import email_recipients as _email_recipients

    if (
        normalized_event_type != "processed"
        and _email_recipients.is_outbound_audit_recipient(recipient)
    ):
        logger.debug(
            "Ignoring SMTP2Go status event for outbound audit mailbox",
            event_type=normalized_event_type,
            smtp2go_message_id=smtp2go_message_id,
        )
        return None
    timestamp_str = event_data.get("timestamp") or event_data.get("time") or event_data.get("sendtime")

    # SMTP2Go uses hyphenated header-style keys for client metadata on
    # opens; fall back to the underscore form for backwards compatibility.
    user_agent = event_data.get("user-agent") or event_data.get("user_agent")
    ip_address = event_data.get("ip") or event_data.get("srchost")
    
    # Parse timestamp
    occurred_at = datetime.now(timezone.utc)
    if timestamp_str:
        try:
            occurred_at = datetime.fromisoformat(str(timestamp_str).replace('Z', '+00:00'))
        except (ValueError, AttributeError):
            logger.warning(
                "Failed to parse webhook timestamp",
                timestamp=timestamp_str,
            )
    
    # Look up ticket reply by SMTP2Go message ID
    lookup_query = """
        SELECT id, email_tracking_id
        FROM ticket_replies
        WHERE smtp2go_message_id = :smtp2go_message_id
        LIMIT 1
    """

    try:
        reply = await db.fetch_one(lookup_query, {'smtp2go_message_id': smtp2go_message_id})
        tracking_id = None
        reply_id = None

        if reply:
            tracking_id = reply['email_tracking_id']
            reply_id = reply['id']
        else:
            # Record the webhook event even if we cannot find a matching ticket reply
            # Use the SMTP2Go email/message ID as a fallback tracking identifier
            fallback_tracking_id = smtp2go_message_id or _extract_tracking_identifier(event_data) or event_data.get('id')
            if isinstance(fallback_tracking_id, str):
                tracking_id = fallback_tracking_id[:64]  # Ensure it fits the column size

            logger.warning(
                "Webhook received for unknown SMTP2Go message; recording event without ticket reply link",
                smtp2go_message_id=smtp2go_message_id,
                event_type=event_type,
            )

        # Map SMTP2Go event types to our event types
        internal_event_type = None
        event_url = None

        if normalized_event_type in ['processed']:
            internal_event_type = 'processed'
        elif normalized_event_type in ['delivered', 'delivery']:
            internal_event_type = 'delivered'
        elif normalized_event_type in ['opened', 'open']:
            internal_event_type = 'open'
        elif normalized_event_type in ['clicked', 'click']:
            internal_event_type = 'click'
            event_url = event_data.get('url')
        elif normalized_event_type in ['bounced', 'bounce']:
            internal_event_type = 'bounce'
        elif normalized_event_type in ['spam', 'spam_complaint']:
            internal_event_type = 'spam'
        elif normalized_event_type in ['rejected', 'reject']:
            internal_event_type = 'rejected'

        if not internal_event_type:
            logger.warning(
                "Unknown SMTP2Go event type",
                event_type=event_type,
                smtp2go_message_id=smtp2go_message_id,
            )
            return None

        if reply_id is None:
            # Marketing campaign emails are not ticket replies; update the
            # campaign recipient and file the event under its tracking id.
            try:
                from app.services import marketing_campaigns as marketing_campaigns_service

                campaign_tracking_id = await marketing_campaigns_service.record_smtp2go_event(
                    smtp2go_message_id, internal_event_type, occurred_at
                )
            except Exception as campaign_exc:  # pragma: no cover - defensive
                campaign_tracking_id = None
                logger.warning(
                    "Failed to record SMTP2Go event for marketing campaign",
                    smtp2go_message_id=smtp2go_message_id,
                    error=str(campaign_exc),
                )
            if campaign_tracking_id:
                tracking_id = campaign_tracking_id

        # If we still don't have a tracking ID, fall back to a generated value to satisfy NOT NULL constraint
        if not tracking_id:
            tracking_id = f"smtp2go-{smtp2go_message_id or 'unknown'}"

        # Insert tracking event
        insert_query = """
            INSERT INTO email_tracking_events
            (tracking_id, event_type, event_url, user_agent, ip_address, occurred_at, smtp2go_data)
            VALUES (:tracking_id, :event_type, :event_url, :user_agent, :ip_address, :occurred_at, :smtp2go_data)
        """
        insert_params = {
            'tracking_id': tracking_id,
            'event_type': internal_event_type,
            'event_url': event_url,
            'user_agent': user_agent,
            'ip_address': ip_address,
            'occurred_at': occurred_at,
            'smtp2go_data': json.dumps(event_data) if event_data else None,  # Store full webhook data for debugging
        }

        event_id = await db.execute_returning_lastrowid(insert_query, insert_params)

        # Update ticket_replies based on event type when a reply is found
        if reply_id is not None:
            if internal_event_type == 'processed':
                # 'processed' event confirms SMTP2Go accepted the email, so set email_sent_at
                update_query = """
                    UPDATE ticket_replies
                    SET email_processed_at = COALESCE(email_processed_at, :occurred_at),
                        email_sent_at = COALESCE(email_sent_at, :occurred_at)
                    WHERE id = :reply_id
                """
                await db.execute(update_query, {'occurred_at': occurred_at, 'reply_id': reply_id})
            elif internal_event_type == 'delivered':
                update_query = """
                    UPDATE ticket_replies
                    SET email_delivered_at = COALESCE(email_delivered_at, :occurred_at)
                    WHERE id = :reply_id
                """
                await db.execute(update_query, {'occurred_at': occurred_at, 'reply_id': reply_id})
            elif internal_event_type == 'open':
                update_query = """
                    UPDATE ticket_replies
                    SET email_opened_at = COALESCE(email_opened_at, :occurred_at),
                        email_open_count = email_open_count + 1
                    WHERE id = :reply_id
                """
                await db.execute(update_query, {'occurred_at': occurred_at, 'reply_id': reply_id})
            elif internal_event_type == 'bounce':
                update_query = """
                    UPDATE ticket_replies
                    SET email_bounced_at = COALESCE(email_bounced_at, :occurred_at)
                    WHERE id = :reply_id
                """
                await db.execute(update_query, {'occurred_at': occurred_at, 'reply_id': reply_id})
            elif internal_event_type == 'rejected':
                update_query = """
                    UPDATE ticket_replies
                    SET email_rejected_at = COALESCE(email_rejected_at, :occurred_at)
                    WHERE id = :reply_id
                """
                await db.execute(update_query, {'occurred_at': occurred_at, 'reply_id': reply_id})

        if internal_event_type in ('bounce', 'rejected') and recipient:
            try:
                from app.repositories import email_blocklist as email_blocklist_repo

                reason = event_data.get('reason') or event_data.get('message') or event_data.get('description')
                await email_blocklist_repo.upsert_entry(
                    email=str(recipient),
                    reason=str(reason) if reason else f"SMTP2Go {internal_event_type} webhook",
                    source="smtp2go_webhook",
                    last_event_type=internal_event_type,
                    last_event_payload=json.dumps(event_data) if event_data else None,
                )
            except Exception as blocklist_exc:  # pragma: no cover - defensive
                logger.warning(
                    "Failed to update email blocklist from SMTP2Go webhook",
                    event_type=internal_event_type,
                    recipient=recipient,
                    error=str(blocklist_exc),
                )

        # Update the per-recipient row so the delivery popup can break the
        # status down by recipient. For 'processed' events SMTP2Go provides a
        # list of recipients (one webhook covers all of them); for the other
        # events the single 'rcpt' applies. We deliberately keep the
        # aggregate ticket_replies updates above so the existing single-status
        # badge keeps working unchanged.
        try:
            # Capture detail to display in the popup. For opens this is the
            # client user-agent (per the new requirement); for bounces /
            # spam / rejected this is SMTP2Go's diagnostic message.
            detail: str | None = None
            if internal_event_type == 'open':
                detail = user_agent or None
            elif internal_event_type in ('bounce', 'rejected', 'spam'):
                detail = (
                    event_data.get('reason')
                    or event_data.get('message')
                    or event_data.get('description')
                    or None
                )
                if detail is not None:
                    detail = str(detail)

            recipient_addresses: list[str] = []
            if internal_event_type == 'processed' and isinstance(event_data.get('recipients'), list):
                recipient_addresses = [str(r) for r in event_data['recipients'] if r]
            elif recipient:
                recipient_addresses = [str(recipient)]

            for address in recipient_addresses:
                await _email_recipients.update_recipient_event(
                    event_type=internal_event_type,
                    occurred_at=occurred_at,
                    recipient_email=address,
                    smtp2go_message_id=smtp2go_message_id,
                    tracking_id=tracking_id,
                    ticket_reply_id=reply_id,
                    detail=detail,
                )
        except Exception as recipients_exc:  # pragma: no cover - defensive
            logger.warning(
                "Failed to update per-recipient row from SMTP2Go webhook",
                event_type=internal_event_type,
                smtp2go_message_id=smtp2go_message_id,
                recipient=recipient,
                error=str(recipients_exc),
            )

        try:
            if internal_event_type == "open":
                await _trigger_engagement_automation(
                    "opened",
                    tracking_id=tracking_id,
                    smtp2go_message_id=smtp2go_message_id,
                    reply_id=reply_id,
                    recipient=str(recipient) if recipient else None,
                    event_data=event_data,
                    occurred_at=occurred_at,
                )
            elif internal_event_type == "click":
                await _trigger_engagement_automation(
                    "clicked",
                    tracking_id=tracking_id,
                    smtp2go_message_id=smtp2go_message_id,
                    reply_id=reply_id,
                    recipient=str(recipient) if recipient else None,
                    event_data=event_data,
                    occurred_at=occurred_at,
                )
            elif internal_event_type in {"processed", "delivered"}:
                module_settings = await module_runtime_service.get_module_settings(
                    "smtp2go"
                )
                delay_seconds = coerce_int(
                    (module_settings or {}).get("not_engaged_delay_seconds"),
                    86400,
                    minimum=0,
                )
                await _schedule_not_engaged_follow_up(
                    tracking_id=tracking_id,
                    smtp2go_message_id=smtp2go_message_id,
                    reply_id=reply_id,
                    recipient=str(recipient) if recipient else None,
                    event_data=event_data,
                    occurred_at=occurred_at,
                    delay_seconds=delay_seconds,
                )
        except Exception as automation_exc:  # pragma: no cover - defensive
            logger.warning(
                "Failed to process SMTP2Go engagement automation hooks",
                event_type=internal_event_type,
                tracking_id=tracking_id,
                error=str(automation_exc),
            )

        logger.info(
            "Processed SMTP2Go webhook event",
            event_id=event_id,
            tracking_id=tracking_id,
            event_type=internal_event_type,
            smtp2go_message_id=smtp2go_message_id,
        )

        return {
            'id': event_id,
            'tracking_id': tracking_id,
            'event_type': internal_event_type,
            'occurred_at': occurred_at,
        }

    except Exception as exc:
        logger.error(
            "Failed to process SMTP2Go webhook",
            event_type=event_type,
            smtp2go_message_id=smtp2go_message_id,
            error=str(exc),
        )
        return None


async def record_raw_webhook_event(
    event_type: str | None,
    event_data: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Persist a webhook event even when it cannot be fully processed.

    This is used as a fallback to ensure we never drop inbound SMTP2Go webhook
    payloads, even when the email ID is unknown or processing raises an error.
    """
    normalized_event_type = (event_type or (event_data or {}).get("event") or "unknown").lower()

    occurred_at = datetime.now(timezone.utc)
    timestamp_str = None
    if isinstance(event_data, dict):
        timestamp_str = event_data.get("timestamp") or event_data.get("time")

    if timestamp_str:
        try:
            occurred_at = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
        except (ValueError, AttributeError):
            logger.warning(
                "Failed to parse webhook timestamp in fallback logger",
                timestamp=timestamp_str,
            )

    tracking_id = _extract_tracking_identifier(event_data) or f"smtp2go-{secrets.token_hex(8)}"

    try:
        insert_query = """
            INSERT INTO email_tracking_events
            (tracking_id, event_type, event_url, user_agent, ip_address, occurred_at, smtp2go_data)
            VALUES (:tracking_id, :event_type, :event_url, :user_agent, :ip_address, :occurred_at, :smtp2go_data)
        """

        insert_params = {
            'tracking_id': tracking_id,
            'event_type': normalized_event_type or 'unknown',
            'event_url': (event_data or {}).get('url') if isinstance(event_data, dict) else None,
            'user_agent': (event_data or {}).get('user_agent') if isinstance(event_data, dict) else None,
            'ip_address': (event_data or {}).get('ip') if isinstance(event_data, dict) else None,
            'occurred_at': occurred_at,
            'smtp2go_data': json.dumps(event_data) if event_data else None,
        }

        event_id = await db.execute_returning_lastrowid(insert_query, insert_params)

        logger.info(
            "Recorded raw SMTP2Go webhook event after processing failure",
            event_id=event_id,
            tracking_id=tracking_id,
            event_type=normalized_event_type,
        )

        return {
            'id': event_id,
            'tracking_id': tracking_id,
            'event_type': normalized_event_type,
            'occurred_at': occurred_at,
        }
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.error(
            "Failed to record raw SMTP2Go webhook event",
            event_type=event_type,
            error=str(exc),
        )
        return None


async def get_analytics_summary(days: int = 30) -> dict[str, Any]:
    """Aggregate recent SMTP2Go delivery and engagement analytics."""

    window_days = coerce_int(days, 30, minimum=1)
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    totals: Counter[str] = Counter()
    trends: dict[str, Counter[str]] = {}
    geo_counts: Counter[str] = Counter()
    device_counts: Counter[str] = Counter()
    client_counts: Counter[str] = Counter()

    try:
        rows = await db.fetch_all(
            """
            SELECT event_type, occurred_at, user_agent, smtp2go_data
            FROM email_tracking_events
            WHERE occurred_at >= :cutoff
            ORDER BY occurred_at ASC
            """,
            {"cutoff": cutoff},
        )
    except Exception as exc:
        logger.error("Failed to load SMTP2Go analytics events", error=str(exc))
        rows = []

    for row in rows or []:
        event_type = str(row.get("event_type") or "unknown").strip().lower() or "unknown"
        occurred_at = row.get("occurred_at")
        if isinstance(occurred_at, datetime):
            trend_key = occurred_at.date().isoformat()
        else:
            trend_key = "unknown"
        totals[event_type] += 1
        bucket = trends.setdefault(trend_key, Counter())
        bucket[event_type] += 1

        if event_type not in {"open", "click"}:
            continue
        payload = _parse_smtp2go_payload(row.get("smtp2go_data"))
        dimensions = extract_engagement_dimensions(
            payload,
            user_agent=str(row.get("user_agent") or "") or None,
        )
        geo = dimensions.get("geo")
        device = dimensions.get("device")
        client = dimensions.get("client")
        if isinstance(geo, str) and geo:
            geo_counts[geo] += 1
        if isinstance(device, str) and device:
            device_counts[device] += 1
        if isinstance(client, str) and client:
            client_counts[client] += 1

    delivered_base = max(totals.get("delivered", 0), totals.get("processed", 0), 1)
    open_rate = round((totals.get("open", 0) / delivered_base) * 100, 2)
    click_rate = round((totals.get("click", 0) / delivered_base) * 100, 2)
    bounce_rate = round((totals.get("bounce", 0) / delivered_base) * 100, 2)

    def _rank(counter: Counter[str]) -> list[dict[str, Any]]:
        return [
            {"label": label, "count": count}
            for label, count in counter.most_common(10)
        ]

    trend_rows = [
        {
            "date": date_key,
            "processed": counts.get("processed", 0),
            "delivered": counts.get("delivered", 0),
            "open": counts.get("open", 0),
            "click": counts.get("click", 0),
            "bounce": counts.get("bounce", 0),
            "rejected": counts.get("rejected", 0),
            "spam": counts.get("spam", 0),
        }
        for date_key, counts in sorted(trends.items())
        if date_key != "unknown"
    ]

    return {
        "days": window_days,
        "totals": dict(totals),
        "rates": {
            "open_rate": open_rate,
            "click_rate": click_rate,
            "bounce_rate": bounce_rate,
        },
        "trends": trend_rows,
        "geo_breakdown": _rank(geo_counts),
        "device_breakdown": _rank(device_counts),
        "client_breakdown": _rank(client_counts),
        "queue": get_delivery_queue_status(),
    }


async def get_email_stats(reply_id: int) -> dict[str, Any] | None:
    """Get email delivery and tracking statistics for a ticket reply.
    
    Args:
        reply_id: ID of the ticket reply
        
    Returns:
        Dict with email statistics, or None if not found
    """
    query = """
        SELECT 
            email_tracking_id,
            smtp2go_message_id,
            email_sent_at,
            email_processed_at,
            email_delivered_at,
            email_opened_at,
            email_open_count,
            email_bounced_at,
            email_rejected_at
        FROM ticket_replies
        WHERE id = :reply_id
        LIMIT 1
    """
    
    try:
        row = await db.fetch_one(query, {'reply_id': reply_id})
        if not row:
            return None
        
        # Get click events
        clicks_query = """
            SELECT event_url, occurred_at
            FROM email_tracking_events
            WHERE tracking_id = :tracking_id
                AND event_type = 'click'
            ORDER BY occurred_at DESC
        """
        clicks = []
        if row['email_tracking_id']:
            click_rows = await db.fetch_all(clicks_query, {'tracking_id': row['email_tracking_id']})
            clicks = [
                {
                    'url': click['event_url'],
                    'clicked_at': click['occurred_at'].isoformat() if click['occurred_at'] else None,
                }
                for click in click_rows
            ]
        
        return {
            'tracking_id': row['email_tracking_id'],
            'smtp2go_message_id': row['smtp2go_message_id'],
            'sent_at': row['email_sent_at'].isoformat() if row['email_sent_at'] else None,
            'processed_at': row['email_processed_at'].isoformat() if row['email_processed_at'] else None,
            'delivered_at': row['email_delivered_at'].isoformat() if row['email_delivered_at'] else None,
            'opened_at': row['email_opened_at'].isoformat() if row['email_opened_at'] else None,
            'open_count': row['email_open_count'],
            'bounced_at': row['email_bounced_at'].isoformat() if row['email_bounced_at'] else None,
            'rejected_at': row['email_rejected_at'].isoformat() if row['email_rejected_at'] else None,
            'clicks': clicks,
            'has_tracking': row['email_tracking_id'] is not None,
        }
    except Exception as exc:
        logger.error(
            "Failed to get email stats",
            reply_id=reply_id,
            error=str(exc),
        )
        return None
