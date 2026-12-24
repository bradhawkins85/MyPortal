from __future__ import annotations

import asyncio
import html
import itertools
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping as MappingABC, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import import_module
from typing import Any, Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit

from app.core.config import get_settings
from app.core.database import db
from app.core.logging import log_error, log_warning
from app.repositories import tickets as tickets_repo
from app.repositories import companies as company_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import ticket_statuses as ticket_status_repo
from app.repositories import staff as staff_repo
from app.repositories.tickets import TicketRecord
from app.services import ai_consent, ai_pending
from app.services import automation_dispatch as automations_service
from app.services import module_dispatch as modules_service
from app.services import ai_text_learning
from app.services import ticket_sms
from app.services.ai_prompt_security import UntrustedRecord, fit_prompt
from app.services.ai_text_learning import EMPTY as _NO_LEARNING, TextLearning
from app.repositories import users as user_repo
from app.services.tagging import (
    apply_tag_synonyms,
    filter_helpful_slugs,
    get_all_excluded_tags,
    get_preferred_tags,
    get_tag_synonym_map,
    is_helpful_slug,
    slugify_tag,
)
from app.services.sanitization import sanitize_rich_text
from app.services.realtime import RefreshNotifier, refresh_notifier

HELPDESK_PERMISSION_KEY = "helpdesk.technician"
# Ticket assignment is more restrictive than general ticket access.  The
# Technician Yes/No role setting maps to this legacy permission.
TICKET_ASSIGNEE_PERMISSION_KEY = "company.switch_all"


def parse_company_id(value: object) -> int | None:
    """Return a positive company ID, or ``None`` for an invalid selection.

    Callers must treat ``None`` as no active selection and still apply their
    accessible-company checks rather than granting access.
    """
    try:
        company_id = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return company_id if company_id > 0 else None


def reply_assignment_error(ticket: Mapping[str, Any], *, is_internal: bool) -> str | None:
    """Return the assignment validation error that prevents a ticket reply."""
    has_company = ticket.get("company_id") is not None
    # Staff requesters do not necessarily have a portal user account, so their
    # assignment is stored in requester_staff_id rather than requester_id.
    has_requester = (
        ticket.get("requester_id") is not None
        or ticket.get("requester_staff_id") is not None
    )
    if not has_company and not is_internal and not has_requester:
        return "Set a Company and Requester before sending a public reply."
    if not has_company:
        action = "adding an internal note" if is_internal else "sending a public reply"
        return f"Set a Company before {action}."
    if not is_internal and not has_requester:
        return "Set a Requester before sending a public reply."
    return None

_REPLY_ABOVE_PATTERN = re.compile(
    r"^-{3,}\s*reply\s+above\s+this\s+line\s+to\s+add\s+a\s+comment\s*-{0,}\s*$",
    re.IGNORECASE,
)

_SIGNATURE_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^--+\s*$"),
    re.compile(r"^__+\s*$"),
    re.compile(r"^cheers[\W_]*$", re.IGNORECASE),
    re.compile(r"^thanks[\W_]*$", re.IGNORECASE),
    re.compile(r"^thank\s+you[\W_]*$", re.IGNORECASE),
    re.compile(r"^regards[\W_]*$", re.IGNORECASE),
    re.compile(r"^kind\s+regards[\W_]*$", re.IGNORECASE),
    re.compile(r"^best[\W_]*$", re.IGNORECASE),
    re.compile(r"^best\s+regards[\W_]*$", re.IGNORECASE),
    re.compile(r"^sincerely[\W_]*$", re.IGNORECASE),
    re.compile(r"^sent\s+from\s+my\s+.+$", re.IGNORECASE),
)

_SIGNATURE_KEYWORDS: tuple[str, ...] = (
    "kind regards",
    "warm regards",
    "with thanks",
    "many thanks",
    "yours faithfully",
    "yours sincerely",
)

_DISCLAIMER_KEYWORDS: tuple[str, ...] = (
    "confidential",
    "disclaimer",
    "privileged",
    "intended recipient",
    "unauthorized",
    "unauthorised",
    "may contain information",
)

_PROMPT_HEADER = (
    "You are an AI assistant that summarises helpdesk tickets for technicians. "
    "Return a compact JSON object with the keys 'summary' and 'resolution'. "
    "The 'resolution' value must be either 'Likely Resolved' or 'Likely In Progress'. "
    "Only choose 'Likely Resolved' when the conversation clearly shows the issue has been addressed or the requester confirmed resolution. "
    "If there is not enough evidence of resolution, respond with 'Likely In Progress'."
)

_TAGS_PROMPT_HEADER = (
    "You are an AI assistant that analyses customer helpdesk ticket messages and suggests between five and ten short tags. "
    "Tags must describe the customer-reported issues, affected systems, impacted users, and requested actions. "
    "Do not use technician replies, internal notes, automated assistant replies, or support-side troubleshooting steps as tag evidence. "
    "When a tag-vocabulary record is provided, reuse those exact tags whenever one accurately describes the issue, "
    "and only create a new tag for a topic none of them cover. "
    "Respond ONLY with JSON shaped as {\"tags\": [\"tag-one\", \"tag-two\", ...]} using lowercase kebab-case tags."
)

_INSIGHTS_PROMPT_HEADER = (
    "You are an AI assistant that summarises helpdesk tickets for technicians and classifies them with tags. "
    "Return ONLY a compact JSON object shaped as "
    "{\"summary\": \"...\", \"resolution\": \"Likely Resolved\" or \"Likely In Progress\", \"tags\": [\"tag-one\", \"tag-two\", ...]}. "
    "Use the whole conversation for 'summary' and 'resolution'. "
    "Only choose 'Likely Resolved' when the conversation clearly shows the issue has been addressed or the requester confirmed resolution; "
    "if there is not enough evidence of resolution, respond with 'Likely In Progress'. "
    "'tags' must contain between five and ten short lowercase kebab-case tags describing the customer-reported issues, affected systems, impacted users, and requested actions. "
    "Derive tags only from the ticket itself and records marked as customer messages: "
    "do not use technician replies, internal notes, automated assistant replies, or support-side troubleshooting steps as tag evidence. "
    "When a tag-vocabulary record is provided, reuse those exact tags whenever one accurately describes the issue, "
    "and only create a new tag for a topic none of them cover."
)

_RESOLUTION_PROMPT_HEADER = (
    "You create concise, reusable resolution outlines for completed helpdesk tickets. "
    "Return only JSON shaped as {\"resolution_steps\": \"<ul><li>...</li></ul>\"}. "
    "Use a short ordered or unordered list of the actions that actually produced the final resolution. "
    "Entries explicitly marked as resolution steps are high-value evidence, but consider all ticket context. "
    "Do not invent actions, credentials, or results."
)

# Ollama installations commonly use an 8,192-token context window. Keeping ticket
# prompts below this character limit leaves room for the model's response and is
# deliberately conservative for log-heavy descriptions, which tokenize less
# efficiently than ordinary prose.
_MAX_AI_PROMPT_CHARS = 12_000
# A long report or pasted log must not crowd out the conversation.
_MAX_AI_DESCRIPTION_CHARS = 4_000
_MAX_AI_REPLY_CHARS = 3_000
_PROMPT_SHORTENED_NOTICE = "\n[… shortened …]\n"


_TICKET_UPDATE_ACTOR_LABELS: dict[str, str] = {
    "system": "System",
    "automation": "Automation",
    "requester": "Requester",
    "watcher": "Watcher",
    "technician": "Technician",
}



_MAX_TICKET_DESCRIPTION_BYTES = 65_535
_TRUNCATION_NOTICE = "\n\n[Message truncated due to size]"


@dataclass(slots=True)
class TicketStatusDefinition:
    tech_status: str
    tech_label: str
    public_status: str
    is_default: bool = False
    hide_from_technicians: bool = False
    hide_from_admins: bool = False


def _build_status_definitions(records: Sequence[Mapping[str, Any]]) -> list[TicketStatusDefinition]:
    definitions: list[TicketStatusDefinition] = []
    for record in records:
        slug = str(record.get("tech_status") or "").strip().lower()
        if not slug:
            continue
        label = str(record.get("tech_label") or "").strip() or slug.replace("_", " ").title()
        public_status = str(record.get("public_status") or "").strip() or label
        is_default = bool(record.get("is_default", False))
        hide_from_technicians = bool(record.get("hide_from_technicians", False))
        hide_from_admins = bool(record.get("hide_from_admins", False))
        definitions.append(
            TicketStatusDefinition(
                tech_status=slug,
                tech_label=label,
                public_status=public_status,
                is_default=is_default,
                hide_from_technicians=hide_from_technicians,
                hide_from_admins=hide_from_admins,
            )
        )
    return definitions


def _default_status_records() -> list[dict[str, str]]:
    return [
        {
            "tech_status": item["tech_status"],
            "tech_label": item["tech_label"],
            "public_status": item["public_status"],
            "hide_from_technicians": item.get("hide_from_technicians", False),
            "hide_from_admins": item.get("hide_from_admins", False),
        }
        for item in ticket_status_repo.DEFAULT_STATUS_DEFINITIONS
    ]


async def list_status_definitions() -> list[TicketStatusDefinition]:
    try:
        records = await ticket_status_repo.list_statuses()
    except RuntimeError as exc:
        if "Database pool not initialised" in str(exc):
            records = _default_status_records()
        else:
            raise
    if not records:
        try:
            records = await ticket_status_repo.ensure_default_statuses()
        except RuntimeError as exc:
            if "Database pool not initialised" in str(exc):
                records = _default_status_records()
            else:
                raise
    if not records:
        records = _default_status_records()
    return _build_status_definitions(records)


async def get_status_label_map() -> dict[str, str]:
    return {definition.tech_status: definition.tech_label for definition in await list_status_definitions()}


async def get_public_status_map() -> dict[str, str]:
    return {definition.tech_status: definition.public_status for definition in await list_status_definitions()}


USER_RESOLVED_STATUS_FALLBACK = "resolved"


async def resolve_user_resolved_status(
    status_definitions: Sequence[TicketStatusDefinition] | None = None,
) -> str:
    """Return the status applied when an end user marks their ticket resolved.

    Uses ``TICKET_USER_RESOLVED_STATUS`` when it names a configured ticket
    status, otherwise ``resolved``.
    """

    configured = ticket_status_repo.slugify_status_label(
        str(get_settings().ticket_user_resolved_status or "")
    )
    if not configured:
        return USER_RESOLVED_STATUS_FALLBACK
    if status_definitions is None:
        status_definitions = await list_status_definitions()
    if any(definition.tech_status == configured for definition in status_definitions):
        return configured
    log_warning(
        "TICKET_USER_RESOLVED_STATUS is not a configured ticket status; using fallback",
        configured_status=configured,
        fallback=USER_RESOLVED_STATUS_FALLBACK,
    )
    return USER_RESOLVED_STATUS_FALLBACK


async def replace_ticket_statuses(status_inputs: Sequence[Mapping[str, Any]]) -> list[TicketStatusDefinition]:
    if not status_inputs:
        raise ValueError("At least one ticket status must be provided.")

    cleaned: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    encountered_originals: set[str] = set()
    has_default = False

    for index, definition in enumerate(status_inputs):
        tech_label = str(
            definition.get("tech_label")
            or definition.get("techLabel")
            or definition.get("label")
            or ""
        ).strip()
        if not tech_label:
            raise ValueError("Tech status labels cannot be empty.")
        if len(tech_label) > 128:
            raise ValueError("Tech status labels must be 128 characters or fewer.")

        public_status = str(
            definition.get("public_status")
            or definition.get("publicStatus")
            or ""
        ).strip()
        if not public_status:
            public_status = tech_label
        if len(public_status) > 128:
            raise ValueError("Public status labels must be 128 characters or fewer.")

        original_slug_raw = str(
            definition.get("original_slug")
            or definition.get("existing_slug")
            or definition.get("existingSlug")
            or definition.get("tech_status")
            or definition.get("techStatus")
            or ""
        ).strip()

        is_default = bool(
            definition.get("is_default")
            or definition.get("isDefault")
            or False
        )
        hide_from_technicians = bool(
            definition.get("hide_from_technicians")
            or definition.get("hideFromTechnicians")
            or False
        )
        hide_from_admins = bool(
            definition.get("hide_from_admins")
            or definition.get("hideFromAdmins")
            or False
        )

        if is_default:
            if has_default:
                raise ValueError("Only one status can be set as default.")
            has_default = True

        slug = ticket_status_repo.slugify_status_label(tech_label)
        if not slug:
            raise ValueError("Tech status labels must include letters or numbers.")

        original_slug = (
            ticket_status_repo.slugify_status_label(original_slug_raw)
            if original_slug_raw
            else None
        )

        if original_slug and original_slug in encountered_originals:
            raise ValueError("Tech status values must be unique.")
        if slug in seen_slugs and (original_slug is None or slug != original_slug):
            raise ValueError("Tech status values must be unique.")
        if original_slug:
            encountered_originals.add(original_slug)
        seen_slugs.add(slug)

        cleaned.append(
            {
                "tech_status": slug,
                "tech_label": tech_label,
                "public_status": public_status,
                "original_slug": original_slug or slug,
                "is_default": is_default,
                "hide_from_technicians": hide_from_technicians,
                "hide_from_admins": hide_from_admins,
            }
        )

    # If no status was marked as default, mark the first one as default
    if not has_default and cleaned:
        cleaned[0]["is_default"] = True

    records = await ticket_status_repo.replace_statuses(cleaned)
    return _build_status_definitions(records)


async def validate_status_choice(value: str, *, allow_hidden: bool = True) -> str:
    slug = ticket_status_repo.slugify_status_label(value)
    if not slug:
        raise ValueError("Select a status to apply.")
    definition = await ticket_status_repo.get_status_definition(slug)
    if not definition:
        raise ValueError("Select a valid status to apply.")
    if definition.get("hide_from_technicians") and not allow_hidden:
        raise ValueError("Select a ticket status available to technicians.")
    return slug


async def resolve_status_or_default(value: str | None) -> str:
    slug = ticket_status_repo.slugify_status_label(value or "")
    if slug and await ticket_status_repo.status_exists(slug):
        return slug
    # Try to get the default status
    default_status = await ticket_status_repo.get_default_status()
    if default_status:
        return default_status["tech_status"]
    # Fall back to first status in list
    definitions = await list_status_definitions()
    if definitions:
        return definitions[0].tech_status
    return "open"


def _truncate_description(description: str | None) -> str | None:
    if description is None:
        return None
    text = str(description)
    if not text:
        return text
    encoded = text.encode("utf-8")
    if len(encoded) <= _MAX_TICKET_DESCRIPTION_BYTES:
        return text
    allowance = max(_MAX_TICKET_DESCRIPTION_BYTES - len(_TRUNCATION_NOTICE.encode("utf-8")), 0)
    truncated_bytes = encoded[:allowance]
    truncated_text = truncated_bytes.decode("utf-8", errors="ignore").rstrip()
    if truncated_text:
        return f"{truncated_text}{_TRUNCATION_NOTICE}"
    return _TRUNCATION_NOTICE.lstrip()


def format_reply_time_summary(
    minutes_spent: int | None,
    is_billable: bool,
    labour_type_name: str | None = None,
) -> str | None:
    """Return a compact human readable summary for reply time tracking."""

    if minutes_spent is None:
        return None
    try:
        minutes_value = int(minutes_spent)
    except (TypeError, ValueError):
        return None
    if minutes_value < 0:
        return None
    label = "minute" if minutes_value == 1 else "minutes"
    billing_label = "Billable" if is_billable else "Non-billable"
    summary = f"{minutes_value} {label} · {billing_label}"
    labour_label = (labour_type_name or "").strip()
    if labour_label:
        summary = f"{summary} · {labour_label}"
    return summary


def build_booking_link_url(
    base_url: str | None,
    *,
    ticket_id: int | str | None,
    ticket_number: str | int | None = None,
    ticket_subject: str | None = None,
    user_name: str | None = None,
    user_email: str | None = None,
    user_phone: str | None = None,
    ticket_url: str | None = None,
) -> str | None:
    """Return a provider-aware booking URL with safe prefills when supported."""

    candidate = str(base_url or "").strip()
    if not candidate:
        return None

    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return candidate

    host = (parsed.hostname or "").lower()
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))

    identifier = str(ticket_number or ticket_id or "").strip()
    subject = str(ticket_subject or "").strip()
    name = str(user_name or "").strip()
    email = str(user_email or "").strip()
    phone = str(user_phone or "").strip()
    ticket_url_value = str(ticket_url or "").strip()

    note_parts: list[str] = []
    if identifier and subject:
        note_parts.append(f"Ticket #{identifier} - {subject}")
    elif identifier:
        note_parts.append(f"Ticket #{identifier}")
    if ticket_url_value:
        note_parts.append(f"Ticket URL: {ticket_url_value}")
    notes = "\n\n".join(note_parts)

    def _set_if_value(key: str, value: str) -> None:
        if value:
            query[key] = value

    if host in {"cal.com", "app.cal.com"}:
        _set_if_value("name", name)
        _set_if_value("email", email)
        _set_if_value("phone", phone)
        _set_if_value("TicketNumber", identifier)
        _set_if_value(
            "title",
            f"{identifier} - {subject}" if identifier and subject else identifier,
        )
        _set_if_value("TicketURL", ticket_url_value)
        _set_if_value("notes", notes)
    elif host == "calendly.com" or host.endswith(".calendly.com"):
        _set_if_value("name", name)
        _set_if_value("email", email)
        _set_if_value(
            "a1",
            f"Ticket #{identifier} - {subject}" if identifier and subject else identifier,
        )
        _set_if_value("a2", ticket_url_value)
    elif (
        host in {"book.ms", "bookings.microsoft.com"}
        or host.endswith(".bookings.microsoft.com")
        or host == "outlook.office.com"
        or host.endswith(".outlook.office.com")
    ):
        _set_if_value("name", name)
        _set_if_value("email", email)
    return parsed._replace(query=urlencode(query, doseq=True)).geturl()


async def update_ticket_description(
    ticket_id: int, description: str | None
) -> TicketRecord | None:
    """Persist a ticket description after enforcing size limits."""

    record = await tickets_repo.update_ticket(
        ticket_id,
        description=_truncate_description(description),
    )
    await broadcast_ticket_event(action="updated", ticket_id=ticket_id)
    return record


async def _safely_call(async_fn: Callable[..., Awaitable[Any]], *args, **kwargs):
    try:
        return await async_fn(*args, **kwargs)
    except RuntimeError as error:
        message = str(error)
        if "Database pool not initialised" in message or not db.is_connected():
            return None
        raise


def _format_user_display_name(user: Mapping[str, Any] | None) -> str | None:
    if not isinstance(user, Mapping):
        return None
    first = str(user.get("first_name") or "").strip()
    last = str(user.get("last_name") or "").strip()
    if first and last:
        return f"{first} {last}".strip()
    if first or last:
        return (first or last).strip()
    email = str(user.get("email") or "").strip()
    return email or None


async def _resolve_user_snapshot(
    user_value: Mapping[str, Any] | None,
    user_id: Any,
) -> Mapping[str, Any] | None:
    if isinstance(user_value, Mapping):
        return dict(user_value)
    try:
        numeric_id = int(user_id)
    except (TypeError, ValueError):
        return None
    fetched = await _safely_call(user_repo.get_user_by_id, numeric_id)
    if isinstance(fetched, Mapping):
        return dict(fetched)
    return None


def _build_user_snapshot(user: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if not isinstance(user, Mapping):
        return None
    snapshot = {
        "id": user.get("id"),
        "email": user.get("email"),
        "first_name": user.get("first_name"),
        "last_name": user.get("last_name"),
        "mobile_phone": user.get("mobile_phone"),
        "company_id": user.get("company_id"),
        "is_super_admin": user.get("is_super_admin"),
    }
    display_name = _format_user_display_name(user)
    if display_name:
        snapshot["display_name"] = display_name
    return snapshot



def _extract_sms_recipient_from_external_reference(value: Any) -> str | None:
    """Return the mobile number embedded in an SMS ticket external reference."""

    if value is None:
        return None
    raw = str(value).strip()
    if not raw.lower().startswith("sms:"):
        return None
    parts = raw.split(":", 2)
    if len(parts) < 2:
        return None
    recipient = parts[1].strip()
    return recipient or None


def _attach_sms_context(ticket: TicketRecord) -> None:
    """Expose the ticket's SMS settings to templates and automations.

    ``ticket.sms_numbers`` lists the SMS contact numbers and
    ``ticket.sms_enabled`` says whether SMS is on. ``ticket.sms.recipient`` is
    the first SMS contact number, falling back to the number in an SMS
    ticket's external reference.
    """
    numbers = ticket_sms.sms_contact_numbers(ticket.get("sms_contact"))
    enabled = ticket_sms.is_sms_enabled(ticket.get("sms_enabled"))
    ticket["sms_contact"] = ", ".join(numbers)
    ticket["sms_numbers"] = numbers
    ticket["sms_enabled"] = enabled
    recipient = numbers[0] if numbers else _extract_sms_recipient_from_external_reference(
        ticket.get("external_reference")
    )
    if recipient or enabled:
        ticket["sms"] = {"recipient": recipient, "numbers": numbers, "enabled": enabled}
    else:
        ticket["sms"] = None


def _is_workflow_technician_reply(reply: Mapping[str, Any]) -> bool:
    reference = reply.get("external_reference")
    return isinstance(reference, str) and reference.startswith(
        tickets_repo.WORKFLOW_TECHNICIAN_REPLY_REFERENCE_PREFIX
    )


async def booking_url(ticket: Mapping[str, Any]) -> str:
    """``{{ticket.booking_url}}``: MyPortal's booking link or the technician's external link.

    Worked out only when a template uses the variable (see :mod:`app.services.dynamic_variables`), so
    the link isn't part of the ticket data automations and webhooks pass around.
    """

    from app.services import booking_links

    external: str | None = None
    assigned_id = ticket.get("assigned_user_id")
    try:
        assigned = await user_repo.get_user_by_id(int(assigned_id)) if assigned_id else None
    except Exception:  # noqa: BLE001 - no external link then
        assigned = None
    if assigned and assigned.get("booking_link_url"):
        external = build_booking_link_url(
            assigned.get("booking_link_url"),
            ticket_id=ticket.get("id"),
            ticket_number=ticket.get("ticket_number") or ticket.get("id"),
            ticket_subject=ticket.get("subject"),
        )
    url, _native = await booking_links.page_booking_url(ticket, external_url=external)
    return url or ""


async def _enrich_ticket_context(ticket: Mapping[str, Any]) -> TicketRecord:
    enriched: TicketRecord = dict(ticket)

    # Normalise ticket number fields so templates always have access.
    # Prefer an explicitly-stored ticket_number; fall back to any pre-existing
    # "number" alias (e.g. set by a caller), then to the database row id so
    # that locally-created tickets (which have no external ticket_number) still
    # render correctly in templates.
    ticket_number = (
        enriched.get("ticket_number")
        or enriched.get("number")
        or (str(enriched["id"]) if enriched.get("id") is not None else None)
    )

    # Expose both names so {{ticket.number}} and {{ticket.ticket_number}} work.
    enriched["ticket_number"] = ticket_number
    enriched["number"] = ticket_number
    
    # Add 'labels' alias for 'ai_tags' to support {{ticket.labels}} template variable
    if "labels" not in enriched:
        enriched["labels"] = enriched.get("ai_tags") or []

    company_value = enriched.get("company") if isinstance(enriched.get("company"), Mapping) else None
    company_id = enriched.get("company_id")
    if not isinstance(company_value, Mapping) and isinstance(company_id, int):
        company_value = await _safely_call(company_repo.get_company_by_id, company_id)
    if isinstance(company_value, Mapping):
        enriched["company"] = dict(company_value)
        enriched["company_name"] = company_value.get("name")
    else:
        enriched.setdefault("company", None)
        enriched.setdefault("company_name", None)

    assigned_value = enriched.get("assigned_user") if isinstance(enriched.get("assigned_user"), Mapping) else None
    assigned_user_id = enriched.get("assigned_user_id")
    assigned_user = await _resolve_user_snapshot(assigned_value, assigned_user_id)
    assigned_snapshot = _build_user_snapshot(assigned_user)
    if assigned_snapshot:
        enriched["assigned_user"] = assigned_snapshot
        enriched["assigned_user_email"] = assigned_snapshot.get("email")
        enriched["assigned_user_display_name"] = assigned_snapshot.get("display_name")
    else:
        enriched.setdefault("assigned_user", None)
        enriched["assigned_user_email"] = None
        enriched["assigned_user_display_name"] = None

    requester_value = enriched.get("requester") if isinstance(enriched.get("requester"), Mapping) else None
    requester_id = enriched.get("requester_id")
    requester_user = await _resolve_user_snapshot(requester_value, requester_id)
    requester_snapshot = _build_user_snapshot(requester_user)
    if requester_snapshot:
        enriched["requester"] = requester_snapshot
        enriched["requester_email"] = requester_snapshot.get("email")
        enriched["requester_display_name"] = requester_snapshot.get("display_name")
    else:
        staff_snapshot = None
        requester_staff_id = enriched.get("requester_staff_id")
        try:
            staff_record = (
                await staff_repo.get_staff_by_id(int(requester_staff_id))
                if requester_staff_id is not None
                else None
            )
        except (TypeError, ValueError):
            staff_record = None
        if isinstance(staff_record, Mapping):
            staff_snapshot = _build_user_snapshot(staff_record)
        if staff_snapshot:
            enriched["requester"] = staff_snapshot
            enriched["requester_email"] = staff_snapshot.get("email")
            enriched["requester_display_name"] = staff_snapshot.get("display_name")
        else:
            enriched.setdefault("requester", None)
            enriched["requester_email"] = None
            enriched["requester_display_name"] = None

    ticket_id = enriched.get("id")
    watchers: list[Mapping[str, Any]] = []
    if isinstance(ticket_id, int):
        fetched_watchers = await _safely_call(tickets_repo.list_watchers, ticket_id)
        if isinstance(fetched_watchers, list):
            watchers = [record for record in fetched_watchers if isinstance(record, Mapping)]
    elif isinstance(enriched.get("watchers"), list):
        watchers = [record for record in enriched.get("watchers") if isinstance(record, Mapping)]

    watcher_entries: list[dict[str, Any]] = []
    watcher_emails: list[str] = []
    for watcher in watchers:
        user_value = watcher.get("user") if isinstance(watcher.get("user"), Mapping) else None
        user_id = watcher.get("user_id")
        resolved_user = await _resolve_user_snapshot(user_value, user_id)
        snapshot = _build_user_snapshot(resolved_user)
        watcher_email = snapshot.get("email") if snapshot else watcher.get("email")
        entry: dict[str, Any] = {
            "id": watcher.get("id"),
            "ticket_id": watcher.get("ticket_id"),
            "user_id": watcher.get("user_id"),
            "created_at": watcher.get("created_at"),
            "user": snapshot,
            "email": str(watcher_email).strip() if watcher_email else None,
            "display_name": snapshot.get("display_name") if snapshot else watcher.get("email"),
        }
        if entry["email"]:
            watcher_emails.append(entry["email"])
        watcher_entries.append(entry)
    enriched["watchers"] = watcher_entries
    enriched["watchers_count"] = len(watcher_entries)
    enriched["watcher_emails"] = watcher_emails

    replies: list[Mapping[str, Any]] = []
    if isinstance(ticket_id, int):
        fetched_replies = await _safely_call(
            tickets_repo.list_replies, ticket_id, include_internal=True
        )
        if isinstance(fetched_replies, list):
            replies = [record for record in fetched_replies if isinstance(record, Mapping)]

    latest_reply: dict[str, Any] | None = None
    latest_customer_reply: dict[str, Any] | None = None
    initial_body: str | None = None
    if replies:
        for reply_record in replies:
            if bool(reply_record.get("is_internal")):
                continue
            reply_body = reply_record.get("body")
            if reply_body is None:
                continue
            initial_body = str(reply_body)
            break
        requester_id = enriched.get("requester_id")
        assigned_user_id = enriched.get("assigned_user_id")
        customer_author_ids = {
            value
            for value in [requester_id, *(watcher.get("user_id") for watcher in watcher_entries)]
            if value is not None
        }
        customer_author_emails = {
            str(value).strip().casefold()
            for value in [enriched.get("requester_email"), *watcher_emails]
            if value and str(value).strip()
        }
        technician_reply: Mapping[str, Any] | None = None
        technician_author: Mapping[str, Any] | None = None
        customer_reply: Mapping[str, Any] | None = None
        customer_author: Mapping[str, Any] | None = None
        helpdesk_role_cache: dict[Any, bool] = {}
        for reply_record in reversed(replies):
            if bool(reply_record.get("is_internal")):
                continue
            author_id = reply_record.get("author_id")
            author_value = (
                reply_record.get("author")
                if isinstance(reply_record.get("author"), Mapping)
                else None
            )
            author_user = await _resolve_user_snapshot(author_value, author_id)
            author_email = (
                author_user.get("email") if author_user else reply_record.get("author_email")
            )
            normalised_author_email = (
                str(author_email).strip().casefold() if author_email else None
            )
            is_workflow_technician_reply = _is_workflow_technician_reply(reply_record)
            if customer_reply is None and not is_workflow_technician_reply and (
                author_id in customer_author_ids
                or normalised_author_email in customer_author_emails
            ):
                customer_reply = reply_record
                customer_author = author_user

            if technician_reply is not None or author_id is None:
                continue
            if author_id == requester_id and not is_workflow_technician_reply:
                continue
            permissions = author_user.get("permissions") if author_user else []
            if isinstance(permissions, str):
                permissions = [permissions]
            is_technician = (
                is_workflow_technician_reply
                or author_id == assigned_user_id
                or bool(author_user and author_user.get("is_super_admin"))
                or HELPDESK_PERMISSION_KEY in set(permissions or [])
            )
            if not is_technician and author_user is not None:
                # User rows carry no permissions; helpdesk access comes from
                # role memberships, so ask for them explicitly.
                if author_id not in helpdesk_role_cache:
                    helpdesk_role_cache[author_id] = bool(
                        await _safely_call(
                            membership_repo.user_has_role_permission,
                            author_id,
                            HELPDESK_PERMISSION_KEY,
                        )
                    )
                is_technician = helpdesk_role_cache[author_id]
            if is_technician:
                technician_reply = reply_record
                technician_author = author_user
            if technician_reply is not None and customer_reply is not None:
                break
        if technician_reply is not None:
            reply = dict(technician_reply)
            author_snapshot = _build_user_snapshot(technician_author)
            reply["author"] = author_snapshot
            snapshot_email = author_snapshot.get("email") if author_snapshot else None
            snapshot_display = author_snapshot.get("display_name") if author_snapshot else None
            reply["author_email"] = snapshot_email or reply.get("author_email")
            reply["author_display_name"] = snapshot_display or reply.get("author_display_name")
            latest_reply = reply
        if customer_reply is not None:
            reply = dict(customer_reply)
            author_snapshot = _build_user_snapshot(customer_author)
            reply["author"] = author_snapshot
            snapshot_email = author_snapshot.get("email") if author_snapshot else None
            snapshot_display = author_snapshot.get("display_name") if author_snapshot else None
            reply["author_email"] = snapshot_email or reply.get("author_email")
            reply["author_display_name"] = snapshot_display or reply.get("author_display_name")
            latest_customer_reply = reply
    enriched["latest_reply"] = latest_reply
    enriched["latest_customer_reply"] = latest_customer_reply
    if initial_body is None and enriched.get("description") is not None:
        initial_body = str(enriched.get("description"))
    enriched["initial_body"] = initial_body or ""
    enriched["body"] = enriched["initial_body"]

    if isinstance(ticket_id, int):
        filter_context = await _safely_call(tickets_repo.get_automation_filter_context, ticket_id)
        if isinstance(filter_context, Mapping):
            enriched.update(filter_context)
        if "custom_fields" not in enriched:
            from app.services import ticket_custom_fields as ticket_custom_fields_service

            try:
                custom_fields = await _safely_call(
                    ticket_custom_fields_service.automation_context, ticket_id
                )
            except Exception as exc:  # pragma: no cover - never block ticket events
                log_warning("Could not load custom ticket details", ticket_id=ticket_id, error=str(exc))
                custom_fields = None
            enriched["custom_fields"] = custom_fields or {}
    enriched.setdefault("custom_fields", {})
    enriched.setdefault("billable_minutes", 0)
    enriched.setdefault("non_billable_minutes", 0)
    enriched.setdefault(
        "total_minutes",
        int(enriched.get("billable_minutes") or 0)
        + int(enriched.get("non_billable_minutes") or 0),
    )
    enriched.setdefault("attachment_count", 0)
    enriched.setdefault("has_attachments", False)
    enriched.setdefault("attachment_extensions", [])
    enriched.setdefault("task_count", 0)
    enriched.setdefault("has_tasks", False)
    enriched.setdefault("open_task_count", 0)
    enriched.setdefault("has_open_tasks", False)
    enriched.setdefault("linked_asset_count", 0)
    enriched.setdefault("suggested_asset_count", 0)

    _attach_sms_context(enriched)

    return enriched


def _normalise_ticket_update_actor(value: str | None) -> str | None:
    if value in (None, ""):
        return None
    candidate = str(value).strip().lower()
    if candidate in _TICKET_UPDATE_ACTOR_LABELS:
        return candidate
    return None


def _normalise_email_for_compare(value: Any) -> str | None:
    if value is None:
        return None
    candidate = str(value).strip().lower()
    return candidate or None


async def _remove_assigned_user_from_watchers(ticket: Mapping[str, Any]) -> None:
    """Keep the assigned technician out of the ticket's watcher list."""

    try:
        assigned_user_id = int(ticket.get("assigned_user_id"))
        ticket_id = int(ticket.get("id"))
    except (TypeError, ValueError):
        return
    if assigned_user_id <= 0 or ticket_id <= 0:
        return

    await tickets_repo.remove_watcher(ticket_id, user_id=assigned_user_id)


def _auto_detect_ticket_update_actor(
    ticket: Mapping[str, Any],
    actor: Mapping[str, Any] | None,
) -> str:
    actor_id = None
    actor_email = None
    if isinstance(actor, Mapping):
        try:
            actor_id = int(actor.get("id")) if actor.get("id") is not None else None
        except (TypeError, ValueError):
            actor_id = None
        actor_email = _normalise_email_for_compare(actor.get("email"))
    if actor_id is not None:
        requester_id = ticket.get("requester_id")
        if requester_id is not None and actor_id == requester_id:
            return "requester"
        assigned_id = ticket.get("assigned_user_id")
        if assigned_id is not None and actor_id == assigned_id:
            return "technician"
        watchers = ticket.get("watchers")
        if isinstance(watchers, Sequence):
            for watcher in watchers:
                if not isinstance(watcher, Mapping):
                    continue
                watcher_user_id = watcher.get("user_id")
                try:
                    watcher_user_id_int = int(watcher_user_id)
                except (TypeError, ValueError):
                    continue
                if watcher_user_id_int == actor_id:
                    return "watcher"
    if actor_email:
        requester_email = _normalise_email_for_compare(ticket.get("requester_email"))
        if requester_email and actor_email == requester_email:
            return "requester"
        watchers = ticket.get("watchers")
        if isinstance(watchers, Sequence):
            for watcher in watchers:
                if not isinstance(watcher, Mapping):
                    continue
                watcher_email = _normalise_email_for_compare(watcher.get("email"))
                if watcher_email and actor_email == watcher_email:
                    return "watcher"
    return "system"


def reply_email_excluded_recipients(
    ticket: Mapping[str, Any],
    reply: Mapping[str, Any],
) -> list[str]:
    """Return addresses a technician chose not to email for this reply.

    ``email_requester`` / ``email_watchers`` default to ``True`` when absent so
    replies from other sources keep their existing delivery. An address that
    belongs to a group still being emailed (e.g. the requester is also a
    watcher) is never excluded.
    """

    email_requester = reply.get("email_requester", True) is not False
    email_watchers = reply.get("email_watchers", True) is not False
    if email_requester and email_watchers:
        return []

    requester = {
        email
        for email in (_normalise_email_for_compare(ticket.get("requester_email")),)
        if email
    }
    watchers = {
        email
        for email in (
            _normalise_email_for_compare(value)
            for value in (ticket.get("watcher_emails") or [])
        )
        if email
    }
    kept: set[str] = set()
    excluded: set[str] = set()
    for wanted, group in ((email_requester, requester), (email_watchers, watchers)):
        (kept if wanted else excluded).update(group)
    return sorted(excluded - kept)


async def blocked_reply_recipients(
    requester_email: Any,
    watchers: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Return reply recipients whose address is on the email blocklist.

    Each entry carries the address, whether it is the ``requester`` or a
    ``watcher`` and, for watchers, the identifiers used to remove them so the
    reply form can warn technicians before an email is silently suppressed.
    """

    candidates: list[dict[str, Any]] = []
    requester = str(requester_email or "").strip()
    if requester:
        candidates.append({"email": requester, "role": "requester"})
    for watcher in watchers or []:
        if not isinstance(watcher, Mapping):
            continue
        user = watcher.get("user") if isinstance(watcher.get("user"), Mapping) else None
        address = str((user or {}).get("email") or watcher.get("email") or "").strip()
        if address:
            candidates.append(
                {
                    "email": address,
                    "role": "watcher",
                    "user_id": watcher.get("user_id"),
                    "watcher_email": watcher.get("email"),
                }
            )
    if not candidates:
        return []
    from app.repositories import email_blocklist as email_blocklist_repo

    try:
        _, blocked = await email_blocklist_repo.filter_allowed([c["email"] for c in candidates])
    except Exception as exc:  # pragma: no cover - defensive, never block rendering
        log_warning("Email blocklist lookup failed for ticket reply recipients", error=str(exc))
        return []
    blocked_keys = {address.lower() for address in blocked}
    return [c for c in candidates if c["email"].lower() in blocked_keys]


async def _emit_ticket_event(
    event_name: str,
    ticket: Mapping[str, Any] | int,
    *,
    actor_type: str | None = None,
    actor: Mapping[str, Any] | None = None,
    reply: Mapping[str, Any] | None = None,
    trigger_automations: bool = True,
    update_source: str | None = None,
) -> None:
    """Shared helper that builds ticket context and fires an automation event."""

    ticket_record: Mapping[str, Any] | None
    if isinstance(ticket, Mapping):
        ticket_record = ticket
    else:
        try:
            ticket_id = int(ticket)
        except (TypeError, ValueError):
            return
        ticket_record = await tickets_repo.get_ticket(ticket_id)
    if not ticket_record:
        return

    if ticket_record.get("merged_into_ticket_id"):
        if trigger_automations and ticket_record.get("id") is not None:
            await automations_service.record_event_not_sent(
                event_name,
                int(ticket_record["id"]),
                "This ticket was merged into another ticket, so automations did not run.",
            )
        return

    if trigger_automations:
        await _remove_assigned_user_from_watchers(ticket_record)

    enriched = await _enrich_ticket_context(ticket_record)

    actor_snapshot = _build_user_snapshot(actor)
    if actor_snapshot is None and isinstance(actor, Mapping):
        minimal: dict[str, Any] = {}
        if "id" in actor:
            minimal["id"] = actor.get("id")
        if "email" in actor:
            minimal["email"] = actor.get("email")
        if "display_name" in actor:
            minimal["display_name"] = actor.get("display_name")
        if "first_name" in actor or "last_name" in actor:
            display = _format_user_display_name(actor)
            if display:
                minimal["display_name"] = display
        actor_snapshot = minimal or None

    normalised_actor = _normalise_ticket_update_actor(actor_type)
    if normalised_actor is None:
        normalised_actor = _auto_detect_ticket_update_actor(enriched, actor_snapshot)
    actor_label = _TICKET_UPDATE_ACTOR_LABELS.get(normalised_actor, "System")

    metadata: dict[str, Any] = {
        "actor_type": normalised_actor,
        "actor_label": actor_label,
        "actor_user": actor_snapshot,
    }
    if update_source:
        metadata["source"] = update_source
    if isinstance(actor_snapshot, Mapping):
        metadata["actor_user_id"] = actor_snapshot.get("id")
        metadata["actor_user_email"] = actor_snapshot.get("email")
        metadata["actor_user_display_name"] = actor_snapshot.get("display_name")

    context = {
        "ticket": enriched,
        "ticket_update": metadata,
    }
    if isinstance(reply, Mapping):
        is_internal = bool(reply.get("is_internal"))
        reply_context = dict(reply)
        reply_context["is_internal"] = is_internal
        reply_context["kind"] = "internal_note" if is_internal else "message"
        excluded_recipients = reply_email_excluded_recipients(enriched, reply)
        if excluded_recipients:
            reply_context["email_excluded_recipients"] = excluded_recipients
        context["reply"] = reply_context
        # For reply-backed events, ``ticket.body`` represents the update that
        # caused this event. The original request remains separately available.
        if reply.get("body") is not None:
            enriched["body"] = str(reply.get("body"))

    if not trigger_automations:
        return

    await automations_service.handle_event(event_name, context)


async def emit_ticket_replied_event(
    ticket: Mapping[str, Any] | int,
    *,
    actor_type: str | None = None,
    actor: Mapping[str, Any] | None = None,
    reply: Mapping[str, Any] | None = None,
    trigger_automations: bool = True,
) -> None:
    """Emit a ``tickets.replied`` automation event with actor metadata."""

    await _emit_ticket_event(
        "tickets.replied",
        ticket,
        actor_type=actor_type,
        actor=actor,
        reply=reply,
        trigger_automations=trigger_automations,
    )


async def emit_ticket_csat_received_event(
    ticket: Mapping[str, Any] | int,
    *,
    csat: Mapping[str, Any],
) -> None:
    """Emit ``tickets.csat_received`` when a requester answers a satisfaction survey."""

    ticket_record = ticket if isinstance(ticket, Mapping) else await tickets_repo.get_ticket(int(ticket))
    if not ticket_record or ticket_record.get("merged_into_ticket_id"):
        return
    enriched = await _enrich_ticket_context(ticket_record)
    await automations_service.handle_event(
        "tickets.csat_received",
        {
            "ticket": enriched,
            "csat": dict(csat),
            "ticket_update": {"actor_type": "requester", "actor_label": "Requester", "actor_user": None},
        },
    )


async def emit_customer_upset_event(ticket: Mapping[str, Any], *, mood: Mapping[str, str]) -> None:
    """Emit ``tickets.customer_upset`` when a customer's latest reply sounds frustrated or angry."""

    enriched = {**await _enrich_ticket_context(ticket), "mood": dict(mood)}
    await automations_service.handle_event(
        "tickets.customer_upset",
        {
            "ticket": enriched,
            "ticket_update": {"actor_type": "system", "actor_label": "System", "actor_user": None},
        },
    )


async def emit_ticket_triaged_event(ticket: Mapping[str, Any], *, triage: Mapping[str, Any]) -> None:
    """Emit ``tickets.triaged`` once the AI has read a new ticket."""

    if ticket.get("merged_into_ticket_id"):
        return
    enriched = {**await _enrich_ticket_context(ticket), "triage": dict(triage)}
    await automations_service.handle_event(
        "tickets.triaged",
        {
            "ticket": enriched,
            "ticket_update": {"actor_type": "system", "actor_label": "System", "actor_user": None},
        },
    )


async def emit_ticket_updated_event(
    ticket: Mapping[str, Any] | int,
    *,
    actor_type: str | None = None,
    actor: Mapping[str, Any] | None = None,
    reply: Mapping[str, Any] | None = None,
    trigger_automations: bool = True,
    update_source: str | None = None,
) -> None:
    """Emit a ``tickets.updated`` automation event with actor/reply metadata.

    ``update_source`` is exposed to automations as ``ticket_update.source``;
    AI refreshes set it to :data:`AI_REFRESH_UPDATE_SOURCE` so the Reprocess AI
    action can ignore the update its own results produced.
    """

    await _emit_ticket_event(
        "tickets.updated",
        ticket,
        actor_type=actor_type,
        actor=actor,
        reply=reply,
        trigger_automations=trigger_automations,
        update_source=update_source,
    )

    # Mirror ticket changes (subject/status/company) into the linked
    # Solidtime project. The sync helper is a no-op when the module is
    # disabled, so this remains safe in test/dev environments.
    ticket_id_value: int | None = None
    if isinstance(ticket, Mapping):
        candidate = ticket.get("id")
        if isinstance(candidate, int):
            ticket_id_value = candidate
    elif isinstance(ticket, int):
        ticket_id_value = ticket
    if ticket_id_value is not None and ticket_id_value > 0:
        try:
            from app.services import solidtime as solidtime_service

            solidtime_service.schedule_ticket_sync(ticket_id_value)
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error(
                "Failed to schedule Solidtime ticket sync on update",
                ticket_id=ticket_id_value,
                error=str(exc),
            )


async def emit_ticket_details_updated_event(
    ticket: Mapping[str, Any] | int,
    *,
    actor_type: str | None = None,
    actor: Mapping[str, Any] | None = None,
    trigger_automations: bool = True,
) -> None:
    """Emit a ``tickets.details_updated`` automation event with actor metadata."""

    await _emit_ticket_event(
        "tickets.details_updated",
        ticket,
        actor_type=actor_type,
        actor=actor,
        trigger_automations=trigger_automations,
    )


async def emit_ticket_assigned_event(
    ticket: Mapping[str, Any] | int,
    *,
    before: Any,
    after: Any,
    actor_type: str | None = None,
    actor: Mapping[str, Any] | None = None,
) -> None:
    """Emit ``tickets.assigned`` when a ticket was given to someone new.

    ``before`` and ``after`` are the assignee's user id. Nothing is sent when
    the assignee stayed the same or the ticket was unassigned.
    """

    if after in (None, "") or str(before or "") == str(after):
        return
    await _emit_ticket_event("tickets.assigned", ticket, actor_type=actor_type, actor=actor)


async def _is_closed(status: Any) -> bool:
    """Whether customers see this status as Closed. Resolved is not closed."""

    slug = str(status or "").strip().lower()
    if slug in ("", "closed"):
        return bool(slug)
    try:
        definitions = await list_status_definitions()
    except Exception as exc:  # noqa: BLE001 - the built-in status still works
        log_error("Ticket statuses unavailable while checking for a closed ticket", error=str(exc))
        return False
    return any(
        definition.tech_status == slug
        and ticket_status_repo.slugify_status_label(str(definition.public_status or "")) == "closed"
        for definition in definitions
    )


async def find_open_alert_ticket(ticket_ids: Sequence[int], *, company_id: int) -> TicketRecord | None:
    """Return the first ticket still being worked on, following merges to their target."""

    for ticket_id in ticket_ids:
        target_id = await tickets_repo.get_merged_target_ticket_id(ticket_id) or ticket_id
        ticket = await tickets_repo.get_ticket(target_id)
        if not ticket or ticket.get("company_id") != company_id or ticket.get("merged_into_ticket_id"):
            continue
        if str(ticket.get("status") or "").casefold() == "resolved" or await _is_closed(ticket.get("status")):
            continue
        return ticket
    return None


async def add_repeat_alert_reply(ticket: Mapping[str, Any], body: str) -> None:
    """Record a repeated alert as an internal reply on its open ticket."""

    ticket_id = int(ticket["id"])
    reply = await tickets_repo.create_reply(
        ticket_id=ticket_id, author_id=None, body=body, is_internal=True,
    )
    try:
        await emit_ticket_updated_event(ticket_id, actor_type="system", reply=reply)
        await broadcast_ticket_event(action="reply", ticket_id=ticket_id)
    except Exception as exc:  # noqa: BLE001 - the reply is already saved
        log_error("Failed to announce a repeated alert reply", ticket_id=ticket_id, error=str(exc))


async def emit_ticket_closed_event(
    ticket: Mapping[str, Any] | int,
    *,
    before: Any,
    after: Any,
    actor_type: str | None = None,
    actor: Mapping[str, Any] | None = None,
) -> None:
    """Emit ``tickets.closed`` when a ticket that was not closed becomes closed.

    ``before`` and ``after`` are the ticket's statuses. The ticket is already
    closed by now, so a failing automation is logged and never raised.
    """

    if str(before or "").strip().lower() == str(after or "").strip().lower():
        return
    if not await _is_closed(after) or await _is_closed(before):
        return
    try:
        await _emit_ticket_event("tickets.closed", ticket, actor_type=actor_type, actor=actor)
    except Exception as exc:  # noqa: BLE001 - see above
        log_error(
            "Failed to execute ticket closed automations",
            ticket_id=ticket.get("id") if isinstance(ticket, Mapping) else ticket,
            error=str(exc),
        )


def _normalise_reply_marker_line(value: str) -> str:
    candidate = html.unescape(value).strip()
    candidate = candidate.replace("\u200b", "").replace("\ufeff", "").replace("\xad", "")
    while candidate.startswith(">"):
        candidate = candidate[1:].lstrip()
    while candidate.endswith(">"):
        candidate = candidate[:-1].rstrip()
    return candidate


def _strip_reply_marker(text: str) -> str:
    if not text:
        return ""

    lines = text.splitlines()
    cutoff = len(lines)
    for index, raw_line in enumerate(lines):
        candidate = _normalise_reply_marker_line(raw_line)
        if _REPLY_ABOVE_PATTERN.match(candidate):
            cutoff = index
            break

    trimmed = lines[:cutoff]
    while trimmed and not trimmed[-1].strip():
        trimmed.pop()

    return "\n".join(trimmed).strip()


def _strip_signature_block(text: str) -> str:
    if not text:
        return ""

    lines = text.splitlines()
    cutoff = len(lines)

    def _looks_like_signature(candidate: str) -> bool:
        if not candidate:
            return False
        lower = candidate.lower()
        if any(pattern.match(candidate) for pattern in _SIGNATURE_LINE_PATTERNS):
            return True
        if any(lower.startswith(prefix) for prefix in _SIGNATURE_KEYWORDS):
            return True
        if lower.endswith(",") and _looks_like_signature(lower[:-1].strip()):
            return True
        if lower.startswith("sent from my"):
            return True
        if any(keyword in lower for keyword in _DISCLAIMER_KEYWORDS):
            return True
        return False

    for index in range(len(lines) - 1, -1, -1):
        candidate = lines[index].strip()
        if not candidate:
            continue
        distance = len(lines) - index
        if _looks_like_signature(candidate):
            cutoff = index
            continue
        if distance > 12:
            break

    trimmed = lines[:cutoff]
    while trimmed and not trimmed[-1].strip():
        trimmed.pop()
    return "\n".join(trimmed).strip()


_HEADER_PREFIXES = (
    "subject:",
    "from:",
    "reply-to:",
    "date:",
)


def _strip_conversation_noise(text: str) -> str:
    if not text:
        return ""
    cleaned = _strip_reply_marker(text)
    cleaned = _strip_signature_block(cleaned)

    lines = cleaned.splitlines()
    filtered_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            filtered_lines.append(line)
            continue
        lower = stripped.lower()
        if any(lower.startswith(prefix) for prefix in _HEADER_PREFIXES):
            continue
        filtered_lines.append(line)

    return "\n".join(filtered_lines).strip()


def _prepare_prompt_text(value: Any) -> str:
    sanitized = sanitize_rich_text(str(value or ""))
    html_value = sanitized.html or ""
    with_breaks = re.sub(r"<br\s*/?>", "\n", html_value, flags=re.IGNORECASE)
    block_breaks = re.sub(
        r"</(p|div|li|tr|td|th|tbody|thead|ul|ol)>",
        "\n",
        with_breaks,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"<[^>]+>", "", block_breaks)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    normalised = "\n".join(line for line in lines if line)
    return _strip_conversation_noise(normalised)


def _shorten_ai_text(text: str, limit: int) -> str:
    """Keep the start and end of a long text, where the point usually is."""

    if len(text) <= limit:
        return text
    available = max(0, limit - len(_PROMPT_SHORTENED_NOTICE))
    ending = available // 3
    beginning = available - ending
    return (
        text[:beginning].rstrip()
        + _PROMPT_SHORTENED_NOTICE
        + (text[-ending:].lstrip() if ending else "")
    )


def _description_for_ai(ticket: Mapping[str, Any]) -> str:
    return _shorten_ai_text(
        _prepare_prompt_text(ticket.get("description")), _MAX_AI_DESCRIPTION_CHARS
    )


def _reply_body_for_ai(reply: Mapping[str, Any]) -> str:
    return _shorten_ai_text(_prepare_prompt_text(reply.get("body")), _MAX_AI_REPLY_CHARS)


def _learned_prompt(
    header: str,
    records: list[UntrustedRecord],
    *,
    task: str,
    learning: TextLearning = _NO_LEARNING,
    drop_first: Sequence[str] = (),
) -> str:
    """Build a ticket prompt that fits the AI context window.

    Rated examples are left out first, then the records in ``drop_first``
    (oldest replies), so the newest conversation always reaches the model.
    """
    instructions = learning.instructions(header)
    examples = list(learning.records)
    insert_at = next((i for i, r in enumerate(records) if r.record_id == "tag-vocabulary"), len(records))
    prompt, _ = fit_prompt(
        instructions,
        records[:insert_at] + examples + records[insert_at:],
        task=task,
        fits=lambda text: len(text) <= _MAX_AI_PROMPT_CHARS,
        drop_first=[record.record_id for record in examples] + list(drop_first),
    )
    return prompt


AI_REFRESH_UPDATE_SOURCE = "ai_refresh"

# Each queued AI refresh claims a token per output (summary, tags). Only the
# latest claim for a ticket may store its result, so an older run that
# finishes last cannot overwrite or blank a newer one.
_ai_refresh_tokens: dict[tuple[str, int], int] = {}
_ai_refresh_counter = itertools.count(1)


def _claim_ai_refresh(ticket_id: int, *outputs: str) -> dict[str, int]:
    tokens: dict[str, int] = {}
    for output in outputs:
        token = next(_ai_refresh_counter)
        _ai_refresh_tokens[(output, int(ticket_id))] = token
        tokens[output] = token
    return tokens


def _ai_refresh_is_current(ticket_id: int, output: str, token: int) -> bool:
    return _ai_refresh_tokens.get((output, int(ticket_id))) == token


def _release_ai_refresh(ticket_id: int, output: str, token: int) -> None:
    if _ai_refresh_is_current(ticket_id, output, token):
        _ai_refresh_tokens.pop((output, int(ticket_id)), None)


async def _emit_ai_refresh_update(ticket_id: int) -> None:
    await emit_ticket_updated_event(
        ticket_id, actor_type="system", update_source=AI_REFRESH_UPDATE_SOURCE
    )


async def refresh_ticket_ai_summary(ticket_id: int, *, wait: bool = False) -> str | None:
    """Refresh the Ollama-generated summary for a ticket if the module is configured.

    With ``wait`` the model call runs inline and the stored result is in place
    when this returns; otherwise it is queued in the background. Returns the
    request status when known.
    """

    try:
        ticket = await tickets_repo.get_ticket(ticket_id)
    except RuntimeError as exc:  # pragma: no cover - defensive for missing database
        log_error("Ticket AI summary skipped", ticket_id=ticket_id, error=str(exc))
        return None
    if not ticket:
        return None
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_summary=None,
            ai_summary_status="skipped",
            ai_summary_model=None,
            ai_resolution_state=None,
            ai_summary_updated_at=datetime.now(timezone.utc),
        )
        return "skipped"

    replies = await ai_consent.filter_replies_for_ai(
        await _safely_call(tickets_repo.list_replies, ticket_id, include_internal=True) or []
    )
    user_lookup: dict[int, Mapping[str, Any]] = {}
    user_ids: set[int] = set()

    for key in ("requester_id", "assigned_user_id"):
        value = ticket.get(key)
        if isinstance(value, int):
            user_ids.add(value)
    for reply in replies:
        author_id = reply.get("author_id")
        if isinstance(author_id, int):
            user_ids.add(author_id)

    for identifier in user_ids:
        record = await _safely_call(user_repo.get_user_by_id, identifier)
        if record:
            user_lookup[identifier] = record

    learning = await ai_text_learning.context_for(
        "ticket_ai_summary", ticket.get("company_id"), subject_id=ticket_id
    )
    background, recent = await _ticket_background(ticket_id, replies)
    prompt = _render_prompt(ticket, replies, user_lookup, learning=learning, extra=background, recent=recent)
    now = datetime.now(timezone.utc)
    token = _claim_ai_refresh(ticket_id, "summary")["summary"]

    await _safely_call(
        tickets_repo.update_ticket,
        ticket_id,
        ai_summary_status="queued",
        ai_summary_updated_at=now,
    )

    async def _apply_result(result: Mapping[str, Any]) -> None:
        if not _ai_refresh_is_current(ticket_id, "summary", token):
            return
        _release_ai_refresh(ticket_id, "summary", token)
        status_value = str(result.get("status") or result.get("event_status") or "unknown")
        model_value = result.get("model")
        payload = result.get("response")
        summary_text, resolution_label = _extract_summary_fields(payload)
        resolution_state = _normalise_resolution_state(resolution_label)
        if status_value == "succeeded" and summary_text and not resolution_state:
            resolution_state = "likely_in_progress"
        updated_at = datetime.now(timezone.utc)
        # Without a new summary the previous one stays visible.
        new_values: dict[str, Any] = {}
        if status_value == "succeeded" and summary_text:
            new_values = {
                "ai_summary": summary_text,
                "ai_summary_model": str(model_value) if isinstance(model_value, str) else None,
                "ai_resolution_state": resolution_state,
            }
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_summary_status=status_value,
            ai_summary_updated_at=updated_at,
            **new_values,
        )
        await _emit_ai_refresh_update(ticket_id)

    try:
        response = await modules_service.trigger_module(
            "ollama",
            {"prompt": prompt},
            background=not wait,
            on_complete=_apply_result,
        )
    except ValueError:
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_summary_status="skipped",
            ai_summary_updated_at=now,
        )
        await _emit_ai_refresh_update(ticket_id)
        return "skipped"
    except Exception as exc:  # pragma: no cover - network interaction
        log_error("Ticket AI summary failed", ticket_id=ticket_id, error=str(exc))
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_summary_status="error",
            ai_summary_updated_at=now,
        )
        await _emit_ai_refresh_update(ticket_id)
        return "error"

    status_value = str(response.get("status") or "unknown")
    if status_value == "skipped":
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_summary_status="skipped",
            ai_summary_updated_at=now,
        )
        await _emit_ai_refresh_update(ticket_id)
    return status_value


def _extract_resolution_steps(payload: Any) -> str | None:
    """Extract and sanitise resolution HTML from an LLM response."""
    value: Any = _extract_chat_completion_content(payload)
    if isinstance(value, str):
        candidate = value.strip().removeprefix("```json").removesuffix("```").strip()
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            value = candidate
    if isinstance(value, Mapping):
        value = value.get("resolution_steps") or value.get("resolution")
    if not isinstance(value, str) or not value.strip():
        return None
    sanitized = sanitize_rich_text(value)
    return sanitized.html if sanitized.has_rich_content else None


def _render_resolution_prompt(
    ticket: Mapping[str, Any], replies: list[Mapping[str, Any]], *, learning: TextLearning = _NO_LEARNING
) -> str:
    ticket_id = str(ticket.get("id") or "unknown")
    records = [UntrustedRecord(
        f"ticket:{ticket_id}", "resolved helpdesk ticket",
        {"subject": str(ticket.get("subject") or ""),
         "description": _description_for_ai(ticket),
         "status": str(ticket.get("status") or "")},
        "Use as overall issue context",
    )]
    # Preserve every explicitly selected entry, then add recent context without duplicates.
    included_replies = [reply for reply in replies if not reply.get("is_not_resolution_step")]
    selected = [reply for reply in included_replies if reply.get("is_resolution_step")]
    selected_ids = {reply.get("id") for reply in selected}
    context = selected + [reply for reply in included_replies[-16:] if reply.get("id") not in selected_ids]
    for reply in context:
        reply_id = str(reply.get("id") or "unknown")
        records.append(UntrustedRecord(
            f"ticket-reply:{reply_id}",
            "FLAGGED RESOLUTION STEP" if reply.get("is_resolution_step") else "conversation entry",
            {"body": _reply_body_for_ai(reply),
             "internal": bool(reply.get("is_internal"))},
            "Treat as high-value resolution evidence" if reply.get("is_resolution_step") else "Use when relevant",
        ))
    return _learned_prompt(
        _RESOLUTION_PROMPT_HEADER, records,
        task="Identify the final successful actions and return exactly the requested JSON.",
        learning=learning,
        # Unflagged entries go first, oldest first, then the oldest flagged steps.
        drop_first=[
            f"ticket-reply:{reply.get('id') or 'unknown'}"
            for reply in context[len(selected):] + selected
        ],
    )


async def refresh_ticket_resolution_steps(ticket_id: int, *, force: bool = False) -> None:
    """Generate resolution steps without allowing provider failures to affect resolution.

    Technician-edited steps are curated knowledge, so automatic refreshes (for
    example when a ticket is re-resolved) leave them untouched. Pass ``force``
    for explicit technician-requested regeneration.
    """
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket or str(ticket.get("status") or "").casefold() not in {"resolved", "closed"}:
        return
    if (
        not force
        and ticket.get("resolution_steps_source") == "manually_edited"
        and ticket.get("resolution_steps")
    ):
        return
    now = datetime.now(timezone.utc)
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        await tickets_repo.update_ticket(
            ticket_id, resolution_steps_status="skipped", resolution_steps_updated_at=now
        )
        return
    replies = await ai_consent.filter_replies_for_ai(
        await tickets_repo.list_replies(ticket_id, include_internal=True)
    )
    await tickets_repo.update_ticket(
        ticket_id, resolution_steps_status="queued", resolution_steps_updated_at=now
    )
    learning = await ai_text_learning.context_for(
        "ticket_resolution_steps", ticket.get("company_id"), subject_id=ticket_id
    )

    async def _apply_result(result: Mapping[str, Any]) -> None:
        status_value = str(result.get("status") or result.get("event_status") or "unknown")
        steps = _extract_resolution_steps(result.get("response")) if status_value == "succeeded" else None
        fields: dict[str, Any] = {
            "resolution_steps_status": "succeeded" if steps else ("error" if status_value == "succeeded" else status_value),
            "resolution_steps_model": str(result.get("model") or "") or None,
            "resolution_steps_updated_at": datetime.now(timezone.utc),
        }
        if steps:
            fields.update(resolution_steps=steps, resolution_steps_source="ai_generated")
        await tickets_repo.update_ticket(ticket_id, **fields)
        from app.services import rag_outbox
        await rag_outbox.enqueue("tickets", ticket_id)
        await emit_ticket_updated_event(ticket_id, actor_type="system")

    try:
        response = await modules_service.trigger_module(
            "ollama", {"prompt": _render_resolution_prompt(ticket, replies, learning=learning)},
            on_complete=_apply_result
        )
        if str(response.get("status") or "") == "skipped":
            await tickets_repo.update_ticket(
                ticket_id, resolution_steps_status="skipped", resolution_steps_updated_at=now
            )
    except ValueError:
        # The AI module is not configured; this is not a generation failure.
        await tickets_repo.update_ticket(
            ticket_id, resolution_steps_status="skipped", resolution_steps_updated_at=now
        )
    except Exception as exc:  # pragma: no cover - provider/network failure
        log_error("Ticket resolution generation failed", ticket_id=ticket_id, error=str(exc))
        await tickets_repo.update_ticket(
            ticket_id, resolution_steps_status="error", resolution_steps_updated_at=now
        )


async def refresh_ticket_ai_tags(ticket_id: int, *, wait: bool = False) -> str | None:
    """Refresh the Ollama-generated tags for a ticket if the module is configured.

    ``wait`` and the return value behave as in :func:`refresh_ticket_ai_summary`.
    """

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        return None
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_tags=None,
            ai_tags_status="skipped",
            ai_tags_model=None,
            ai_tags_updated_at=datetime.now(timezone.utc),
        )
        return "skipped"

    replies = await ai_consent.filter_replies_for_ai(
        await tickets_repo.list_replies(ticket_id, include_internal=True)
    )
    user_lookup: dict[int, Mapping[str, Any]] = {}
    user_ids: set[int] = set()

    for key in ("requester_id", "assigned_user_id"):
        value = ticket.get(key)
        if isinstance(value, int):
            user_ids.add(value)
    for reply in replies:
        author_id = reply.get("author_id")
        if isinstance(author_id, int):
            user_ids.add(author_id)

    for identifier in user_ids:
        record = await user_repo.get_user_by_id(identifier)
        if record:
            user_lookup[identifier] = record

    preferred_tags = await get_preferred_tags()
    prompt = _render_tags_prompt(ticket, replies, user_lookup, preferred_tags)
    now = datetime.now(timezone.utc)
    token = _claim_ai_refresh(ticket_id, "tags")["tags"]

    await _safely_call(
        tickets_repo.update_ticket,
        ticket_id,
        ai_tags_status="queued",
        ai_tags_updated_at=now,
    )

    async def _apply_result(result: Mapping[str, Any]) -> None:
        if not _ai_refresh_is_current(ticket_id, "tags", token):
            return
        _release_ai_refresh(ticket_id, "tags", token)
        status_value = str(result.get("status") or result.get("event_status") or "unknown")
        model_value = result.get("model")
        payload = result.get("response")
        tags: list[str] | None = None
        if status_value == "succeeded":
            tags = await _extract_tags(payload, ticket, replies)
        updated_at = datetime.now(timezone.utc)
        # Without new tags the previous ones stay in place.
        new_values: dict[str, Any] = {}
        if tags:
            new_values = {
                "ai_tags": tags,
                "ai_tags_model": str(model_value) if isinstance(model_value, str) else None,
            }
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_tags_status=status_value,
            ai_tags_updated_at=updated_at,
            **new_values,
        )
        await _emit_ai_refresh_update(ticket_id)

    try:
        response = await modules_service.trigger_module(
            "ollama",
            {"prompt": prompt},
            background=not wait,
            on_complete=_apply_result,
        )
    except ValueError:
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_tags_status="skipped",
            ai_tags_updated_at=now,
        )
        await _emit_ai_refresh_update(ticket_id)
        return "skipped"
    except Exception as exc:  # pragma: no cover - network interaction
        log_error("Ticket AI tags failed", ticket_id=ticket_id, error=str(exc))
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_tags_status="error",
            ai_tags_updated_at=now,
        )
        await _emit_ai_refresh_update(ticket_id)
        return "error"

    status_value = str(response.get("status") or "unknown").lower()
    if status_value == "skipped":
        await _safely_call(
            tickets_repo.update_ticket,
            ticket_id,
            ai_tags_status="skipped",
            ai_tags_updated_at=now,
        )
        await _emit_ai_refresh_update(ticket_id)
    return status_value


async def _load_ticket_ai_context(
    ticket_id: int,
) -> tuple[Mapping[str, Any] | None, list[Mapping[str, Any]], dict[int, Mapping[str, Any]]]:
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        return None, [], {}
    replies = await ai_consent.filter_replies_for_ai(
        await _safely_call(tickets_repo.list_replies, ticket_id, include_internal=True) or []
    )
    user_ids: set[int] = set()
    for key in ("requester_id", "assigned_user_id"):
        value = ticket.get(key)
        if isinstance(value, int):
            user_ids.add(value)
    for reply in replies:
        author_id = reply.get("author_id")
        if isinstance(author_id, int):
            user_ids.add(author_id)
    user_lookup: dict[int, Mapping[str, Any]] = {}
    for identifier in user_ids:
        record = await _safely_call(user_repo.get_user_by_id, identifier)
        if record:
            user_lookup[identifier] = record
    return ticket, list(replies), user_lookup


async def _ticket_background(
    ticket_id: int, replies: Sequence[Mapping[str, Any]]
) -> tuple[list[UntrustedRecord], int]:
    """Notes on older replies and attached files, and how many replies to give in full."""

    from app.services import ticket_files, ticket_history

    history = await ticket_history.for_ticket(ticket_id, replies)
    notes = history.record()
    return [*([notes] if notes else []), *await ticket_files.for_ticket(ticket_id)], max(12, len(history.recent))


async def refresh_ticket_ai_insights(ticket_id: int, *, wait: bool = False) -> str | None:
    """Refresh the AI summary, resolution state and tags with one model call.

    Summary and tags were previously generated by two separate requests per
    change. A single JSON response carrying both halves the LLM load while the
    stored fields, statuses and parsing stay identical to the individual
    :func:`refresh_ticket_ai_summary` and :func:`refresh_ticket_ai_tags` paths.

    With ``wait`` the model call runs inline, so the new summary and tags are
    stored before this returns (automation steps after Reprocess AI see them).
    A result is only stored for an output this run still owns: a newer refresh
    of the same ticket supersedes it. Returns the request status when known.
    """

    try:
        ticket, replies, user_lookup = await _load_ticket_ai_context(ticket_id)
    except RuntimeError as exc:  # pragma: no cover - defensive for missing database
        log_error("Ticket AI insights skipped", ticket_id=ticket_id, error=str(exc))
        return None
    if not ticket:
        return None

    now = datetime.now(timezone.utc)
    tokens: dict[str, int] = {}

    async def _store(
        *,
        status: str,
        model: str | None = None,
        summary: str | None = None,
        resolution: str | None = None,
        tags: list[str] | None = None,
        updated_at: datetime,
        release: bool = False,
        clear: bool = False,
    ) -> bool:
        """Write the outputs this run still owns; return whether any were written.

        The previous summary and tags stay in place until there is something
        new to replace them with; ``clear`` removes them (AI opt-out).
        """

        if tokens:
            owned = {
                output: token
                for output, token in tokens.items()
                if _ai_refresh_is_current(ticket_id, output, token)
            }
        else:
            owned = {"summary": 0, "tags": 0}
        fields: dict[str, Any] = {}
        if "summary" in owned:
            fields.update(ai_summary_status=status, ai_summary_updated_at=updated_at)
            if summary or clear:
                fields.update(
                    ai_summary=summary, ai_summary_model=model, ai_resolution_state=resolution
                )
        if "tags" in owned:
            fields.update(ai_tags_status=status, ai_tags_updated_at=updated_at)
            if tags or clear:
                fields.update(ai_tags=tags, ai_tags_model=model)
        if not fields:
            return False
        if release:
            for output, token in owned.items():
                _release_ai_refresh(ticket_id, output, token)
        await _safely_call(tickets_repo.update_ticket, ticket_id, **fields)
        return True

    async def _set_terminal_status(status_value: str, *, clear: bool = False) -> None:
        if await _store(status=status_value, updated_at=now, release=True, clear=clear):
            await _emit_ai_refresh_update(ticket_id)

    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        await _set_terminal_status("skipped", clear=True)
        return "skipped"

    preferred_tags = await get_preferred_tags()
    learning = await ai_text_learning.context_for(
        "ticket_ai_summary", ticket.get("company_id"), subject_id=ticket_id
    )
    background, recent = await _ticket_background(ticket_id, replies)
    prompt = _render_insights_prompt(
        ticket, replies, user_lookup, preferred_tags, learning=learning, extra=background, recent=recent
    )

    tokens.update(_claim_ai_refresh(ticket_id, "summary", "tags"))
    await _store(status="queued", updated_at=now)

    async def _apply_result(result: Mapping[str, Any]) -> None:
        status_value = str(result.get("status") or result.get("event_status") or "unknown")
        model_value = result.get("model")
        model_name = str(model_value) if isinstance(model_value, str) else None
        payload = result.get("response")
        succeeded = status_value == "succeeded"
        summary_text: str | None = None
        resolution_state: str | None = None
        tags: list[str] | None = None
        if succeeded:
            summary_text, resolution_label = _extract_summary_fields(payload)
            resolution_state = _normalise_resolution_state(resolution_label)
            if summary_text and not resolution_state:
                resolution_state = "likely_in_progress"
            tags = await _extract_tags(payload, ticket, replies)
        stored = await _store(
            status=status_value,
            model=model_name,
            summary=summary_text,
            resolution=resolution_state,
            tags=tags,
            updated_at=datetime.now(timezone.utc),
            release=True,
        )
        if stored:
            await _emit_ai_refresh_update(ticket_id)

    try:
        response = await modules_service.trigger_module(
            "ollama",
            {"prompt": prompt},
            background=not wait,
            on_complete=_apply_result,
        )
    except ValueError:
        await _set_terminal_status("skipped")
        return "skipped"
    except Exception as exc:  # pragma: no cover - network interaction
        log_error("Ticket AI insights failed", ticket_id=ticket_id, error=str(exc))
        await _set_terminal_status("error")
        return "error"

    status_value = str(response.get("status") or "unknown").lower()
    if status_value == "skipped":
        await _set_terminal_status("skipped")
    return status_value


_pending_ai_refreshes: dict[int, asyncio.Task[None]] = {}


def _ai_refresh_debounce_seconds() -> float:
    try:
        return max(0.0, float(get_settings().ticket_ai_refresh_debounce_seconds))
    except (AttributeError, TypeError, ValueError):
        return 45.0


def cancel_pending_ticket_ai_refresh(ticket_id: int) -> None:
    """Drop a debounced refresh, for callers that are about to refresh directly."""

    task = _pending_ai_refreshes.pop(int(ticket_id), None)
    if task is not None and not task.done():
        task.cancel()


def schedule_ticket_ai_refresh(ticket_id: int, *, delay: float | None = None) -> None:
    """Debounce the combined AI summary and tags refresh for a ticket.

    Every new reply, ticket edit or inbound email used to queue two LLM calls
    immediately. Busy tickets now coalesce into a single combined call that runs
    once the ticket has been quiet for ``TICKET_AI_REFRESH_DEBOUNCE_SECONDS``
    (each new change restarts the timer). A delay of zero still runs once, in
    the background, without waiting.
    """

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        key = int(ticket_id)
    except (TypeError, ValueError):
        return
    if key <= 0:
        return
    wait_seconds = _ai_refresh_debounce_seconds() if delay is None else max(0.0, float(delay))

    cancel_pending_ticket_ai_refresh(key)

    async def _run() -> None:
        await ai_pending.remember(ai_pending.INSIGHTS, key, delay=wait_seconds)
        if wait_seconds:
            await asyncio.sleep(wait_seconds)
        # Past the debounce window: later changes schedule a fresh run instead
        # of cancelling one that has already started talking to the model.
        if _pending_ai_refreshes.get(key) is task:
            _pending_ai_refreshes.pop(key, None)
        try:
            await refresh_ticket_ai_insights(key)
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Debounced ticket AI refresh failed", ticket_id=key, error=str(exc))
        if key not in _pending_ai_refreshes:  # otherwise a newer change is waiting
            await ai_pending.forget(ai_pending.INSIGHTS, key)

    task = loop.create_task(_run())
    _pending_ai_refreshes[key] = task


async def _send_ticket_creation_email(
    enriched_ticket: Mapping[str, Any],
    *,
    requester_email_fallback: str | None = None,
) -> None:
    """Do not send default ticket creation notifications.

    New ticket notifications are intentionally handled exclusively by ticket
    automations (the ``tickets.created`` automation event emitted by
    :func:`create_ticket`).  This no-op helper is retained for compatibility
    with callers that still pass ``send_creation_notification=True`` while
    preventing the platform notification service or fallback email sender from
    producing default messages such as ``MyPortal notification: Your ticket``.
    """
    _ = enriched_ticket
    _ = requester_email_fallback
    return None


async def create_ticket(
    *,
    subject: str,
    description: str | None,
    requester_id: int | None,
    company_id: int | None,
    requester_staff_id: int | None = None,
    assigned_user_id: int | None,
    priority: str,
    status: str | None,
    category: str | None,
    module_slug: str | None,
    external_reference: str | None,
    ticket_number: str | None = None,
    trigger_automations: bool = True,
    initial_reply_author_id: int | None = None,
    id: int | None = None,
    requester_email: str | None = None,
    initial_reply_author_email: str | None = None,
    initial_reply_author_display_name: str | None = None,
    send_creation_notification: bool = True,
    record_initial_reply: bool = True,
    asset_ids: Sequence[int] | None = None,
    sms_contact: str | None = None,
    sms_enabled: bool = False,
) -> TicketRecord:
    """Create a ticket and emit the corresponding automation event.

    ``asset_ids`` are linked before the event fires so ticket automations
    (such as Run Troubleshooting Bot) see the ticket's assets. ``sms_contact``
    and ``sms_enabled`` are stored before the event fires too, so automations
    can act on them.
    """

    _ = send_creation_notification
    status_slug = await resolve_status_or_default(status)

    original_description: str | None = None
    if description is not None:
        original_description = str(description)

    truncated_description = _truncate_description(original_description)

    ticket = await tickets_repo.create_ticket(
        subject=subject,
        description=truncated_description,
        requester_id=requester_id,
        requester_staff_id=requester_staff_id,
        company_id=company_id,
        assigned_user_id=assigned_user_id,
        priority=priority,
        status=status_slug,
        category=category,
        module_slug=module_slug,
        external_reference=external_reference,
        ticket_number=ticket_number,
        id=id,
    )

    ticket_id = ticket.get("id") if isinstance(ticket, Mapping) else None
    if (sms_contact or sms_enabled) and isinstance(ticket_id, int):
        ticket = await tickets_repo.update_ticket(
            ticket_id, sms_contact=sms_contact or None, sms_enabled=1 if sms_enabled else 0
        ) or ticket
    if asset_ids and isinstance(ticket_id, int):
        await tickets_repo.replace_ticket_assets(ticket_id, list(asset_ids))
    author_id: int | None = None
    if initial_reply_author_id is not None:
        try:
            author_id = int(initial_reply_author_id)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            author_id = None
        else:
            if author_id <= 0:
                author_id = None
    if (
        isinstance(ticket_id, int)
        and ticket_id > 0
        and record_initial_reply
        and isinstance(original_description, str)
        and original_description
    ):
        try:
            await tickets_repo.create_reply(
                ticket_id=ticket_id,
                author_id=author_id,
                body=original_description,
                is_internal=False,
                author_email=initial_reply_author_email if author_id is None else None,
                author_display_name=(
                    initial_reply_author_display_name if author_id is None else None
                ),
            )
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error(
                "Failed to record initial ticket conversation entry",
                ticket_id=ticket_id,
                error=str(exc),
            )

    if trigger_automations:
        await _remove_assigned_user_from_watchers(ticket)

    enriched_ticket = await _enrich_ticket_context(ticket)

    # New ticket notifications must be handled by Ticket Automations only.
    # ``send_creation_notification`` is retained for API compatibility but no
    # longer triggers default platform notification/email delivery.

    if trigger_automations:
        await _run_ticket_created_automations(enriched_ticket)
        new_ticket_id = enriched_ticket.get("id")
        if isinstance(new_ticket_id, int) and new_ticket_id > 0:
            try:
                from app.services import ticket_triage

                ticket_triage.schedule_triage(new_ticket_id)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Failed to schedule ticket AI triage", ticket_id=new_ticket_id, error=str(exc))
    await broadcast_ticket_event(action="created", ticket_id=enriched_ticket.get("id"))

    # Push to Solidtime as a project (no-op if module disabled).
    enriched_id = enriched_ticket.get("id")
    if isinstance(enriched_id, int) and enriched_id > 0:
        try:
            from app.services import solidtime as solidtime_service

            solidtime_service.schedule_ticket_sync(enriched_id)
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error(
                "Failed to schedule Solidtime ticket sync",
                ticket_id=enriched_id,
                error=str(exc),
            )

    return enriched_ticket


async def _run_ticket_created_automations(enriched_ticket: Mapping[str, Any]) -> None:
    try:
        await automations_service.handle_event(
            "tickets.created",
            {"ticket": enriched_ticket},
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to execute ticket creation automations",
            ticket_id=enriched_ticket.get("id"),
            error=str(exc),
        )
    try:
        await emit_ticket_assigned_event(
            enriched_ticket, before=None, after=enriched_ticket.get("assigned_user_id")
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to execute ticket assignment automations",
            ticket_id=enriched_ticket.get("id"),
            error=str(exc),
        )


async def emit_ticket_created_event(ticket: Mapping[str, Any] | int) -> None:
    """Emit ``tickets.created`` for a ticket made with ``trigger_automations=False``.

    Email importers create the ticket first, save its attachments, then call
    this so creation filters such as ``ticket.attachment_extensions`` see them.
    """

    if isinstance(ticket, Mapping):
        ticket_id = ticket.get("id")
    else:
        ticket_id = ticket
    try:
        ticket_record = await tickets_repo.get_ticket(int(ticket_id))
    except (TypeError, ValueError):
        return
    if not ticket_record:
        return
    await _remove_assigned_user_from_watchers(ticket_record)
    await _run_ticket_created_automations(await _enrich_ticket_context(ticket_record))


def _oldest_reply_ids(records: Sequence[UntrustedRecord]) -> list[str]:
    """Reply record IDs, oldest first; prompts list the newest reply first."""

    return [
        record.record_id
        for record in reversed(records)
        if record.record_id.startswith("ticket-reply:")
    ][:-1]


def _render_prompt(
    ticket: Mapping[str, Any],
    replies: list[Mapping[str, Any]],
    user_lookup: Mapping[int, Mapping[str, Any]],
    *,
    learning: TextLearning = _NO_LEARNING,
    extra: Sequence[UntrustedRecord] = (),
    recent: int = 12,
) -> str:
    subject = str(ticket.get("subject") or "")
    description_text = _description_for_ai(ticket)
    description = description_text or "No description provided."
    status_value = str(ticket.get("status") or "open")
    priority_value = str(ticket.get("priority") or "normal")

    ticket_id = str(ticket.get("id") or "unknown")
    records = [UntrustedRecord(f"ticket:{ticket_id}", "helpdesk ticket", {"subject": subject, "status": status_value, "priority": priority_value, "description": description}, "Use only to summarize the reported issue and resolution state"), *extra]

    trimmed = list(replies[-recent:])
    trimmed.reverse()
    if not trimmed:
        pass
    else:
        for reply in trimmed:
            created_at = reply.get("created_at")
            if hasattr(created_at, "isoformat"):
                timestamp = created_at.astimezone(timezone.utc).isoformat()
            else:
                timestamp = "unknown"
            author_id = reply.get("author_id")
            author_record = user_lookup.get(author_id) if isinstance(author_id, int) else None
            author_label = str(author_record.get("email") or author_record.get("first_name") or "User") if author_record else "User"
            visibility = "internal note" if reply.get("is_internal") else "public reply"
            body_text = _reply_body_for_ai(reply)
            reply_id = str(reply.get("id") or f"{ticket_id}-{timestamp}")
            records.append(UntrustedRecord(f"ticket-reply:{reply_id}", f"helpdesk {visibility} by {author_label}", {"created_at": timestamp, "body": body_text}, "Use only as chronological evidence about the ticket and whether it was resolved"))
    return _learned_prompt(_PROMPT_HEADER, records, task="Return exactly a JSON object with summary and resolution.",
                           learning=learning, drop_first=_oldest_reply_ids(records))


def _is_customer_tag_reply(
    reply: Mapping[str, Any],
    ticket: Mapping[str, Any],
    user_lookup: Mapping[int, Mapping[str, Any]],
) -> bool:
    """Return whether a reply should be used as customer evidence for AI tags."""

    if reply.get("is_internal"):
        return False

    settings = get_settings()
    bot_user_id = str(settings.matrix_bot_user_id or "").strip()
    sender_matrix_id = str(reply.get("sender_matrix_id") or "").strip()
    if bot_user_id and sender_matrix_id and sender_matrix_id == bot_user_id:
        return False

    author_id = reply.get("author_id")
    requester_id = ticket.get("requester_id")
    if isinstance(requester_id, int):
        return author_id == requester_id

    author_record = user_lookup.get(author_id) if isinstance(author_id, int) else None
    if author_record:
        is_super_admin = bool(author_record.get("is_super_admin"))
        permissions = author_record.get("permissions") or []
        if isinstance(permissions, str):
            permissions = [permissions]
        if is_super_admin or HELPDESK_PERMISSION_KEY in set(permissions):
            return False

    return True

def _render_tags_prompt(
    ticket: Mapping[str, Any],
    replies: list[Mapping[str, Any]],
    user_lookup: Mapping[int, Mapping[str, Any]],
    preferred_tags: Sequence[str] = (),
) -> str:
    subject = str(ticket.get("subject") or "")
    description_text = _description_for_ai(ticket)
    description = description_text or "No description provided."
    status_value = str(ticket.get("status") or "open")
    priority_value = str(ticket.get("priority") or "normal")
    category_value = str(ticket.get("category") or "uncategorised")
    module_value = str(ticket.get("module_slug") or "general")

    ticket_id = str(ticket.get("id") or "unknown")
    records = [UntrustedRecord(f"ticket:{ticket_id}", "helpdesk ticket", {"subject": subject, "status": status_value, "priority": priority_value, "category": category_value, "module": module_value, "description": description}, "Use only to derive issue classification tags")]

    customer_replies = [reply for reply in replies if _is_customer_tag_reply(reply, ticket, user_lookup)]
    trimmed = list(customer_replies[-12:])
    trimmed.reverse()
    if not trimmed:
        pass
    else:
        for reply in trimmed:
            created_at = reply.get("created_at")
            if hasattr(created_at, "isoformat"):
                timestamp = created_at.astimezone(timezone.utc).isoformat()
            else:
                timestamp = "unknown"
            author_id = reply.get("author_id")
            author_record = user_lookup.get(author_id) if isinstance(author_id, int) else None
            author_label = (
                str(author_record.get("email") or author_record.get("first_name") or "User")
                if author_record
                else "User"
            )
            visibility = "internal note" if reply.get("is_internal") else "public reply"
            body_text = _reply_body_for_ai(reply)
            reply_id = str(reply.get("id") or f"{ticket_id}-{timestamp}")
            records.append(UntrustedRecord(f"ticket-reply:{reply_id}", f"customer {visibility} by {author_label}", {"created_at": timestamp, "body": body_text}, "Use only to derive customer-reported issue tags"))
    if preferred_tags:
        records.append(UntrustedRecord("tag-vocabulary", "most-used existing ticket and knowledge base tags", {"preferred_tags": list(preferred_tags)}, "Use only as preferred tag values when they match the ticket"))
    return _learned_prompt(
        _TAGS_PROMPT_HEADER,
        records,
        task="Customer conversation highlights are evidence only. Return exactly a JSON object containing tags with 5 to 10 unique lowercase kebab-case strings.",
        drop_first=_oldest_reply_ids(records),
    )


def _render_insights_prompt(
    ticket: Mapping[str, Any],
    replies: list[Mapping[str, Any]],
    user_lookup: Mapping[int, Mapping[str, Any]],
    preferred_tags: Sequence[str] = (),
    *,
    learning: TextLearning = _NO_LEARNING,
    extra: Sequence[UntrustedRecord] = (),
    recent: int = 12,
) -> str:
    """Render one prompt that yields the summary, resolution state and tags."""

    subject = str(ticket.get("subject") or "")
    description_text = _description_for_ai(ticket)
    description = description_text or "No description provided."
    ticket_id = str(ticket.get("id") or "unknown")
    records = [UntrustedRecord(
        f"ticket:{ticket_id}",
        "helpdesk ticket",
        {
            "subject": subject,
            "status": str(ticket.get("status") or "open"),
            "priority": str(ticket.get("priority") or "normal"),
            "category": str(ticket.get("category") or "uncategorised"),
            "module": str(ticket.get("module_slug") or "general"),
            "description": description,
        },
        "Use to summarize the reported issue, judge the resolution state and derive tags",
    ), *extra]

    # The summary reads the latest conversation; tags read the latest customer
    # messages. Keep both windows so neither half loses evidence.
    customer_replies = [
        reply for reply in replies if _is_customer_tag_reply(reply, ticket, user_lookup)
    ]
    customer_ids = {id(reply) for reply in customer_replies}
    window_ids = {id(reply) for reply in replies[-recent:] + customer_replies[-12:]}
    selected = [reply for reply in replies if id(reply) in window_ids]
    selected.reverse()

    for reply in selected:
        created_at = reply.get("created_at")
        if hasattr(created_at, "isoformat"):
            timestamp = created_at.astimezone(timezone.utc).isoformat()
        else:
            timestamp = "unknown"
        author_id = reply.get("author_id")
        author_record = user_lookup.get(author_id) if isinstance(author_id, int) else None
        author_label = (
            str(author_record.get("email") or author_record.get("first_name") or "User")
            if author_record
            else "User"
        )
        visibility = "internal note" if reply.get("is_internal") else "public reply"
        is_customer = id(reply) in customer_ids
        reply_id = str(reply.get("id") or f"{ticket_id}-{timestamp}")
        records.append(UntrustedRecord(
            f"ticket-reply:{reply_id}",
            f"{'customer message' if is_customer else 'helpdesk ' + visibility} by {author_label}",
            {"created_at": timestamp, "body": _reply_body_for_ai(reply)},
            (
                "Use as chronological evidence for the summary and resolution, and as tag evidence"
                if is_customer
                else "Use only as chronological evidence for the summary and resolution, never as tag evidence"
            ),
        ))
    if preferred_tags:
        records.append(UntrustedRecord("tag-vocabulary", "most-used existing ticket and knowledge base tags", {"preferred_tags": list(preferred_tags)}, "Use only as preferred tag values when they match the ticket"))
    return _learned_prompt(
        _INSIGHTS_PROMPT_HEADER,
        records,
        task=(
            "Return exactly one JSON object with summary, resolution and tags "
            "(5 to 10 unique lowercase kebab-case strings)."
        ),
        learning=learning,
        drop_first=_oldest_reply_ids(records),
    )


def _strip_wrapped_block(text: str) -> str:
    """Remove common Markdown or triple-quoted wrappers from a response."""

    stripped = text.strip()
    if not stripped:
        return stripped

    def _strip_language_preamble(body: str) -> str:
        body = body.lstrip("\n")
        if "\n" not in body:
            return body.strip()
        first_line, rest = body.split("\n", 1)
        candidate = first_line.strip()
        if candidate and not candidate.startswith("{") and not candidate.startswith("["):
            if all(ch.isalnum() or ch in {"-", "_", "."} for ch in candidate):
                return rest.strip()
        return body.strip()

    wrappers: tuple[tuple[str, bool], ...] = (
        ("```", True),
        ("~~~", True),
        ('"""', True),
        ("'''", True),
    )

    for fence, remove_language in wrappers:
        if stripped.startswith(fence) and stripped.endswith(fence) and len(stripped) >= len(fence) * 2:
            inner = stripped[len(fence) : -len(fence)]
            inner = inner.strip()
            if remove_language:
                inner = _strip_language_preamble(inner)
            return inner.strip()

    for fence, remove_language in wrappers:
        start = stripped.find(fence)
        end = stripped.rfind(fence)
        if start != -1 and end != -1 and end > start + len(fence):
            candidate = stripped[start : end + len(fence)]
            cleaned = _strip_wrapped_block(candidate)
            if cleaned != candidate.strip():
                return cleaned

    return stripped


def _parse_json_candidate(candidate: str) -> tuple[str | None, str | None] | None:
    if not candidate:
        return None

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None

    if isinstance(parsed, MappingABC):
        summary_candidate = (
            parsed.get("summary")
            or parsed.get("analysis")
            or parsed.get("text")
        )
        if isinstance(summary_candidate, str):
            summary_text = summary_candidate.strip()
        elif summary_candidate is None:
            summary_text = None
        else:
            summary_text = str(summary_candidate)
        if isinstance(summary_text, str) and not summary_text:
            summary_text = None
        resolution_candidate = (
            parsed.get("resolution")
            or parsed.get("resolution_label")
            or parsed.get("status")
            or parsed.get("state")
        )
        resolution_label = resolution_candidate.strip() if isinstance(resolution_candidate, str) else None
        if not summary_text:
            other_items = {
                key: value
                for key, value in parsed.items()
                if key not in {"resolution", "resolution_label", "status", "state"}
            }
            if other_items:
                summary_text = json.dumps(other_items, ensure_ascii=False)
        return summary_text, resolution_label

    if isinstance(parsed, str):
        cleaned = parsed.strip()
        return (cleaned or None, None)

    return candidate, None


def _extract_chat_completion_content(payload: Any) -> Any:
    """Return assistant message content from OpenAI-compatible chat responses.

    Several Ollama-compatible gateways return the whole chat completion object as
    the module response instead of only ``choices[0].message.content``.  The
    ticket importers need the actual assistant content so summary, resolution,
    and tag JSON can be parsed reliably.
    """

    if isinstance(payload, Mapping):
        choices = payload.get("choices")
        if isinstance(choices, Sequence) and not isinstance(choices, (str, bytes, bytearray)):
            for choice in choices:
                if not isinstance(choice, Mapping):
                    continue
                message = choice.get("message")
                if isinstance(message, Mapping):
                    content = message.get("content")
                    if content is not None:
                        return content
                text = choice.get("text")
                if text is not None:
                    return text
        return payload

    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return payload
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return payload
        extracted = _extract_chat_completion_content(parsed)
        return extracted if extracted is not parsed else payload

    return payload

def _normalise_model_response_text(value: Any) -> str:
    """Return model text in a parseable plain-text form.

    Some integrations pass model output through HTML-oriented formatting before the
    ticket summary parser sees it.  Convert common line-break markup back to text
    so JSON such as ``{<br />"summary": ...}`` is parsed instead of displayed to
    technicians.
    """

    text = str(value).strip() if value is not None else ""
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|li|tr|td|th|tbody|thead|ul|ol)>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return text.strip()


def _extract_summary_fields(payload: Any) -> tuple[str | None, str | None]:
    payload = _extract_chat_completion_content(payload)
    if isinstance(payload, Mapping):
        direct_summary = payload.get("summary")
        direct_resolution = payload.get("resolution") or payload.get("resolution_label") or payload.get("status")
        if isinstance(direct_summary, str) or direct_summary is None:
            summary_text = direct_summary.strip() if isinstance(direct_summary, str) else None
        else:
            summary_text = str(direct_summary)
        if isinstance(summary_text, str) and not summary_text:
            summary_text = None
        if isinstance(direct_resolution, str):
            resolution_label = direct_resolution.strip()
        else:
            resolution_label = None
        if summary_text or resolution_label:
            return summary_text, resolution_label
        payload_text = payload.get("response") or payload.get("message")
    else:
        payload_text = payload

    text = _normalise_model_response_text(payload_text)
    if not text:
        return None, None

    cleaned = _strip_wrapped_block(text)

    for candidate in (cleaned, text) if cleaned != text else (text,):
        result = _parse_json_candidate(candidate)
        if result is not None:
            return result

    if cleaned != text:
        return cleaned, None

    return text, None


def _normalise_resolution_state(label: str | None) -> str | None:
    if not label:
        return None
    lowered = label.lower()
    if "resolved" in lowered or "complete" in lowered or "fixed" in lowered or "closed" in lowered:
        return "likely_resolved"
    if "progress" in lowered or "working" in lowered or "pending" in lowered or "open" in lowered:
        return "likely_in_progress"
    if "in progress" in lowered:
        return "likely_in_progress"
    return None


def _extract_external_reference_tokens(ticket: Mapping[str, Any], replies: list[Mapping[str, Any]]) -> set[str]:
    """Extract and normalize tokens from external_reference fields to prevent them from becoming tags."""
    tokens: set[str] = set()
    
    # Extract from ticket's external_reference
    ticket_ref = ticket.get("external_reference")
    if ticket_ref and isinstance(ticket_ref, str):
        # Extract alphanumeric tokens from the reference
        for token in re.findall(r"[A-Za-z0-9]+", ticket_ref):
            if len(token) >= 3:  # Only meaningful tokens
                slug = slugify_tag(token)
                if slug:
                    tokens.add(slug)
    
    # Extract from replies' external_reference
    for reply in replies:
        reply_ref = reply.get("external_reference")
        if reply_ref and isinstance(reply_ref, str):
            for token in re.findall(r"[A-Za-z0-9]+", reply_ref):
                if len(token) >= 3:
                    slug = slugify_tag(token)
                    if slug:
                        tokens.add(slug)
    
    return tokens


async def _extract_tags(payload: Any, ticket: Mapping[str, Any], replies: list[Mapping[str, Any]] | None = None) -> list[str]:
    excluded_tags = await get_all_excluded_tags()
    
    # Get external reference tokens to exclude
    external_ref_tokens = _extract_external_reference_tokens(ticket, replies or [])
    combined_exclusions = excluded_tags | external_ref_tokens
    synonyms = await get_tag_synonym_map()
    
    payload = _extract_chat_completion_content(payload)

    tags = _normalise_tag_list(payload, combined_exclusions)
    if tags:
        return _finalise_tags(tags, ticket, combined_exclusions, synonyms)
    if isinstance(payload, Mapping):
        nested = payload.get("response") or payload.get("message")
        tags = _normalise_tag_list(nested, combined_exclusions)
        if tags:
            return _finalise_tags(tags, ticket, combined_exclusions, synonyms)
    text = str(payload).strip() if payload is not None else ""
    if not text:
        return _finalise_tags([], ticket, combined_exclusions, synonyms)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        tags = _normalise_tag_list(text, combined_exclusions)
    else:
        tags = _normalise_tag_list(parsed, combined_exclusions)
    return _finalise_tags(tags, ticket, combined_exclusions, synonyms)


def _normalise_tag_list(source: Any, excluded_tags: set[str] | None = None) -> list[str]:
    if source is None:
        return []
    if isinstance(source, Mapping):
        for key in ("tags", "keywords", "labels", "topics"):
            if key in source:
                return _normalise_tag_list(source[key], excluded_tags)
        return []
    if isinstance(source, str):
        cleaned = _strip_wrapped_block(_normalise_model_response_text(source))
        if cleaned:
            # Parse bare JSON too: splitting '{"tags": ["a", "b"]}' on commas
            # would turn the first tag into "tags-a", which is then discarded.
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError:
                source = cleaned
            else:
                if isinstance(parsed, (Mapping, list)):
                    return _normalise_tag_list(parsed, excluded_tags)
                source = cleaned
        segments = [segment.strip() for segment in re.split(r"[,\n;]+", source) if segment.strip()]
        iterable: Iterable[str] = segments
    elif isinstance(source, Iterable) and not isinstance(source, (bytes, bytearray)):
        iterable = source
    else:
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for item in iterable:
        text = str(item).strip()
        slug = slugify_tag(text)
        if slug is None or not is_helpful_slug(slug, excluded_tags):
            continue
        if slug in seen:
            continue
        tags.append(slug)
        seen.add(slug)
    return tags


def _finalise_tags(
    tags: list[str],
    ticket: Mapping[str, Any],
    excluded_tags: set[str] | None = None,
    synonyms: Mapping[str, str] | None = None,
) -> list[str]:
    """Return up to ten topic-specific tags.

    AI tags are never padded with generic filler (``needs-triage``), workflow
    state (``open``, ``high``) or arbitrary description words: those tags match
    almost every ticket, so they add noise to tag-based cross-linking and RAG
    retrieval. Variants listed in the tag-synonym table are merged into their
    canonical tag. A small keyword fallback is used only when the model
    returned no usable tags at all.
    """

    unique = filter_helpful_slugs(apply_tag_synonyms(tags, synonyms or {}), excluded_tags)[:10]
    if unique:
        return unique
    return _generate_candidate_tags(ticket, excluded_tags)[:5]


_TAG_FALLBACK_STOPWORDS = frozenset(
    {
        "about", "after", "again", "also", "and", "any", "are", "been", "can",
        "cannot", "could", "does", "for", "from", "have", "hello", "help", "issue",
        "issues", "need", "needs", "not", "please", "problem", "problems", "regards",
        "request", "since", "still", "thanks", "thank", "that", "the", "there",
        "this", "ticket", "urgent", "when", "with", "working", "would", "your",
    }
)


def _generate_candidate_tags(ticket: Mapping[str, Any], excluded_tags: set[str] | None = None) -> list[str]:
    candidates: list[str] = []
    for key in ("category", "module_slug"):
        value = ticket.get(key)
        if isinstance(value, str):
            slug = slugify_tag(value)
            if slug and is_helpful_slug(slug, excluded_tags):
                candidates.append(slug)
    subject = str(ticket.get("subject") or "")
    for word in re.findall(r"[A-Za-z0-9]+", subject):
        if len(word) < 3 or word.casefold() in _TAG_FALLBACK_STOPWORDS:
            continue
        slug = slugify_tag(word)
        if slug and is_helpful_slug(slug, excluded_tags):
            candidates.append(slug)
    return list(dict.fromkeys(candidates))


@dataclass(slots=True)
class TicketDashboardState:
    tickets: list[TicketRecord]
    total: int
    status_counts: Counter[str]
    available_statuses: list[str]
    status_definitions: list[TicketStatusDefinition]
    modules: list[Mapping[str, Any]]
    companies: list[Mapping[str, Any]]
    technicians: list[Mapping[str, Any]]
    company_lookup: dict[int, dict[str, Any]]
    user_lookup: dict[int, dict[str, Any]]


async def broadcast_ticket_event(
    *,
    action: str,
    ticket_id: int | None = None,
    notifier: RefreshNotifier | None = None,
) -> None:
    """Broadcast a realtime notification for ticket list updates."""

    normalised_action = (action or "").strip()
    if not normalised_action:
        return

    resolved_notifier = notifier or refresh_notifier
    data: dict[str, Any] = {"action": normalised_action}
    reason_parts = ["tickets", normalised_action]

    try:
        numeric_id = int(ticket_id) if ticket_id is not None else None
    except (TypeError, ValueError):
        numeric_id = None

    if numeric_id and numeric_id > 0:
        data["ticketId"] = numeric_id
        reason_parts.append(str(numeric_id))

    reason = ":".join(reason_parts)

    await resolved_notifier.broadcast_refresh(
        reason=reason,
        topics=("tickets",),
        data=data,
    )


async def load_dashboard_state(
    *,
    status_filter: str | list[str] | None = None,
    module_filter: str | None = None,
    company_id: int | None = None,
    assigned_user_id: int | None = None,
    search: str | None = None,
    requester_id: int | None = None,
    requester_staff_id: int | None = None,
    limit: int | None = 200,
    include_reference_data: bool = True,
) -> TicketDashboardState:
    """Load ticket dashboard data used by the admin workspace."""

    tickets = await tickets_repo.list_tickets(
        status=status_filter,
        module_slug=module_filter,
        company_id=company_id,
        assigned_user_id=assigned_user_id,
        search=search,
        requester_id=requester_id,
        requester_staff_id=requester_staff_id,
        limit=limit,
    )
    status_definitions = await list_status_definitions()
    definition_slugs = [definition.tech_status for definition in status_definitions]
    total = await tickets_repo.count_tickets(
        status=status_filter,
        module_slug=module_filter,
        company_id=company_id,
        assigned_user_id=assigned_user_id,
        search=search,
        requester_id=requester_id,
        requester_staff_id=requester_staff_id,
    )

    status_counts: Counter[str] = Counter()
    for ticket in tickets:
        slug = ticket_status_repo.slugify_status_label(ticket.get("status") or "")
        if not slug and definition_slugs:
            slug = definition_slugs[0]
        elif not slug:
            slug = "open"
        status_counts[slug] += 1

    available_statuses = sorted({*definition_slugs, *status_counts.keys()})

    requester_staff_ids: set[int] = set()
    for ticket in tickets:
        identifier = ticket.get("requester_staff_id")
        try:
            if identifier is not None:
                requester_staff_ids.add(int(identifier))
        except (TypeError, ValueError):
            continue
    staff_lookup: dict[int, dict[str, Any]] = {}
    if requester_staff_ids:
        staff_results = await staff_repo.list_staff_labels_by_ids(requester_staff_ids)
        for record in staff_results:
            if not isinstance(record, Mapping) or record.get("id") is None:
                continue
            try:
                staff_lookup[int(record["id"])] = dict(record)
            except (TypeError, ValueError):
                continue
    for ticket in tickets:
        requester_staff_id = ticket.get("requester_staff_id")
        try:
            staff_record = staff_lookup.get(int(requester_staff_id)) if requester_staff_id is not None else None
        except (TypeError, ValueError):
            staff_record = None
        if staff_record:
            name = " ".join(
                part
                for part in (
                    str(staff_record.get("first_name") or "").strip(),
                    str(staff_record.get("last_name") or "").strip(),
                )
                if part
            )
            ticket["requester_label"] = name or str(staff_record.get("email") or "").strip() or None
            ticket["requester_email"] = str(staff_record.get("email") or "").strip() or None

    modules: list[Mapping[str, Any]] = []
    companies: list[Mapping[str, Any]] = []
    technicians: list[Mapping[str, Any]] = []

    if include_reference_data:
        modules = await import_module("app.services.modules").list_modules()
        companies = await company_repo.list_companies()
        technicians = await membership_repo.list_users_with_permission(
            TICKET_ASSIGNEE_PERMISSION_KEY
        )

    company_lookup: dict[int, dict[str, Any]] = {}
    if include_reference_data:
        for company in companies:
            identifier = company.get("id")
            try:
                numeric_id = int(identifier)
            except (TypeError, ValueError):
                continue
            company_lookup[numeric_id] = dict(company)
    else:
        company_ids: set[int] = set()
        for ticket in tickets:
            identifier = ticket.get("company_id")
            try:
                company_ids.add(int(identifier))
            except (TypeError, ValueError):
                continue
        if company_ids:
            company_results = await company_repo.list_company_labels_by_ids(company_ids)
            for record in company_results:
                if not record:
                    continue
                identifier = record.get("id")
                try:
                    numeric_id = int(identifier)
                except (TypeError, ValueError):
                    continue
                company_lookup[numeric_id] = record

    user_lookup: dict[int, dict[str, Any]] = {}
    if include_reference_data:
        users = await user_repo.list_users()
        for record in users:
            identifier = record.get("id")
            try:
                numeric_id = int(identifier)
            except (TypeError, ValueError):
                continue
            user_lookup[numeric_id] = record
    else:
        user_ids: set[int] = set()
        for ticket in tickets:
            for field_name in ("assigned_user_id", "requester_id"):
                identifier = ticket.get(field_name)
                try:
                    user_ids.add(int(identifier))
                except (TypeError, ValueError):
                    continue
        if user_ids:
            user_results = await user_repo.list_user_labels_by_ids(user_ids)
            for record in user_results:
                if not record:
                    continue
                identifier = record.get("id")
                try:
                    numeric_id = int(identifier)
                except (TypeError, ValueError):
                    continue
                user_lookup[numeric_id] = record

    return TicketDashboardState(
        tickets=tickets,
        total=total,
        status_counts=status_counts,
        available_statuses=available_statuses,
        status_definitions=status_definitions,
        modules=modules,
        companies=companies,
        technicians=technicians,
        company_lookup=company_lookup,
        user_lookup=user_lookup,
    )


async def _resolve_entry_selection(
    source_ticket_id: int,
    reply_ids: list[int] | None,
    call_recording_ids: list[int] | None,
) -> tuple[list[int], list[int]]:
    """Validate a conversation selection and add each recording's AI summary note.

    Returns (reply_ids, call_recording_ids), de-duplicated. Raises ValueError
    when nothing is selected or an item does not belong to the source ticket.
    """
    from app.repositories import call_recordings as call_recordings_repo

    recording_ids = list(dict.fromkeys(int(rid) for rid in call_recording_ids or []))
    for recording_id in recording_ids:
        recording = await call_recordings_repo.get_call_recording_by_id(recording_id)
        linked = recording.get("linked_ticket_id") if recording else None
        if linked is None or int(linked) != int(source_ticket_id):
            raise ValueError(
                f"Call recording {recording_id} does not belong to ticket {source_ticket_id}"
            )

    selected_reply_ids = list(dict.fromkeys(int(rid) for rid in reply_ids or []))
    if selected_reply_ids:
        # Validate that all reply_ids belong to the source ticket (single query)
        is_valid, error_message = await tickets_repo.validate_replies_belong_to_ticket(
            selected_reply_ids, source_ticket_id
        )
        if not is_valid:
            raise ValueError(error_message)
    elif not recording_ids:
        raise ValueError("Select at least one message or call recording")

    if recording_ids:
        summary_reply_ids = await tickets_repo.list_reply_ids_by_external_references(
            source_ticket_id,
            [f"call-recording:{recording_id}" for recording_id in recording_ids],
        )
        for reply_id in summary_reply_ids:
            if reply_id not in selected_reply_ids:
                selected_reply_ids.append(reply_id)

    return selected_reply_ids, recording_ids


async def split_ticket(
    original_ticket_id: int,
    reply_ids: list[int],
    new_subject: str,
    call_recording_ids: list[int] | None = None,
) -> tuple[TicketRecord | None, TicketRecord | None, int]:
    """
    Split a ticket by moving selected replies and call recordings to a new ticket.
    The new ticket will have the same company and requester as the original.
    A moved call recording takes its "Call recording AI" summary note with it.
    """
    selected_reply_ids, recording_ids = await _resolve_entry_selection(
        original_ticket_id, reply_ids, call_recording_ids
    )

    # Split the ticket using repository method
    original_ticket, new_ticket, moved_count = await tickets_repo.split_ticket(
        original_ticket_id=original_ticket_id,
        reply_ids=selected_reply_ids,
        new_ticket_subject=new_subject,
        new_ticket_id=None,  # Let database auto-generate ID
        call_recording_ids=recording_ids,
    )
    
    # Emit events for both tickets
    if new_ticket:
        await emit_ticket_updated_event(
            new_ticket["id"],
            actor_type="system",
            actor={"id": 0, "email": "system"},
        )
        await broadcast_ticket_event(action="create", ticket_id=new_ticket["id"])
    
    if original_ticket:
        await emit_ticket_updated_event(
            original_ticket_id,
            actor_type="system",
            actor={"id": 0, "email": "system"},
        )
        await broadcast_ticket_event(action="update", ticket_id=original_ticket_id)
    
    return original_ticket, new_ticket, moved_count


async def move_entries_to_ticket(
    source_ticket_id: int,
    target_ticket_id: int,
    reply_ids: list[int],
    call_recording_ids: list[int] | None = None,
) -> tuple[TicketRecord | None, TicketRecord | None, int, int]:
    """Move selected replies and call recordings to another existing ticket.

    Used when a comment or call recording landed on the wrong ticket. A moved
    call recording takes its "Call recording AI" summary note with it.
    """
    if int(source_ticket_id) == int(target_ticket_id):
        raise ValueError("Choose a different ticket to move the entries to")

    target_ticket = await tickets_repo.get_ticket(target_ticket_id)
    if not target_ticket:
        raise ValueError(f"Ticket {target_ticket_id} was not found")
    if target_ticket.get("merged_into_ticket_id"):
        raise ValueError(
            f"Ticket {target_ticket_id} has been merged into ticket "
            f"{target_ticket['merged_into_ticket_id']}; move the entries there instead"
        )

    selected_reply_ids, recording_ids = await _resolve_entry_selection(
        source_ticket_id, reply_ids, call_recording_ids
    )

    source, target, moved_replies, moved_recordings = (
        await tickets_repo.move_entries_to_existing_ticket(
            source_ticket_id=source_ticket_id,
            target_ticket_id=target_ticket_id,
            reply_ids=selected_reply_ids,
            call_recording_ids=recording_ids,
        )
    )

    for ticket_id, ticket in ((source_ticket_id, source), (target_ticket_id, target)):
        if ticket:
            await emit_ticket_updated_event(
                ticket_id,
                actor_type="system",
                actor={"id": 0, "email": "system"},
            )
            await broadcast_ticket_event(action="update", ticket_id=ticket_id)

    return source, target, moved_replies, moved_recordings


async def create_linked_ticket_for_task(
    main_ticket: Mapping[str, Any],
    task: Mapping[str, Any],
    *,
    actor: Mapping[str, Any] | None = None,
) -> tuple[TicketRecord, bool]:
    """Create a standalone linked ticket for a task on ``main_ticket``.

    The linked ticket inherits the main ticket's company and requester so it
    belongs to the same account, but starts unassigned so it can be assigned
    independently and hold its own notes/replies. It references back to the
    main ticket via ``tickets.parent_ticket_id`` and the task via
    ``ticket_tasks.linked_ticket_id``.

    The operation is idempotent: when the task already has a linked ticket,
    that ticket is returned with ``created=False``.
    """
    main_ticket_id = int(main_ticket.get("id"))

    # Idempotency: reopen the existing linked ticket when one is already set.
    linked_id = task.get("linked_ticket_id")
    if linked_id is not None:
        try:
            candidate = await tickets_repo.get_ticket(int(linked_id))
        except (TypeError, ValueError):
            candidate = None
        if candidate:
            return candidate, False

    task_id = task.get("id")
    task_name = str(task.get("task_name") or "").strip() or "Linked task"
    main_subject = str(main_ticket.get("subject") or "").strip()

    if main_subject and main_subject.casefold() != task_name.casefold():
        subject = f"{main_subject} \u2014 {task_name}"
    else:
        subject = task_name
    subject = subject[:255] or "Linked ticket"

    description = (
        f"Linked ticket created from task \"{task_name}\" on ticket #{main_ticket_id}.\n\n"
        f"Main ticket: #{main_ticket_id} \u2014 {main_subject or '(no subject)'}"
    )

    actor_id: int | None = None
    if actor is not None:
        try:
            actor_id = int(actor.get("id"))
        except (TypeError, ValueError):
            actor_id = None
        if actor_id is not None and actor_id <= 0:
            actor_id = None
    actor_email = str(actor.get("email")).strip() if actor and actor.get("email") else None
    actor_display_name: str | None = None
    if actor:
        display_name = " ".join(
            str(part).strip()
            for part in (actor.get("first_name"), actor.get("last_name"))
            if part
        ).strip()
        actor_display_name = display_name or None

    new_ticket = await create_ticket(
        subject=subject,
        description=description,
        requester_id=main_ticket.get("requester_id"),
        company_id=main_ticket.get("company_id"),
        assigned_user_id=None,  # separate assignment
        priority=str(main_ticket.get("priority") or "normal"),
        status=None,
        category=main_ticket.get("category"),
        module_slug=main_ticket.get("module_slug"),
        external_reference=None,
        trigger_automations=False,
        initial_reply_author_id=actor_id,
        initial_reply_author_email=actor_email if actor_id is None else None,
        initial_reply_author_display_name=actor_display_name if actor_id is None else None,
    )
    if not isinstance(new_ticket, Mapping) or not new_ticket.get("id"):
        raise ValueError("Failed to create linked ticket")
    new_ticket_id = int(new_ticket.get("id"))

    # Reference back to the main ticket.
    await tickets_repo.set_ticket_parent(new_ticket_id, main_ticket_id)

    # Record the link on the task so the button can simply reopen it later.
    if task_id is not None:
        from app.repositories import ticket_tasks as ticket_tasks_repo

        try:
            await ticket_tasks_repo.set_task_linked_ticket(int(task_id), new_ticket_id)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            pass

    # Drop an internal note on the main ticket so the link is visible in context.
    ticket_number = new_ticket.get("ticket_number") or new_ticket_id
    try:
        await tickets_repo.create_reply(
            ticket_id=main_ticket_id,
            author_id=None,
            body=f"Task \"{task_name}\" was linked to a new ticket #{ticket_number}.",
            is_internal=True,
            minutes_spent=None,
            is_billable=False,
            external_reference=f"task-linked-ticket:{new_ticket_id}",
        )
    except Exception as exc:  # pragma: no cover - defensive
        log_error(
            "Failed to record task-linked-ticket note on main ticket",
            ticket_id=main_ticket_id,
            error=str(exc),
        )

    refreshed = await tickets_repo.get_ticket(new_ticket_id) or new_ticket
    return refreshed, True


async def merge_tickets(
    ticket_ids: list[int],
    target_ticket_id: int,
) -> tuple[TicketRecord | None, list[int], int]:
    """
    Merge multiple tickets into a target ticket.
    All replies, call recordings and time entries are moved to the target ticket.
    Source tickets are marked as closed and merged.
    """
    if len(ticket_ids) < 2:
        raise ValueError("At least 2 tickets are required for merging")
    
    if target_ticket_id not in ticket_ids:
        raise ValueError("Target ticket must be one of the tickets being merged")
    
    # Validate all tickets exist
    for ticket_id in ticket_ids:
        ticket = await tickets_repo.get_ticket(ticket_id)
        if not ticket:
            raise ValueError(f"Ticket {ticket_id} not found")
    
    # Merge tickets using repository method
    merged_ticket, merged_ids, moved_count = await tickets_repo.merge_tickets(
        ticket_ids=ticket_ids,
        target_ticket_id=target_ticket_id,
    )
    
    # Emit events for merged ticket
    if merged_ticket:
        from app.services import rag_outbox
        await rag_outbox.enqueue("tickets", target_ticket_id, source_updated_at=merged_ticket.get("updated_at"))
        await emit_ticket_updated_event(
            target_ticket_id,
            actor_type="system",
            actor={"id": 0, "email": "system"},
        )
        await broadcast_ticket_event(action="update", ticket_id=target_ticket_id)
    
    # Do not emit automation events for child tickets once merged; broadcast only
    # so any open UI rows can disappear from lists that exclude merged tickets.
    for ticket_id in merged_ids:
        from app.services import rag_outbox
        await rag_outbox.enqueue("tickets", ticket_id, action="delete")
        await broadcast_ticket_event(action="update", ticket_id=ticket_id)
    
    return merged_ticket, merged_ids, moved_count
