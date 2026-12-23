from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
import uuid
from contextlib import suppress
from urllib.parse import quote, urlparse
from datetime import datetime, time, timedelta, timezone
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.services.monitored_http import monitored_client
from app.services.outbound_url_guard import (
    redirect_guard_hooks,
    resolve_outbound_address,
    validate_outbound_url_async,
)

from app.core.config import get_settings
from app.core.logging import log_error, log_info, log_warning
from app.repositories import companies as company_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import licenses as license_repo
from app.repositories import staff as staff_repo
from app.repositories import staff_custom_fields as staff_custom_fields_repo
from app.repositories import staff_onboarding_workflows as workflow_repo
from app.repositories import staff_requests as staff_requests_repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as user_repo
from app.services import audit as audit_service
from app.services import email as email_service
from app.services import m365 as m365_service
from app.services.m365 import M365Error
from app.services import m365_oof_schedules
from app.services import notifications as notifications_service
from app.services import staff_workflow_scripts
from app.services import system_variables
from app.services import workflow_variable_functions
from app.services.sanitization import sanitize_rich_text
from app.services import webhook_monitor
from app.services import tickets as tickets_service
from app.security.api_keys import hash_api_key
from app.security.encryption import decrypt_secret, encrypt_secret

STATE_REQUESTED = "requested"
STATE_AWAITING_APPROVAL = "awaiting_approval"
STATE_APPROVED = "approved"
STATE_DENIED = "denied"
STATE_WAITING_EXTERNAL = "waiting_external"
STATE_PROVISIONING = "provisioning"
STATE_PAUSED_LICENSE_UNAVAILABLE = "paused_license_unavailable"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_OFFBOARDING_AWAITING_APPROVAL = "offboarding_awaiting_approval"
STATE_OFFBOARDING_APPROVED = "offboarding_approved"
STATE_OFFBOARDING_DENIED = "offboarding_denied"
STATE_OFFBOARDING_WAITING_EXTERNAL = "offboarding_waiting_external"
STATE_OFFBOARDING_IN_PROGRESS = "offboarding_in_progress"
STATE_OFFBOARDING_COMPLETED = "offboarding_completed"
STATE_OFFBOARDING_FAILED = "offboarding_failed"
STATE_CANCELLED = "cancelled"
STATE_OFFBOARDING_CANCELLED = "offboarding_cancelled"

DIRECTION_ONBOARDING = "onboarding"
DIRECTION_OFFBOARDING = "offboarding"
_VAR_PATTERN = re.compile(r"\$\{vars\.([a-zA-Z0-9_.-]+)(\s*\|[^{}]*)?\}")
_SECRET_KEY_TOKENS = ("password", "secret", "token", "key", "verification_code")


def _default_workflow_key(direction: str) -> str:
    return (
        workflow_repo.DEFAULT_OFFBOARDING_WORKFLOW_KEY
        if direction == DIRECTION_OFFBOARDING
        else workflow_repo.DEFAULT_WORKFLOW_KEY
    )


def _workflow_webhook_secret(scope: str, *, length: int = 32) -> str:
    settings = get_settings()
    secret_key = str(settings.secret_key)
    digest = hmac.new(
        secret_key.encode("utf-8"), scope.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:length]


def _build_static_workflow_webhook_credentials(
    *,
    company_id: int,
    direction: str,
    workflow_key: str,
    step_name: str,
) -> tuple[str, str]:
    workflow_scope = (
        f"staff-workflow-webhook:v1:{company_id}:{direction}:{workflow_key}:{step_name}"
    )
    return (
        _workflow_webhook_secret(f"{workflow_scope}:url", length=32),
        _workflow_webhook_secret(f"{workflow_scope}:post-key", length=43),
    )


# Kid-friendly word list: words are stored exclusively in the database table
# workflow_kid_friendly_words (migration 199).  They are never served by any
# API or UI route; the only access path is workflow_repo.get_kid_friendly_words().
# Letter substitutions used for kid-friendly password "symbol" replacements.
_KID_SUBSTITUTIONS: dict[str, str] = {
    "a": "@",
    "i": "!",
    "s": "$",
    "e": "3",
    "o": "0",
}

# In-process cache populated on first use; avoids repeated DB round-trips while
# ensuring the word list remains inaccessible via any network interface.
_kid_words_cache: list[str] = []
_kid_words_lock = asyncio.Lock()


def _generate_strong_password(
    *,
    length: int = 16,
    use_upper: bool = True,
    use_digits: bool = True,
    use_symbols: bool = True,
) -> str:
    """Generate a cryptographically random strong password."""
    import string

    lower = string.ascii_lowercase
    upper = string.ascii_uppercase if use_upper else ""
    digits = string.digits if use_digits else ""
    symbols = "!@#$%^&*-_=+?" if use_symbols else ""
    alphabet = lower + upper + digits + symbols
    if not alphabet:
        alphabet = lower

    length = max(8, min(length, 128))

    # Guarantee at least one character from each requested category.
    required: list[str] = [secrets.choice(lower)]
    if use_upper:
        required.append(secrets.choice(upper))
    if use_digits:
        required.append(secrets.choice(digits))
    if use_symbols:
        required.append(secrets.choice(symbols))

    remaining = [secrets.choice(alphabet) for _ in range(length - len(required))]
    password_chars = required + remaining
    # Shuffle using secrets module for unpredictable ordering.
    for i in range(len(password_chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        password_chars[i], password_chars[j] = password_chars[j], password_chars[i]
    return "".join(password_chars)


async def _generate_kid_friendly_password() -> str:
    """Generate a kid-friendly word-based password using words from the database.

    Words are loaded from workflow_kid_friendly_words on first call and cached
    in-process; the cache is never serialised or transmitted.

    Format: two capitalised common words (first letter upper-case only) followed
    by 2-4 random digits, with 1-2 letter-to-symbol substitutions applied to
    non-leading characters across both words.  The large DB word pool (~4 000+
    entries) combined with random digit count and substitution positions provides
    many billions of possible combinations.
    """
    global _kid_words_cache

    async with _kid_words_lock:
        if not _kid_words_cache:
            _kid_words_cache = await workflow_repo.get_kid_friendly_words()

    word_pool = _kid_words_cache
    if not word_pool:
        raise WorkflowStepError(
            "Kid-friendly word list is empty — ensure migration 199 has run"
        )

    word1 = secrets.choice(word_pool)
    word2 = secrets.choice(word_pool)

    # Capitalise first letter of each word only (as per requirements).
    word1 = word1[0].upper() + word1[1:]
    word2 = word2[0].upper() + word2[1:]

    # Collect candidate positions for symbol substitutions across both words,
    # skipping the capitalised first letter of each word to preserve readability.
    candidates: list[tuple[int, int, str]] = []  # (word_index, char_index, replacement)
    for word_idx, word in enumerate([word1, word2]):
        for char_idx, ch in enumerate(word):
            if char_idx == 0:
                continue
            lower_ch = ch.lower()
            if lower_ch in _KID_SUBSTITUTIONS:
                candidates.append((word_idx, char_idx, _KID_SUBSTITUTIONS[lower_ch]))

    # Apply 1-2 substitutions chosen at random from available positions.
    num_substitutions = min(secrets.choice([1, 2]), len(candidates))
    available = list(candidates)
    chosen: list[tuple[int, int, str]] = []
    for _ in range(num_substitutions):
        if not available:
            break
        pick_idx = secrets.randbelow(len(available))
        chosen.append(available.pop(pick_idx))

    words = [list(word1), list(word2)]
    for word_idx, char_idx, replacement in chosen:
        words[word_idx][char_idx] = replacement

    # Guarantee at least one symbol is present even when no substitution
    # candidates were found (e.g. both words lack substitutable letters).
    if not chosen:
        sym = secrets.choice(list(_KID_SUBSTITUTIONS.values()))
        # Insert after the first character of word2 to preserve capitalization.
        if len(words[1]) > 1:
            pos = secrets.randbelow(len(words[1]) - 1) + 1
            words[1].insert(pos, sym)
        else:
            words[1].append(sym)

    final_word1 = "".join(words[0])
    final_word2 = "".join(words[1])

    # Append 2-4 random digits for extra entropy.
    num_digits = secrets.choice([2, 3, 4])
    digit_suffix = "".join(str(secrets.randbelow(10)) for _ in range(num_digits))

    return f"{final_word1}{final_word2}{digit_suffix}"


class WorkflowStepError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        step_name: str | None = None,
        request_payload: dict[str, Any] | None = None,
        http_status: int | None = None,
        create_ticket_on_failure: bool = True,
    ) -> None:
        super().__init__(message)
        self.step_name = step_name
        self.request_payload = request_payload or {}
        self.http_status = http_status
        self.create_ticket_on_failure = bool(create_ticket_on_failure)


class LicenseExhaustionError(WorkflowStepError):
    """A required license has no free seat; the workflow pauses until one does.

    ``create_ticket`` lets a step ask for a helpdesk ticket when it pauses, in
    addition to the policy-wide ``create_ticket_on_license_unavailable`` flag.
    """

    def __init__(
        self,
        message: str,
        *,
        create_ticket: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(message, **kwargs)
        self.create_ticket = bool(create_ticket)


def _build_license_retry_metadata(
    *,
    workflow_key: str,
    execution_id: int,
    step_name: str | None,
    error_text: str,
) -> dict[str, Any]:
    return {
        "reason": "license_unavailable",
        "workflow_key": workflow_key,
        "execution_id": execution_id,
        "step": step_name or "assign_license",
        "paused_at": _utc_now_naive().isoformat(),
        "retry_trigger": "license_capacity_change",
        "error": error_text,
    }


def _should_create_license_exhaustion_ticket(policy_config: dict[str, Any]) -> bool:
    return bool(policy_config.get("create_ticket_on_license_unavailable"))


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _serialise_dt(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat()
        return value.isoformat()
    if isinstance(value, str):
        return value or None
    return str(value)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _resolve_timezone(value: str | None) -> tuple[ZoneInfo | None, str | None]:
    zone_name = str(value or "").strip()
    if not zone_name:
        return None, None
    try:
        return ZoneInfo(zone_name), zone_name
    except ZoneInfoNotFoundError:
        return None, None


def _extract_timezone_name(source: dict[str, Any] | None) -> str | None:
    if not isinstance(source, dict):
        return None
    candidate_keys = ("timezone", "time_zone", "tz", "iana_timezone")
    for key in candidate_keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for container_key in ("settings", "preferences", "profile"):
        container = source.get(container_key)
        if isinstance(container, dict):
            for key in candidate_keys:
                value = container.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


def _format_datetime_tokens(dt: datetime, *, prefix: str) -> dict[str, str]:
    return {
        f"{prefix}.iso": dt.isoformat(),
        f"{prefix}.date": dt.strftime("%Y-%m-%d"),
        f"{prefix}.display": dt.strftime("%b %d, %Y"),
    }


def _build_now_tokens(
    *, timezone_name: str | None
) -> tuple[dict[str, str], str | None]:
    utc_now = datetime.now(timezone.utc)
    tokens = {
        "now.iso": utc_now.isoformat(),
        "now.date": utc_now.strftime("%Y-%m-%d"),
        "now.datetime_utc": utc_now.strftime("%Y-%m-%d %H:%M:%S UTC"),
    }
    local_zone, resolved_zone_name = _resolve_timezone(timezone_name)
    if local_zone is None:
        return tokens, None
    local_now = utc_now.astimezone(local_zone)
    tokens.update(_format_datetime_tokens(local_now, prefix="now.local"))
    tokens["now.local.datetime"] = local_now.strftime("%Y-%m-%d %H:%M:%S %Z")
    return tokens, resolved_zone_name


def _to_utc_naive(value: datetime, *, requested_zone: ZoneInfo | None) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    if requested_zone is not None:
        return (
            value.replace(tzinfo=requested_zone)
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
        )
    return value


def _offboarding_actions_immediately(staff: Mapping[str, Any] | None) -> bool:
    """True when an offboarding request asked for its workflow to run once approved."""
    return bool((staff or {}).get("offboarding_action_immediately"))


def _compute_scheduled_execution(
    *,
    staff: dict[str, Any],
    direction: str,
    requested_timezone: str | None,
) -> tuple[datetime | None, str | None]:
    requested_zone, requested_zone_name = _resolve_timezone(requested_timezone)
    if direction == DIRECTION_OFFBOARDING:
        if _offboarding_actions_immediately(staff):
            # The configured offboarding date stays on the staff record for
            # external scripts; only the workflow itself starts straight away.
            return _utc_now_naive(), requested_zone_name
        offboard_local = _parse_datetime(staff.get("date_offboarded"))
        if offboard_local is None:
            return None, requested_zone_name
        scheduled_for_utc = _to_utc_naive(offboard_local, requested_zone=requested_zone)
        return scheduled_for_utc, requested_zone_name

    onboard_local = _parse_datetime(staff.get("date_onboarded"))
    if onboard_local is None:
        return None, requested_zone_name

    if onboard_local.tzinfo is not None:
        local_zone = requested_zone or onboard_local.tzinfo
        onboard_local = onboard_local.astimezone(local_zone)
    else:
        local_zone = requested_zone or timezone.utc
        onboard_local = onboard_local.replace(tzinfo=local_zone)

    run_date_local = (onboard_local - timedelta(days=6)).date()
    scheduled_local = datetime.combine(run_date_local, time.min, tzinfo=local_zone)
    return (
        scheduled_local.astimezone(timezone.utc).replace(tzinfo=None),
        requested_zone_name,
    )


async def resolve_approver_user_ids(
    *,
    company_id: int,
    policy: dict[str, Any] | None = None,
) -> list[int]:
    policy_config = (
        (policy or {}).get("config")
        if isinstance((policy or {}).get("config"), dict)
        else {}
    )
    approver_user_ids_raw = policy_config.get("approver_user_ids")
    designated_ids: set[int] = set()
    if isinstance(approver_user_ids_raw, list):
        for raw_id in approver_user_ids_raw:
            try:
                designated_ids.add(int(raw_id))
            except (TypeError, ValueError):
                continue

    memberships = await membership_repo.list_company_memberships(company_id)
    company_admin_ids: set[int] = set()
    permission_based_ids: set[int] = set()
    approver_permission = str(
        policy_config.get("approver_permission") or "staff.approve"
    ).strip()
    for membership in memberships:
        if str(membership.get("status") or "").lower() != "active":
            continue
        try:
            member_user_id = int(membership.get("user_id"))
        except (TypeError, ValueError):
            continue
        permissions = set(
            membership.get("combined_permissions")
            or membership.get("permissions")
            or []
        )
        if bool(membership.get("is_admin")) or "company.admin" in permissions:
            company_admin_ids.add(member_user_id)
        if approver_permission and approver_permission in permissions:
            permission_based_ids.add(member_user_id)

    return sorted(designated_ids | permission_based_ids | company_admin_ids)


def requested_by_details(user: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """Return the (name, email) snapshot stored against a staff request."""
    if not user:
        return None, None
    email = str(user.get("email") or "").strip() or None
    name = " ".join(
        part
        for part in (
            str(user.get("first_name") or "").strip(),
            str(user.get("last_name") or "").strip(),
        )
        if part
    ) or email
    return name, email


async def notify_staff_approval_requested(
    *,
    company_id: int,
    staff: dict[str, Any],
    requester_user_id: int | None,
    direction: str = DIRECTION_ONBOARDING,
    requester_name: str | None = None,
) -> list[int]:
    policy = await workflow_repo.get_company_workflow_policy(
        company_id,
        default_workflow_key=_default_workflow_key(direction),
        direction=direction,
    )
    approver_ids = await resolve_approver_user_ids(company_id=company_id, policy=policy)
    if not approver_ids:
        return []
    staff_name = " ".join(
        part for part in [staff.get("first_name"), staff.get("last_name")] if part
    ).strip() or (staff.get("email") or f"staff #{staff.get('id')}")
    direction_label = (
        "offboarding" if direction == DIRECTION_OFFBOARDING else "onboarding"
    )
    message = f"Approval requested for staff {direction_label}: {staff_name}."

    company = await company_repo.get_company_by_id(company_id)
    company_name = (company or {}).get("name") or f"Company #{company_id}"

    requested_by: str | None = requester_name
    if requested_by is None and requester_user_id is not None:
        requester = await user_repo.get_user_by_id(requester_user_id)
        if requester:
            requested_by = " ".join(
                part
                for part in [requester.get("first_name"), requester.get("last_name")]
                if part
            ).strip() or (requester.get("email") or f"User #{requester_user_id}")
        else:
            requested_by = f"User #{requester_user_id}"

    metadata = {
        "company": company_name,
        "staff": staff_name,
        "requested_by": requested_by,
        "staff_id": staff.get("id"),
    }
    event_type = (
        "staff.offboarding.approval_requested"
        if direction == DIRECTION_OFFBOARDING
        else "staff.onboarding.approval_requested"
    )
    for approver_id in approver_ids:
        try:
            await notifications_service.emit_notification(
                event_type=event_type,
                message=message,
                user_id=approver_id,
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001
            log_warning(
                "Failed to send staff approval request notification",
                company_id=company_id,
                staff_id=staff.get("id"),
                approver_id=approver_id,
                error=str(exc),
            )
    return approver_ids


def _coerce_positive_int(value: Any) -> int | None:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


async def _resolve_workflow_ticket(
    step: dict[str, Any], vars_map: dict[str, Any]
) -> dict[str, Any]:
    ticket_ref = (
        _resolve_template_value(step.get("ticket_id"), vars_map=vars_map)
        or _resolve_template_value(step.get("ticket_number"), vars_map=vars_map)
        or vars_map.get("ticket_id")
        or vars_map.get("ticket_number")
    )
    ticket = await tickets_repo.get_ticket_by_number_or_id(str(ticket_ref or ""))
    if not ticket:
        raise WorkflowStepError(
            "Ticket step requires an existing ticket_id or ticket_number"
        )
    return dict(ticket)


async def _create_failure_ticket(
    *,
    company_id: int,
    staff: dict[str, Any],
    error_text: str,
    error_context: dict[str, Any] | None = None,
) -> int | None:
    company = await company_repo.get_company_by_id(company_id)
    company_name = (company or {}).get("name") or f"Company #{company_id}"
    staff_name = " ".join(
        part for part in [staff.get("first_name"), staff.get("last_name")] if part
    ).strip() or (staff.get("email") or f"staff #{staff.get('id')}")
    description = (
        "Automated onboarding workflow failed.\n\n"
        f"Company: {company_name} (ID: {company_id})\n"
        f"Staff: {staff_name} (ID: {staff.get('id')})\n"
        f"Email: {staff.get('email') or 'n/a'}\n"
        f"Error: {error_text}\n"
    )
    if error_context:
        context_lines = [
            f"- {key}: {value}"
            for key, value in sorted(error_context.items())
            if value not in (None, "")
        ]
        if context_lines:
            description += "\nContext:\n" + "\n".join(context_lines) + "\n"
    status_value = await tickets_service.resolve_status_or_default(None)
    ticket = await tickets_service.create_ticket(
        subject=f"Staff onboarding workflow failed for {staff_name}",
        description=description,
        requester_id=None,
        company_id=company_id,
        assigned_user_id=None,
        priority="high",
        status=status_value,
        category="staff-onboarding",
        module_slug="m365",
        external_reference=f"staff-onboarding:{staff.get('id')}",
    )
    ticket_id = ticket.get("id")
    try:
        return int(ticket_id) if ticket_id is not None else None
    except (TypeError, ValueError):
        return None


def _parse_timeout_hours(value: Any, *, default_hours: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default_hours
    return max(1, parsed)


async def _escalate_stale_non_actionable_state(
    *,
    company_id: int,
    staff: dict[str, Any],
    onboarding_status: str,
    initiated_by_user_id: int | None,
) -> dict[str, Any]:
    direction = (
        DIRECTION_OFFBOARDING
        if onboarding_status
        in {
            STATE_OFFBOARDING_AWAITING_APPROVAL,
            STATE_OFFBOARDING_WAITING_EXTERNAL,
        }
        else DIRECTION_ONBOARDING
    )
    policy = await workflow_repo.get_company_workflow_policy(
        company_id,
        default_workflow_key=_default_workflow_key(direction),
        direction=direction,
    )
    policy_config = (
        policy.get("config") if isinstance(policy.get("config"), dict) else {}
    )
    timeout_by_state = {
        STATE_AWAITING_APPROVAL: _parse_timeout_hours(
            policy_config.get("awaiting_approval_timeout_hours"),
            default_hours=48,
        ),
        STATE_WAITING_EXTERNAL: _parse_timeout_hours(
            policy_config.get("waiting_external_timeout_hours"),
            default_hours=24,
        ),
        STATE_OFFBOARDING_AWAITING_APPROVAL: _parse_timeout_hours(
            policy_config.get("offboarding_awaiting_approval_timeout_hours"),
            default_hours=48,
        ),
        STATE_OFFBOARDING_WAITING_EXTERNAL: _parse_timeout_hours(
            policy_config.get("offboarding_waiting_external_timeout_hours"),
            default_hours=24,
        ),
    }
    timeout_hours = timeout_by_state.get(onboarding_status)
    if timeout_hours is None:
        return {
            "state": "ignored",
            "reason": "not_actionable",
            "required_state": f"{STATE_APPROVED}|{STATE_PROVISIONING}",
            "current_state": onboarding_status or None,
        }

    now = _utc_now_naive()
    candidate_timestamps = [
        staff.get("updated_at"),
        staff.get("requested_at"),
        staff.get("created_at"),
    ]
    stale_anchor: datetime | None = None
    for timestamp in candidate_timestamps:
        if isinstance(timestamp, datetime):
            stale_anchor = timestamp.replace(tzinfo=None)
            break
        if isinstance(timestamp, str) and timestamp.strip():
            try:
                stale_anchor = datetime.fromisoformat(
                    timestamp.strip().replace("Z", "+00:00")
                ).replace(tzinfo=None)
                break
            except ValueError:
                continue
    if stale_anchor is None:
        return {
            "state": "ignored",
            "reason": "missing_stale_anchor",
            "required_state": f"{STATE_APPROVED}|{STATE_PROVISIONING}",
            "current_state": onboarding_status or None,
        }

    stale_age_hours = max(0.0, (now - stale_anchor).total_seconds() / 3600)
    if stale_age_hours < timeout_hours:
        return {
            "state": "ignored",
            "reason": "within_timeout_window",
            "required_state": f"{STATE_APPROVED}|{STATE_PROVISIONING}",
            "current_state": onboarding_status or None,
            "stale_age_hours": round(stale_age_hours, 2),
            "timeout_hours": timeout_hours,
        }

    execution = await workflow_repo.get_execution_by_staff_id(int(staff["id"]))
    if (
        execution
        and onboarding_status
        in {STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL}
        and await workflow_repo.get_waiting_workflow_suspension(int(execution["id"]))
    ):
        # A Suspend Until step waits on purpose; it is not stuck.
        return {
            "state": "ignored",
            "reason": "suspended",
            "required_state": f"{STATE_APPROVED}|{STATE_PROVISIONING}",
            "current_state": onboarding_status or None,
        }
    if execution and execution.get("helpdesk_ticket_id"):
        return {
            "state": "ignored",
            "reason": "already_escalated",
            "required_state": f"{STATE_APPROVED}|{STATE_PROVISIONING}",
            "current_state": onboarding_status or None,
            "helpdesk_ticket_id": execution.get("helpdesk_ticket_id"),
        }

    error_text = (
        f"Onboarding request is stale in state '{onboarding_status}' "
        f"for {round(stale_age_hours, 2)} hours (timeout: {timeout_hours} hours)."
    )
    ticket_id = await _create_failure_ticket(
        company_id=company_id,
        staff=staff,
        error_text=error_text,
        error_context={
            "escalation_reason": "stale_non_actionable_state",
            "current_state": onboarding_status,
            "stale_age_hours": round(stale_age_hours, 2),
            "timeout_hours": timeout_hours,
        },
    )
    if execution:
        await workflow_repo.update_execution_state(
            int(execution["id"]),
            state=onboarding_status,
            # Kept, so the step it waits on can still be found and resumed.
            current_step=execution.get("current_step"),
            last_error=error_text,
            helpdesk_ticket_id=ticket_id,
        )
    await audit_service.log_action(
        user_id=initiated_by_user_id,
        action="staff.onboarding.workflow.escalated",
        entity_type="staff",
        entity_id=int(staff["id"]),
        metadata={
            "company_id": company_id,
            "current_state": onboarding_status,
            "stale_age_hours": round(stale_age_hours, 2),
            "timeout_hours": timeout_hours,
            "helpdesk_ticket_id": ticket_id,
        },
    )
    log_warning(
        "Escalated stale staff onboarding workflow state",
        company_id=company_id,
        staff_id=staff.get("id"),
        current_state=onboarding_status,
        stale_age_hours=round(stale_age_hours, 2),
        timeout_hours=timeout_hours,
        helpdesk_ticket_id=ticket_id,
    )
    return {
        "state": "escalated",
        "reason": "stale_non_actionable_state",
        "current_state": onboarding_status,
        "helpdesk_ticket_id": ticket_id,
        "stale_age_hours": round(stale_age_hours, 2),
        "timeout_hours": timeout_hours,
    }


# Waits before trying again when Microsoft 365 is busy or has not finished
# copying a new account everywhere. These are on top of a step's own retries.
_TRANSIENT_RETRY_DELAYS = (5, 15, 30)
_BUSY_HTTP_STATUSES = frozenset({429, 503})
# How long after creating an account a "not found" can mean "not copied yet".
_NEW_ACCOUNT_SETTLE_TIME = timedelta(minutes=10)


def _is_transient_step_error(exc: Exception, *, new_account: bool) -> bool:
    status = getattr(exc, "http_status", None)
    if status in _BUSY_HTTP_STATUSES:
        return True
    return new_account and (
        status == 404 or "unable to locate m365 user" in str(exc).lower()
    )


# A request the workflow waits on is sent at least this often before giving up.
_MIN_DELIVERY_ATTEMPTS = 3
_MAX_JSON_RESPONSE_LENGTH = 32_768


async def _attempt_step(
    *,
    execution_id: int,
    step_name: str,
    max_retries: int,
    request_payload: dict[str, Any],
    callback,
    secret_vars: set[str] | None = None,
    secret_values: Iterable[str] = (),
    new_account: bool = False,
) -> dict[str, Any]:
    secret_values = tuple(secret_values)
    last_error: Exception | None = None
    attempt = 0
    retries_used = 0
    transient_retries_used = 0
    while True:
        attempt += 1
        try:
            response_payload = await callback()
            raw_response = (
                response_payload
                if isinstance(response_payload, dict)
                else {"result": str(response_payload)}
            )
            # Redact any keys that look like secrets (passwords, tokens, keys) before
            # persisting to the database so that generated passwords are never stored.
            effective_secret_vars: set[str] = set(secret_vars or ())
            if isinstance(raw_response, dict):
                for key in raw_response:
                    if _is_secret_var(str(key)):
                        effective_secret_vars.add(str(key))
            log_response = _redact_payload(
                raw_response,
                secret_vars=effective_secret_vars,
                secret_values=secret_values,
            )
            await workflow_repo.append_step_log(
                execution_id=execution_id,
                step_name=step_name,
                status="success",
                attempt=attempt,
                request_payload=request_payload,
                response_payload=log_response,
            )
            return (
                response_payload
                if isinstance(response_payload, dict)
                else {"result": response_payload}
            )
        except LicenseExhaustionError as exc:
            # Waiting seconds will not free a seat: hand straight back so the
            # workflow pauses until license capacity changes.
            exc.step_name = exc.step_name or step_name
            exc.request_payload = exc.request_payload or request_payload
            raise
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            await workflow_repo.append_step_log(
                execution_id=execution_id,
                step_name=step_name,
                status="failed",
                attempt=attempt,
                request_payload=request_payload,
                error_message=_scrub_secret_text(str(exc), secret_values),
            )
            if transient_retries_used < len(
                _TRANSIENT_RETRY_DELAYS
            ) and _is_transient_step_error(exc, new_account=new_account):
                delay = _TRANSIENT_RETRY_DELAYS[transient_retries_used]
                transient_retries_used += 1
            elif retries_used < max_retries:
                delay = min(2**retries_used, 5)
                retries_used += 1
            else:
                break
            await asyncio.sleep(delay)
    raise WorkflowStepError(
        _scrub_secret_text(str(last_error), secret_values)
        if last_error
        else f"{step_name} failed",
        step_name=step_name,
        request_payload=request_payload,
    )


_BUILD_VARIABLE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,99}$")
# Names the engine fills itself; a built variable must not overwrite them.
_RESERVED_VARIABLE_NAMES = frozenset(
    {
        "company_id",
        "company_name",
        "staff_id",
        "staff_email",
        "staff_custom_fields",
        "staff_first_name",
        "staff_last_name",
        "staff_full_name",
        "requestor_email",
    }
)
_RESERVED_VARIABLE_PREFIXES = (
    "staff.",
    "system.",
    "now.",
    "custom_fields.",
    "staff_custom_fields.",
    "offboarding.",
)


def _build_variable_output_name(step: Mapping[str, Any]) -> str:
    name = str(step.get("output_var") or "").strip()
    if not name:
        raise WorkflowStepError("Build variable needs a variable name to save the value as")
    if not _BUILD_VARIABLE_NAME_PATTERN.fullmatch(name) or ".." in name or name.endswith("."):
        raise WorkflowStepError(
            f"'{name}' is not a valid variable name; use letters, numbers, dots, dashes and underscores"
        )
    lowered = name.lower()
    if lowered in _RESERVED_VARIABLE_NAMES or lowered.startswith(_RESERVED_VARIABLE_PREFIXES):
        raise WorkflowStepError(
            f"'{name}' is a built-in variable name; choose a different name"
        )
    return name


def _run_build_variable_step(step: Mapping[str, Any]) -> dict[str, Any]:
    """Return the step's already-resolved value under its chosen variable name."""

    name = _build_variable_output_name(step)
    raw_value = step.get("value")
    if isinstance(raw_value, (dict, list)):
        raise WorkflowStepError("Build variable value must be text")
    value = "" if raw_value is None else str(raw_value).strip()
    if _VAR_PATTERN.search(value):
        raise WorkflowStepError(
            "Build variable could not work out every part of its value; check the variable functions",
            request_payload={"output_var": name},
        )
    if not value and not _step_flag(step, "allow_empty", False):
        raise WorkflowStepError(
            f"Build variable '{name}' worked out empty; turn on 'Allow an empty result' if that is expected",
            request_payload={"output_var": name},
        )
    return {name: value}


def _build_variable_is_secret(
    raw_step: Mapping[str, Any], *, secret_vars: Iterable[str]
) -> bool:
    if _step_flag(raw_step, "secret", False):
        return True
    known_secrets = {str(name) for name in secret_vars}
    for match in _VAR_PATTERN.finditer(str(raw_step.get("value") or "")):
        referenced = match.group(1)
        if _is_secret_var(referenced) or referenced in known_secrets:
            return True
        if any(referenced.startswith(f"{name}.") for name in known_secrets):
            return True
    return False


def _is_secret_var(name: str) -> bool:
    lowered = name.strip().lower()
    return any(token in lowered for token in _SECRET_KEY_TOKENS)


def _get_nested_value(payload: Any, path: str) -> Any:
    current = payload
    for part in [piece for piece in str(path or "").split(".") if piece]:
        if isinstance(current, dict):
            if part not in current:
                return None
            current = current.get(part)
            continue
        if isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                return None
            if index < 0 or index >= len(current):
                return None
            current = current[index]
            continue
        return None
    return current


def _lookup_template_var(match: re.Match[str], vars_map: dict[str, Any]) -> Any:
    path = match.group(1)
    value = vars_map.get(path) if path in vars_map else _get_nested_value(vars_map, path)
    pipes = match.group(2)
    if not pipes:
        return value
    try:
        _, calls = workflow_variable_functions.parse_pipeline(path + pipes)
        return workflow_variable_functions.apply_pipeline(value, calls)
    except workflow_variable_functions.VariableFunctionError as exc:
        log_warning("Workflow variable function failed", variable=path, error=str(exc))
        return match.group(0)


def _resolve_template_value(raw: Any, *, vars_map: dict[str, Any]) -> Any:
    if isinstance(raw, str):
        exact_match = _VAR_PATTERN.fullmatch(raw.strip())
        if exact_match:
            return _lookup_template_var(exact_match, vars_map)

        def _replace(match: re.Match[str]) -> str:
            value = _lookup_template_var(match, vars_map)
            if value is None:
                return ""
            return str(value)

        return _VAR_PATTERN.sub(_replace, raw)
    if isinstance(raw, dict):
        return {
            key: _resolve_template_value(value, vars_map=vars_map)
            for key, value in raw.items()
        }
    if isinstance(raw, list):
        return [_resolve_template_value(item, vars_map=vars_map) for item in raw]
    return raw


_REDACTED = "***redacted***"
# Shorter secrets are not scrubbed from free text: replacing them would mangle
# unrelated words while protecting very little.
_MIN_SCRUB_SECRET_LENGTH = 4


def _secret_value_texts(
    vars_map: Mapping[str, Any], secret_vars: Iterable[str]
) -> tuple[str, ...]:
    """Return the plaintext of secret variables, longest first, for scrubbing."""

    texts: set[str] = set()
    for name in secret_vars:
        value = vars_map.get(str(name))
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (dict, list)):
            continue
        text = str(value)
        if len(text) >= _MIN_SCRUB_SECRET_LENGTH:
            texts.add(text)
    return tuple(sorted(texts, key=len, reverse=True))


def _scrub_secret_text(text: str, secret_values: Iterable[str]) -> str:
    for secret in secret_values:
        if secret and secret in text:
            text = text.replace(secret, _REDACTED)
    return text


def _redact_payload(
    payload: Any,
    *,
    secret_vars: set[str],
    secret_values: Iterable[str] = (),
) -> Any:
    """Redact secret-named keys and any embedded secret values.

    Key-based redaction alone misses templated text such as
    ``"Password: ${vars.ad_password}"`` once it has been resolved, so the
    plaintext of known secret variables is also scrubbed from every string.
    """

    secret_values = tuple(secret_values)
    if isinstance(payload, dict):
        redacted: dict[str, Any] = {}
        for key, value in payload.items():
            if _is_secret_var(str(key)) or str(key) in secret_vars:
                redacted[key] = _REDACTED
            else:
                redacted[key] = _redact_payload(
                    value, secret_vars=secret_vars, secret_values=secret_values
                )
        return redacted
    if isinstance(payload, list):
        return [
            _redact_payload(item, secret_vars=secret_vars, secret_values=secret_values)
            for item in payload
        ]
    if isinstance(payload, str) and secret_values:
        return _scrub_secret_text(payload, secret_values)
    return payload


def _parse_json_text(value: str) -> Any:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _coerce_step_json_fields(step: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(step)
    json_field_targets = {
        "headers_json": "headers",
        "query_params_json": "query_params",
        "json_body": "json",
        "store_json": "store",
    }
    for source_field, target_field in json_field_targets.items():
        raw_value = normalized.get(source_field)
        if not isinstance(raw_value, str):
            continue
        parsed = _parse_json_text(raw_value)
        if parsed is not None:
            normalized[target_field] = parsed
    return normalized


def _resolve_json_object_candidate(raw: Any, *, field_name: str) -> dict[str, Any]:
    if raw in (None, ""):
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = _parse_json_text(raw)
        if isinstance(parsed, dict):
            return parsed
    raise WorkflowStepError(f"{field_name} must be a JSON object")


def _validate_web_url(value: str, *, field_name: str) -> str:
    url = str(value or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise WorkflowStepError(f"{field_name} must be a valid http/https URL")
    return url


def _normalize_plain_text_payload(raw_text: str) -> str:
    # Keep external data as plain text only, avoid HTML/script interpretation in downstream consumers.
    normalized = str(raw_text or "")
    normalized = normalized.replace("\x00", "")
    normalized = normalized.replace("<", "&lt;").replace(">", "&gt;")
    return normalized[:4000]


def _normalise_workflow_steps(
    policy_config: dict[str, Any], *, direction: str
) -> list[dict[str, Any]]:
    configured_key = (
        "offboarding_steps" if direction == DIRECTION_OFFBOARDING else "steps"
    )
    configured = policy_config.get(configured_key)
    # A workflow only ever does what is set up in it: one with no steps has
    # nothing to run, rather than a built-in set nobody chose.
    if not isinstance(configured, list):
        configured = []
    steps: list[dict[str, Any]] = []
    used_names: set[str] = set()
    for index, raw_step in enumerate(configured):
        if not isinstance(raw_step, dict):
            continue
        config = (
            raw_step.get("config")
            if isinstance(raw_step.get("config"), dict)
            else raw_step
        )
        enabled = bool(raw_step.get("enabled", True))
        if not enabled:
            continue
        step_type = (
            str(config.get("type") or raw_step.get("type") or raw_step.get("key") or "")
            .strip()
            .lower()
        )
        if not step_type:
            continue
        step_name = str(raw_step.get("name") or f"step_{index + 1}_{step_type}").strip()
        # A run finds its finished steps by name; without this, the second of
        # two steps sharing one would be taken as already done.
        base_name = step_name
        copy_number = 2
        while step_name in used_names:
            step_name = f"{base_name} ({copy_number})"
            copy_number += 1
        used_names.add(step_name)
        step_record = dict(config)
        # Keep the workflow step display name separate from action-specific fields.
        # Some actions (for example hudu_push_password) legitimately use config.name
        # as their payload label, so overwriting it with the step name changes the
        # external API payload.
        step_record["_workflow_step_name"] = step_name
        step_record.setdefault("name", step_name)
        step_record["type"] = step_type
        steps.append(step_record)
    return steps


def _resolve_step_max_retries(step: dict[str, Any], *, default_max_retries: int) -> int:
    retry_policy = (
        step.get("retry_policy") if isinstance(step.get("retry_policy"), dict) else {}
    )
    value = retry_policy.get(
        "max_retries", step.get("max_retries", default_max_retries)
    )
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(default_max_retries))


def _resolve_step_failure_policy(step: dict[str, Any]) -> dict[str, Any]:
    failure_policy = (
        step.get("failure_policy")
        if isinstance(step.get("failure_policy"), dict)
        else {}
    )
    mode = str(failure_policy.get("mode") or "fail_fast").strip().lower()
    if mode not in {"continue", "fail_fast", "pause"}:
        mode = "fail_fast"
    create_ticket_on_failure = bool(
        failure_policy.get(
            "create_ticket_on_failure",
            failure_policy.get("createTicketOnFailure", True),
        )
    )
    return {
        "mode": mode,
        "create_ticket_on_failure": create_ticket_on_failure,
    }


def _normalize_condition_values(raw: Any) -> list[str]:
    if isinstance(raw, str):
        values = [item.strip() for item in raw.split(",")]
    elif isinstance(raw, list):
        values = [str(item or "").strip() for item in raw]
    else:
        return []
    return [value for value in values if value]


def _evaluate_step_conditions(
    *,
    step: dict[str, Any],
    staff: dict[str, Any],
    staff_custom_fields: dict[str, Any],
) -> tuple[bool, str | None]:
    conditions = (
        step.get("conditions") if isinstance(step.get("conditions"), dict) else {}
    )
    if not conditions:
        return True, None

    allowed_departments = {
        value.lower()
        for value in _normalize_condition_values(conditions.get("department_in"))
    }
    if allowed_departments:
        staff_department = str(staff.get("department") or "").strip().lower()
        if staff_department not in allowed_departments:
            return False, "department_not_in_scope"

    required_custom_fields = _normalize_condition_values(
        conditions.get("custom_fields_truthy")
    )
    for field_name in required_custom_fields:
        if not _is_truthy_custom_field(staff_custom_fields.get(field_name)):
            return False, f"custom_field_not_truthy:{field_name}"
    return True, None


def _normalize_group_ids(raw_group_ids: Any) -> list[str]:
    if isinstance(raw_group_ids, str):
        raw_group_ids = [
            item.strip() for item in raw_group_ids.split(",") if item.strip()
        ]
    if not isinstance(raw_group_ids, list):
        return []
    normalized: list[str] = []
    for raw_group_id in raw_group_ids:
        group_id = str(raw_group_id or "").strip()
        if group_id:
            normalized.append(group_id)
    return normalized


def _is_removable_group(group: Mapping[str, Any]) -> bool:
    """Return True when Graph allows removing members from ``group``.

    Dynamic groups, groups synced from on-premises AD, and Exchange-managed
    groups (distribution lists and mail-enabled security groups) reject
    membership changes through Microsoft Graph.
    """
    group_types = group.get("groupTypes") or []
    if "DynamicMembership" in group_types:
        return False
    if group.get("onPremisesSyncEnabled"):
        return False
    if group.get("mailEnabled") and "Unified" not in group_types:
        return False
    return True


def _graph_user_ids_for_permission(permission: Mapping[str, Any]) -> set[str]:
    user_ids: set[str] = set()
    for key in ("grantedToV2", "grantedTo"):
        entry = permission.get(key)
        if isinstance(entry, dict):
            user_ids.add(str((entry.get("user") or {}).get("id") or "").strip())
    for key in ("grantedToIdentitiesV2", "grantedToIdentities"):
        for entry in permission.get(key) or []:
            if isinstance(entry, dict):
                user_ids.add(str((entry.get("user") or {}).get("id") or "").strip())
    user_ids.discard("")
    return user_ids


async def _remove_user_from_groups(
    *,
    access_token: str,
    m365_user_id: str,
    group_ids: list[str],
) -> dict[str, Any]:
    """Remove a user from Teams/M365 groups.

    With no ``group_ids`` every Microsoft 365 group (the groups behind Teams)
    the user is a member or owner of is discovered and processed. Distribution
    lists and security groups are handled by ``m365_remove_distribution_groups``. Groups that cannot be changed through Graph are
    skipped, and per-group failures are reported instead of failing the
    whole step. Explicitly configured groups that fail still raise.
    """
    encoded_user_id = quote(m365_user_id, safe="")
    discover = not group_ids
    owned_group_ids: list[str] = []
    skipped: list[dict[str, Any]] = []
    if discover:
        memberships = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
            access_token,
            "https://graph.microsoft.com/v1.0/users/"
            + encoded_user_id
            + "/memberOf/microsoft.graph.group"
            + "?$select=id,displayName,groupTypes,mailEnabled,securityEnabled,onPremisesSyncEnabled",
        )
        for item in memberships:
            group_id = str(item.get("id") or "").strip()
            if not group_id:
                continue
            if "Unified" not in (item.get("groupTypes") or []):
                # Distribution lists and security groups have their own step.
                continue
            if _is_removable_group(item):
                group_ids.append(group_id)
            else:
                skipped.append({"group_id": group_id, "reason": "not_manageable"})
        try:
            owned = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
                access_token,
                "https://graph.microsoft.com/v1.0/users/"
                + encoded_user_id
                + "/ownedObjects/microsoft.graph.group"
                + "?$select=id,groupTypes,mailEnabled,onPremisesSyncEnabled",
            )
        except M365Error as exc:
            log_warning(
                "Offboarding: unable to list groups owned by user",
                user_id=m365_user_id,
                http_status=exc.http_status,
            )
            owned = []
        owned_group_ids = [
            str(item.get("id") or "").strip()
            for item in owned
            if str(item.get("id") or "").strip()
            and "Unified" in (item.get("groupTypes") or [])
            and _is_removable_group(item)
        ]

    removed: list[str] = []
    failed: list[dict[str, Any]] = []
    for group_id in group_ids:
        try:
            await m365_service._graph_delete(  # pyright: ignore[reportPrivateUsage]
                access_token,
                "https://graph.microsoft.com/v1.0/groups/"
                + quote(group_id, safe="")
                + "/members/"
                + encoded_user_id
                + "/$ref",
            )
            removed.append(group_id)
        except M365Error as exc:
            if exc.http_status == 404:
                skipped.append({"group_id": group_id, "reason": "not_a_member"})
                continue
            log_warning(
                "Offboarding: unable to remove user from group",
                group_id=group_id,
                user_id=m365_user_id,
                http_status=exc.http_status,
            )
            failed.append({"group_id": group_id, "http_status": exc.http_status})

    removed_owner: list[str] = []
    for group_id in owned_group_ids:
        try:
            await m365_service._graph_delete(  # pyright: ignore[reportPrivateUsage]
                access_token,
                "https://graph.microsoft.com/v1.0/groups/"
                + quote(group_id, safe="")
                + "/owners/"
                + encoded_user_id
                + "/$ref",
            )
            removed_owner.append(group_id)
        except M365Error as exc:
            # Graph refuses to remove the last owner of a group; leave it in place.
            log_warning(
                "Offboarding: unable to remove user as group owner",
                group_id=group_id,
                user_id=m365_user_id,
                http_status=exc.http_status,
            )
            skipped.append(
                {"group_id": group_id, "reason": "owner_not_removed", "http_status": exc.http_status}
            )

    if failed and not discover:
        raise WorkflowStepError(
            "Unable to remove the user from group(s): "
            + ", ".join(str(item["group_id"]) for item in failed)
        )
    return {
        "m365_user_id": m365_user_id,
        "group_ids": removed,
        "owner_removed_group_ids": removed_owner,
        "skipped_groups": skipped,
        "failed_groups": failed,
        "operation": "remove",
    }


async def _remove_user_from_sharepoint_sites(
    *,
    access_token: str,
    m365_user_id: str,
    site_ids: list[str],
) -> dict[str, Any]:
    """Remove a user's direct access grants from SharePoint sites.

    With no ``site_ids`` every SharePoint site visible to the app is checked
    (OneDrive personal sites are excluded). Membership of group-connected
    sites comes from the Microsoft 365 group and is handled by the Teams group
    removal step. Sites that cannot be read are skipped rather than failing
    the whole step; explicitly configured sites that fail still raise.
    """
    discover = not site_ids
    if discover:
        sites = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
            access_token,
            "https://graph.microsoft.com/v1.0/sites?search=*&$select=id,webUrl&$top=200",
        )
        for site in sites:
            site_id = str(site.get("id") or "").strip()
            web_url = str(site.get("webUrl") or "").lower()
            if not site_id or "-my.sharepoint." in web_url or "/personal/" in web_url:
                continue
            site_ids.append(site_id)

    processed: list[str] = []
    removed_permissions: list[dict[str, str]] = []
    failed: list[dict[str, Any]] = []
    for site_id in site_ids:
        encoded_site_id = quote(site_id, safe="")
        permission_sources = (
            ("site", "https://graph.microsoft.com/v1.0/sites/" + encoded_site_id + "/permissions"),
            ("library", "https://graph.microsoft.com/v1.0/sites/" + encoded_site_id + "/drive/root/permissions"),
        )
        readable_sources = 0
        site_errors: list[int | None] = []
        for source, list_url in permission_sources:
            try:
                permissions = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
                    access_token, list_url
                )
            except M365Error as exc:
                site_errors.append(exc.http_status)
                continue
            readable_sources += 1
            for permission in permissions.get("value") or []:
                permission_id = str(permission.get("id") or "").strip()
                if not permission_id or permission.get("inheritedFrom"):
                    continue
                if m365_user_id not in _graph_user_ids_for_permission(permission):
                    continue
                try:
                    await m365_service._graph_delete(  # pyright: ignore[reportPrivateUsage]
                        access_token,
                        list_url.split("?", 1)[0] + "/" + quote(permission_id, safe=""),
                    )
                    removed_permissions.append(
                        {"site_id": site_id, "source": source, "permission_id": permission_id}
                    )
                except M365Error as exc:
                    if exc.http_status != 404:
                        site_errors.append(exc.http_status)
        if not readable_sources:
            log_warning(
                "Offboarding: unable to check SharePoint site access",
                site_id=site_id,
                user_id=m365_user_id,
                http_status=site_errors[0],
            )
            failed.append({"site_id": site_id, "http_status": site_errors[0]})
            continue
        processed.append(site_id)

    if failed and not discover:
        raise WorkflowStepError(
            "Unable to remove the user from SharePoint site(s): "
            + ", ".join(str(item["site_id"]) for item in failed)
        )
    return {
        "m365_user_id": m365_user_id,
        "site_ids": processed,
        "removed_permissions": removed_permissions,
        "failed_sites": failed,
        "operation": "remove",
    }


def _step_flag(step: Mapping[str, Any], key: str, default: bool) -> bool:
    value = step.get(key)
    if value is None or value == "":
        return default
    return _is_truthy_custom_field(value)


def _mail_group_kind(group: Mapping[str, Any]) -> str | None:
    """Classify a Graph group as ``distribution_list``, ``security_group`` or None."""
    group_types = group.get("groupTypes") or []
    if "Unified" in group_types:
        return None
    if group.get("mailEnabled"):
        return "security_group" if group.get("securityEnabled") else "distribution_list"
    if group.get("securityEnabled"):
        return "security_group"
    return None


async def _remove_user_from_distribution_groups(
    *,
    company_id: int,
    staff: Mapping[str, Any],
    step: Mapping[str, Any],
) -> dict[str, Any]:
    """Remove a leaver from distribution lists, security groups and contact memberships.

    Cloud security groups are changed through Microsoft Graph. Distribution
    lists and mail-enabled security groups are owned by Exchange Online, so
    they are changed with ``Remove-DistributionGroupMember``. Mail contacts
    that use the leaver's email address are removed from every distribution
    list too. Groups synced from on-premises AD and dynamic groups cannot be
    changed from the cloud and are skipped. Individual failures are reported
    rather than failing the step unless nothing could be removed.
    """
    include_lists = _step_flag(step, "remove_distribution_lists", True)
    include_security = _step_flag(step, "remove_security_groups", True)
    include_contacts = _step_flag(step, "remove_mail_contacts", True)

    user = await _resolve_staff_m365_user(company_id, dict(staff))
    m365_user_id = str(user["id"]).strip()
    encoded_user_id = quote(m365_user_id, safe="")
    user_upn = str(user.get("userPrincipalName") or user.get("mail") or "").strip()
    access_token = await m365_service.acquire_access_token(
        company_id, force_client_credentials=True
    )

    removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    exo_session: tuple[str, str] | None = None

    async def _exchange() -> tuple[str, str]:
        nonlocal exo_session
        if exo_session is None:
            exo_session = await m365_service.acquire_exchange_session(company_id)
        return exo_session

    if include_lists or include_security:
        memberships = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
            access_token,
            "https://graph.microsoft.com/v1.0/users/"
            + encoded_user_id
            + "/memberOf/microsoft.graph.group"
            + "?$select=id,displayName,mail,groupTypes,mailEnabled,securityEnabled,onPremisesSyncEnabled",
        )
        for group in memberships:
            group_id = str(group.get("id") or "").strip()
            kind = _mail_group_kind(group)
            if not group_id or kind is None:
                continue
            if (kind == "distribution_list" and not include_lists) or (
                kind == "security_group" and not include_security
            ):
                continue
            entry: dict[str, Any] = {
                "group_id": group_id,
                "name": str(group.get("displayName") or "").strip(),
                "kind": kind,
            }
            if "DynamicMembership" in (group.get("groupTypes") or []):
                skipped.append({**entry, "reason": "dynamic_membership"})
                continue
            if group.get("onPremisesSyncEnabled"):
                skipped.append({**entry, "reason": "managed_on_premises"})
                continue
            try:
                if group.get("mailEnabled"):
                    group_mail = str(group.get("mail") or "").strip()
                    if not group_mail or not user_upn:
                        skipped.append({**entry, "reason": "no_email_address"})
                        continue
                    await m365_service.remove_distribution_group_member(
                        company_id,
                        group_mail,
                        user_upn,
                        exo_session=await _exchange(),
                    )
                else:
                    await m365_service._graph_delete(  # pyright: ignore[reportPrivateUsage]
                        access_token,
                        "https://graph.microsoft.com/v1.0/groups/"
                        + quote(group_id, safe="")
                        + "/members/"
                        + encoded_user_id
                        + "/$ref",
                    )
            except M365Error as exc:
                if exc.http_status == 404:
                    skipped.append({**entry, "reason": "not_a_member"})
                    continue
                log_warning(
                    "Offboarding: unable to remove user from group",
                    group_id=group_id,
                    user_id=m365_user_id,
                    http_status=exc.http_status,
                )
                failed.append({**entry, "http_status": exc.http_status, "error": str(exc)[:300]})
                continue
            removed.append(entry)

    contacts: list[dict[str, str]] = []
    if include_contacts:
        addresses = {
            str(value).strip().lower()
            for value in (staff.get("email"), user.get("mail"), user.get("userPrincipalName"))
            if str(value or "").strip()
        }
        try:
            session = await _exchange()
            contacts = await m365_service.find_mail_contacts_for_addresses(
                company_id, addresses, exo_session=session
            )
            for contact in contacts:
                groups = await m365_service.list_distribution_groups_with_member(
                    company_id, contact["distinguished_name"], exo_session=session
                )
                for group in groups:
                    entry = {
                        "group_id": group["identity"],
                        "name": group.get("display_name") or group["identity"],
                        "kind": "contact_membership",
                        "contact": contact.get("display_name") or contact.get("email"),
                    }
                    if group.get("synced"):
                        skipped.append({**entry, "reason": "managed_on_premises"})
                        continue
                    try:
                        await m365_service.remove_distribution_group_member(
                            company_id,
                            group["identity"],
                            contact["distinguished_name"],
                            exo_session=session,
                        )
                    except M365Error as exc:
                        log_warning(
                            "Offboarding: unable to remove mail contact from distribution list",
                            group=group["identity"],
                            http_status=exc.http_status,
                        )
                        failed.append(
                            {**entry, "http_status": exc.http_status, "error": str(exc)[:300]}
                        )
                        continue
                    removed.append(entry)
        except M365Error as exc:
            log_warning(
                "Offboarding: unable to check mail contacts in Exchange Online",
                user_id=m365_user_id,
                http_status=exc.http_status,
            )
            failed.append(
                {"kind": "contact_lookup", "http_status": exc.http_status, "error": str(exc)[:300]}
            )

    if failed and not removed:
        raise WorkflowStepError(
            "Unable to remove the user from distribution lists or security groups: "
            + "; ".join(
                str(item.get("name") or item.get("kind")) + " (" + str(item.get("error") or "") + ")"
                for item in failed[:5]
            )
        )
    return {
        "m365_user_id": m365_user_id,
        "removed": removed,
        "skipped": skipped,
        "failed": failed,
        "groups_removed": sum(1 for item in removed if item["kind"] != "contact_membership"),
        "contact_memberships_removed": sum(
            1 for item in removed if item["kind"] == "contact_membership"
        ),
        "mail_contacts_found": len(contacts),
    }


def _normalise_custom_field_group_mappings(
    policy_config: dict[str, Any],
) -> dict[str, list[str]]:
    raw_mappings = (
        policy_config.get("custom_field_group_mappings")
        or policy_config.get("customFieldGroupMappings")
        or {}
    )
    mappings: dict[str, list[str]] = {}
    if isinstance(raw_mappings, dict):
        iterable = raw_mappings.items()
    elif isinstance(raw_mappings, list):
        iterable = []
        for item in raw_mappings:
            if not isinstance(item, dict):
                continue
            field_name = (
                item.get("field_name")
                or item.get("field")
                or item.get("custom_field_name")
                or item.get("customFieldName")
            )
            iterable.append(
                (
                    field_name,
                    item.get("group_ids")
                    or item.get("groupIds")
                    or item.get("groups")
                    or item.get("group_id"),
                )
            )
    else:
        return mappings

    for raw_field_name, raw_group_ids in iterable:
        field_name = str(raw_field_name or "").strip()
        if not field_name:
            continue
        group_ids = _normalize_group_ids(raw_group_ids)
        if not group_ids:
            continue
        mappings[field_name] = group_ids
    return mappings


def _is_truthy_custom_field(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes", "on", "checked"}


async def _execute_custom_field_group_memberships(
    *,
    execution_id: int,
    company_id: int,
    staff: dict[str, Any],
    custom_fields: dict[str, Any],
    policy_config: dict[str, Any],
    vars_map: dict[str, Any],
    max_retries: int,
) -> dict[str, Any]:
    mappings = _normalise_custom_field_group_mappings(policy_config)
    if not mappings:
        return {"executed": False, "groups_added": []}

    selected_groups: list[tuple[str, str]] = []
    for field_name, group_ids in mappings.items():
        if not _is_truthy_custom_field(custom_fields.get(field_name)):
            continue
        for group_id in group_ids:
            selected_groups.append((field_name, group_id))
    if not selected_groups:
        return {"executed": False, "groups_added": []}

    m365_user_id = str(vars_map.get("m365_user_id") or "").strip()
    if not m365_user_id:
        resolved_user = await _resolve_staff_m365_user(company_id, staff)
        m365_user_id = str(resolved_user.get("id") or "").strip()
    if not m365_user_id:
        raise WorkflowStepError(
            "Unable to resolve M365 user for custom-field group assignments"
        )

    added_groups: list[str] = []
    for field_name, group_id in selected_groups:
        step_name = f"custom_field_group:{field_name}:{group_id}"
        await _attempt_step(
            execution_id=execution_id,
            step_name=step_name,
            max_retries=max_retries,
            request_payload={
                "field_name": field_name,
                "group_id": group_id,
                "m365_user_id": m365_user_id,
            },
            callback=lambda group_id=group_id: _execute_policy_step(
                step={
                    "type": "m365_add_group",
                    "group_id": group_id,
                    "user_id": m365_user_id,
                },
                company_id=company_id,
                staff=staff,
                policy_config=policy_config,
                vars_map=vars_map,
            ),
        )
        added_groups.append(group_id)
    vars_map["m365_groups_added_from_custom_fields"] = added_groups
    return {"executed": True, "groups_added": added_groups}


def _set_nested_payload_value(
    payload: dict[str, Any], *, path: str, value: Any
) -> None:
    parts = [part.strip() for part in path.split(".") if part.strip()]
    if not parts:
        return
    cursor = payload
    for part in parts[:-1]:
        if not isinstance(cursor.get(part), dict):
            cursor[part] = {}
        cursor = cursor[part]
    cursor[parts[-1]] = value


async def _execute_policy_step(
    *,
    step: dict[str, Any],
    company_id: int,
    staff: dict[str, Any],
    policy_config: dict[str, Any],
    vars_map: dict[str, Any],
    execution_id: int | None = None,
    step_name: str | None = None,
) -> dict[str, Any]:
    async def _resolve_step_user_id() -> str:
        configured_user_id = str(
            _resolve_template_value(step.get("user_id"), vars_map=vars_map)
            or vars_map.get("m365_user_id")
            or ""
        ).strip()
        if configured_user_id:
            return configured_user_id
        user = await _resolve_staff_m365_user(company_id, staff)
        return str(user["id"])

    step_type = str(step.get("type") or "").strip().lower()
    if step_type == "provision_account":
        return await _run_provisioning_step(company_id=company_id, staff=staff)
    if step_type == "offboard_account":
        return await _run_offboarding_step(
            company_id=company_id,
            staff=staff,
            policy_config=policy_config,
            step_config=step,
            vars_map=vars_map,
        )
    if step_type == "m365_assign_license":
        return await _run_licensing_step(
            company_id=company_id, staff=staff, policy_config=policy_config
        )

    if step_type == "m365_export_onedrive":
        return await _run_export_onedrive_step(
            company_id=company_id,
            staff=staff,
            step_config=step,
            vars_map=vars_map,
            execution_id=execution_id,
            step_name=step_name or "m365_export_onedrive",
        )

    if step_type in {"http_get", "http_post"}:
        method = "GET" if step_type == "http_get" else "POST"
        url = _validate_web_url(
            _resolve_template_value(step.get("url"), vars_map=vars_map),
            field_name="url",
        )
        headers = _resolve_template_value(step.get("headers") or {}, vars_map=vars_map)
        headers = _resolve_json_object_candidate(headers, field_name="headers")
        query_params = _resolve_template_value(
            step.get("query_params") or step.get("query") or step.get("params") or {},
            vars_map=vars_map,
        )
        query_params = _resolve_json_object_candidate(
            query_params, field_name="query_params"
        )
        body = _resolve_template_value(
            (
                step.get("json")
                if step.get("json") is not None
                else (step.get("body") or {})
            ),
            vars_map=vars_map,
        )
        if isinstance(body, str):
            parsed_body = _parse_json_text(body)
            if parsed_body is not None:
                body = parsed_body
        failure_policy = _resolve_step_failure_policy(step)
        use_monitor = (
            method == "POST"
            and failure_policy["mode"] == "pause"
            and execution_id is not None
        )
        if use_monitor:
            event = await webhook_monitor.enqueue_event(
                name=f"Staff workflow webhook: {step_name or step.get('name') or 'http_post'}",
                target_url=(
                    str(httpx.URL(url).copy_merge_params(query_params))
                    if query_params
                    else url
                ),
                payload=body,
                headers={str(k): str(v) for k, v in headers.items()},
                max_attempts=max(
                    _MIN_DELIVERY_ATTEMPTS,
                    _resolve_step_max_retries(step, default_max_retries=0) + 1,
                ),
                backoff_seconds=max(1, int(step.get("backoff_seconds") or 300)),
                attempt_immediately=False,
                metadata={
                    "resume_source": "staff_workflow_http_post",
                    "execution_id": int(execution_id),
                    "step_name": str(step_name or step.get("name") or "http_post"),
                },
            )
            if str(event.get("status") or "").lower() == "succeeded":
                return {
                    "status_code": event.get("response_status"),
                    "body": _normalize_plain_text_payload(
                        str(event.get("response_body") or "")
                    ),
                    "webhook_event_id": event.get("id"),
                }
            return {
                "pause": True,
                "reason": "webhook_delivery_pending",
                "webhook_event_id": event.get("id"),
                "webhook_status": event.get("status"),
            }
        timeout_seconds = max(1, int(step.get("timeout_seconds") or 30))
        # The URL was template-resolved from staff data, so re-validate it at
        # fetch time (scheme plus loopback/link-local/metadata literals are
        # rejected up front).  Full DNS resolution happens per request via the
        # redirect guard hooks below, which also cover every redirect hop.
        await validate_outbound_url_async(url, check_dns=False)
        async with monitored_client(
            httpx.AsyncClient,
            timeout=timeout_seconds,
            event_hooks=redirect_guard_hooks(),
        ) as client:
            response = await client.request(
                method,
                url,
                headers=headers,
                params=query_params or None,
                json=body if method == "POST" else None,
            )
        payload: dict[str, Any] = {"status_code": response.status_code}
        payload["body"] = _normalize_plain_text_payload(response.text)
        if response.status_code >= 400:
            raise WorkflowStepError(
                f"HTTP {method} failed ({response.status_code})",
                request_payload={"url": url},
                http_status=response.status_code if method == "GET" else None,
            )
        if len(response.text) <= _MAX_JSON_RESPONSE_LENGTH:
            response_json = _parse_json_text(response.text)
            if isinstance(response_json, (dict, list)):
                payload["response_json"] = response_json
        return payload

    if step_type == "curl_text":
        url = _validate_web_url(
            _resolve_template_value(step.get("url"), vars_map=vars_map),
            field_name="url",
        )
        # Re-validate the template-resolved URL so a staff field cannot point
        # the fetch at loopback/link-local/metadata addresses. The hostname is
        # resolved and checked here, and curl is pinned to that address with
        # --resolve so it cannot look the name up again and be rebound to an
        # internal address. Redirects are not followed (they would bypass the
        # check) and only http/https are allowed.
        hostname, port, address = await resolve_outbound_address(url)
        curl_args = ["--proto", "=http,https", "--max-redirs", "0"]
        if hostname != address:
            pinned = f"[{address}]" if ":" in address else address
            curl_args += ["--resolve", f"{hostname}:{port}:{pinned}"]
        timeout_seconds = max(1, int(step.get("timeout_seconds") or 30))
        process = await asyncio.create_subprocess_exec(
            "curl",
            "--silent",
            "--show-error",
            *curl_args,
            "--max-time",
            str(timeout_seconds),
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        body_text = _normalize_plain_text_payload(
            stdout.decode("utf-8", errors="replace")
        )
        payload = {"status_code": int(process.returncode or 0), "body": body_text}
        if process.returncode != 0:
            err_text = _normalize_plain_text_payload(
                stderr.decode("utf-8", errors="replace")
            )
            raise WorkflowStepError(
                f"CURL request failed (exit {process.returncode})",
                request_payload={"url": url, "error": err_text},
            )
        return payload

    if step_type == "m365_create_user":
        email = str(staff.get("email") or "").strip().lower()
        if not email:
            raise WorkflowStepError("Staff email is required for m365_create_user")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        nickname = email.split("@", 1)[0]
        password = secrets.token_urlsafe(18)
        payload: dict[str, Any] = {
            "accountEnabled": True,
            "displayName": " ".join(
                part
                for part in [staff.get("first_name"), staff.get("last_name")]
                if part
            ).strip()
            or email,
            "mailNickname": str(step.get("mail_nickname") or nickname).strip(),
            "userPrincipalName": str(step.get("user_principal_name") or email).strip(),
            "passwordProfile": {
                "forceChangePasswordNextSignIn": bool(
                    step.get("force_password_change", True)
                ),
                "password": password,
            },
        }
        mobile_phone_val = str(staff.get("mobile_phone") or "").strip()
        if mobile_phone_val:
            payload["mobilePhone"] = mobile_phone_val
        result = await m365_service._graph_post(
            access_token, "https://graph.microsoft.com/v1.0/users", payload
        )  # pyright: ignore[reportPrivateUsage]
        return {
            "m365_user_id": result.get("id"),
            "user_principal_name": payload["userPrincipalName"],
            "generated_password": password,
        }

    if step_type == "m365_add_group":
        group_id = str(
            _resolve_template_value(step.get("group_id"), vars_map=vars_map) or ""
        ).strip()
        m365_user_id = await _resolve_step_user_id()
        if not group_id or not m365_user_id:
            raise WorkflowStepError("m365_add_group requires group_id and user_id")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        await _add_user_to_group(
            access_token=access_token, group_id=group_id, m365_user_id=m365_user_id
        )
        return {"group_id": group_id, "m365_user_id": m365_user_id, "added": True}

    if step_type in {"m365_add_teams_group_member", "m365_remove_teams_group_member"}:
        group_ids = _normalize_group_ids(
            _resolve_template_value(step.get("group_ids"), vars_map=vars_map)
            or _resolve_template_value(step.get("group_ids_csv"), vars_map=vars_map)
            or _resolve_template_value(step.get("group_id"), vars_map=vars_map)
        )
        if not group_ids and step_type == "m365_add_teams_group_member":
            raise WorkflowStepError(f"{step_type} requires one or more group IDs")
        m365_user_id = await _resolve_step_user_id()
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        if step_type == "m365_remove_teams_group_member":
            return await _remove_user_from_groups(
                access_token=access_token,
                m365_user_id=m365_user_id,
                group_ids=group_ids,
            )
        changed_group_ids: list[str] = []
        for group_id in group_ids:
            await _add_user_to_group(
                access_token=access_token, group_id=group_id, m365_user_id=m365_user_id
            )
            changed_group_ids.append(group_id)
        return {
            "m365_user_id": m365_user_id,
            "group_ids": changed_group_ids,
            "operation": "add",
        }

    if step_type in {
        "m365_add_sharepoint_site_member",
        "m365_remove_sharepoint_site_member",
    }:
        site_ids = _normalize_group_ids(
            _resolve_template_value(step.get("site_ids"), vars_map=vars_map)
            or _resolve_template_value(step.get("site_ids_csv"), vars_map=vars_map)
            or _resolve_template_value(step.get("site_id"), vars_map=vars_map)
        )
        if not site_ids and step_type == "m365_add_sharepoint_site_member":
            raise WorkflowStepError(f"{step_type} requires one or more site IDs")
        m365_user_id = await _resolve_step_user_id()
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        site_role = (
            str(
                _resolve_template_value(step.get("site_role"), vars_map=vars_map)
                or "write"
            )
            .strip()
            .lower()
        )
        if site_role not in {"read", "write"}:
            raise WorkflowStepError("site_role must be either 'read' or 'write'")
        if step_type == "m365_remove_sharepoint_site_member":
            result = await _remove_user_from_sharepoint_sites(
                access_token=access_token,
                m365_user_id=m365_user_id,
                site_ids=site_ids,
            )
            result["site_role"] = site_role
            return result
        changed_site_ids: list[str] = []
        access_scopes: dict[str, str] = {}
        for site_id in site_ids:
            access_scopes[site_id] = await _grant_sharepoint_site_access(
                access_token=access_token,
                site_id=site_id,
                user={"id": m365_user_id},
                site_role=site_role,
            )
            changed_site_ids.append(site_id)
        return {
            "m365_user_id": m365_user_id,
            "site_ids": changed_site_ids,
            "operation": "add",
            "site_role": site_role,
            "access_scopes": access_scopes,
        }

    if step_type == "m365_rename_upn_display_name":
        user = await _resolve_staff_m365_user(company_id, staff)
        user_id = str(user["id"]).strip()
        encoded_user_id = quote(user_id, safe="")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        current_display_name = str(user.get("displayName") or "").strip()
        current_upn = str(
            user.get("userPrincipalName") or user.get("mail") or ""
        ).strip()
        upn_prefix_raw = _resolve_template_value(
            step.get("upn_prefix"), vars_map=vars_map
        )
        upn_prefix = str(upn_prefix_raw).strip() if upn_prefix_raw else ""
        upn_local, _, upn_domain = current_upn.partition("@")
        next_upn = current_upn
        if upn_prefix and upn_domain and upn_local:
            next_upn = f"{upn_prefix}.{upn_local}@{upn_domain}"
        display_name_raw = _resolve_template_value(
            step.get("display_name"), vars_map=vars_map
        )
        next_display_name = (
            str(display_name_raw).strip() if display_name_raw else ""
        ) or current_display_name
        patch_payload = {}
        if next_upn != current_upn:
            patch_payload["userPrincipalName"] = next_upn
        if next_display_name != current_display_name:
            patch_payload["displayName"] = next_display_name
        if patch_payload:
            await _graph_patch(
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}",
                patch_payload,
            )
        return {
            "m365_user_id": user_id,
            "renamed": True,
            "previous": {
                "displayName": current_display_name,
                "userPrincipalName": current_upn,
            },
            "updated": patch_payload,
        }

    if step_type == "m365_update_org_fields":
        user = await _resolve_staff_m365_user(company_id, staff)
        user_id = str(user["id"]).strip()
        encoded_user_id = quote(user_id, safe="")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        next_department_raw = _resolve_template_value(
            step.get("department"), vars_map=vars_map
        ) or step.get("department_value")
        next_company_raw = _resolve_template_value(
            step.get("company_name"), vars_map=vars_map
        ) or step.get("company_value")
        next_department = (
            str(next_department_raw).strip() if next_department_raw else ""
        )
        next_company = str(next_company_raw).strip() if next_company_raw else ""
        patch_payload = {}
        if next_department:
            patch_payload["department"] = next_department
        if next_company:
            patch_payload["companyName"] = next_company
        if patch_payload:
            await _graph_patch(
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}",
                patch_payload,
            )
        return {
            "m365_user_id": user_id,
            "updated": patch_payload,
        }

    if step_type == "m365_remove_distribution_groups":
        return await _remove_user_from_distribution_groups(
            company_id=company_id,
            staff=staff,
            step=step,
        )

    if step_type == "m365_hide_from_gal":
        user = await _resolve_staff_m365_user(company_id, staff)
        user_id = str(user["id"]).strip()
        encoded_user_id = quote(user_id, safe="")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        property_path = (
            str(step.get("property_path") or "showInAddressList").strip()
            or "showInAddressList"
        )
        hidden_value = _step_flag(step, "hidden", True)
        user_upn = str(user.get("userPrincipalName") or "").strip()
        if property_path == "showInAddressList" and user_upn:
            # Exchange owns this setting; changing it in Entra does not
            # reliably take a mailbox out of the address list.
            try:
                await m365_service.set_mailbox_hidden_from_address_lists(
                    company_id, user_upn, hidden=hidden_value, object_id=user_id
                )
                return {
                    "m365_user_id": user_id,
                    "hidden": hidden_value,
                    "updated_through": "exchange_online",
                }
            except M365Error as exc:
                if exc.http_status != 404:
                    raise
                # Without a mailbox only the directory entry can be hidden.
        patch_payload: dict[str, Any] = {}
        _set_nested_payload_value(
            patch_payload, path=property_path, value=not hidden_value
        )
        await _graph_patch(
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}",
            patch_payload,
        )
        return {
            "m365_user_id": user_id,
            "property_path": property_path,
            "hidden": hidden_value,
            "updated": patch_payload,
        }

    if step_type == "m365_identity_hygiene":
        user = await _resolve_staff_m365_user(company_id, staff)
        user_id = str(user["id"]).strip()
        encoded_user_id = quote(user_id, safe="")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        hygiene_updates = (
            step.get("hygiene_updates")
            if isinstance(step.get("hygiene_updates"), dict)
            else {
                "businessPhones": [],
            }
        )
        patch_payload = _resolve_template_value(hygiene_updates, vars_map=vars_map)
        if not isinstance(patch_payload, dict):
            raise WorkflowStepError(
                "m365_identity_hygiene requires hygiene_updates object"
            )
        # Graph API rejects empty strings for most string fields; convert them to None (null) to clear the field.
        patch_payload = {k: (None if v == "" else v) for k, v in patch_payload.items()}
        await _graph_patch(
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}",
            patch_payload,
        )
        revoked_sessions = False
        if bool(step.get("revoke_sign_in_sessions", True)):
            await m365_service.revoke_sign_in_sessions(access_token, user_id)
            revoked_sessions = True
        return {
            "m365_user_id": user_id,
            "updated": patch_payload,
            "revoke_sign_in_sessions": revoked_sessions,
        }

    if step_type == "create_ticket":
        linked_ticket_id = _coerce_positive_int(vars_map.get("offboarding.ticket_id"))
        linked_ticket = (
            await tickets_repo.get_ticket(linked_ticket_id) if linked_ticket_id else None
        )
        if linked_ticket and int(linked_ticket.get("company_id") or 0) == int(
            company_id
        ):
            # The request named the customer's existing ticket: report there
            # instead of opening a second one.
            return {
                "ticket_id": int(linked_ticket["id"]),
                "ticket_number": linked_ticket.get("ticket_number")
                or linked_ticket.get("id"),
                "reused_existing_ticket": True,
            }
        subject = str(
            _resolve_template_value(step.get("subject"), vars_map=vars_map)
            or "Staff onboarding workflow checkpoint"
        ).strip()
        description = str(
            _resolve_template_value(step.get("description"), vars_map=vars_map) or ""
        ).strip()
        requester_id, requester_staff_id = await _resolve_workflow_ticket_requester(
            company_id, staff
        )
        assigned_user_id = _coerce_positive_int(
            _resolve_template_value(step.get("assigned_user_id"), vars_map=vars_map)
        )
        status_value = await tickets_service.resolve_status_or_default(
            _resolve_template_value(step.get("status"), vars_map=vars_map)
        )
        ticket = await tickets_service.create_ticket(
            subject=subject,
            description=description or subject,
            requester_id=requester_id,
            requester_staff_id=requester_staff_id,
            company_id=company_id,
            assigned_user_id=assigned_user_id,
            priority=str(
                _resolve_template_value(step.get("priority"), vars_map=vars_map)
                or "normal"
            ),
            status=status_value,
            category=str(step.get("category") or "staff-onboarding"),
            module_slug=str(step.get("module_slug") or "m365"),
            external_reference=f"staff-workflow:{staff.get('id')}:{step_name or step.get('name')}",
            initial_reply_author_id=requester_id,
        )
        ticket_number = ticket.get("ticket_number") or ticket.get("id")
        return {"ticket_id": ticket.get("id"), "ticket_number": ticket_number}

    if step_type == "update_ticket":
        ticket = await _resolve_workflow_ticket(step, vars_map)
        update_fields: dict[str, Any] = {}
        if step.get("status") not in (None, ""):
            update_fields["status"] = await tickets_service.resolve_status_or_default(
                _resolve_template_value(step.get("status"), vars_map=vars_map)
            )
        if step.get("priority") not in (None, ""):
            update_fields["priority"] = str(
                _resolve_template_value(step.get("priority"), vars_map=vars_map) or ""
            ).strip()
        if not update_fields:
            raise WorkflowStepError("update_ticket requires status or priority")
        updated = await tickets_repo.update_ticket(int(ticket["id"]), **update_fields)
        await tickets_service.emit_ticket_updated_event(
            updated or int(ticket["id"]), actor_type="system"
        )
        await tickets_service.emit_ticket_closed_event(
            updated or int(ticket["id"]), before=ticket.get("status"), after=update_fields.get("status"),
            actor_type="system",
        )
        return {
            "ticket_id": int(ticket["id"]),
            "ticket_number": ticket.get("ticket_number") or ticket.get("id"),
            "updated": update_fields,
        }

    if step_type == "reply_ticket":
        ticket = await _resolve_workflow_ticket(step, vars_map)
        body_text = str(
            _resolve_template_value(step.get("body"), vars_map=vars_map) or ""
        ).strip()
        # Store HTML like a technician reply so line breaks survive in the
        # notification email that quotes ``ticket.latest_reply.body``.
        sanitized_body = sanitize_rich_text(body_text)
        if not sanitized_body.has_rich_content:
            raise WorkflowStepError("reply_ticket requires body")
        # Reply as the technician who approved the request, falling back to
        # the assigned technician, then to System.
        author_id = _coerce_positive_int(
            staff.get("approved_by_user_id")
        ) or _coerce_positive_int(ticket.get("assigned_user_id"))
        author = await user_repo.get_user_by_id(author_id) if author_id else None
        if author_id and not author:
            author_id = _coerce_positive_int(ticket.get("assigned_user_id"))
            author = await user_repo.get_user_by_id(author_id) if author_id else None
            if not author:
                author_id = None
        reply = await tickets_repo.create_reply(
            ticket_id=int(ticket["id"]),
            author_id=author_id,
            body=sanitized_body.html,
            is_internal=bool(step.get("is_internal") or step.get("internal_note")),
            author_display_name="System" if author_id is None else None,
            external_reference=(
                tickets_repo.WORKFLOW_TECHNICIAN_REPLY_REFERENCE_PREFIX
                + str(staff.get("id"))
                + ":"
                + secrets.token_hex(8)
            )
            if author_id
            else None,
        )
        actor_type = "technician" if author_id else "system"
        await tickets_service.emit_ticket_updated_event(
            ticket, actor_type=actor_type, actor=author, reply=reply
        )
        await tickets_service.emit_ticket_replied_event(
            ticket, actor_type=actor_type, actor=author, reply=reply
        )
        return {
            "ticket_id": int(ticket["id"]),
            "ticket_number": ticket.get("ticket_number") or ticket.get("id"),
            "reply_id": reply.get("id"),
            "is_internal": bool(reply.get("is_internal")),
        }

    if step_type == "conditional_pause":
        left = _resolve_template_value(step.get("if"), vars_map=vars_map)
        equals = _resolve_template_value(step.get("equals"), vars_map=vars_map)
        if left == equals:
            return {
                "pause": True,
                "reason": str(step.get("reason") or "condition matched"),
            }
        return {"pause": False}

    if step_type in {"send_welcome_email", "send_custom_email", "email_requestor"}:
        recipients = _normalize_email_recipients(
            _resolve_template_value(
                step.get("to") or step.get("recipients"), vars_map=vars_map
            )
        )
        if step_type == "send_welcome_email" and not recipients:
            recipients = _normalize_email_recipients(vars_map.get("staff_email"))
        if step_type == "email_requestor" and not recipients:
            recipients = _normalize_email_recipients(vars_map.get("requestor_email"))
        if not recipients:
            raise WorkflowStepError(f"{step_type} requires at least one recipient")

        subject = str(
            _resolve_template_value(step.get("subject"), vars_map=vars_map) or ""
        ).strip()
        if not subject:
            subject = (
                "Welcome to the team"
                if step_type == "send_welcome_email"
                else "Staff onboarding update"
            )

        html_body = str(
            _resolve_template_value(
                step.get("html_body") or step.get("body_html") or step.get("body"),
                vars_map=vars_map,
            )
            or ""
        ).strip()
        text_body = (
            str(
                _resolve_template_value(step.get("text_body"), vars_map=vars_map) or ""
            ).strip()
            or None
        )
        if not html_body and not text_body:
            raise WorkflowStepError(f"{step_type} requires html_body/body or text_body")
        if not html_body and text_body:
            html_body = text_body.replace("\n", "<br>")

        sent, provider_metadata = await email_service.send_email(
            subject=subject,
            recipients=recipients,
            html_body=html_body,
            text_body=text_body,
            sender=str(
                _resolve_template_value(step.get("from"), vars_map=vars_map) or ""
            ).strip()
            or None,
            reply_to=str(
                _resolve_template_value(step.get("reply_to"), vars_map=vars_map) or ""
            ).strip()
            or None,
        )
        if not sent:
            raise WorkflowStepError("Email delivery was skipped or failed")
        return {
            "email_sent": True,
            "email_type": step_type,
            "recipients": recipients,
            "subject": subject,
            "provider_metadata": provider_metadata or {},
        }

    if step_type == "build_variable":
        return _run_build_variable_step(step)

    if step_type == "generate_password":
        pw_length = max(8, min(int(step.get("length") or 16), 128))
        use_upper = bool(step.get("use_upper", True))
        use_digits = bool(step.get("use_digits", True))
        use_symbols = bool(step.get("use_symbols", True))
        generated = _generate_strong_password(
            length=pw_length,
            use_upper=use_upper,
            use_digits=use_digits,
            use_symbols=use_symbols,
        )
        var_name = (
            str(step.get("output_var") or "generated_password").strip()
            or "generated_password"
        )
        return {"generated_password": generated, var_name: generated}

    if step_type == "generate_kid_friendly_password":
        generated = await _generate_kid_friendly_password()
        var_name = (
            str(step.get("output_var") or "generated_password").strip()
            or "generated_password"
        )
        return {"generated_password": generated, var_name: generated}

    if step_type == "create_myportal_credential":
        from app.services import workflow_vault

        if execution_id is None or not step_name:
            raise WorkflowStepError("Create MyPortal credential requires workflow execution context")
        secret_value = str(step.get("secret_source") or "")
        if not secret_value:
            raise WorkflowStepError("Create MyPortal credential requires an approved prior-step secret")
        def _optional_id(field: str) -> int | None:
            raw = step.get(field)
            if raw in (None, ""):
                return None
            try:
                return int(raw)
            except (TypeError, ValueError) as exc:
                raise WorkflowStepError(f"{field} must be a numeric ID") from exc
        try:
            result = await workflow_vault.create_for_staff_workflow(
                company_id=company_id,
                staff_id=int(staff["id"]),
                execution_id=execution_id,
                step_identity=step_name,
                name=str(step.get("credential_name") or ""),
                username=str(step.get("username") or "").strip() or None,
                credential_class=str(step.get("credential_class") or "other").strip().lower(),
                plaintext=secret_value,
                owner=str(step.get("owner") or "").strip() or None,
                expires_on=step.get("expires_on"),
                review_on=step.get("review_on"),
                asset_id=_optional_id("asset_id"),
                ticket_id=_optional_id("ticket_id"),
            )
        except workflow_vault.WorkflowVaultError as exc:
            raise WorkflowStepError(str(exc)) from exc
        output_var = str(step.get("credential_output_var") or "credential_id").strip()
        return {
            "credential_id": result["credential_id"],
            "credential_version": result["credential_version"],
            output_var: result["credential_id"],
        }

    if step_type == "share_myportal_credential":
        from app.services import workflow_credential_shares

        if execution_id is None or not step_name:
            raise WorkflowStepError("Share MyPortal credential requires workflow execution context")
        try:
            result = await workflow_credential_shares.create_for_staff_workflow(
                company_id=company_id,
                workflow_staff_id=int(staff["id"]),
                execution_id=execution_id,
                step_identity=step_name,
                credential_id=step.get("credential_id"),
                selector_type=str(step.get("selector_type") or ""),
                staff_id=step.get("staff_id"),
                job_title=step.get("job_title"),
                recipient_email=step.get("recipient_email"),
                permissions=step.get("permissions"),
                reason=str(step.get("reason") or ""),
                expires_at=step.get("expires_at"),
                verification_code=step.get("verification_code"),
                grantor_user_id=staff.get("requested_by_user_id"),
            )
        except workflow_credential_shares.WorkflowCredentialShareError as exc:
            raise WorkflowStepError(str(exc)) from exc
        output_var = str(step.get("output_var") or "credential_share").strip()
        return {output_var: result, "grant_id": result["grant_id"], "url": result["url"]}

    if step_type == "create_user":
        # Resolve UPN/email: prefer the configured user_principal_name template (which
        # supports variables like ${vars.staff.first_name}.${vars.staff.last_name}@co.com),
        # then fall back to the staff member's stored email address.
        configured_upn = (
            str(
                _resolve_template_value(
                    step.get("user_principal_name"), vars_map=vars_map
                )
                or ""
            )
            .strip()
            .lower()
        )
        staff_email = str(staff.get("email") or "").strip().lower()
        email = configured_upn or staff_email
        if not email:
            raise WorkflowStepError(
                "User Principal Name is required for create_user. "
                "Configure the 'User Principal Name (email)' field on this step "
                "or ensure the staff member has an email address set."
            )
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        nickname = email.split("@", 1)[0]
        raw_password = str(
            _resolve_template_value(step.get("password"), vars_map=vars_map) or ""
        ).strip()
        if not raw_password:
            raw_password = secrets.token_urlsafe(18)
        display_name = str(
            _resolve_template_value(step.get("display_name"), vars_map=vars_map)
            or " ".join(
                p for p in [staff.get("first_name"), staff.get("last_name")] if p
            ).strip()
            or email
        ).strip()
        upn = email
        mail_nickname = str(
            _resolve_template_value(step.get("mail_nickname"), vars_map=vars_map)
            or nickname
        ).strip()
        user_payload: dict[str, Any] = {
            "accountEnabled": bool(step.get("account_enabled", True)),
            "displayName": display_name,
            "mailNickname": mail_nickname,
            "userPrincipalName": upn,
            "passwordProfile": {
                "forceChangePasswordNextSignIn": bool(
                    step.get("force_change_password_next_signin", True)
                ),
                "password": raw_password,
            },
        }
        given_name = str(
            _resolve_template_value(step.get("given_name"), vars_map=vars_map)
            or staff.get("first_name")
            or ""
        ).strip()
        if given_name:
            user_payload["givenName"] = given_name
        surname = str(
            _resolve_template_value(step.get("surname"), vars_map=vars_map)
            or staff.get("last_name")
            or ""
        ).strip()
        if surname:
            user_payload["surname"] = surname
        job_title = str(
            _resolve_template_value(step.get("job_title"), vars_map=vars_map)
            or staff.get("job_title")
            or ""
        ).strip()
        if job_title:
            user_payload["jobTitle"] = job_title
        department = str(
            _resolve_template_value(step.get("department"), vars_map=vars_map)
            or staff.get("department")
            or ""
        ).strip()
        if department:
            user_payload["department"] = department
        company_name_val = str(
            _resolve_template_value(step.get("company_name"), vars_map=vars_map) or ""
        ).strip()
        if company_name_val:
            user_payload["companyName"] = company_name_val
        office_location = str(
            _resolve_template_value(step.get("office_location"), vars_map=vars_map)
            or ""
        ).strip()
        if office_location:
            user_payload["officeLocation"] = office_location
        usage_location = str(
            _resolve_template_value(step.get("usage_location"), vars_map=vars_map) or ""
        ).strip()
        if usage_location:
            user_payload["usageLocation"] = usage_location
        mobile_phone = str(
            _resolve_template_value(step.get("mobile_phone"), vars_map=vars_map)
            or staff.get("mobile_phone")
            or ""
        ).strip()
        if mobile_phone:
            user_payload["mobilePhone"] = mobile_phone
        result = await m365_service._graph_post(
            access_token, "https://graph.microsoft.com/v1.0/users", user_payload
        )  # pyright: ignore[reportPrivateUsage]
        new_user_id = result.get("id")
        if new_user_id:
            vars_map["m365_user_id"] = str(new_user_id)
        outputs: dict[str, Any] = {
            "m365_user_id": new_user_id,
            "user_principal_name": upn,
            "generated_password": raw_password,
        }
        # A request submitted without an email gets its address from the UPN
        # generated here; expose it so later steps can use ${vars.staff.email}.
        if not vars_map.get("staff.email"):
            outputs["staff.email"] = upn
            outputs["staff_email"] = upn
            outputs["staff.email_local_part"] = upn.split("@", 1)[0]
            vars_map.update(
                {key: outputs[key] for key in ("staff.email", "staff_email", "staff.email_local_part")}
            )
        return outputs

    if step_type == "assign_licenses":
        m365_user_id = await _resolve_step_user_id()
        if not m365_user_id:
            raise WorkflowStepError(
                "assign_licenses requires a resolvable M365 user ID"
            )
        encoded_user_id = quote(m365_user_id, safe="")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        licenses_csv = str(
            _resolve_template_value(
                step.get("licenses_csv") or step.get("license_skus"), vars_map=vars_map
            )
            or ""
        ).strip()
        sku_part_numbers = [s.strip() for s in licenses_csv.split(",") if s.strip()]
        if not sku_part_numbers:
            raise WorkflowStepError(
                "assign_licenses requires licenses_csv with at least one SKU part number"
            )
        # Resolve subscribed SKU IDs from the tenant by matching part numbers.
        skus_response = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
            access_token,
            "https://graph.microsoft.com/v1.0/subscribedSkus?$select=skuId,skuPartNumber,consumedUnits,prepaidUnits",
        )
        sku_map = {
            str(entry.get("skuPartNumber") or "").upper(): entry
            for entry in (skus_response.get("value") or [])
            if entry.get("skuId")
        }
        user_payload = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}?$select=usageLocation,licenseAssignmentStates",
        )
        if not str(user_payload.get("usageLocation") or "").strip():
            raise WorkflowStepError(
                "assign_licenses: set the user's usageLocation before assigning a license"
            )
        assignment_states = user_payload.get("licenseAssignmentStates") or []
        direct_sku_ids = _assigned_sku_ids(assignment_states, through_groups=False)
        held_sku_ids = {
            *direct_sku_ids,
            *_assigned_sku_ids(assignment_states, through_groups=True),
        }
        wanted_sku_ids: list[str] = []
        already_held: list[str] = []
        add_licenses = []
        for part_number in sku_part_numbers:
            sku = sku_map.get(part_number.upper())
            if not sku:
                raise WorkflowStepError(
                    f"assign_licenses: SKU part number not found in tenant: {part_number}"
                )
            sku_id = str(sku["skuId"])
            if sku_id in wanted_sku_ids:
                continue
            wanted_sku_ids.append(sku_id)
            if sku_id in held_sku_ids:
                # Already theirs, so it neither needs a free seat nor adding.
                already_held.append(part_number)
                continue
            enabled = int((sku.get("prepaidUnits") or {}).get("enabled") or 0)
            consumed = int(sku.get("consumedUnits") or 0)
            if enabled <= consumed:
                raise LicenseExhaustionError(
                    f"assign_licenses: no available licenses for SKU: {part_number}"
                )
            add_licenses.append({"skuId": sku_id})
        remove_licenses: list[str] = []
        if _step_flag(step, "remove_existing_licenses", False):
            remove_licenses = [
                sku_id for sku_id in direct_sku_ids if sku_id not in wanted_sku_ids
            ]
        if add_licenses or remove_licenses:
            await m365_service._graph_post(  # pyright: ignore[reportPrivateUsage]
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/assignLicense",
                {"addLicenses": add_licenses, "removeLicenses": remove_licenses},
            )
        return {
            "m365_user_id": m365_user_id,
            "licenses_assigned": sku_part_numbers,
            "licenses_already_held": already_held,
            "licenses_removed": remove_licenses,
        }

    if step_type == "check_available_licenses":
        return await _run_check_available_licenses_step(
            company_id=company_id, step=step, vars_map=vars_map
        )

    if step_type == "add_to_groups":
        m365_user_id = await _resolve_step_user_id()
        if not m365_user_id:
            raise WorkflowStepError("add_to_groups requires a resolvable M365 user ID")
        group_ids = _normalize_group_ids(
            _resolve_template_value(
                step.get("group_ids_csv")
                or step.get("group_ids")
                or step.get("group_id"),
                vars_map=vars_map,
            )
        )
        if not group_ids:
            raise WorkflowStepError(
                "add_to_groups requires group_ids_csv with at least one group ID"
            )
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        # Validate every target before the first write, avoiding a partially
        # applied group set when a later group is immutable or role-assignable.
        for group_id in group_ids:
            group = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
                access_token,
                f"https://graph.microsoft.com/v1.0/groups/{quote(group_id, safe='')}?$select=id,groupTypes,isAssignableToRole",
            )
            if "DynamicMembership" in (group.get("groupTypes") or []):
                raise WorkflowStepError(
                    f"add_to_groups: {group_id} uses dynamic membership and cannot be changed manually"
                )
            if bool(group.get("isAssignableToRole")):
                raise WorkflowStepError(
                    f"add_to_groups: {group_id} is role-assignable; use a separately reviewed privileged workflow"
                )
        added_group_ids: list[str] = []
        for group_id in group_ids:
            await _add_user_to_group(
                access_token=access_token, group_id=group_id, m365_user_id=m365_user_id
            )
            added_group_ids.append(group_id)
        return {"m365_user_id": m365_user_id, "groups_added": added_group_ids}

    if step_type == "set_manager":
        m365_user_id = await _resolve_step_user_id()
        if not m365_user_id:
            raise WorkflowStepError("set_manager requires a resolvable M365 user ID")
        encoded_user_id = quote(m365_user_id, safe="")
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        manager_id = str(
            _resolve_template_value(step.get("manager_id"), vars_map=vars_map) or ""
        ).strip()
        if not manager_id:
            manager_email = (
                str(
                    _resolve_template_value(
                        step.get("manager_email"), vars_map=vars_map
                    )
                    or ""
                )
                .strip()
                .lower()
            )
            if not manager_email:
                raise WorkflowStepError(
                    "set_manager requires manager_id or manager_email"
                )
            encoded_manager_email = quote(manager_email, safe="")
            manager_lookup = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_manager_email}?$select=id",
            )
            manager_id = str(manager_lookup.get("id") or "").strip()
            if not manager_id:
                raise WorkflowStepError(
                    f"set_manager: unable to resolve manager from email {manager_email}"
                )
        encoded_manager_id = quote(manager_id, safe="")
        ref_url = (
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/manager/$ref"
        )
        ref_payload = {
            "@odata.id": f"https://graph.microsoft.com/v1.0/directoryObjects/{encoded_manager_id}"
        }
        headers = {"Authorization": f"Bearer {access_token}"}
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            ref_response = await client.put(ref_url, headers=headers, json=ref_payload)
        if ref_response.status_code not in (200, 204):
            raise WorkflowStepError(
                f"set_manager: Graph PUT manager/$ref failed ({ref_response.status_code})",
                request_payload={"url": ref_url},
            )
        return {
            "m365_user_id": m365_user_id,
            "manager_id": manager_id,
            "manager_set": True,
        }

    if step_type == "push_to_password_pusher":
        from app.services import (
            modules as modules_service,
        )  # local import to avoid circular dependency

        secret_text = str(
            _resolve_template_value(
                step.get("payload"),
                vars_map=vars_map,
            )
            or ""
        ).strip()
        if not secret_text:
            raise WorkflowStepError(
                "push_to_password_pusher requires a 'payload' field with the secret text to push"
            )
        action_payload: dict[str, Any] = {"payload": secret_text}
        for field in (
            "expire_after_days",
            "expire_after_views",
            "deletable_by_viewer",
            "retrieval_step",
            "note",
        ):
            val = _resolve_template_value(step.get(field), vars_map=vars_map)
            if val is not None:
                action_payload[field] = val
        result = await modules_service.trigger_module(
            "password-pusher", action_payload, background=False
        )
        if result.get("status") in ("failed", "error"):
            raise WorkflowStepError(
                f"Password Pusher push failed: {result.get('last_error') or result.get('status')}",
                request_payload={"secret_length": len(secret_text)},
            )
        push_url = str(result.get("push_url") or "")
        url_token = str(result.get("url_token") or "")
        var_name = str(step.get("output_var") or "push_url").strip() or "push_url"
        return {"push_url": push_url, "url_token": url_token, var_name: push_url}

    if step_type == "hudu_create_contact":
        from app.services import (
            hudu as hudu_service,
        )  # local import to avoid circular dependency
        from app.repositories import companies as company_repo_local

        company = await company_repo_local.get_company_by_id(company_id)
        if not company:
            raise WorkflowStepError(
                f"Company {company_id} not found for Hudu contact creation"
            )
        hudu_id = str(company.get("hudu_id") or "").strip()
        if not hudu_id:
            raise WorkflowStepError(
                f"Company {company_id} does not have a Hudu ID configured. "
                "Set the Hudu company ID on the company record before using this step."
            )

        first_name = str(
            _resolve_template_value(step.get("first_name"), vars_map=vars_map)
            or staff.get("first_name")
            or ""
        ).strip()
        last_name = str(
            _resolve_template_value(step.get("last_name"), vars_map=vars_map)
            or staff.get("last_name")
            or ""
        ).strip()
        if not first_name and not last_name:
            raise WorkflowStepError(
                "hudu_create_contact requires a first_name or last_name"
            )

        email = (
            str(
                _resolve_template_value(step.get("email"), vars_map=vars_map)
                or staff.get("email")
                or ""
            ).strip()
            or None
        )
        job_title = (
            str(
                _resolve_template_value(step.get("job_title"), vars_map=vars_map)
                or staff.get("job_title")
                or ""
            ).strip()
            or None
        )
        phone = (
            str(
                _resolve_template_value(step.get("phone"), vars_map=vars_map)
                or staff.get("phone")
                or ""
            ).strip()
            or None
        )
        notes = (
            str(
                _resolve_template_value(step.get("notes"), vars_map=vars_map) or ""
            ).strip()
            or None
        )

        try:
            person = await hudu_service.create_person(
                company_id=hudu_id,
                first_name=first_name,
                last_name=last_name,
                email=email,
                job_title=job_title,
                phone=phone,
                notes=notes,
            )
        except hudu_service.HuduConfigurationError as exc:
            raise WorkflowStepError(f"Hudu is not configured: {exc}") from exc
        except Exception as exc:
            raise WorkflowStepError(f"Failed to create Hudu contact: {exc}") from exc

        person_id = str(person.get("id") or "")
        return {
            "hudu_person_id": person_id,
            "hudu_person_name": f"{first_name} {last_name}".strip(),
        }

    if step_type == "hudu_push_password":
        from app.services import (
            hudu as hudu_service,
        )  # local import to avoid circular dependency
        from app.repositories import companies as company_repo_local

        company = await company_repo_local.get_company_by_id(company_id)
        if not company:
            raise WorkflowStepError(
                f"Company {company_id} not found for Hudu password push"
            )
        hudu_id = str(company.get("hudu_id") or "").strip()
        if not hudu_id:
            raise WorkflowStepError(
                f"Company {company_id} does not have a Hudu ID configured. "
                "Set the Hudu company ID on the company record before using this step."
            )

        name = str(
            _resolve_template_value(step.get("name"), vars_map=vars_map) or ""
        ).strip()
        if not name:
            full_name = " ".join(
                p for p in [staff.get("first_name"), staff.get("last_name")] if p
            ).strip()
            name = (
                f"{full_name} - Account Password" if full_name else "Account Password"
            )

        password_value = str(
            _resolve_template_value(step.get("password"), vars_map=vars_map) or ""
        ).strip()
        if not password_value:
            raise WorkflowStepError(
                "hudu_push_password requires a 'password' field (use a variable from a previous generate_password step)"
            )

        username = (
            str(
                _resolve_template_value(step.get("username"), vars_map=vars_map)
                or staff.get("email")
                or ""
            ).strip()
            or None
        )
        url_val = (
            str(
                _resolve_template_value(step.get("url"), vars_map=vars_map) or ""
            ).strip()
            or None
        )
        description = (
            str(
                _resolve_template_value(step.get("description"), vars_map=vars_map)
                or ""
            ).strip()
            or None
        )

        try:
            asset_pw = await hudu_service.create_asset_password(
                company_id=hudu_id,
                name=name,
                password=password_value,
                username=username,
                url=url_val,
                description=description,
            )
        except hudu_service.HuduConfigurationError as exc:
            raise WorkflowStepError(f"Hudu is not configured: {exc}") from exc
        except Exception as exc:
            raise WorkflowStepError(f"Failed to push password to Hudu: {exc}") from exc

        asset_pw_id = str(asset_pw.get("id") or "")
        return {
            "hudu_asset_password_id": asset_pw_id,
            "hudu_password_name": name,
        }

    if step_type == "delete_staff_record":
        staff_id = int(staff.get("id") or 0)
        if not staff_id:
            raise WorkflowStepError(
                "delete_staff_record: staff ID is not available in workflow context"
            )
        # The record is deleted once the workflow has finished: the workflow's own
        # history, and every step still to come, depend on it.
        return {
            _DELETE_STAFF_VARIABLE: True,
            "staff_id": staff_id,
        }

    if step_type == "disable_myportal_account":
        email = (staff.get("email") or "").strip().lower()
        if not email:
            raise WorkflowStepError(
                "disable_myportal_account: staff email is not available in workflow context"
            )
        portal_user = await user_repo.get_user_by_email(email)
        if not portal_user:
            return {
                "disabled": False,
                "reason": "no_portal_account",
                "email": email,
            }
        user_id = portal_user.get("id")
        if not user_id:
            raise WorkflowStepError(
                "disable_myportal_account: portal user record is missing an ID"
            )
        user_id = int(user_id)
        await user_repo.update_user(user_id, is_active=0)
        return {
            "disabled": True,
            "user_id": user_id,
            "email": email,
        }

    raise WorkflowStepError(f"Unsupported workflow step type: {step_type}")


def _normalize_email_recipients(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    if isinstance(raw, list):
        normalized: list[str] = []
        for item in raw:
            value = str(item or "").strip()
            if value:
                normalized.append(value)
        return normalized
    return []


async def _run_provisioning_step(
    *, company_id: int, staff: dict[str, Any]
) -> dict[str, Any]:
    email = (staff.get("email") or "").strip().lower()
    if not email:
        raise WorkflowStepError("Staff email is required for M365 provisioning")

    # M365 operation: verify Graph connectivity and user visibility.
    users = await m365_service.get_all_users(company_id)
    matched = next(
        (
            user
            for user in users
            if str(user.get("mail") or user.get("userPrincipalName") or "")
            .strip()
            .lower()
            == email
        ),
        None,
    )
    return {
        "matched_user": bool(matched),
        "matched_user_id": matched.get("id") if matched else None,
        "users_scanned": len(users),
    }


async def _run_licensing_step(
    *,
    company_id: int,
    staff: dict[str, Any],
    policy_config: dict[str, Any],
) -> dict[str, Any]:
    # M365 operation: refresh current license allocation snapshot.
    await m365_service.sync_company_licenses(company_id)

    required_sku = str(policy_config.get("required_license_sku") or "").strip()
    target_license_id = policy_config.get("assign_license_id")

    if required_sku:
        license_record = await license_repo.get_license_by_company_and_sku(
            company_id, required_sku
        )
        if not license_record:
            raise WorkflowStepError(f"Required license SKU not found: {required_sku}")
        target_license_id = license_record.get("id")
        allocated = int(license_record.get("allocated") or 0)
        capacity = int(license_record.get("count") or 0)
        if allocated >= capacity:
            raise LicenseExhaustionError(
                f"License exhaustion for SKU {required_sku}: allocated={allocated}, capacity={capacity}"
            )

    if target_license_id is None:
        return {"assigned": False, "reason": "No license assignment policy configured"}

    await license_repo.link_staff_to_license(int(staff["id"]), int(target_license_id))
    return {"assigned": True, "license_id": int(target_license_id)}


CHECK_LICENSES_WHEN_UNAVAILABLE = ("pause", "continue", "fail")
_LICENSE_REFRESH_MIN_INTERVAL = timedelta(minutes=5)
_license_refreshed_at: dict[int, datetime] = {}


def _split_license_names(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple, set)):
        values = [str(item) for item in raw]
    else:
        values = str(raw or "").split(",")
    names: list[str] = []
    seen: set[str] = set()
    for value in values:
        name = value.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


async def _refresh_m365_license_counts(company_id: int) -> str | None:
    """Refresh M365 seat counts, at most every few minutes per company.

    A paused workflow is retried every minute, so the refresh is throttled to
    avoid a Graph call each time. Returns an error message when the refresh
    fails; the check then uses the counts MyPortal already holds.
    """

    now = _utc_now_naive()
    last = _license_refreshed_at.get(company_id)
    if last is not None and now - last < _LICENSE_REFRESH_MIN_INTERVAL:
        return None
    _license_refreshed_at[company_id] = now
    try:
        await m365_service.sync_company_licenses(company_id)
    except Exception as exc:  # noqa: BLE001
        log_warning(
            "Check available licenses could not refresh Microsoft 365 license counts",
            company_id=company_id,
            error=str(exc),
        )
        return str(exc) or exc.__class__.__name__
    return None


def _match_company_license(
    licenses: list[dict[str, Any]], wanted: str
) -> dict[str, Any] | None:
    key = wanted.strip().lower()
    for field in ("platform", "display_name", "name"):
        for record in licenses:
            if str(record.get(field) or "").strip().lower() == key:
                return record
    return None


async def _run_check_available_licenses_step(
    *,
    company_id: int,
    step: dict[str, Any],
    vars_map: dict[str, Any],
) -> dict[str, Any]:
    wanted = _split_license_names(
        _resolve_template_value(
            step.get("licenses_csv") or step.get("license_skus"), vars_map=vars_map
        )
    )
    if not wanted:
        raise WorkflowStepError(
            "check_available_licenses requires at least one license to check"
        )
    match_mode = str(step.get("match") or "all").strip().lower()
    if match_mode not in {"all", "any"}:
        match_mode = "all"
    when_unavailable = str(step.get("when_unavailable") or "pause").strip().lower()
    if when_unavailable not in CHECK_LICENSES_WHEN_UNAVAILABLE:
        when_unavailable = "pause"
    try:
        seats_needed = max(1, int(step.get("seats_required") or 1))
    except (TypeError, ValueError):
        seats_needed = 1

    refresh_error: str | None = None
    if _step_flag(step, "refresh_m365", True):
        refresh_error = await _refresh_m365_license_counts(company_id)

    company_licenses = await license_repo.list_company_licenses(company_id)
    availability: list[dict[str, Any]] = []
    available_names: list[str] = []
    unavailable_names: list[str] = []
    for name in wanted:
        record = _match_company_license(company_licenses, name)
        if record is None:
            availability.append(
                {"license": name, "found": False, "available": 0, "has_capacity": False}
            )
            unavailable_names.append(name)
            continue
        capacity = int(record.get("count") or 0)
        allocated = int(record.get("allocated") or 0)
        free = max(0, capacity - allocated)
        has_capacity = free >= seats_needed
        availability.append(
            {
                "license": name,
                "found": True,
                "license_id": int(record["id"]) if record.get("id") is not None else None,
                "display_name": record.get("display_name") or record.get("name"),
                "capacity": capacity,
                "allocated": allocated,
                "available": free,
                "has_capacity": has_capacity,
            }
        )
        (available_names if has_capacity else unavailable_names).append(name)

    if match_mode == "any":
        licenses_available = bool(available_names)
    else:
        licenses_available = not unavailable_names

    outputs: dict[str, Any] = {
        "licenses_available": licenses_available,
        "available_licenses": available_names,
        "unavailable_licenses": unavailable_names,
        "license_availability": availability,
    }
    if refresh_error:
        outputs["license_refresh_error"] = refresh_error
    if licenses_available or when_unavailable == "continue":
        return outputs

    details = []
    for item in availability:
        if not item["found"]:
            details.append(f"{item['license']} (not found for this company)")
        else:
            details.append(
                f"{item['license']} ({item['available']} of {item['capacity']} free)"
            )
    requirement = "any of" if match_mode == "any" else "all of"
    message = (
        f"No license available to assign: needs {requirement} "
        f"{', '.join(wanted)} with {seats_needed} free seat"
        f"{'s' if seats_needed != 1 else ''}; found {'; '.join(details)}"
    )
    request_payload = {
        "licenses": wanted,
        "match": match_mode,
        "seats_required": seats_needed,
        "license_availability": availability,
    }
    if when_unavailable == "pause":
        raise LicenseExhaustionError(
            message,
            request_payload=request_payload,
            create_ticket=_step_flag(step, "create_ticket_when_paused", False),
        )
    raise WorkflowStepError(message, request_payload=request_payload)


async def _graph_patch(
    access_token: str, url: str, payload: dict[str, Any]
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}"}
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.patch(url, headers=headers, json=payload)
    if response.status_code not in (200, 204):
        log_error(
            "Microsoft Graph PATCH failed",
            url=url,
            status=response.status_code,
            body=response.text,
        )
        raise WorkflowStepError(
            f"Microsoft Graph PATCH failed ({response.status_code})",
            request_payload={"url": url, "payload": payload},
            http_status=response.status_code,
        )
    if response.status_code == 204:
        return {}
    return response.json()


def _assigned_sku_ids(states: Iterable[Any], *, through_groups: bool) -> list[str]:
    """SKU IDs a user holds directly, or through group-based licensing."""
    sku_ids: list[str] = []
    for state in states:
        if not isinstance(state, Mapping) or not state.get("skuId"):
            continue
        if bool(state.get("assignedByGroup")) != through_groups:
            continue
        sku_id = str(state["skuId"])
        if sku_id not in sku_ids:
            sku_ids.append(sku_id)
    return sku_ids


async def _add_user_to_group(
    *, access_token: str, group_id: str, m365_user_id: str
) -> None:
    """Add a user to a group; one they already belong to counts as done."""
    try:
        await m365_service._graph_post(  # pyright: ignore[reportPrivateUsage]
            access_token,
            f"https://graph.microsoft.com/v1.0/groups/{quote(group_id, safe='')}/members/$ref",
            {
                "@odata.id": "https://graph.microsoft.com/v1.0/directoryObjects/"
                + quote(m365_user_id, safe="")
            },
        )
    except M365Error as exc:
        if exc.http_status == 400 and "already exist" in str(exc).lower():
            log_info("Microsoft 365 user is already in the group", group_id=group_id)
            return
        raise


async def _grant_sharepoint_site_access(
    *, access_token: str, site_id: str, user: Mapping[str, Any], site_role: str
) -> str:
    """Give a user access to a site and return the scope that was granted.

    Microsoft documents site permissions for applications only, and refuses
    them for people in many tenants. The site's document library accepts
    people, so access is granted there when the site itself refuses."""
    encoded_site_id = quote(site_id, safe="")
    site_url = f"https://graph.microsoft.com/v1.0/sites/{encoded_site_id}"
    try:
        await m365_service._graph_post(  # pyright: ignore[reportPrivateUsage]
            access_token,
            f"{site_url}/permissions",
            {
                "roles": [site_role],
                "grantedToIdentitiesV2": [{"user": {"id": str(user["id"])}}],
            },
        )
        return "site"
    except M365Error as exc:
        if exc.http_status not in {400, 403, 405, 501}:
            raise
        log_info(
            "SharePoint refused site access for a person; sharing its library instead",
            site_id=site_id,
            http_status=exc.http_status,
        )
    await m365_service._graph_post(  # pyright: ignore[reportPrivateUsage]
        access_token,
        f"{site_url}/drive/root/invite",
        {
            "recipients": [{"objectId": str(user["id"])}],
            "roles": [site_role],
            "requireSignIn": True,
            "sendInvitation": False,
        },
    )
    return "library"


async def _resolve_staff_m365_user(
    company_id: int,
    staff: dict[str, Any],
    *,
    access_token: str | None = None,
) -> dict[str, Any]:
    email = str(staff.get("email") or "").strip().lower()
    if not email:
        raise WorkflowStepError("Staff email is required for offboarding")
    # When an access_token is provided use it directly so that the same tenant
    # context is shared between this lookup and subsequent write operations
    # (PATCH/POST/DELETE).  Acquiring a separate token internally could yield a
    # token for a different effective tenant when CSP credentials are involved,
    # causing the user IDs returned here to be unresolvable by the write token.
    if access_token is not None:
        users = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
            access_token,
            "https://graph.microsoft.com/v1.0/users?$select=id,mail,userPrincipalName",
        )
    else:
        # Use force_client_credentials=True so the token used for user lookup is
        # consistent with the token used for subsequent write operations (PATCH,
        # POST, DELETE).  Without this, a stale cached/delegated token for a
        # different tenant could return user GUIDs that are unknown to the
        # client-credentials token, causing 404 errors on PATCH.
        users = await m365_service.get_all_users(
            company_id, force_client_credentials=True
        )
    matched = next(
        (
            user
            for key in ("userPrincipalName", "mail")
            for user in users
            if str(user.get(key) or "").strip().lower() == email
        ),
        None,
    )
    if not matched or not matched.get("id"):
        raise WorkflowStepError(f"Unable to locate M365 user for {email}")
    return matched


async def _graph_post_for_location(
    access_token: str, url: str, payload: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    headers = {"Authorization": f"Bearer {access_token}"}
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.post(url, headers=headers, json=payload)
    if response.status_code not in (200, 201, 202, 204):
        log_error(
            "Microsoft Graph POST failed",
            url=url,
            status=response.status_code,
            body=response.text,
        )
        raise WorkflowStepError(
            f"Microsoft Graph POST failed ({response.status_code})",
            request_payload={"url": url, "payload": payload},
            http_status=response.status_code,
        )
    body = {} if response.status_code == 204 or not response.text else response.json()
    return body, response.headers.get("Location")


async def _wait_for_graph_copy(
    access_token: str,
    monitor_url: str,
    *,
    timeout_seconds: int,
    company_id: int | None = None,
) -> dict[str, Any]:
    _validate_copy_monitor_url(monitor_url)
    deadline = datetime.now(timezone.utc) + timedelta(seconds=max(1, timeout_seconds))
    headers = {"Authorization": f"Bearer {access_token}"}
    last_payload: dict[str, Any] = {}
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        while datetime.now(timezone.utc) < deadline:
            response = await client.get(monitor_url, headers=headers)
            if response.status_code == 401 and company_id is not None:
                access_token = await m365_service.acquire_access_token(
                    company_id, force_client_credentials=True
                )
                headers = {"Authorization": f"Bearer {access_token}"}
                response = await client.get(monitor_url, headers=headers)
            if response.status_code in {429, 503}:
                retry_after = min(
                    60,
                    max(1, int(response.headers.get("Retry-After", "5") or 5)),
                )
                await asyncio.sleep(retry_after)
                continue
            if response.status_code >= 400:
                raise WorkflowStepError(
                    f"OneDrive export copy monitor failed ({response.status_code})",
                    request_payload={"monitor_url": monitor_url},
                    http_status=response.status_code,
                )
            last_payload = response.json() if response.text else {}
            status_text = str(last_payload.get("status") or "").strip().lower()
            if status_text in {"completed", "complete", "succeeded"}:
                return last_payload
            if status_text in {"failed", "deleted", "cancelled", "canceled"}:
                raise WorkflowStepError(
                    f"OneDrive export copy failed: {status_text or 'unknown'}",
                    request_payload={
                        "monitor_url": monitor_url,
                        "monitor_payload": last_payload,
                    },
                )
            await asyncio.sleep(5)
    raise WorkflowStepError(
        "OneDrive export copy did not complete before timeout",
        request_payload={"monitor_url": monitor_url, "last_payload": last_payload},
    )


def _validate_copy_monitor_url(monitor_url: str) -> None:
    """Reject operation URLs which could exfiltrate the Graph bearer token."""

    parsed = urlparse(str(monitor_url or ""))
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or not (
        hostname == "graph.microsoft.com" or hostname.endswith(".sharepoint.com")
    ):
        raise WorkflowStepError(
            "OneDrive copy returned an untrusted or invalid monitor URL",
            request_payload={"monitor_url": monitor_url},
        )


def _onedrive_export_permission_message(exc: M365Error | WorkflowStepError) -> str:
    """Return an actionable message for Graph-denied OneDrive export writes."""

    graph_code = getattr(exc, "graph_error_code", None)
    suffix = f" Graph error code: {graph_code}." if graph_code else ""
    return (
        "Microsoft Graph denied access while creating the OneDrive export folder in the "
        "selected SharePoint document library. Confirm the company's M365 enterprise app "
        "has admin-consented application permissions to write SharePoint/OneDrive content "
        "(Sites.ReadWrite.All or Files.ReadWrite.All), and if the tenant uses Sites.Selected, "
        "grant the app write access to the selected export SharePoint site before retrying."
        f"{suffix}"
    )


def _raise_onedrive_export_graph_error(
    exc: M365Error | WorkflowStepError, *, operation: str
) -> None:
    """Preserve Graph status codes and add context for OneDrive export failures."""

    http_status = getattr(exc, "http_status", None)
    if http_status == 403:
        raise WorkflowStepError(
            _onedrive_export_permission_message(exc),
            request_payload={"operation": operation},
            http_status=403,
            create_ticket_on_failure=True,
        ) from exc
    raise exc


async def export_onedrive_for_staff(
    *,
    company_id: int,
    staff: dict[str, Any],
    destination_drive_id: str,
    destination_parent_item_id: str = "root",
    mark_source_read_only: bool = True,
    wait_for_completion: bool = True,
    copy_timeout_seconds: int = 3600,
    folder_conflict_behavior: str = "fail",
) -> dict[str, Any]:
    """Export a staff member's OneDrive using explicit destination settings."""

    return await _run_export_onedrive_step(
        company_id=company_id,
        staff=staff,
        step_config={
            "destination_drive_id": destination_drive_id,
            "destination_parent_item_id": destination_parent_item_id,
            "mark_source_read_only": mark_source_read_only,
            "wait_for_completion": wait_for_completion,
            "copy_timeout_seconds": copy_timeout_seconds,
            "folder_conflict_behavior": folder_conflict_behavior,
        },
        vars_map={},
    )


async def _run_export_onedrive_step(
    *,
    company_id: int,
    staff: dict[str, Any],
    step_config: dict[str, Any] | None = None,
    vars_map: dict[str, Any] | None = None,
    execution_id: int | None = None,
    step_name: str = "m365_export_onedrive",
) -> dict[str, Any]:
    """Copy a OneDrive root and return only verifiable protection/export claims.

    Progress records are deliberately written independently of the step's success log so a
    retry can reuse the destination folder and outstanding Graph operation URLs.
    """

    _vars = vars_map or {}
    _step = step_config or {}
    persisted = _vars.get("onedrive_export_state")
    state: dict[str, Any] = dict(persisted) if isinstance(persisted, dict) else {}

    async def persist() -> None:
        if execution_id is not None:
            await workflow_repo.append_step_log(
                execution_id=execution_id,
                step_name=f"{step_name}:export_state",
                status="progress",
                attempt=1,
                response_payload={"onedrive_export_state": state},
            )

    destination_drive_id = str(
        _resolve_template_value(_step.get("destination_drive_id"), vars_map=_vars) or ""
    ).strip()
    if not destination_drive_id:
        company = await company_repo.get_company_by_id(company_id)
        destination_drive_id = str(
            (company or {}).get("onedrive_export_drive_id") or ""
        ).strip()
    destination_parent_item_id = (
        str(
            _resolve_template_value(
                _step.get("destination_parent_item_id"), vars_map=_vars
            )
            or "root"
        ).strip()
        or "root"
    )
    if not destination_drive_id:
        raise WorkflowStepError(
            "Export OneDrive requires a destination_drive_id or a company OneDrive export site setting"
        )

    conflict_behavior = (
        str(_step.get("folder_conflict_behavior") or "fail").strip().lower()
    )
    if conflict_behavior not in {"fail", "rename"}:
        raise WorkflowStepError(
            "folder_conflict_behavior must be fail or rename; replace is unsafe for resumable exports"
        )

    access_token = await m365_service.acquire_access_token(
        company_id, force_client_credentials=True
    )
    user = await _resolve_staff_m365_user(company_id, staff, access_token=access_token)
    user_id = str(user["id"]).strip()
    user_upn = str(user.get("userPrincipalName") or staff.get("email") or "").strip()
    if not user_upn:
        raise WorkflowStepError("Unable to resolve user UPN for OneDrive export")
    encoded_user_id = quote(user_id, safe="")
    safe_folder_name = user_upn.replace("/", "_").replace("\\", "_")
    encoded_drive = quote(destination_drive_id, safe="")
    if state and (
        str(state.get("destination_drive_id") or destination_drive_id)
        != destination_drive_id
        or str(state.get("m365_user_id") or user_id) != user_id
    ):
        raise WorkflowStepError(
            "Persisted OneDrive export state belongs to a different source or destination"
        )

    # These reads validate both resources and the app's effective source/destination access.
    source_root = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
        access_token,
        f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/drive/root?$select=id,name,webUrl",
    )
    source_root_id = str(source_root.get("id") or "root").strip() or "root"
    destination_drive = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
        access_token,
        f"https://graph.microsoft.com/v1.0/drives/{encoded_drive}?$select=id,driveType,webUrl,sharePointIds",
    )
    if (
        str(destination_drive.get("driveType") or "documentLibrary")
        != "documentLibrary"
    ):
        raise WorkflowStepError(
            "OneDrive export destination must be a SharePoint document library"
        )
    if destination_parent_item_id.lower() != "root":
        await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
            access_token,
            f"https://graph.microsoft.com/v1.0/drives/{encoded_drive}/items/{quote(destination_parent_item_id, safe='')}?$select=id,folder",
        )

    destination_folder_id = str(state.get("destination_folder_id") or "").strip()
    destination_folder: dict[str, Any]
    if destination_folder_id:
        destination_folder = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
            access_token,
            f"https://graph.microsoft.com/v1.0/drives/{encoded_drive}/items/{quote(destination_folder_id, safe='')}?$select=id,name,webUrl,folder",
        )
        if str(destination_folder.get("name") or "") != safe_folder_name:
            raise WorkflowStepError(
                "Persisted OneDrive export destination no longer matches this user"
            )
    else:
        children_url = (
            f"https://graph.microsoft.com/v1.0/drives/{encoded_drive}/root/children"
            if destination_parent_item_id.lower() == "root"
            else f"https://graph.microsoft.com/v1.0/drives/{encoded_drive}/items/{quote(destination_parent_item_id, safe='')}/children"
        )
        try:
            destination_folder = await m365_service._graph_post(  # pyright: ignore[reportPrivateUsage]
                access_token,
                children_url,
                {
                    "name": safe_folder_name,
                    "folder": {},
                    "@microsoft.graph.conflictBehavior": conflict_behavior,
                },
            )
        except M365Error as exc:
            _raise_onedrive_export_graph_error(
                exc, operation="create_destination_folder"
            )
        destination_folder_id = str(destination_folder.get("id") or "").strip()
        if not destination_folder_id:
            raise WorkflowStepError(
                "Graph did not return an ID for the OneDrive export destination folder"
            )
        state.update(
            {
                "destination_drive_id": destination_drive_id,
                "destination_folder_id": destination_folder_id,
                "m365_user_id": user_id,
            }
        )
        await persist()

    source_children = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
        access_token,
        f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/drive/items/{quote(source_root_id, safe='')}/children",
    )
    operations = state.setdefault("operations", {})
    copied_items: list[dict[str, str]] = []
    for child in source_children:
        child_id, child_name = (
            str(child.get("id") or "").strip(),
            str(child.get("name") or "").strip(),
        )
        if not child_id:
            continue
        copied_items.append({"id": child_id, "name": child_name})
        operation = operations.get(child_id)
        if isinstance(operation, dict) and operation.get("monitor_url"):
            continue
        try:
            _, monitor_url = await _graph_post_for_location(
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/drive/items/{quote(child_id, safe='')}/copy",
                {
                    "parentReference": {
                        "driveId": destination_drive_id,
                        "id": destination_folder_id,
                    },
                    "name": child_name,
                },
            )
        except WorkflowStepError as exc:
            _raise_onedrive_export_graph_error(exc, operation="copy_source_item")
        if not monitor_url:
            operations[child_id] = {"name": child_name, "status": "missing_monitor_url"}
            await persist()
            raise WorkflowStepError(
                f"OneDrive copy for {child_name or child_id} was accepted without a monitor URL",
                request_payload={"source_item_id": child_id},
            )
        _validate_copy_monitor_url(monitor_url)
        operations[child_id] = {
            "name": child_name,
            "monitor_url": monitor_url,
            "status": "in_progress",
        }
        await persist()

    wait = bool(_step.get("wait_for_completion", True))
    if wait:
        timeout_seconds = int(_step.get("copy_timeout_seconds") or 3600)
        for child_id, operation in operations.items():
            if operation.get("status") == "completed":
                continue
            payload = await _wait_for_graph_copy(
                access_token,
                str(operation["monitor_url"]),
                timeout_seconds=timeout_seconds,
                company_id=company_id,
            )
            operation.update({"status": "completed", "monitor_payload": payload})
            await persist()

    destination_items = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
        access_token,
        f"https://graph.microsoft.com/v1.0/drives/{encoded_drive}/items/{quote(destination_folder_id, safe='')}/children?$select=id,name",
    )
    destination_names = {str(item.get("name") or "") for item in destination_items}
    missing_names = sorted(
        item["name"] for item in copied_items if item["name"] not in destination_names
    )
    operations_complete = all(
        op.get("status") == "completed" for op in operations.values()
    )
    inventory_verified = not missing_names and (not copied_items or operations_complete)
    copy_status = "completed" if inventory_verified else "in_progress"

    protection_operation = (
        str(_step.get("source_protection_operation") or "none").strip().lower()
    )
    protection_applied = False
    protection_status = "not_requested"
    if protection_operation == "disable_account":
        await _graph_patch(
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}",
            {"accountEnabled": False},
        )
        protection_applied, protection_status = True, "applied"
    elif protection_operation != "none":
        protection_status = "unsupported"
    # A read sharing invitation is intentionally never used as evidence that an owner lost write access.
    if bool(_step.get("require_source_protection")) and not protection_applied:
        raise WorkflowStepError(
            "Configured source protection was not applied; destructive steps remain blocked",
            request_payload={"source_protection_operation": protection_operation},
        )
    if wait and not inventory_verified:
        raise WorkflowStepError(
            "OneDrive export inventory verification is incomplete",
            request_payload={"missing_destination_items": missing_names},
        )

    result = {
        "company_id": int(company_id),
        "staff_id": int(staff["id"]),
        "m365_user_id": user_id,
        "user_principal_name": user_upn,
        "destination_drive_id": destination_drive_id,
        "destination_parent_item_id": destination_parent_item_id,
        "destination_folder_id": destination_folder_id,
        "destination_folder_name": safe_folder_name,
        "destination_folder_web_url": destination_folder.get("webUrl"),
        "copy_monitor_urls": [
            str(op.get("monitor_url"))
            for op in operations.values()
            if op.get("monitor_url")
        ],
        "copy_operations": list(operations.values()),
        "copy_status": copy_status,
        "source_items_submitted": len(copied_items),
        "source_items": copied_items,
        "missing_destination_items": missing_names,
        "inventory_verified": inventory_verified,
        "source_protection_operation": protection_operation,
        "source_protection_status": protection_status,
        "source_protection_applied": protection_applied,
        "source_marked_read_only": False,
        "export_verified": inventory_verified,
        "onedrive_export_state": state,
    }
    return result


_SHARED_MAILBOX_CONVERSION_PENDING = "shared_mailbox_conversion_pending"


async def _run_offboarding_step(
    *,
    company_id: int,
    staff: dict[str, Any],
    policy_config: dict[str, Any],
    step_config: dict[str, Any] | None = None,
    vars_map: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _vars = vars_map if vars_map is not None else {}
    _step = step_config or {}

    disable_sign_in = bool(
        _step.get(
            "disable_sign_in", policy_config.get("offboarding_disable_sign_in", True)
        )
    )
    convert_to_shared_mailbox = bool(
        _step.get(
            "convert_to_shared_mailbox",
            policy_config.get("offboarding_convert_to_shared_mailbox", False),
        )
    )
    remove_licenses = bool(
        _step.get(
            "revoke_licenses", policy_config.get("offboarding_remove_licenses", True)
        )
    )
    remove_groups = bool(
        _step.get(
            "remove_from_groups", policy_config.get("offboarding_remove_groups", True)
        )
    )
    remove_calendar_events = bool(
        _step.get(
            "remove_calendar_events",
            policy_config.get("offboarding_remove_calendar_events", False),
        )
    )
    disable_mailbox_rules = bool(
        _step.get(
            "disable_mailbox_rules",
            policy_config.get("offboarding_disable_mailbox_rules", False),
        )
    )
    configured_group_ids = [
        str(group_id).strip()
        for group_id in (policy_config.get("offboarding_group_ids") or [])
        if str(group_id).strip()
    ]

    # Email forwarding: step field may reference a workflow var or be a literal address.
    raw_forwarding = _step.get("forwarding_address") or ""
    forwarding_address = (
        str(_resolve_template_value(raw_forwarding, vars_map=_vars) or "").strip()
        or None
    )

    # Out-of-office: step field may reference a workflow var.
    raw_ooo = _step.get("out_of_office_message") or ""
    out_of_office_message = (
        str(_resolve_template_value(raw_ooo, vars_map=_vars) or "").strip() or None
    )

    # Mailbox access grant: step field lists comma-separated emails or a workflow var.
    raw_mailbox_grant = _step.get("mailbox_grant_emails") or ""
    resolved_mailbox_grant_raw = _resolve_template_value(
        raw_mailbox_grant, vars_map=_vars
    )
    mailbox_grant_email_list: list[str] = []
    if isinstance(resolved_mailbox_grant_raw, list):
        mailbox_grant_email_list = [
            str(e).strip() for e in resolved_mailbox_grant_raw if str(e).strip()
        ]
    elif resolved_mailbox_grant_raw:
        mailbox_grant_email_list = [
            e.strip() for e in str(resolved_mailbox_grant_raw).split(",") if e.strip()
        ]

    # Acquire the access token ONCE and reuse it for every subsequent operation
    # (user lookup AND all Graph writes).  Acquiring separate tokens for lookup
    # vs. write could yield tokens for different effective tenants when CSP
    # credentials are involved, making the user GUIDs from the lookup
    # unresolvable by the write token and producing 404 errors on PATCH.
    access_token = await m365_service.acquire_access_token(
        company_id, force_client_credentials=True
    )
    user = await _resolve_staff_m365_user(company_id, staff, access_token=access_token)
    user_id = str(user["id"]).strip()
    encoded_user_id = quote(user_id, safe="")
    user_upn = str(user.get("userPrincipalName") or staff.get("email") or "").strip()
    steps_executed: list[str] = []
    removed_license_count = 0
    group_license_count = 0
    removed_group_count = 0
    mailbox_rules_disabled_count = 0

    if disable_sign_in:
        await m365_service.set_user_account_enabled(
            access_token, user_id, enabled=False
        )
        steps_executed.append("disable_sign_in")

    # A reply queued before the person left must not replace the leaver's
    # message later. Failing to clear it is no reason to stop the offboarding.
    try:
        await m365_oof_schedules.cancel_for_mailboxes(
            company_id, [user_upn, staff.get("email")]
        )
    except Exception as exc:  # noqa: BLE001
        log_error(
            "Offboarding: scheduled out-of-office replies could not be cancelled",
            company_id=company_id,
            user_id=user_id,
            error=str(exc),
        )

    # Apply the OOO reply and email forwarding BEFORE removing licences: once
    # the Exchange Online licence is revoked the mailbox stops accepting these
    # settings.  A 404 on /mailboxSettings means the user has no Exchange Online
    # mailbox at all; log a warning and continue rather than failing the step.
    # Graph's mailboxSettings has no forwarding properties (sending them is a
    # 400), so forwarding goes through Exchange Online ``Set-Mailbox``.
    if forwarding_address:
        if not user_upn:
            raise WorkflowStepError(
                "Email forwarding requires the user's principal name"
            )
        try:
            await m365_service.set_mailbox_forwarding(
                company_id, user_upn, forwarding_address, object_id=user_id
            )
        except M365Error as exc:
            raise M365Error(
                f"Setting up email forwarding failed: {exc}",
                http_status=exc.http_status,
            ) from exc
        steps_executed.append("set_email_forwarding")

    # Grant FullAccess while the mailbox still has its licence, for the same
    # reason as forwarding above.
    mailbox_access_granted_to: list[str] = []
    if mailbox_grant_email_list:
        if not user_upn:
            raise WorkflowStepError(
                "Granting mailbox access requires the user's principal name"
            )
        try:
            mailbox_access_granted_to = await m365_service.grant_mailbox_full_access(
                company_id, user_upn, mailbox_grant_email_list, object_id=user_id
            )
        except M365Error as exc:
            raise M365Error(
                f"Granting mailbox access failed: {exc}",
                http_status=exc.http_status,
            ) from exc
        steps_executed.append("grant_mailbox_access")

    if out_of_office_message:
        mailbox_settings_patch: dict[str, Any] = {
            "automaticRepliesSetting": {
                "status": "AlwaysEnabled",
                "internalReplyMessage": out_of_office_message,
                "externalReplyMessage": out_of_office_message,
            }
        }
        try:
            await _graph_patch(
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/mailboxSettings",
                mailbox_settings_patch,
            )
            steps_executed.append("set_out_of_office")
        except WorkflowStepError as exc:
            if exc.http_status == 404:
                # The user has no Exchange Online mailbox (or it has already been
                # deprovisioned).  Log a warning and continue with the remaining
                # offboarding operations.
                log_warning(
                    "Offboarding: mailboxSettings not available (no Exchange Online mailbox)",
                    user_id=user_id,
                    user_upn=user_upn,
                )
            else:
                raise

    if remove_calendar_events and user_upn:
        await m365_service.remove_calendar_events(company_id, user_upn)
        steps_executed.append("remove_calendar_events")

    if disable_mailbox_rules:
        try:
            mailbox_rules = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/mailFolders/inbox/messageRules?$select=id,isEnabled",
            )
            for rule in mailbox_rules:
                rule_id = str(rule.get("id") or "").strip()
                if not rule_id:
                    continue
                if not bool(rule.get("isEnabled", True)):
                    continue
                try:
                    await _graph_patch(
                        access_token,
                        f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/mailFolders/inbox/messageRules/{quote(rule_id, safe='')}",
                        {"isEnabled": False},
                    )
                    mailbox_rules_disabled_count += 1
                except WorkflowStepError as exc:
                    if exc.http_status == 404:
                        continue
                    if exc.http_status == 403:
                        log_warning(
                            "Offboarding: message rule disable skipped (Graph permission denied)",
                            user_id=user_id,
                            user_upn=user_upn,
                            rule_id=rule_id,
                        )
                        continue
                    raise
            if mailbox_rules_disabled_count:
                steps_executed.append("disable_mailbox_rules")
        except M365Error as exc:
            if exc.http_status == 404:
                log_warning(
                    "Offboarding: messageRules not available (no Exchange Online mailbox)",
                    user_id=user_id,
                    user_upn=user_upn,
                )
            elif exc.http_status == 403:
                log_warning(
                    "Offboarding: messageRules not accessible (Graph permission denied)",
                    user_id=user_id,
                    user_upn=user_upn,
                )
            else:
                raise

    if convert_to_shared_mailbox and remove_licenses and not user_upn:
        # Removing the licence from a mailbox that was never converted makes
        # Microsoft delete it, so stop before the licences go.
        raise WorkflowStepError(
            "Converting the mailbox to a shared mailbox requires the user's "
            "principal name; licences were not removed"
        )

    if convert_to_shared_mailbox and user_upn:
        # A mailbox that cannot be found must fail the step: reporting success
        # here let later steps remove licences from a mailbox that was never
        # converted.  The marker stays set if conversion fails, so a later
        # step (even one run under a "continue" failure policy) keeps the
        # licences rather than letting Microsoft delete the mailbox.
        _vars[_SHARED_MAILBOX_CONVERSION_PENDING] = True
        try:
            await m365_service.convert_mailbox_to_shared(
                company_id, user_upn, object_id=user_id
            )
        except M365Error as exc:
            raise M365Error(
                f"Converting the mailbox to a shared mailbox failed: {exc}",
                http_status=exc.http_status,
            ) from exc
        _vars[_SHARED_MAILBOX_CONVERSION_PENDING] = False
        steps_executed.append("convert_to_shared_mailbox")

    # Groups go before licences: a licence that came from a group can only be
    # taken away by leaving that group.
    if remove_groups:
        group_ids = configured_group_ids
        if not group_ids:
            # Use the type-cast endpoint to return only groups (excludes directory roles,
            # administrative units, and other non-group objects that also appear in memberOf).
            # Include groupTypes so we can skip dynamic-membership groups below.
            membership_payload = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/memberOf/microsoft.graph.group?$select=id,groupTypes",
            )
            group_ids = [
                str(item.get("id")).strip()
                for item in (membership_payload.get("value") or [])
                if item.get("id")
                # Skip dynamic-membership groups — their members cannot be removed manually.
                and "DynamicMembership" not in (item.get("groupTypes") or [])
            ]
        for group_id in group_ids:
            try:
                await m365_service._graph_delete(  # pyright: ignore[reportPrivateUsage]
                    access_token,
                    f"https://graph.microsoft.com/v1.0/groups/{group_id}/members/{encoded_user_id}/$ref",
                )
                removed_group_count += 1
            except M365Error as exc:
                # Some groups (e.g. role-assignable groups, Teams-provisioned groups with
                # restricted membership) may return 403 or 400 even with broad Graph
                # permissions.  Log a warning and continue so that the rest of the
                # offboarding step can complete.
                log_warning(
                    "Offboarding: skipping group removal due to Graph API error",
                    group_id=group_id,
                    user_id=user_id,
                    http_status=exc.http_status,
                    error=str(exc),
                )
        steps_executed.append("remove_groups")

    if remove_licenses and _vars.get(_SHARED_MAILBOX_CONVERSION_PENDING):
        raise WorkflowStepError(
            "Licences were not removed because converting the mailbox to a "
            "shared mailbox did not complete earlier in this workflow. Removing "
            "them now would delete the mailbox. Fix the conversion, then retry."
        )

    if remove_licenses:
        license_payload = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}?$select=licenseAssignmentStates",
        )
        assignment_states = license_payload.get("licenseAssignmentStates") or []
        # Asking Microsoft to remove a licence held through a group fails the
        # whole request, so only those assigned to the user are listed.
        sku_ids = _assigned_sku_ids(assignment_states, through_groups=False)
        group_license_count = len(
            _assigned_sku_ids(assignment_states, through_groups=True)
        )
        if group_license_count:
            log_warning(
                "Offboarding: licences assigned through groups were not removed directly",
                user_id=user_id,
                count=group_license_count,
            )
        if sku_ids:
            await m365_service._graph_post(  # pyright: ignore[reportPrivateUsage]
                access_token,
                f"https://graph.microsoft.com/v1.0/users/{encoded_user_id}/assignLicense",
                {"addLicenses": [], "removeLicenses": sku_ids},
            )
            removed_license_count = len(sku_ids)
        steps_executed.append("remove_licenses")

    return {
        "company_id": int(company_id),
        "staff_id": int(staff["id"]),
        "offboarded": True,
        "m365_user_id": user_id,
        "steps_executed": steps_executed,
        "licenses_removed": removed_license_count,
        "group_licenses_at_removal": group_license_count,
        "groups_removed": removed_group_count,
        "mailbox_rules_disabled": mailbox_rules_disabled_count,
        "converted_to_shared_mailbox": "convert_to_shared_mailbox" in steps_executed,
        "out_of_office_set": "set_out_of_office" in steps_executed,
        "email_forwarding_set": "set_email_forwarding" in steps_executed,
        "mailbox_access_requested_for": mailbox_grant_email_list,
        "mailbox_access_granted_to": mailbox_access_granted_to,
    }


_WEBHOOK_STEP_TYPES = frozenset({"wait_external_checkpoint", "wait_for_webhook"})


async def _advance_script_step(
    *,
    execution_id: int,
    company_id: int,
    staff: dict[str, Any],
    step: Mapping[str, Any],
    raw_values: Any,
    vars_map: dict[str, Any],
    step_name: str,
    request_payload: dict[str, Any],
) -> dict[str, Any]:
    """Advance a Run Script step, logging its outcome once it has one.

    Script values are read before workflow variables are filled in, so a
    value holding quotes cannot break the stored name/value list."""
    try:
        values = {
            name: _resolve_template_value(value, vars_map=vars_map)
            for name, value in staff_workflow_scripts.parse_values(raw_values).items()
        }
        script_state = await staff_workflow_scripts.advance(
            execution_id=execution_id,
            company_id=company_id,
            staff_id=int(staff["id"]),
            step={**step, "script_values_json": values},
            step_name=step_name,
        )
    except staff_workflow_scripts.ScriptStepFailed as exc:
        await workflow_repo.append_step_log(
            execution_id=execution_id,
            step_name=step_name,
            status="failed",
            attempt=1,
            request_payload=request_payload,
            response_payload=exc.details,
            error_message=str(exc),
        )
        raise WorkflowStepError(
            str(exc), step_name=step_name, request_payload=request_payload
        ) from None
    if script_state["state"] == "succeeded":
        await workflow_repo.append_step_log(
            execution_id=execution_id,
            step_name=step_name,
            status="success",
            attempt=1,
            request_payload=request_payload,
            response_payload=script_state["outputs"],
        )
    return script_state


SUSPEND_STEP_TYPE = "suspend_until"
SUSPEND_MODE_DURATION = "duration"
SUSPEND_MODE_SCHEDULED_DATE = "scheduled_date"
SUSPEND_MODE_DATETIME = "datetime"
_SUSPEND_UNIT_MINUTES = {"minutes": 1, "hours": 60, "days": 1440}
_SUSPEND_MAX_MINUTES = 366 * 1440


def _suspend_duration_minutes(step: Mapping[str, Any]) -> int:
    unit = str(step.get("duration_unit") or "minutes").strip().lower()
    if unit not in _SUSPEND_UNIT_MINUTES:
        raise WorkflowStepError(f"Unsupported suspend duration unit: {unit}")
    try:
        amount = float(str(step.get("duration_value") or "").strip())
    except ValueError:
        raise WorkflowStepError(
            "Suspend Until needs how long to wait, as a number"
        ) from None
    minutes = int(round(amount * _SUSPEND_UNIT_MINUTES[unit]))
    if minutes <= 0:
        raise WorkflowStepError("Suspend Until needs a wait longer than zero")
    return min(minutes, _SUSPEND_MAX_MINUTES)


def _scheduled_date_utc(
    staff: Mapping[str, Any], *, direction: str, requested_timezone: str | None
) -> datetime | None:
    """The staff member's offboarding (or start) date and time in UTC.

    Read in the request's timezone, as when the workflow itself is scheduled,
    so a workflow actioned immediately can still suspend until that date."""
    field = "date_offboarded" if direction == DIRECTION_OFFBOARDING else "date_onboarded"
    value = _parse_datetime(staff.get(field))
    if value is None:
        return None
    requested_zone, _zone_name = _resolve_timezone(requested_timezone)
    return _to_utc_naive(value, requested_zone=requested_zone)


def _resolve_suspend_until(
    step: Mapping[str, Any],
    *,
    staff: Mapping[str, Any],
    direction: str,
    requested_timezone: str | None,
    local_timezone: str | None,
    now: datetime,
) -> datetime:
    """When a Suspend Until step reached ``now`` should resume, in naive UTC."""
    mode = str(step.get("resume_mode") or SUSPEND_MODE_DURATION).strip().lower()
    if mode == SUSPEND_MODE_DURATION:
        return now + timedelta(minutes=_suspend_duration_minutes(step))
    if mode == SUSPEND_MODE_SCHEDULED_DATE:
        resume_at = _scheduled_date_utc(
            staff, direction=direction, requested_timezone=requested_timezone
        )
        if resume_at is None:
            label = "offboarding" if direction == DIRECTION_OFFBOARDING else "start"
            raise WorkflowStepError(
                f"Suspend Until cannot wait for the {label} date because the staff member has none"
            )
        return resume_at
    if mode == SUSPEND_MODE_DATETIME:
        raw = str(step.get("resume_at") or "").strip()
        value = _parse_datetime(raw)
        if value is None:
            raise WorkflowStepError(
                f"Suspend Until needs a valid date and time to resume at (got '{raw}')"
            )
        zone, _zone_name = _resolve_timezone(local_timezone)
        return _to_utc_naive(value, requested_zone=zone)
    raise WorkflowStepError(f"Unsupported Suspend Until mode: {mode}")


def _suspend_status_text(resume_at: datetime, local_timezone: str | None) -> str:
    zone, zone_name = _resolve_timezone(local_timezone)
    if zone is not None and zone_name:
        local = resume_at.replace(tzinfo=timezone.utc).astimezone(zone)
        return f"Suspended until {local:%d %b %Y %H:%M} ({zone_name})"
    return f"Suspended until {resume_at:%d %b %Y %H:%M} UTC"


def _utc_iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat() + "Z"


async def _advance_suspend_step(
    *,
    execution_id: int,
    company_id: int,
    staff: dict[str, Any],
    step: Mapping[str, Any],
    step_name: str,
    direction: str,
    vars_map: Mapping[str, Any],
    request_payload: dict[str, Any],
) -> dict[str, Any]:
    """Suspend the workflow at this step until its resume time.

    Returns ``{"state": "waiting", ...}`` while the time is still to come and
    ``{"state": "succeeded", "outputs": ...}`` (logged) once it has passed."""
    now = _utc_now_naive()
    execution = await workflow_repo.get_execution_by_id(execution_id) or {}
    requested_timezone = (
        str(execution.get("requested_timezone") or "").strip() or None
    )
    # Times typed into the step are read in the company's time zone, else the
    # time zone the request was made in.
    local_timezone = (
        str(vars_map.get("now.local.timezone") or "").strip() or requested_timezone
    )
    record = await workflow_repo.get_workflow_suspension(execution_id, step_name)
    if record is None:
        resume_at = _resolve_suspend_until(
            step,
            staff=staff,
            direction=direction,
            requested_timezone=requested_timezone,
            local_timezone=local_timezone,
            now=now,
        )
        if resume_at > now:
            await workflow_repo.create_workflow_suspension(
                execution_id=execution_id,
                company_id=company_id,
                staff_id=int(staff["id"]),
                step_name=step_name,
                resume_at=resume_at,
            )
            status_text = _suspend_status_text(resume_at, local_timezone)
            await workflow_repo.append_step_log(
                execution_id=execution_id,
                step_name=step_name,
                status="paused",
                attempt=1,
                request_payload={
                    **request_payload,
                    "pause_reason": "suspended",
                    "resume_at": _utc_iso(resume_at),
                },
                response_payload={"message": status_text},
            )
            return {"state": "waiting", "resume_at": resume_at, "message": status_text}
    else:
        resume_at = _parse_datetime(record.get("resume_at")) or now
        if str(record.get("status") or "") == "waiting":
            if resume_at > now:
                return {
                    "state": "waiting",
                    "resume_at": resume_at,
                    "message": _suspend_status_text(resume_at, local_timezone),
                }
            await workflow_repo.finish_workflow_suspension(int(record["id"]))

    outputs = {
        "suspended_until": _utc_iso(resume_at),
        "resumed_at": _utc_iso(now),
    }
    await workflow_repo.append_step_log(
        execution_id=execution_id,
        step_name=step_name,
        status="success",
        attempt=1,
        request_payload=request_payload,
        response_payload=outputs,
    )
    return {"state": "succeeded", "outputs": outputs}


async def _prepare_held_webhook_checkpoints(
    *,
    execution_id: int,
    company_id: int,
    staff_id: int,
    direction: str,
    policy_config: dict[str, Any],
    steps: list[dict[str, Any]],
    succeeded_steps: set[str],
) -> None:
    """Open the checkpoints of Pause For Webhook steps after a running script.

    A script often calls the webhook of a later Pause For Webhook step itself.
    With its checkpoint already open the call is recorded and held (the
    workflow does not resume while the script runs), and the webhook step
    continues straight away once the workflow reaches it."""
    for offset, step in enumerate(steps):
        if str(step.get("type") or "").strip().lower() not in _WEBHOOK_STEP_TYPES:
            continue
        step_name = str(
            step.get("_workflow_step_name") or step.get("name") or f"step_{offset + 1}"
        )
        if step_name in succeeded_steps:
            continue
        webhook_public_id, webhook_post_key = _build_static_workflow_webhook_credentials(
            company_id=company_id,
            direction=direction,
            workflow_key=str(policy_config.get("workflow_key") or ""),
            step_name=step_name,
        )
        if await workflow_repo.get_latest_external_checkpoint_for_webhook(
            execution_id=execution_id, webhook_public_id=webhook_public_id
        ):
            continue
        await workflow_repo.create_external_checkpoint(
            execution_id=execution_id,
            company_id=company_id,
            staff_id=staff_id,
            confirmation_token_hash=hash_api_key(secrets.token_urlsafe(32)),
            webhook_public_id=webhook_public_id,
            webhook_post_key_hash=hash_api_key(webhook_post_key),
            step_name=step_name,
        )


def _checkpoint_callback_payload(checkpoint: Mapping[str, Any]) -> dict[str, Any]:
    raw_payload = checkpoint.get("callback_payload_json")
    if isinstance(raw_payload, str):
        try:
            raw_payload = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError):
            return {}
    return raw_payload if isinstance(raw_payload, dict) else {}


async def _continue_from_held_webhook(
    *,
    execution_id: int,
    step_name: str,
    checkpoint: Mapping[str, Any],
    vars_map: dict[str, Any],
    secret_vars: set[str],
) -> None:
    """Complete a Pause For Webhook step whose webhook was called earlier.

    The caller has claimed ``checkpoint`` (marked it used). A held call that
    reported failure fails the step."""
    payload = _checkpoint_callback_payload(checkpoint)
    _apply_checkpoint_values(
        payload, execution_id=execution_id, vars_map=vars_map, secret_vars=secret_vars
    )
    outcome = str(payload.get("outcome") or WEBHOOK_OUTCOME_SUCCESS)
    plain_values = payload.get("values") if isinstance(payload.get("values"), dict) else {}
    secret_names = (
        payload.get("secret_values_encrypted")
        if isinstance(payload.get("secret_values_encrypted"), dict)
        else {}
    )
    step_response = {
        "webhook_public_id": checkpoint.get("webhook_public_id"),
        "outcome": outcome,
        "held_until_step": True,
        "values": {**plain_values, **{name: _REDACTED for name in secret_names}},
    }
    request_payload = {
        "source": checkpoint.get("source") or "webhook",
        "received_at": _serialise_dt(checkpoint.get("confirmed_at")),
    }
    if outcome == WEBHOOK_OUTCOME_FAILED:
        error_text = (
            str(payload.get("error") or "").strip()
            or "External script reported failure via workflow webhook"
        )
        await workflow_repo.append_step_log(
            execution_id=execution_id,
            step_name=step_name,
            status="failed",
            attempt=1,
            request_payload=request_payload,
            response_payload=step_response,
            error_message=error_text,
        )
        raise WorkflowStepError(
            error_text, step_name=step_name, request_payload=request_payload
        )
    await workflow_repo.append_step_log(
        execution_id=execution_id,
        step_name=step_name,
        status="success",
        attempt=1,
        request_payload=request_payload,
        response_payload=step_response,
    )


def _termination_at_utc(staff: Mapping[str, Any]) -> str | None:
    """The requested offboarding (termination) date and time as UTC ISO 8601."""
    value = _parse_datetime(staff.get("date_offboarded"))
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0).isoformat() + "Z"


def _on_premises_sid(staff: Mapping[str, Any]) -> str | None:
    return str(staff.get("m365_on_premises_sid") or "").strip() or None


async def _refresh_on_premises_sid(
    company_id: int, staff: dict[str, Any]
) -> str | None:
    """Return the staff member's on-premises SID, asking M365 when none is stored.

    Staff synced before the SID was collected have none yet; look it up so the
    external automation is told which Active Directory account to offboard.
    Best effort: a cloud-only account or a failed lookup leaves it empty."""
    sid = _on_premises_sid(staff)
    if sid:
        return sid
    email = str(staff.get("email") or "").strip().lower()
    if not email:
        return None
    try:
        access_token = await m365_service.acquire_access_token(
            company_id, force_client_credentials=True
        )
        user_payload = await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
            access_token,
            f"https://graph.microsoft.com/v1.0/users/{quote(email, safe='')}"
            "?$select=id,onPremisesSecurityIdentifier",
        )
    except Exception as exc:  # noqa: BLE001
        log_warning(
            "Unable to look up the staff member's on-premises SID",
            company_id=company_id,
            staff_id=staff.get("id"),
            error=str(exc),
        )
        return None
    sid = str(user_payload.get("onPremisesSecurityIdentifier") or "").strip() or None
    if sid and staff.get("id") is not None:
        await staff_repo.update_m365_on_premises_sid(int(staff["id"]), sid)
        staff["m365_on_premises_sid"] = sid
    return sid


STEP_STATUS_CONTINUED = "continued"
STEP_STATUS_INTERRUPTED = "interrupted"
_FINISHED_STEP_STATUSES = frozenset({"success", STEP_STATUS_CONTINUED})
_DELETE_STAFF_VARIABLE = "staff_record_deletion_requested"
_RUNNING_SUFFIX = ":running"
_MAX_STEP_INTERRUPTIONS = 2
# Steps that create or send something. Run twice they would make a second
# account, ticket or message, so a restart part-way through one needs a person
# to look before it is run again.
_STEPS_UNSAFE_TO_REPEAT = frozenset(
    {
        "create_user",
        "m365_create_user",
        "m365_rename_upn_display_name",
        "http_post",
        "create_ticket",
        "reply_ticket",
        "send_welcome_email",
        "send_custom_email",
        "email_requestor",
        "create_myportal_credential",
        "share_myportal_credential",
        "push_to_password_pusher",
        "hudu_create_contact",
        "hudu_push_password",
    }
)


class InterruptedStepError(WorkflowStepError):
    """The portal restarted during a step that is not safe to run again."""


def _finished_step_names(logs: Iterable[Mapping[str, Any]]) -> set[str]:
    """Steps that need not run again, going by each one's latest outcome."""
    finished: set[str] = set()
    for item in logs:
        name = str(item.get("step_name"))
        status = str(item.get("status"))
        if status in _FINISHED_STEP_STATUSES:
            finished.add(name)
        elif status == "failed":
            finished.discard(name)
    return finished


def _running_step_marker(index: int, step_name: str) -> str:
    # current_step holds 128 characters.
    return f"{index}:{step_name}"[: 128 - len(_RUNNING_SUFFIX)] + _RUNNING_SUFFIX


async def _check_interrupted_step(
    *,
    execution_id: int,
    step: Mapping[str, Any],
    step_name: str,
    prior_logs: Iterable[Mapping[str, Any]],
) -> None:
    """Decide whether a step cut off by a restart can simply run again."""
    earlier = sum(
        1
        for item in prior_logs
        if str(item.get("step_name")) == step_name
        and str(item.get("status")) == STEP_STATUS_INTERRUPTED
    )
    message = f"MyPortal restarted while '{step_name}' was running."
    await workflow_repo.append_step_log(
        execution_id=execution_id,
        step_name=step_name,
        status=STEP_STATUS_INTERRUPTED,
        attempt=earlier + 1,
        request_payload={},
        response_payload={},
        error_message=message,
    )
    step_type = str(step.get("type") or "").strip().lower()
    if step_type in _STEPS_UNSAFE_TO_REPEAT or earlier >= _MAX_STEP_INTERRUPTIONS:
        raise InterruptedStepError(
            f"{message} Check whether it finished. Resume the workflow to run the "
            "step again, or force-complete the step to carry on without it.",
            step_name=step_name,
            request_payload={"interrupted": True},
        )


def _stored_output_value(outputs: Mapping[str, Any], path: str) -> Any:
    """Read ``path`` from a step's outputs.

    ``body.…`` reaches into an HTTP response that was JSON; ``body`` alone is
    its text."""
    value = _get_nested_value(outputs, path)
    if value is None and path.startswith("body."):
        value = _get_nested_value(
            outputs.get("response_json"), path[len("body.") :]
        )
    return value


async def _keep_secret_values(
    *,
    execution_id: int,
    vars_map: Mapping[str, Any],
    secret_names: Iterable[str],
    plain_vars: Mapping[str, Any],
    safe_vars: Mapping[str, Any],
) -> None:
    """Store, encrypted, the outputs the step log leaves out or redacts.

    Without them a password made before a pause could not be used after it."""
    names = {str(name) for name in secret_names}
    names.update(
        str(name) for name, value in plain_vars.items() if safe_vars.get(name) != value
    )
    for name in sorted(names):
        value = vars_map.get(name)
        await workflow_repo.store_secret_value(
            execution_id,
            name=name,
            value_encrypted=encrypt_secret(json.dumps(value, default=str)),
        )


def _contains_redaction(value: Any) -> bool:
    if isinstance(value, str):
        return _REDACTED in value
    if isinstance(value, dict):
        return any(_contains_redaction(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_redaction(item) for item in value)
    return False


async def _restore_secret_values(
    *, execution_id: int, vars_map: dict[str, Any], secret_vars: set[str]
) -> set[str]:
    """Load the encrypted outputs of earlier steps back into ``vars_map``.

    Returns the names whose value is no longer available."""
    redacted = {name for name, value in vars_map.items() if _contains_redaction(value)}
    wanted = redacted | {name for name in secret_vars if vars_map.get(name) is None}
    if not wanted:
        return set()
    stored = await workflow_repo.list_secret_values(execution_id)
    for name, ciphertext in stored.items():
        try:
            vars_map[name] = json.loads(decrypt_secret(ciphertext))
        except Exception as exc:  # noqa: BLE001 - reported when a step needs it
            log_warning(
                "Unable to read a stored workflow secret",
                execution_id=execution_id,
                name=name,
                error=type(exc).__name__,
            )
            continue
        wanted.discard(name)
    for name in wanted & redacted:
        # The placeholder must never be used as if it were the value.
        vars_map.pop(name, None)
    return wanted


def _require_available_secrets(
    step: Mapping[str, Any], *, step_name: str, lost_secrets: set[str]
) -> None:
    if not lost_secrets:
        return
    text = json.dumps(step, default=str)
    for match in _VAR_PATTERN.finditer(text):
        path = match.group(1)
        if path in lost_secrets or path.split(".", 1)[0] in lost_secrets:
            raise WorkflowStepError(
                f"The value of '{path}' from an earlier step is no longer available, "
                "so this step was not run. Start the workflow again to create a new one.",
                step_name=step_name,
                request_payload={"missing_variable": path},
            )


async def _execute_policy_steps(
    *,
    execution_id: int,
    company_id: int,
    staff: dict[str, Any],
    direction: str,
    policy_config: dict[str, Any],
    max_retries: int,
    waiting_external_state: str,
    interrupted_at: str | None = None,
) -> dict[str, Any]:
    """Run the steps not yet done.

    ``interrupted_at`` is the execution's ``current_step`` when a restart cut
    off its last run."""
    steps = _normalise_workflow_steps(policy_config, direction=direction)
    prior_logs = (
        await workflow_repo.list_step_logs_for_execution_ids([execution_id])
    ).get(execution_id, [])
    succeeded_steps = _finished_step_names(prior_logs)
    custom_field_map = await staff_custom_fields_repo.get_all_staff_field_values(
        company_id,
        [int(staff["id"])],
    )
    staff_custom_fields = custom_field_map.get(int(staff["id"]), {})
    staff_first_name = str(staff.get("first_name") or "").strip()
    staff_last_name = str(staff.get("last_name") or "").strip()
    staff_full_name = " ".join(
        part for part in [staff_first_name, staff_last_name] if part
    ).strip()
    staff_email = str(staff.get("email") or "").strip().lower() or None
    staff_email_local_part = staff_email.split("@", 1)[0] if staff_email else ""
    vars_map: dict[str, Any] = {
        "company_id": company_id,
        "staff_id": int(staff["id"]),
        "staff_email": staff_email,
        "staff_custom_fields": dict(staff_custom_fields),
        "staff.first_name": staff_first_name,
        "staff.last_name": staff_last_name,
        "staff.full_name": staff_full_name,
        "staff.email": staff_email,
        "staff.email_local_part": staff_email_local_part,
        "staff.job_title": str(staff.get("job_title") or "").strip() or None,
        "staff.department": str(staff.get("department") or "").strip() or None,
        "staff.office_location": str(staff.get("office_location") or "").strip()
        or None,
        "staff.mobile_phone": str(staff.get("mobile_phone") or "").strip() or None,
        "staff.on_premises_sid": _on_premises_sid(staff),
        # Backward-compatible aliases.
        "staff_first_name": staff_first_name,
        "staff_last_name": staff_last_name,
        "staff_full_name": staff_full_name,
    }
    requestor_email = await _resolve_requestor_email(staff)
    if requestor_email:
        vars_map["requestor_email"] = requestor_email
    company = await company_repo.get_company_by_id(company_id)
    if company:
        vars_map["company_name"] = company.get("name")
        # Shipped step defaults reference ${vars.staff.company_name}.
        vars_map["staff.company_name"] = company.get("name")
    requestor_timezone_name: str | None = None
    requestor_user_id = staff.get("requested_by_user_id")
    if requestor_user_id is not None:
        try:
            requestor = await user_repo.get_user_by_id(int(requestor_user_id))
        except (TypeError, ValueError):
            requestor = None
        requestor_timezone_name = _extract_timezone_name(requestor)
    company_timezone_name = _extract_timezone_name(company)
    now_tokens, resolved_timezone_name = _build_now_tokens(
        timezone_name=company_timezone_name or requestor_timezone_name
    )
    vars_map.update(now_tokens)
    if resolved_timezone_name:
        vars_map["now.local.timezone"] = resolved_timezone_name
    for name, value in system_variables.get_system_variables().items():
        vars_map[f"system.{name}"] = value
    for name, value in staff_custom_fields.items():
        vars_map[f"custom_fields.{name}"] = value
        vars_map[f"staff_custom_fields.{name}"] = value

    # Offboarding-request-specific variables (captured at request time).
    if direction == DIRECTION_OFFBOARDING:
        ooo_message = str(staff.get("offboarding_out_of_office") or "").strip() or None
        forward_to = (
            str(staff.get("offboarding_email_forward_to") or "").strip() or None
        )
        raw_grant = staff.get("offboarding_mailbox_grant_emails")
        grant_emails: list[str] = []
        if isinstance(raw_grant, str) and raw_grant.strip():
            try:
                parsed_grant = json.loads(raw_grant)
                if isinstance(parsed_grant, list):
                    grant_emails = [str(e) for e in parsed_grant if e]
            except (json.JSONDecodeError, TypeError):
                grant_emails = []
        vars_map["offboarding.out_of_office_message"] = ooo_message
        vars_map["offboarding.email_forward_to"] = forward_to
        vars_map["offboarding.mailbox_grant_emails"] = grant_emails
        vars_map["offboarding.termination_at"] = _termination_at_utc(staff)
        linked_ticket_id = _coerce_positive_int(staff.get("offboarding_ticket_id"))
        linked_ticket = (
            await tickets_repo.get_ticket(linked_ticket_id) if linked_ticket_id else None
        )
        if linked_ticket and int(linked_ticket.get("company_id") or 0) == int(
            company_id
        ):
            linked_number = linked_ticket.get("ticket_number") or linked_ticket.get(
                "id"
            )
            vars_map["offboarding.ticket_id"] = int(linked_ticket["id"])
            vars_map["offboarding.ticket_number"] = linked_number
            # Ticket steps default to ${vars.ticket_number}; point them at the
            # customer's ticket from the start.
            vars_map["ticket_id"] = int(linked_ticket["id"])
            vars_map["ticket_number"] = linked_number

    secret_vars: set[str] = set()

    for item in prior_logs:
        if str(item.get("status")) == "progress" and str(
            item.get("step_name") or ""
        ).endswith(":export_state"):
            progress_payload = item.get("response_payload")
            if isinstance(progress_payload, str):
                try:
                    progress_payload = json.loads(progress_payload)
                except (TypeError, json.JSONDecodeError):
                    progress_payload = {}
            if isinstance(progress_payload, dict) and isinstance(
                progress_payload.get("onedrive_export_state"), dict
            ):
                vars_map["onedrive_export_state"] = progress_payload[
                    "onedrive_export_state"
                ]
        if str(item.get("status")) != "success":
            continue
        response_payload = item.get("response_payload")
        if isinstance(response_payload, str):
            try:
                response_payload = json.loads(response_payload)
            except Exception:  # noqa: BLE001
                response_payload = {}
        if isinstance(response_payload, dict) and isinstance(
            response_payload.get("context_patch"), dict
        ):
            patch = response_payload["context_patch"]
            patch_vars = patch.get("vars")
            if isinstance(patch_vars, dict):
                for key, value in patch_vars.items():
                    vars_map[str(key)] = value
            # Older logs stored this list redacted as a plain string.
            patch_secret_names = patch.get("secret_vars")
            if isinstance(patch_secret_names, list):
                for name in patch_secret_names:
                    secret_vars.add(str(name))

    await _apply_webhook_callback_values(
        execution_id=execution_id, vars_map=vars_map, secret_vars=secret_vars
    )
    lost_secrets = await _restore_secret_values(
        execution_id=execution_id, vars_map=vars_map, secret_vars=secret_vars
    )
    account_created_at: datetime | None = None

    for index, step in enumerate(steps):
        step_name = str(
            step.get("_workflow_step_name") or step.get("name") or f"step_{index + 1}"
        )
        if step_name in succeeded_steps:
            continue
        if str(step.get("type")).strip().lower() in {
            "wait_external_checkpoint",
            "wait_for_webhook",
        }:
            webhook_public_id, webhook_post_key = (
                _build_static_workflow_webhook_credentials(
                    company_id=company_id,
                    direction=direction,
                    workflow_key=str(policy_config.get("workflow_key") or ""),
                    step_name=step_name,
                )
            )
            # A webhook called while an earlier Run Script step was still
            # running (often by that script itself) was recorded and held;
            # use it now instead of pausing again.
            existing_checkpoint = (
                await workflow_repo.get_latest_external_checkpoint_for_webhook(
                    execution_id=execution_id, webhook_public_id=webhook_public_id
                )
            )
            if (
                existing_checkpoint
                and str(existing_checkpoint.get("status") or "") == "confirmed"
                and await workflow_repo.mark_external_checkpoint_used(
                    int(existing_checkpoint["id"])
                )
            ):
                await _continue_from_held_webhook(
                    execution_id=execution_id,
                    step_name=step_name,
                    checkpoint=existing_checkpoint,
                    vars_map=vars_map,
                    secret_vars=secret_vars,
                )
                await workflow_repo.update_execution_state(
                    execution_id,
                    state=(
                        STATE_OFFBOARDING_IN_PROGRESS
                        if direction == DIRECTION_OFFBOARDING
                        else STATE_PROVISIONING
                    ),
                    current_step=f"{index + 1}:{step_name}",
                )
                continue
            confirmation_token = secrets.token_urlsafe(32)
            await workflow_repo.create_external_checkpoint(
                execution_id=execution_id,
                company_id=company_id,
                staff_id=int(staff["id"]),
                confirmation_token_hash=hash_api_key(confirmation_token),
                webhook_public_id=webhook_public_id,
                webhook_post_key_hash=hash_api_key(webhook_post_key),
                step_name=step_name,
            )
            if existing_checkpoint:
                # Replaced by the checkpoint above, which carries a token
                # the caller can use.
                await workflow_repo.cancel_external_checkpoint(
                    int(existing_checkpoint["id"])
                )
            settings = get_settings()
            base_url = (
                str(settings.public_base_url or settings.portal_url or "")
                .strip()
                .rstrip("/")
            )
            webhook_path = f"/api/staff/workflow-webhooks/{webhook_public_id}"
            pause_details: dict[str, Any] = {}
            if direction == DIRECTION_OFFBOARDING:
                on_premises_sid = await _refresh_on_premises_sid(company_id, staff)
                vars_map["staff.on_premises_sid"] = on_premises_sid
                pause_details = {
                    "on_premises_sid": on_premises_sid,
                    "termination_at": _termination_at_utc(staff),
                }
                await workflow_repo.append_step_log(
                    execution_id=execution_id,
                    step_name=step_name,
                    status="paused",
                    attempt=1,
                    request_payload={
                        "pause_reason": "waiting_for_webhook",
                        **pause_details,
                    },
                    response_payload={},
                )
            await workflow_repo.update_execution_state(
                execution_id,
                state=waiting_external_state,
                current_step=f"{index}:{step_name}",
            )
            # A call that arrived before the pause was recorded was held;
            # whoever claims it (this run or the webhook) carries on.
            latest_checkpoint = (
                await workflow_repo.get_latest_external_checkpoint_for_webhook(
                    execution_id=execution_id, webhook_public_id=webhook_public_id
                )
            )
            if (
                latest_checkpoint
                and str(latest_checkpoint.get("status") or "") == "confirmed"
            ):
                if not await workflow_repo.mark_external_checkpoint_used(
                    int(latest_checkpoint["id"])
                ):
                    return {"paused": True, "superseded": True}
                await _continue_from_held_webhook(
                    execution_id=execution_id,
                    step_name=step_name,
                    checkpoint=latest_checkpoint,
                    vars_map=vars_map,
                    secret_vars=secret_vars,
                )
                await workflow_repo.update_execution_state(
                    execution_id,
                    state=(
                        STATE_OFFBOARDING_IN_PROGRESS
                        if direction == DIRECTION_OFFBOARDING
                        else STATE_PROVISIONING
                    ),
                    current_step=f"{index + 1}:{step_name}",
                )
                continue
            return {
                "paused": True,
                "current_step": f"{index}:{step_name}",
                "confirmation_token": confirmation_token,
                "webhook_post_key": webhook_post_key,
                "webhook_url": (
                    f"{base_url}{webhook_path}" if base_url else webhook_path
                ),
                **pause_details,
            }

        resolved_step = _resolve_template_value(step, vars_map=vars_map)
        if isinstance(resolved_step, dict):
            resolved_step = _coerce_step_json_fields(resolved_step)
        should_execute, skip_reason = _evaluate_step_conditions(
            step=resolved_step if isinstance(resolved_step, dict) else step,
            staff=staff,
            staff_custom_fields=staff_custom_fields,
        )
        if not should_execute:
            await workflow_repo.append_step_log(
                execution_id=execution_id,
                step_name=step_name,
                status="skipped",
                attempt=1,
                request_payload={
                    "conditions": (
                        resolved_step if isinstance(resolved_step, dict) else step
                    ).get("conditions")
                    or {}
                },
                response_payload={
                    "skipped": True,
                    "reason": skip_reason or "conditions_not_met",
                },
            )
            await workflow_repo.update_execution_state(
                execution_id,
                state=(
                    STATE_OFFBOARDING_IN_PROGRESS
                    if direction == DIRECTION_OFFBOARDING
                    else STATE_PROVISIONING
                ),
                current_step=f"{index + 1}:{step_name}:skipped",
            )
            continue
        secret_values = _secret_value_texts(vars_map, secret_vars)
        request_payload = _redact_payload(
            resolved_step, secret_vars=secret_vars, secret_values=secret_values
        )
        step_max_retries = _resolve_step_max_retries(
            step, default_max_retries=max_retries
        )
        step_failure_policy = _resolve_step_failure_policy(step)
        try:
            effective_precheck_step = (
                resolved_step if isinstance(resolved_step, dict) else step
            )
            step_secret_vars = set(secret_vars)
            if str(effective_precheck_step.get("type") or "").strip().lower() in {
                "generate_password",
                "generate_kid_friendly_password",
            }:
                generated_output = str(
                    effective_precheck_step.get("output_var") or "generated_password"
                ).strip()
                if generated_output:
                    step_secret_vars.add(generated_output)
            build_variable_secret_name: str | None = None
            if str(effective_precheck_step.get("type") or "").strip().lower() == "build_variable":
                if _build_variable_is_secret(step, secret_vars=secret_vars):
                    build_variable_secret_name = (
                        str(effective_precheck_step.get("output_var") or "").strip() or None
                    )
                if build_variable_secret_name:
                    step_secret_vars.add(build_variable_secret_name)
                    if isinstance(request_payload, dict):
                        request_payload = {**request_payload, "value": _REDACTED}
            if str(effective_precheck_step.get("type") or "").strip().lower() == "share_myportal_credential":
                # A standing portal URL is harmless, but treating every share URL
                # as sensitive prevents external bearer URLs entering logs/tickets.
                step_secret_vars.update({"url", "verification_code"})
            if bool(effective_precheck_step.get("depends_on_onedrive_export")):
                exception = effective_precheck_step.get("export_exception")
                exception_authorized = isinstance(exception, dict) and bool(
                    exception.get("authorized_by") and exception.get("reason")
                )
                if (
                    not bool(vars_map.get("export_verified"))
                    and not exception_authorized
                ):
                    raise WorkflowStepError(
                        "Destructive step is blocked until the OneDrive export is verified or an authorized exception is recorded",
                        request_payload={"dependency": "verified_onedrive_export"},
                    )
            _require_available_secrets(step, step_name=step_name, lost_secrets=lost_secrets)
            step_marker = _running_step_marker(index, step_name)
            if interrupted_at and (
                interrupted_at.split(":", 1)[-1] == step_marker.split(":", 1)[-1]
            ):
                interrupted_at = None
                await _check_interrupted_step(
                    execution_id=execution_id,
                    step=effective_precheck_step,
                    step_name=step_name,
                    prior_logs=prior_logs,
                )
            if (
                str(effective_precheck_step.get("type") or "").strip().lower()
                == staff_workflow_scripts.STEP_TYPE
            ):
                script_state = await _advance_script_step(
                    execution_id=execution_id,
                    company_id=company_id,
                    staff=staff,
                    step=effective_precheck_step,
                    raw_values=step.get("script_values_json"),
                    vars_map=vars_map,
                    step_name=step_name,
                    request_payload=(
                        request_payload
                        if isinstance(request_payload, dict)
                        else {"request": request_payload}
                    ),
                )
                if script_state["state"] == "waiting":
                    await _prepare_held_webhook_checkpoints(
                        execution_id=execution_id,
                        company_id=company_id,
                        staff_id=int(staff["id"]),
                        direction=direction,
                        policy_config=policy_config,
                        steps=steps[index + 1 :],
                        succeeded_steps=succeeded_steps,
                    )
                    status_text = str(
                        script_state.get("message") or "Waiting for the script to finish"
                    )
                    await workflow_repo.update_execution_state(
                        execution_id,
                        state=waiting_external_state,
                        current_step=f"{index}:{step_name}",
                        last_error=status_text,
                    )
                    return {
                        "paused": True,
                        "pause_reason": "rmm_script",
                        "current_step": f"{index}:{step_name}",
                        "status_text": status_text,
                        "step_name": step_name,
                        "confirmation_token": None,
                    }
                response_payload = script_state["outputs"]
            elif (
                str(effective_precheck_step.get("type") or "").strip().lower()
                == SUSPEND_STEP_TYPE
            ):
                suspend_state = await _advance_suspend_step(
                    execution_id=execution_id,
                    company_id=company_id,
                    staff=staff,
                    step=effective_precheck_step,
                    step_name=step_name,
                    direction=direction,
                    vars_map=vars_map,
                    request_payload=(
                        request_payload
                        if isinstance(request_payload, dict)
                        else {"request": request_payload}
                    ),
                )
                if suspend_state["state"] == "waiting":
                    status_text = str(suspend_state["message"])
                    await workflow_repo.update_execution_state(
                        execution_id,
                        state=waiting_external_state,
                        current_step=f"{index}:{step_name}",
                        last_error=status_text,
                    )
                    return {
                        "paused": True,
                        "pause_reason": "suspended",
                        "current_step": f"{index}:{step_name}",
                        "status_text": status_text,
                        "step_name": step_name,
                        "resume_at": _utc_iso(suspend_state["resume_at"]),
                        "confirmation_token": None,
                    }
                response_payload = suspend_state["outputs"]
            else:
                await workflow_repo.update_execution_state(
                    execution_id,
                    state=(
                        STATE_OFFBOARDING_IN_PROGRESS
                        if direction == DIRECTION_OFFBOARDING
                        else STATE_PROVISIONING
                    ),
                    current_step=step_marker,
                )
                response_payload = await _attempt_step(
                    execution_id=execution_id,
                    step_name=step_name,
                    max_retries=step_max_retries,
                    request_payload=(
                        request_payload
                        if isinstance(request_payload, dict)
                        else {"request": request_payload}
                    ),
                    callback=lambda: _execute_policy_step(
                        step=resolved_step if isinstance(resolved_step, dict) else step,
                        company_id=company_id,
                        staff=staff,
                        policy_config=policy_config,
                        vars_map=vars_map,
                        execution_id=execution_id,
                        step_name=step_name,
                    ),
                    secret_vars=step_secret_vars,
                    secret_values=secret_values,
                    new_account=(
                        account_created_at is not None
                        and _utc_now_naive() - account_created_at
                        < _NEW_ACCOUNT_SETTLE_TIME
                    ),
                )
        except WorkflowStepError as exc:
            if isinstance(exc, LicenseExhaustionError):
                raise
            if isinstance(exc, InterruptedStepError):
                step_failure_policy = {
                    "mode": "pause",
                    "create_ticket_on_failure": True,
                }
            if step_failure_policy["mode"] == "continue":
                # Recorded as dealt with, so a later pause does not run it again.
                await workflow_repo.append_step_log(
                    execution_id=execution_id,
                    step_name=step_name,
                    status=STEP_STATUS_CONTINUED,
                    attempt=1,
                    request_payload={},
                    response_payload={"continued_after_failure": True},
                    error_message=str(exc),
                )
                await workflow_repo.update_execution_state(
                    execution_id,
                    state=(
                        STATE_OFFBOARDING_IN_PROGRESS
                        if direction == DIRECTION_OFFBOARDING
                        else STATE_PROVISIONING
                    ),
                    current_step=f"{index + 1}:{step_name}:failed_continue",
                )
                continue
            if step_failure_policy["mode"] == "pause":
                await workflow_repo.update_execution_state(
                    execution_id,
                    state=waiting_external_state,
                    current_step=f"{index}:{step_name}",
                    last_error=str(exc),
                )
                return {
                    "paused": True,
                    "confirmation_token": None,
                    "pause_reason": "step_failure",
                    "current_step": f"{index}:{step_name}",
                    "step_name": step_name,
                    "error_text": str(exc),
                    "request_payload": exc.request_payload,
                    "create_ticket_on_pause": bool(
                        step_failure_policy["create_ticket_on_failure"]
                    ),
                }
            exc.create_ticket_on_failure = bool(
                step_failure_policy["create_ticket_on_failure"]
            )
            raise
        step_outputs = (
            response_payload
            if isinstance(response_payload, dict)
            else {"result": response_payload}
        )
        context_patch: dict[str, Any] = {"vars": {}, "secret_vars": []}
        effective_step = resolved_step if isinstance(resolved_step, dict) else step
        if str(effective_step.get("type") or "").strip().lower() in {
            "generate_password",
            "generate_kid_friendly_password",
        }:
            generated_output = str(
                effective_step.get("output_var") or "generated_password"
            ).strip()
            if generated_output:
                secret_vars.add(generated_output)
                context_patch["secret_vars"].append(generated_output)
        if build_variable_secret_name:
            secret_vars.add(build_variable_secret_name)
            context_patch["secret_vars"].append(build_variable_secret_name)
        output_var = str(effective_step.get("output_var") or "").strip()
        if output_var and str(effective_step.get("type") or "").strip().lower() == "build_variable":
            # The step's outputs already hold the value under this name.
            output_var = ""
        if output_var:
            vars_map[output_var] = step_outputs
            if output_var not in secret_vars:
                context_patch["vars"][output_var] = step_outputs
            if _is_secret_var(output_var):
                secret_vars.add(output_var)
                context_patch["secret_vars"].append(output_var)
        if isinstance(effective_step.get("store"), dict):
            for variable_name, source_path in effective_step["store"].items():
                value = _stored_output_value(step_outputs, str(source_path))
                vars_map[str(variable_name)] = value
                if _is_secret_var(str(variable_name)):
                    secret_vars.add(str(variable_name))
                    context_patch["secret_vars"].append(str(variable_name))
                else:
                    context_patch["vars"][str(variable_name)] = value
        if isinstance(step_outputs, dict):
            for key, value in step_outputs.items():
                if key in {"generated_password", "secret", "token"}:
                    secret_vars.add(key)
                vars_map[key] = value
                if key in secret_vars or _is_secret_var(key):
                    context_patch["secret_vars"].append(key)
                else:
                    context_patch["vars"][key] = value
        effective_type = str(effective_step.get("type") or "").strip().lower()
        if effective_type in {"create_user", "m365_create_user"}:
            account_created_at = _utc_now_naive()
        if not str(staff.get("email") or "").strip():
            created_email = str(step_outputs.get("staff.email") or "").strip().lower()
            if created_email:
                await staff_repo.set_email_if_blank(int(staff["id"]), created_email)
                staff["email"] = created_email
        safe_vars = _redact_payload(
            context_patch["vars"],
            secret_vars=secret_vars,
            secret_values=_secret_value_texts(vars_map, secret_vars),
        )
        await _keep_secret_values(
            execution_id=execution_id,
            vars_map=vars_map,
            secret_names=context_patch["secret_vars"],
            plain_vars=context_patch["vars"],
            safe_vars=safe_vars,
        )
        await workflow_repo.append_step_log(
            execution_id=execution_id,
            step_name=f"{step_name}:context",
            status="success",
            attempt=1,
            request_payload={"source_step": step_name},
            response_payload={
                "context_patch": {
                    "vars": safe_vars,
                    # Names only, never values: kept readable so the history
                    # can list protected outputs and resumed runs know them.
                    "secret_vars": sorted(set(context_patch["secret_vars"])),
                }
            },
        )
        if bool(step_outputs.get("pause")):
            await workflow_repo.update_execution_state(
                execution_id,
                state=waiting_external_state,
                current_step=f"{index}:{step_name}",
                last_error=str(step_outputs.get("reason") or "paused"),
            )
            return {
                "paused": True,
                "confirmation_token": None,
                "current_step": f"{index}:{step_name}",
                "status_text": str(step_outputs.get("reason") or "paused"),
            }
        await workflow_repo.update_execution_state(
            execution_id,
            state=(
                STATE_OFFBOARDING_IN_PROGRESS
                if direction == DIRECTION_OFFBOARDING
                else STATE_PROVISIONING
            ),
            current_step=f"{index + 1}:{step_name}",
        )
    if direction == DIRECTION_ONBOARDING:
        await _execute_custom_field_group_memberships(
            execution_id=execution_id,
            company_id=company_id,
            staff=staff,
            custom_fields=staff_custom_fields,
            policy_config=policy_config,
            vars_map=vars_map,
            max_retries=max_retries,
        )
    return {
        "paused": False,
        **(
            {"delete_staff_record": True}
            if vars_map.get(_DELETE_STAFF_VARIABLE)
            else {}
        ),
    }


async def _resolve_workflow_ticket_requester(
    company_id: int, staff: dict[str, Any]
) -> tuple[int | None, int | None]:
    """Return (requester user id, requester staff id) for a workflow-created ticket.

    The requester is linked so they receive updates when replies are added. A
    staff member requested on behalf of by a technician may have no portal login;
    their staff record (matched on the stored requester email) is linked instead.
    """
    requester_id = _coerce_positive_int(staff.get("requested_by_user_id"))
    if requester_id is not None:
        return requester_id, None
    requester_email = str(staff.get("requested_by_email") or "").strip()
    if not requester_email:
        return None, None
    requester_staff = await staff_repo.get_staff_by_company_and_email(
        company_id, requester_email
    )
    return None, _coerce_positive_int((requester_staff or {}).get("id"))


async def _resolve_requestor_email(staff: dict[str, Any]) -> str | None:
    # A technician may request onboarding on behalf of a staff member without a
    # portal login; the stored requester email is then the only way to reach them.
    snapshot_email = str(staff.get("requested_by_email") or "").strip().lower() or None
    user_id = _coerce_positive_int(staff.get("requested_by_user_id"))
    if user_id is None:
        return snapshot_email
    requestor = await user_repo.get_user_by_id(user_id)
    if not requestor:
        return snapshot_email
    email = str(requestor.get("email") or "").strip().lower()
    return email or snapshot_email


async def run_staff_onboarding_workflow(
    *,
    company_id: int,
    staff_id: int,
    initiated_by_user_id: int | None,
    direction: str = DIRECTION_ONBOARDING,
    scheduled_for_utc: datetime | None = None,
    requested_timezone: str | None = None,
    workflow_key: str | None = None,
    execution_id: int | None = None,
) -> dict[str, Any]:
    """Run a staff member's workflow.

    With ``execution_id`` the queued execution is run; without it a new one is
    started, provided the request is approved and none is under way."""
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise ValueError("Staff not found")
    onboarding_status = str(staff.get("onboarding_status") or "").strip().lower()
    if execution_id is not None:
        if onboarding_status in _WITHDRAWN_STATUSES[direction]:
            await workflow_repo.update_execution_state(
                execution_id,
                state=(
                    STATE_OFFBOARDING_CANCELLED
                    if direction == DIRECTION_OFFBOARDING
                    else STATE_CANCELLED
                ),
                current_step="cancelled",
                last_error=(
                    f"The {direction} request was no longer approved when the "
                    "workflow was due, so it did not run."
                ),
                completed_at=_utc_now_naive(),
            )
            return {
                "state": "ignored",
                "reason": "not_actionable",
                "current_state": onboarding_status,
                "direction": direction,
                "execution_id": execution_id,
            }
        return await resume_staff_onboarding_workflow_after_external_confirmation(
            company_id=company_id,
            staff_id=staff_id,
            execution_id=execution_id,
            initiated_by_user_id=initiated_by_user_id,
        )

    # An execution naming a workflow must match that specifically configured policy;
    # silently substituting another policy could run steps the company did not choose.
    if workflow_key:
        policy = await workflow_repo.get_company_workflow_policy_by_key(
            company_id, workflow_key, direction
        )
        if not policy:
            return {"state": "skipped", "reason": "workflow_not_configured"}
    else:
        policy = await workflow_repo.get_company_workflow_policy(
            company_id,
            default_workflow_key=_default_workflow_key(direction),
            direction=direction,
        )
    if not policy.get("is_configured", True):
        return {"state": "skipped", "reason": "workflow_not_configured"}
    if not policy.get("is_enabled", True):
        return {"state": "skipped", "reason": "workflow_disabled"}

    if direction == DIRECTION_OFFBOARDING:
        actionable_states = {STATE_OFFBOARDING_APPROVED, STATE_OFFBOARDING_IN_PROGRESS}
        stale_states = {
            STATE_OFFBOARDING_AWAITING_APPROVAL,
            STATE_OFFBOARDING_WAITING_EXTERNAL,
        }
    else:
        actionable_states = {STATE_APPROVED, STATE_PROVISIONING}
        stale_states = {STATE_AWAITING_APPROVAL, STATE_WAITING_EXTERNAL}

    # Every workflow is scheduled: it only runs once the request is approved.
    if onboarding_status not in actionable_states:
        if onboarding_status in stale_states:
            return await _escalate_stale_non_actionable_state(
                company_id=company_id,
                staff=staff,
                onboarding_status=onboarding_status,
                initiated_by_user_id=initiated_by_user_id,
            )
        return {
            "state": "ignored",
            "reason": "not_actionable",
            "required_state": "|".join(sorted(actionable_states)),
            "current_state": onboarding_status or None,
            "direction": direction,
        }

    resolved_workflow_key = str(
        policy.get("workflow_key") or _default_workflow_key(direction)
    )
    unfinished = await workflow_repo.list_unfinished_executions(
        staff_id=staff_id, workflow_key=resolved_workflow_key, direction=direction
    )
    if unfinished:
        return {
            "state": "ignored",
            "reason": "already_running",
            "current_state": onboarding_status or None,
            "direction": direction,
            "execution_id": int(unfinished[0]["id"]),
        }

    execution = await workflow_repo.create_or_reset_execution(
        company_id=company_id,
        staff_id=staff_id,
        workflow_key=resolved_workflow_key,
        direction=direction,
        scheduled_for_utc=scheduled_for_utc,
        requested_timezone=requested_timezone,
    )
    return await resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=company_id,
        staff_id=staff_id,
        execution_id=int(execution["id"]),
        initiated_by_user_id=initiated_by_user_id,
    )


# A queued workflow whose request is in one of these states was withdrawn.
_WITHDRAWN_STATUSES = {
    DIRECTION_ONBOARDING: frozenset(
        {STATE_AWAITING_APPROVAL, STATE_DENIED, STATE_CANCELLED}
    ),
    DIRECTION_OFFBOARDING: frozenset(
        {
            STATE_OFFBOARDING_AWAITING_APPROVAL,
            STATE_OFFBOARDING_DENIED,
            STATE_OFFBOARDING_CANCELLED,
        }
    ),
}


async def _close_execution_waits(
    execution_id: int, *, discard_secrets: bool = False
) -> None:
    """Stop waiting on webhooks and scripts once an execution has finished.

    Stored secrets are kept after a failure, so a retry can use them."""
    try:
        await workflow_repo.cancel_pending_external_checkpoints(execution_id)
        await workflow_repo.cancel_waiting_script_step_runs(execution_id)
        await workflow_repo.cancel_waiting_workflow_suspensions(execution_id)
        if discard_secrets:
            await workflow_repo.delete_secret_values(execution_id)
    except Exception as exc:  # noqa: BLE001 - the outcome is recorded regardless
        log_warning(
            "Could not close a finished workflow's pending waits",
            execution_id=execution_id,
            error=str(exc),
        )


_RUN_HEARTBEAT_SECONDS = 30
_CLAIM_POLL_SECONDS = 0.5
# How long a webhook call or button press waits for a run that is just ending.
CLAIM_WAIT_SECONDS = 30.0
_FINISHED_STATES = frozenset(
    {
        STATE_COMPLETED,
        STATE_OFFBOARDING_COMPLETED,
        STATE_CANCELLED,
        STATE_OFFBOARDING_CANCELLED,
    }
)


async def _claim_execution_run(
    execution_id: int, *, run_token: str, wait_seconds: float
) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while True:
        if await workflow_repo.claim_execution_run(
            execution_id,
            run_token=run_token,
            stale_before=_utc_now_naive() - workflow_repo.RUN_STALE_AFTER,
        ):
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_CLAIM_POLL_SECONDS)


async def _keep_run_alive(execution_id: int, *, run_token: str) -> None:
    while True:
        await asyncio.sleep(_RUN_HEARTBEAT_SECONDS)
        try:
            await workflow_repo.touch_execution_run(execution_id, run_token=run_token)
        except Exception as exc:  # noqa: BLE001 - the next beat may succeed
            log_warning(
                "Could not refresh a running workflow's heartbeat",
                execution_id=execution_id,
                error=str(exc),
            )


async def resume_staff_onboarding_workflow_after_external_confirmation(
    *,
    company_id: int,
    staff_id: int,
    execution_id: int,
    initiated_by_user_id: int | None,
    forced_failure: WorkflowStepError | None = None,
    expected_step: str | None = None,
    wait_seconds: float = 0.0,
) -> dict[str, Any]:
    """Carry an execution on from its first unfinished step.

    Only one worker runs an execution at a time; ``already_running`` is
    returned when another holds it. With ``expected_step`` the execution is
    left alone unless it still waits on that ``current_step``."""
    run_token = str(uuid.uuid4())
    if not await _claim_execution_run(
        execution_id, wait_seconds=wait_seconds, run_token=run_token
    ):
        log_info(
            "Staff workflow is already being run; not starting it twice",
            execution_id=execution_id,
        )
        return {"state": "already_running", "execution_id": execution_id}
    heartbeat = asyncio.create_task(_keep_run_alive(execution_id, run_token=run_token))
    try:
        return await _run_claimed_execution(
            company_id=company_id,
            staff_id=staff_id,
            execution_id=execution_id,
            initiated_by_user_id=initiated_by_user_id,
            forced_failure=forced_failure,
            expected_step=expected_step,
        )
    finally:
        heartbeat.cancel()
        with suppress(Exception):
            await workflow_repo.release_execution_run(execution_id, run_token=run_token)


def _combined_staff_status(direction: str, states: Iterable[str]) -> str:
    """The staff member's status when several workflows serve one request."""
    offboarding = direction == DIRECTION_OFFBOARDING
    present = set(states)
    for members, status in (
        (
            {STATE_REQUESTED, STATE_PROVISIONING, STATE_OFFBOARDING_IN_PROGRESS},
            STATE_OFFBOARDING_IN_PROGRESS if offboarding else STATE_PROVISIONING,
        ),
        (
            {STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL},
            STATE_OFFBOARDING_WAITING_EXTERNAL
            if offboarding
            else STATE_WAITING_EXTERNAL,
        ),
        ({STATE_PAUSED_LICENSE_UNAVAILABLE}, STATE_PAUSED_LICENSE_UNAVAILABLE),
        (
            {STATE_FAILED, STATE_OFFBOARDING_FAILED},
            STATE_OFFBOARDING_FAILED if offboarding else STATE_FAILED,
        ),
        (
            {STATE_APPROVED, STATE_OFFBOARDING_APPROVED},
            STATE_OFFBOARDING_APPROVED if offboarding else STATE_APPROVED,
        ),
    ):
        if present & members:
            return status
    return STATE_OFFBOARDING_COMPLETED if offboarding else STATE_COMPLETED


async def _record_staff_progress(
    *,
    staff: Mapping[str, Any],
    execution: Mapping[str, Any],
    execution_id: int,
    direction: str,
    state: str,
) -> tuple[str, list[int]]:
    """Update the staff member's status after an execution changed ``state``.

    They are only marked on- or offboarded once every workflow queued by the
    same request has finished. Returns the status and those executions."""
    staff_id = int(staff["id"])
    batch = str(execution.get("request_batch") or "").strip()
    states = {execution_id: state}
    if batch:
        for sibling in await workflow_repo.list_batch_executions(
            staff_id=staff_id, request_batch=batch
        ):
            states.setdefault(int(sibling["id"]), str(sibling.get("state") or ""))
    status = _combined_staff_status(direction, states.values())
    completed_at = _utc_now_naive()
    if status == STATE_OFFBOARDING_COMPLETED:
        await staff_repo.mark_offboarding_completed(
            staff_id,
            onboarding_status=status,
            date_offboarded=(
                None if _offboarding_actions_immediately(staff) else completed_at
            ),
        )
    else:
        await staff_repo.set_workflow_status(
            staff_id,
            onboarding_status=status,
            onboarding_complete=status == STATE_COMPLETED,
            onboarding_completed_at=(
                completed_at if status == STATE_COMPLETED else None
            ),
        )
    return status, list(states)


def _log_requests_staff_deletion(log: Mapping[str, Any]) -> bool:
    if str(log.get("status")) != "success":
        return False
    payload = log.get("response_payload")
    if isinstance(payload, str):
        payload = _parse_json_text(payload)
    return isinstance(payload, dict) and bool(payload.get(_DELETE_STAFF_VARIABLE))


async def _delete_staff_if_requested(
    *,
    company_id: int,
    staff: dict[str, Any],
    execution_id: int,
    execution_ids: list[int],
    requested: bool,
    initiated_by_user_id: int | None,
) -> bool:
    """Delete the staff record once every workflow that needs it has finished.

    Deleting it removes the workflow history too, so it always comes last."""
    if not requested and len(execution_ids) > 1:
        logs = await workflow_repo.list_step_logs_for_execution_ids(execution_ids)
        requested = any(
            _log_requests_staff_deletion(log)
            for items in logs.values()
            for log in items
        )
    if not requested:
        return False
    staff_id = int(staff["id"])
    try:
        await staff_repo.delete_staff(staff_id)
    except Exception as exc:  # noqa: BLE001 - the workflow itself has finished
        error_text = f"The workflow finished, but the staff record could not be deleted: {exc}"
        log_error(
            "Could not delete a staff record after its workflow",
            staff_id=staff_id,
            execution_id=execution_id,
            error=str(exc),
        )
        await _raise_workflow_ticket(
            company_id=company_id,
            staff=staff,
            execution_id=execution_id,
            error_text=error_text,
            error_context={"execution_id": execution_id, "step": "delete_staff_record"},
        )
        return False
    await audit_service.log_action(
        user_id=initiated_by_user_id,
        action="staff.deleted_by_workflow",
        entity_type="staff",
        entity_id=staff_id,
        metadata={"company_id": company_id, "execution_ids": execution_ids},
    )
    return True


async def _raise_workflow_ticket(
    *,
    company_id: int,
    staff: dict[str, Any],
    execution_id: int,
    error_text: str,
    error_context: dict[str, Any],
) -> int | None:
    """Raise a failure ticket; a problem doing so is logged, not raised."""
    try:
        return await _create_failure_ticket(
            company_id=company_id,
            staff=staff,
            error_text=error_text,
            error_context=error_context,
        )
    except Exception as exc:  # noqa: BLE001
        log_error(
            "Failed to create helpdesk ticket for staff workflow",
            company_id=company_id,
            staff_id=staff.get("id"),
            execution_id=execution_id,
            error=str(exc),
        )
        return None


async def _fail_execution(
    *,
    company_id: int,
    staff: dict[str, Any],
    execution: Mapping[str, Any],
    execution_id: int,
    direction: str,
    workflow_key: str,
    error_text: str,
    initiated_by_user_id: int | None,
    failed_step: str | None = None,
    failed_payload: dict[str, Any] | None = None,
    retries_used: int | None = None,
    create_ticket: bool = True,
) -> dict[str, Any]:
    offboarding = direction == DIRECTION_OFFBOARDING
    failed_state = STATE_OFFBOARDING_FAILED if offboarding else STATE_FAILED
    staff_id = int(staff["id"])
    ticket_id: int | None = None
    if create_ticket:
        ticket_id = await _raise_workflow_ticket(
            company_id=company_id,
            staff=staff,
            execution_id=execution_id,
            error_text=error_text,
            error_context={
                "execution_id": execution_id,
                "workflow_key": workflow_key,
                "current_state": (
                    STATE_OFFBOARDING_IN_PROGRESS if offboarding else STATE_PROVISIONING
                ),
                "step": failed_step or "provisioning_pipeline",
                "payload": failed_payload,
            },
        )
    await _close_execution_waits(execution_id)
    await workflow_repo.update_execution_state(
        execution_id,
        state=failed_state,
        current_step="failed",
        retries_used=retries_used,
        last_error=error_text,
        helpdesk_ticket_id=ticket_id,
        completed_at=_utc_now_naive(),
    )
    await _record_staff_progress(
        staff=staff,
        execution=execution,
        execution_id=execution_id,
        direction=direction,
        state=failed_state,
    )
    await audit_service.log_action(
        user_id=initiated_by_user_id,
        action=f"staff.{direction}.workflow.failed",
        entity_type="staff",
        entity_id=staff_id,
        metadata={
            "company_id": company_id,
            "execution_id": execution_id,
            "workflow_key": workflow_key,
            "error": error_text,
            "helpdesk_ticket_id": ticket_id,
        },
    )
    log_error(
        "Staff onboarding workflow failed",
        company_id=company_id,
        staff_id=staff_id,
        execution_id=execution_id,
        error=error_text,
    )
    return {"state": failed_state, "execution_id": execution_id, "error": error_text}


def _with_external_confirmation(
    policy_config: dict[str, Any], *, direction: str
) -> dict[str, Any]:
    """Make a workflow with no steps wait for confirmation when set to.

    Applied on every run, so it still holds when the workflow resumes."""
    offboarding = direction == DIRECTION_OFFBOARDING
    if not policy_config.get(
        "requires_onprem_confirmation" if offboarding else "requires_external_confirmation"
    ):
        return policy_config
    steps_key = "offboarding_steps" if offboarding else "steps"
    if policy_config.get(steps_key):
        return policy_config
    return {
        **policy_config,
        steps_key: [
            {"name": "await_external_confirmation", "type": "wait_external_checkpoint"}
        ],
    }


def _require_something_to_do(policy_config: dict[str, Any], *, direction: str) -> None:
    if _normalise_workflow_steps(policy_config, direction=direction):
        return
    if direction == DIRECTION_ONBOARDING and (
        policy_config.get("custom_field_group_mappings")
        or policy_config.get("customFieldGroupMappings")
    ):
        return
    raise WorkflowStepError(
        "This workflow has no steps switched on, so nothing was done. Add its "
        "steps in the workflow designer, then retry this run.",
        step_name="workflow_setup",
    )


async def _run_claimed_execution(
    *,
    company_id: int,
    staff_id: int,
    execution_id: int,
    initiated_by_user_id: int | None,
    forced_failure: WorkflowStepError | None,
    expected_step: str | None,
) -> dict[str, Any]:
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise ValueError("Staff not found")
    execution_record = await workflow_repo.get_execution_by_id(execution_id) or {}
    execution_state = str(execution_record.get("state") or "").strip().lower()
    if execution_state in _FINISHED_STATES:
        return {
            "state": execution_state,
            "reason": "already_finished",
            "execution_id": execution_id,
        }
    if expected_step is not None and (
        execution_state not in {STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL}
        or str(execution_record.get("current_step") or "") != expected_step
    ):
        return {"state": "superseded", "execution_id": execution_id}
    direction = (
        str(execution_record.get("direction") or DIRECTION_ONBOARDING).strip().lower()
    )
    if direction not in {DIRECTION_ONBOARDING, DIRECTION_OFFBOARDING}:
        direction = DIRECTION_ONBOARDING
    # Look up the policy for this specific workflow key so each workflow uses
    # its own configuration rather than the default (primary) policy.
    exec_workflow_key = str(execution_record.get("workflow_key") or "").strip()
    if exec_workflow_key:
        policy = (
            await workflow_repo.get_company_workflow_policy_by_key(
                company_id, exec_workflow_key, direction
            )
            or {"is_configured": False}
        )
    else:
        policy = await workflow_repo.get_company_workflow_policy(
            company_id,
            default_workflow_key=_default_workflow_key(direction),
            direction=direction,
        )
    workflow_key = str(
        policy.get("workflow_key") or exec_workflow_key or _default_workflow_key(direction)
    )
    not_runnable: tuple[str, str] | None = None
    if not policy.get("is_configured", True):
        not_runnable = ("workflow_not_configured", "deleted")
    elif not policy.get("is_enabled", True):
        not_runnable = ("workflow_disabled", "switched off")
    if not_runnable:
        reason, happened = not_runnable
        result = await _fail_execution(
            company_id=company_id,
            staff=staff,
            execution=execution_record,
            execution_id=execution_id,
            direction=direction,
            workflow_key=workflow_key,
            error_text=(
                f"The workflow '{policy.get('workflow_name') or workflow_key}' was "
                f"{happened} before this run finished, so its remaining steps did "
                "not run. Restore it, then retry this run."
            ),
            initiated_by_user_id=initiated_by_user_id,
            failed_step="workflow_setup",
        )
        return {**result, "state": "skipped", "reason": reason}
    max_retries = max(0, int(policy.get("max_retries") or 0))
    policy_config = _with_external_confirmation(
        dict(policy["config"]) if isinstance(policy.get("config"), dict) else {},
        direction=direction,
    )
    policy_config.setdefault("workflow_key", workflow_key)

    offboarding = direction == DIRECTION_OFFBOARDING
    in_progress_state = (
        STATE_OFFBOARDING_IN_PROGRESS if offboarding else STATE_PROVISIONING
    )
    completed_state = STATE_OFFBOARDING_COMPLETED if offboarding else STATE_COMPLETED
    paused_state = (
        STATE_OFFBOARDING_WAITING_EXTERNAL if offboarding else STATE_WAITING_EXTERNAL
    )
    previous_step = str(execution_record.get("current_step") or "")

    async def _record_progress(state: str) -> tuple[str, list[int]]:
        return await _record_staff_progress(
            staff=staff,
            execution=execution_record,
            execution_id=execution_id,
            direction=direction,
            state=state,
        )

    # An interrupted step stays recorded until the run reaches it, in case the
    # portal restarts again before then.
    interrupted_at = (
        previous_step
        if execution_state == in_progress_state
        and previous_step.endswith(_RUNNING_SUFFIX)
        else None
    )
    await workflow_repo.update_execution_state(
        execution_id,
        state=in_progress_state,
        current_step=interrupted_at
        or ("offboarding_pipeline" if offboarding else "provision_account"),
        started_at=None if execution_record.get("started_at") else _utc_now_naive(),
    )
    await _record_progress(in_progress_state)

    try:
        if forced_failure is not None:
            raise forced_failure
        _require_something_to_do(policy_config, direction=direction)
        execution_result = await _execute_policy_steps(
            execution_id=execution_id,
            company_id=company_id,
            staff=staff,
            direction=direction,
            policy_config=policy_config,
            max_retries=max_retries,
            waiting_external_state=paused_state,
            interrupted_at=interrupted_at,
        )
        if execution_result.get("superseded"):
            # A webhook call claimed the pause and resumes the workflow itself.
            return {"state": "superseded", "execution_id": execution_id}
        if execution_result.get("paused"):
            ticket_id: int | None = None
            if execution_result.get(
                "pause_reason"
            ) == "step_failure" and execution_result.get("create_ticket_on_pause"):
                ticket_id = await _raise_workflow_ticket(
                    company_id=company_id,
                    staff=staff,
                    execution_id=execution_id,
                    error_text=str(
                        execution_result.get("error_text") or "Workflow paused"
                    ),
                    error_context={
                        "execution_id": execution_id,
                        "workflow_key": workflow_key,
                        "current_state": in_progress_state,
                        "step": execution_result.get("step_name") or "workflow_step",
                        "payload": execution_result.get("request_payload"),
                        "pause_reason": "step_failure",
                    },
                )
            await workflow_repo.update_execution_state(
                execution_id,
                state=paused_state,
                current_step=str(
                    execution_result.get("current_step")
                    or f"paused_{execution_result.get('step_name') or 'workflow_step'}"
                ),
                last_error=str(
                    execution_result.get("error_text")
                    or execution_result.get("status_text")
                    or execution_result.get("pause_reason")
                    or "paused"
                ),
                helpdesk_ticket_id=ticket_id,
            )
            await _record_progress(paused_state)
            return {
                "state": paused_state,
                "execution_id": execution_id,
                "confirmation_token": execution_result.get("confirmation_token"),
                "webhook_url": execution_result.get("webhook_url"),
                "webhook_post_key": execution_result.get("webhook_post_key"),
                "on_premises_sid": execution_result.get("on_premises_sid"),
                "termination_at": execution_result.get("termination_at"),
                "helpdesk_ticket_id": ticket_id,
            }

        await _close_execution_waits(execution_id, discard_secrets=True)
        await workflow_repo.update_execution_state(
            execution_id,
            state=completed_state,
            current_step="completed",
            retries_used=0,
            completed_at=_utc_now_naive(),
            last_error=None,
        )
        staff_status, execution_ids = await _record_progress(completed_state)
        await audit_service.log_action(
            user_id=initiated_by_user_id,
            action=f"staff.{direction}.workflow.completed",
            entity_type="staff",
            entity_id=staff_id,
            metadata={
                "company_id": company_id,
                "execution_id": execution_id,
                "workflow_key": workflow_key,
            },
        )
        if staff_status == completed_state:
            await _delete_staff_if_requested(
                company_id=company_id,
                staff=staff,
                execution_id=execution_id,
                execution_ids=execution_ids,
                requested=bool(execution_result.get("delete_staff_record")),
                initiated_by_user_id=initiated_by_user_id,
            )
        return {"state": completed_state, "execution_id": execution_id}
    except LicenseExhaustionError as exc:
        error_text = str(exc)
        failed_step = exc.step_name
        retry_metadata = _build_license_retry_metadata(
            workflow_key=workflow_key,
            execution_id=execution_id,
            step_name=failed_step,
            error_text=error_text,
        )

        ticket_id = None
        existing_ticket_id = _coerce_positive_int(
            execution_record.get("helpdesk_ticket_id")
        )
        wants_ticket = _should_create_license_exhaustion_ticket(
            policy_config
        ) or bool(getattr(exc, "create_ticket", False))
        # Paused workflows are retried every minute; raise one ticket only.
        if wants_ticket and existing_ticket_id is None:
            ticket_id = await _raise_workflow_ticket(
                company_id=company_id,
                staff=staff,
                execution_id=execution_id,
                error_text=error_text,
                error_context={
                    "execution_id": execution_id,
                    "workflow_key": workflow_key,
                    "current_state": in_progress_state,
                    "step": failed_step or "assign_license",
                    "pause_reason": "license_unavailable",
                },
            )

        paused_step_name = failed_step or "assign_license"
        prior_logs = (
            await workflow_repo.list_step_logs_for_execution_ids([execution_id])
        ).get(execution_id, [])
        last_log = prior_logs[-1] if prior_logs else {}
        # The resume runner retries every minute; log a repeat pause only once.
        if not (
            str(last_log.get("status") or "") == "paused"
            and str(last_log.get("step_name") or "") == paused_step_name
            and str(last_log.get("error_message") or "") == error_text
        ):
            await workflow_repo.append_step_log(
                execution_id=execution_id,
                step_name=paused_step_name,
                status="paused",
                attempt=1,
                request_payload={"pause_reason": "license_unavailable"},
                response_payload={"retry_metadata": retry_metadata},
                error_message=error_text,
            )
        await workflow_repo.update_execution_state(
            execution_id,
            state=STATE_PAUSED_LICENSE_UNAVAILABLE,
            current_step=f"paused_{failed_step or 'assign_license'}",
            last_error=json.dumps(retry_metadata, ensure_ascii=False),
            helpdesk_ticket_id=ticket_id,
        )
        await _record_progress(STATE_PAUSED_LICENSE_UNAVAILABLE)
        log_warning(
            "Staff onboarding workflow paused due to license exhaustion",
            company_id=company_id,
            staff_id=staff_id,
            execution_id=execution_id,
            step=failed_step,
            helpdesk_ticket_id=ticket_id,
        )
        return {
            "state": STATE_PAUSED_LICENSE_UNAVAILABLE,
            "execution_id": execution_id,
            "retry_metadata": retry_metadata,
            "helpdesk_ticket_id": ticket_id,
        }
    except Exception as exc:  # noqa: BLE001
        step_error = exc if isinstance(exc, WorkflowStepError) else None
        return await _fail_execution(
            company_id=company_id,
            staff=staff,
            execution=execution_record,
            execution_id=execution_id,
            direction=direction,
            workflow_key=workflow_key,
            error_text=str(exc),
            initiated_by_user_id=initiated_by_user_id,
            failed_step=step_error.step_name if step_error else None,
            failed_payload=step_error.request_payload if step_error else None,
            retries_used=max_retries,
            create_ticket=bool(getattr(exc, "create_ticket_on_failure", True)),
        )


_WAITING_STATES = frozenset(
    {
        STATE_WAITING_EXTERNAL,
        STATE_OFFBOARDING_WAITING_EXTERNAL,
        STATE_PAUSED_LICENSE_UNAVAILABLE,
    }
)


async def _replace_waiting_execution(
    execution: Mapping[str, Any], *, direction: str
) -> None:
    execution_id = int(execution["id"])
    await _close_execution_waits(execution_id, discard_secrets=True)
    await workflow_repo.update_execution_state(
        execution_id,
        state=(
            STATE_OFFBOARDING_CANCELLED
            if direction == DIRECTION_OFFBOARDING
            else STATE_CANCELLED
        ),
        current_step="cancelled",
        last_error="Replaced by a newer approved request.",
        completed_at=_utc_now_naive(),
    )


async def enqueue_staff_onboarding_workflow(
    *,
    company_id: int,
    staff_id: int,
    initiated_by_user_id: int | None,
    direction: str = DIRECTION_ONBOARDING,
    requested_timezone: str | None = None,
) -> None:
    staff = await staff_repo.get_staff_by_id(staff_id)
    _, normalized_timezone = _compute_scheduled_execution(
        staff=staff or {},
        direction=direction,
        requested_timezone=requested_timezone,
    )
    policies = await workflow_repo.list_company_workflow_policies(
        company_id, direction=direction, enabled_only=True
    )
    # A workflow must be explicitly configured for this company and direction.
    # Do not manufacture an execution from the repository's compatibility
    # fallback when a company has never set up a workflow.
    if not policies:
        log_info(
            "Skipped queuing unconfigured staff workflow",
            company_id=company_id,
            staff_id=staff_id,
            initiated_by_user_id=initiated_by_user_id,
            direction=direction,
        )
        return

    queued_state = (
        STATE_OFFBOARDING_APPROVED
        if direction == DIRECTION_OFFBOARDING
        else STATE_APPROVED
    )
    request_batch = str(uuid.uuid4())
    for policy in policies:
        workflow_key = str(policy.get("workflow_key") or _default_workflow_key(direction))
        unfinished = await workflow_repo.list_unfinished_executions(
            staff_id=staff_id, workflow_key=workflow_key, direction=direction
        )
        if any(
            str(item.get("state") or "") not in _WAITING_STATES for item in unfinished
        ):
            log_info(
                "Staff workflow is already queued or running; not queuing it again",
                company_id=company_id,
                staff_id=staff_id,
                direction=direction,
                workflow_key=workflow_key,
            )
            continue
        for item in unfinished:
            # A newer approved request replaces a run still waiting on something.
            await _replace_waiting_execution(item, direction=direction)
        # Every workflow is scheduled; a time already due runs on the next tick.
        scheduled_for_utc, _ = _compute_scheduled_execution(
            staff=staff or {},
            direction=direction,
            requested_timezone=requested_timezone,
        )
        execution = await workflow_repo.create_or_reset_execution(
            company_id=company_id,
            staff_id=staff_id,
            workflow_key=workflow_key,
            direction=direction,
            scheduled_for_utc=scheduled_for_utc,
            requested_timezone=normalized_timezone,
            request_batch=request_batch,
            state=queued_state,
            current_step="queued",
        )
        log_info(
            "Queued staff onboarding workflow execution",
            company_id=company_id,
            staff_id=staff_id,
            initiated_by_user_id=initiated_by_user_id,
            direction=direction,
            execution_id=int(execution["id"]),
            state=queued_state,
            workflow_key=workflow_key,
            scheduled_for_utc=(
                scheduled_for_utc.isoformat()
                if isinstance(scheduled_for_utc, datetime)
                else None
            ),
            requested_timezone=normalized_timezone,
        )


async def reschedule_pending_executions(
    *,
    staff_id: int,
    initiated_by_user_id: int | None,
) -> list[dict[str, Any]]:
    """Re-time queued executions after the staff member's on/offboard date changed.

    Only executions that have not started are moved. A cleared date leaves the
    existing schedule alone rather than making the workflow run immediately.
    """
    pending = await workflow_repo.list_scheduled_executions_for_staff(staff_id)
    if not pending:
        return []
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        return []
    moved: list[dict[str, Any]] = []
    for execution in pending:
        direction = str(execution.get("direction") or DIRECTION_ONBOARDING)
        if direction == DIRECTION_OFFBOARDING and _offboarding_actions_immediately(
            staff
        ):
            # Runs as soon as it is approved, so a changed offboarding date
            # does not move it.
            continue
        new_time, _ = _compute_scheduled_execution(
            staff=staff,
            direction=direction,
            requested_timezone=execution.get("requested_timezone"),
        )
        old_time = _parse_datetime(execution.get("scheduled_for_utc"))
        if old_time is not None and old_time.tzinfo is not None:
            old_time = old_time.astimezone(timezone.utc).replace(tzinfo=None)
        if new_time is None or new_time == old_time:
            continue
        if not await workflow_repo.reschedule_execution(
            int(execution["id"]), scheduled_for_utc=new_time
        ):
            continue
        moved.append(
            {
                "execution_id": int(execution["id"]),
                "direction": direction,
                "previous_scheduled_for_utc": _serialise_dt(old_time),
                "scheduled_for_utc": _serialise_dt(new_time),
            }
        )
    if moved:
        await audit_service.log_action(
            user_id=initiated_by_user_id,
            action="staff.workflow.rescheduled",
            entity_type="staff",
            entity_id=staff_id,
            metadata={
                "company_id": int(staff.get("company_id") or 0),
                "executions": moved,
            },
        )
        log_info(
            "Rescheduled staff workflow executions after date change",
            staff_id=staff_id,
            initiated_by_user_id=initiated_by_user_id,
            executions=moved,
        )
    return moved


async def cancel_scheduled_workflow(
    *,
    staff_id: int,
    initiated_by_user_id: int | None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Cancel an on/offboarding that is scheduled but has not started yet.

    Raises ``ValueError`` when nothing is waiting to run, e.g. the workflow is
    already in progress or finished.
    """
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise ValueError("Staff member not found")
    pending = await workflow_repo.list_scheduled_executions_for_staff(staff_id)
    if not pending:
        raise ValueError("There is no scheduled workflow waiting to run")

    cancelled_ids: list[int] = []
    directions: set[str] = set()
    for execution in pending:
        direction = str(execution.get("direction") or DIRECTION_ONBOARDING)
        cancelled_state = (
            STATE_OFFBOARDING_CANCELLED
            if direction == DIRECTION_OFFBOARDING
            else STATE_CANCELLED
        )
        if await workflow_repo.cancel_scheduled_execution(
            int(execution["id"]), cancelled_state=cancelled_state
        ):
            cancelled_ids.append(int(execution["id"]))
            directions.add(direction)
    if not cancelled_ids:
        raise ValueError("The scheduled workflow has already started")

    is_offboarding = DIRECTION_OFFBOARDING in directions
    await staff_repo.mark_scheduled_workflow_cancelled(
        staff_id,
        onboarding_status=(
            STATE_OFFBOARDING_CANCELLED if is_offboarding else STATE_CANCELLED
        ),
        clear_offboarding=is_offboarding,
    )
    reason_text = (reason or "").strip() or None
    for direction in sorted(directions):
        await audit_service.log_action(
            user_id=initiated_by_user_id,
            action=f"staff.{direction}.workflow.cancelled",
            entity_type="staff",
            entity_id=staff_id,
            metadata={
                "company_id": int(staff.get("company_id") or 0),
                "execution_ids": cancelled_ids,
                "reason": reason_text,
            },
        )
    log_info(
        "Cancelled scheduled staff workflow",
        staff_id=staff_id,
        initiated_by_user_id=initiated_by_user_id,
        execution_ids=cancelled_ids,
        directions=sorted(directions),
    )
    return {
        "state": STATE_OFFBOARDING_CANCELLED if is_offboarding else STATE_CANCELLED,
        "staff_id": staff_id,
        "execution_ids": cancelled_ids,
        "directions": sorted(directions),
    }


# Workflows run side by side so that one long step (a OneDrive export can take
# an hour) does not hold up every other company.
MAX_PARALLEL_RUNS = 8
# A scheduler pass waits this long for its workflows, then leaves the rest
# running in the background.
RUNNER_WAIT_SECONDS = 45.0
_active_runs: set[asyncio.Task[Any]] = set()


async def _run_side_by_side(
    next_job: Callable[[], Awaitable[Coroutine[Any, Any, bool] | None]],
    *,
    limit: int,
) -> dict[bool, int]:
    """Start jobs until none are due, and count how they ended.

    Each job returns True when it did its work."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RUNNER_WAIT_SECONDS
    outcomes = {True: 0, False: 0}
    pending: set[asyncio.Task[bool]] = set()
    started = 0
    try:
        while True:
            if started < max(1, int(limit)) and len(_active_runs) < MAX_PARALLEL_RUNS:
                job = await next_job()
                if job is not None:
                    task = asyncio.create_task(job)
                    _active_runs.add(task)
                    task.add_done_callback(_active_runs.discard)
                    pending.add(task)
                    started += 1
                    continue
            remaining = deadline - loop.time()
            if not pending or remaining <= 0:
                return outcomes
            done, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                outcomes[task.result()] += 1
    except asyncio.CancelledError:
        for task in pending:
            task.cancel()
        raise


async def stop_active_runs() -> None:
    """Stop running workflows before shutdown; the next start carries them on."""
    tasks = list(_active_runs)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _resume_job(
    record: Mapping[str, Any],
    *,
    execution_id: int,
    failure_message: str,
    expected_step: str | None = None,
    not_done_states: frozenset[str] = frozenset(),
) -> bool:
    try:
        result = await resume_staff_onboarding_workflow_after_external_confirmation(
            company_id=int(record["company_id"]),
            staff_id=int(record["staff_id"]),
            execution_id=execution_id,
            initiated_by_user_id=None,
            expected_step=expected_step,
        )
    except Exception as exc:  # noqa: BLE001 - one workflow must not stop the rest
        log_error(
            failure_message,
            execution_id=execution_id,
            company_id=record.get("company_id"),
            staff_id=record.get("staff_id"),
            error=str(exc),
        )
        return False
    return str(result.get("state") or "") not in (
        not_done_states | {"already_running", "superseded"}
    )


async def process_due_approved_executions(*, limit: int = 20) -> dict[str, int]:
    async def _run(execution: dict[str, Any]) -> bool:
        try:
            await run_staff_onboarding_workflow(
                company_id=int(execution["company_id"]),
                staff_id=int(execution["staff_id"]),
                initiated_by_user_id=None,
                direction=str(execution.get("direction") or DIRECTION_ONBOARDING),
                execution_id=int(execution["id"]),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            log_error(
                "Failed processing due approved staff workflow execution",
                execution_id=execution.get("id"),
                company_id=execution.get("company_id"),
                staff_id=execution.get("staff_id"),
                error=str(exc),
            )
            return False

    async def _next() -> Coroutine[Any, Any, bool] | None:
        execution = await workflow_repo.claim_next_due_approved_execution(
            now_utc=_utc_now_naive()
        )
        return _run(execution) if execution else None

    outcomes = await _run_side_by_side(_next, limit=limit)
    return {"processed": outcomes[True], "skipped": outcomes[False]}


async def process_paused_license_executions(
    *, limit: int = 20, company_id: int | None = None
) -> dict[str, int]:
    """Try each workflow waiting for a licence once."""
    pass_started = _utc_now_naive()

    async def _next() -> Coroutine[Any, Any, bool] | None:
        execution = await workflow_repo.claim_next_paused_license_execution(
            now_utc=_utc_now_naive(),
            company_id=company_id,
            paused_before=pass_started,
        )
        if not execution:
            return None
        return _resume_job(
            execution,
            execution_id=int(execution["id"]),
            failure_message="Failed resuming paused license-exhausted workflow execution",
            not_done_states=frozenset({STATE_PAUSED_LICENSE_UNAVAILABLE}),
        )

    outcomes = await _run_side_by_side(_next, limit=limit)
    return {"resumed": outcomes[True], "skipped": outcomes[False]}


def start_paused_license_resume(company_id: int) -> None:
    """Resume a company's licence-paused workflows without making a caller wait."""

    async def _run() -> None:
        try:
            await process_paused_license_executions(company_id=company_id)
        except Exception as exc:  # noqa: BLE001 - the scheduler tries again
            log_error(
                "Failed resuming workflows after a license change",
                company_id=company_id,
                error=str(exc),
            )

    task = asyncio.create_task(_run())
    _background_passes.add(task)
    task.add_done_callback(_background_passes.discard)


_background_passes: set[asyncio.Task[None]] = set()


async def _resume_due_steps(
    due: list[dict[str, Any]], *, limit: int, failure_message: str
) -> dict[str, int]:
    """Resume executions still paused on the step each record is about.

    A workflow an admin has since moved on by hand is left alone."""
    queue = iter(
        [
            record
            for record in due
            if _external_checkpoint_step_name(
                {"current_step": record.get("execution_current_step")}
            )
            == str(record.get("step_name") or "")
        ]
    )

    async def _next() -> Coroutine[Any, Any, bool] | None:
        record = next(queue, None)
        if record is None:
            return None
        return _resume_job(
            record,
            execution_id=int(record["execution_id"]),
            failure_message=failure_message,
            expected_step=str(record.get("execution_current_step") or ""),
        )

    outcomes = await _run_side_by_side(_next, limit=limit)
    return {"resumed": outcomes[True], "skipped": outcomes[False]}


async def process_waiting_script_steps(*, limit: int = 20) -> dict[str, int]:
    """Resume workflows paused on a Run Script step that has something due.

    A step is due when its RMM run has finished, it is time to run the script
    again, or its time limit has passed."""
    due = await workflow_repo.list_due_script_step_runs(
        waiting_states=(STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL),
        now_utc=_utc_now_naive(),
        limit=limit,
    )
    return await _resume_due_steps(
        due,
        limit=limit,
        failure_message="Failed resuming staff workflow after its RMM script",
    )


async def process_due_suspended_steps(*, limit: int = 20) -> dict[str, int]:
    """Resume workflows whose Suspend Until step has reached its resume time."""
    due = await workflow_repo.list_due_workflow_suspensions(
        waiting_states=(STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL),
        now_utc=_utc_now_naive(),
        limit=limit,
    )
    return await _resume_due_steps(
        due,
        limit=limit,
        failure_message="Failed resuming suspended staff workflow",
    )


# A run whose worker let go of it this long ago without finishing was cut off.
_INTERRUPTED_IDLE_TIME = timedelta(minutes=1)
_FAILED_SECRET_RETENTION = timedelta(days=30)


async def recover_interrupted_executions(*, limit: int = 20) -> dict[str, int]:
    """Carry on workflows a restart or deployment cut off part-way through."""
    now = _utc_now_naive()
    interrupted = iter(
        await workflow_repo.list_interrupted_executions(
            idle_before=now - _INTERRUPTED_IDLE_TIME,
            stale_before=now - workflow_repo.RUN_STALE_AFTER,
            limit=limit,
        )
    )

    async def _next() -> Coroutine[Any, Any, bool] | None:
        execution = next(interrupted, None)
        if execution is None:
            return None
        log_warning(
            "Carrying on a staff workflow that was interrupted",
            execution_id=execution.get("id"),
            staff_id=execution.get("staff_id"),
            current_step=execution.get("current_step"),
        )
        return _resume_job(
            execution,
            execution_id=int(execution["id"]),
            failure_message="Failed carrying on an interrupted staff workflow",
        )

    outcomes = await _run_side_by_side(_next, limit=limit)
    await workflow_repo.purge_secret_values(
        finished_before=now - _FAILED_SECRET_RETENTION
    )
    return {"resumed": outcomes[True], "skipped": outcomes[False]}


# Requests older than this were left on purpose or forgotten long ago; raising
# tickets for them now would only be noise.
_ESCALATION_MAX_AGE = timedelta(days=30)


async def escalate_overdue_workflows(*, limit: int = 20) -> dict[str, int]:
    """Raise a ticket for approvals and external waits past their time limit."""
    now = _utc_now_naive()
    configs: dict[tuple[int, str], dict[str, Any]] = {}

    async def _timeout_hours(company_id: int, direction: str, kind: str) -> int:
        cache_key = (company_id, direction)
        if cache_key not in configs:
            policy = await workflow_repo.get_company_workflow_policy(
                company_id,
                default_workflow_key=_default_workflow_key(direction),
                direction=direction,
            )
            config = policy.get("config")
            configs[cache_key] = config if isinstance(config, dict) else {}
        prefix = "offboarding_" if direction == DIRECTION_OFFBOARDING else ""
        return _parse_timeout_hours(
            configs[cache_key].get(f"{prefix}{kind}_timeout_hours"),
            default_hours=48 if kind == "awaiting_approval" else 24,
        )

    def _overdue(since: Any, hours: int) -> bool:
        started = _parse_datetime(since)
        if started is None:
            return False
        if started.tzinfo is not None:
            started = started.astimezone(timezone.utc).replace(tzinfo=None)
        return now - started >= timedelta(hours=hours)

    escalated = 0
    failed = 0

    async def _raise(
        staff: dict[str, Any], *, company_id: int, error_text: str, state: str,
        hours: int, execution_id: int,
    ) -> int | None:
        nonlocal escalated, failed
        ticket_id = await _raise_workflow_ticket(
            company_id=company_id,
            staff=staff,
            execution_id=execution_id,
            error_text=error_text,
            error_context={
                "escalation_reason": "stale_non_actionable_state",
                "current_state": state,
                "timeout_hours": hours,
            },
        )
        if ticket_id is None:
            failed += 1
        else:
            escalated += 1
        return ticket_id

    window = {
        "requested_before": now - timedelta(hours=1),
        "requested_after": now - _ESCALATION_MAX_AGE,
    }
    for request in await staff_requests_repo.list_overdue_requests(**window):
        if escalated + failed >= limit:
            break
        company_id = int(request["company_id"])
        hours = await _timeout_hours(company_id, DIRECTION_ONBOARDING, "awaiting_approval")
        if not _overdue(request.get("requested_at"), hours):
            continue
        # Shown as the request: it has no staff record until it is approved.
        subject = {**request, "id": request.get("staff_id")}
        if await _raise(
            subject,
            company_id=company_id,
            error_text=f"This onboarding request has waited more than {hours} hours for approval.",
            state=STATE_AWAITING_APPROVAL,
            hours=hours,
            execution_id=0,
        ):
            await staff_requests_repo.mark_approval_escalated(
                int(request["id"]), escalated_at=now
            )
    for staff in await staff_repo.list_overdue_approvals(**window):
        if escalated + failed >= limit:
            break
        company_id = int(staff["company_id"])
        state = str(staff.get("onboarding_status") or "")
        direction = (
            DIRECTION_OFFBOARDING
            if state == STATE_OFFBOARDING_AWAITING_APPROVAL
            else DIRECTION_ONBOARDING
        )
        hours = await _timeout_hours(company_id, direction, "awaiting_approval")
        if not _overdue(staff.get("requested_at"), hours):
            continue
        if await _raise(
            staff,
            company_id=company_id,
            error_text=f"This {direction} request has waited more than {hours} hours for approval.",
            state=state,
            hours=hours,
            execution_id=0,
        ):
            await staff_repo.mark_approval_escalated(int(staff["id"]), escalated_at=now)
    for execution in await workflow_repo.list_overdue_external_waits(
        idle_before=now - timedelta(hours=1)
    ):
        if escalated + failed >= limit:
            break
        company_id = int(execution["company_id"])
        direction = str(execution.get("direction") or DIRECTION_ONBOARDING)
        hours = await _timeout_hours(company_id, direction, "waiting_external")
        if not _overdue(execution.get("heartbeat_at"), hours):
            continue
        waiting_staff = await staff_repo.get_staff_by_id(int(execution["staff_id"]))
        if not waiting_staff:
            continue
        execution_id = int(execution["id"])
        step_name = _external_checkpoint_step_name(execution)
        error_text = (
            f"The {direction} workflow has waited more than {hours} hours at '{step_name}'."
        )
        ticket_id = await _raise(
            waiting_staff,
            company_id=company_id,
            error_text=error_text,
            state=str(execution.get("state") or ""),
            hours=hours,
            execution_id=execution_id,
        )
        if ticket_id is not None:
            await workflow_repo.set_execution_ticket(
                execution_id, helpdesk_ticket_id=ticket_id, last_error=error_text
            )
    return {"escalated": escalated, "failed": failed}


async def get_staff_workflow_status(staff_id: int) -> dict[str, Any] | None:
    execution = await workflow_repo.get_execution_by_staff_id(staff_id)
    if not execution:
        return None
    return {
        "direction": execution.get("direction") or DIRECTION_ONBOARDING,
        "state": execution.get("state"),
        "current_step": execution.get("current_step"),
        "retries_used": execution.get("retries_used"),
        "last_error": execution.get("last_error"),
        "helpdesk_ticket_id": execution.get("helpdesk_ticket_id"),
        "started_at": _serialise_dt(execution.get("started_at")),
        "completed_at": _serialise_dt(execution.get("completed_at")),
        "requested_at": _serialise_dt(execution.get("requested_at")),
        "scheduled_for_utc": _serialise_dt(execution.get("scheduled_for_utc")),
        "requested_timezone": execution.get("requested_timezone"),
    }


async def retry_failed_workflow_execution(
    *,
    execution_id: int,
    initiated_by_user_id: int | None,
) -> dict[str, Any]:
    """Queue a failed execution to carry on from the step that failed."""
    execution = await workflow_repo.get_execution_by_id(execution_id)
    if not execution:
        raise ValueError("Workflow execution not found")

    state = str(execution.get("state") or "").strip().lower()
    failed_states = {STATE_FAILED, STATE_OFFBOARDING_FAILED}
    if state not in failed_states:
        raise ValueError(f"Execution is not in a failed state (current: {state})")

    company_id = int(execution["company_id"])
    staff_id = int(execution["staff_id"])
    direction = str(execution.get("direction") or DIRECTION_ONBOARDING).strip().lower()
    if direction not in {DIRECTION_ONBOARDING, DIRECTION_OFFBOARDING}:
        direction = DIRECTION_ONBOARDING

    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise ValueError("Staff member not found")

    queued_state = (
        STATE_OFFBOARDING_APPROVED
        if direction == DIRECTION_OFFBOARDING
        else STATE_APPROVED
    )
    others = await workflow_repo.list_unfinished_executions(
        staff_id=staff_id,
        workflow_key=str(execution.get("workflow_key") or ""),
        direction=direction,
    )
    if others:
        raise ValueError(
            "A newer run of this workflow is already under way for this staff member"
        )
    # The same run carries on, so steps that already succeeded (creating the
    # account, sending an email) are not done a second time.
    if not await workflow_repo.requeue_execution(
        execution_id, from_state=state, queued_state=queued_state
    ):
        raise ValueError("Execution is no longer in a failed state")
    await staff_repo.reset_staff_onboarding_status(
        staff_id, onboarding_status=queued_state
    )

    staff_name = (
        f"{staff.get('first_name', '')} {staff.get('last_name', '')}".strip()
        or f"Staff #{staff_id}"
    )
    await audit_service.log_action(
        user_id=initiated_by_user_id,
        action=f"staff.{direction}.workflow.retry",
        entity_type="staff",
        entity_id=staff_id,
        metadata={
            "company_id": company_id,
            "original_execution_id": execution_id,
            "direction": direction,
        },
    )
    log_info(
        "Retrying failed staff workflow execution",
        company_id=company_id,
        staff_id=staff_id,
        original_execution_id=execution_id,
        direction=direction,
        initiated_by_user_id=initiated_by_user_id,
    )
    return {
        "state": "queued",
        "direction": direction,
        "staff_id": staff_id,
        "staff_name": staff_name,
        "original_execution_id": execution_id,
    }


def _external_checkpoint_step_name(execution_record: dict[str, Any]) -> str:
    current_step = str(execution_record.get("current_step") or "").strip()
    if ":" in current_step:
        _index, step_name = current_step.split(":", 1)
        step_name = step_name.strip()
        if step_name:
            return step_name
    if current_step and not current_step.startswith("paused_"):
        return current_step
    return "Pause For Webhook"


async def _mark_external_checkpoint_step_success(
    *,
    execution_record: dict[str, Any],
    source: str,
    response_payload: dict[str, Any] | None = None,
) -> None:
    execution_id = int(execution_record.get("id") or 0)
    if execution_id <= 0:
        return
    step_name = _external_checkpoint_step_name(execution_record)
    prior_logs = await workflow_repo.list_step_logs_for_execution_ids([execution_id])
    for log in prior_logs.get(execution_id, []):
        if (
            str(log.get("step_name") or "") == step_name
            and str(log.get("status") or "").lower() == "success"
        ):
            return
    await workflow_repo.append_step_log(
        execution_id=execution_id,
        step_name=step_name,
        status="success",
        attempt=1,
        request_payload={
            "source": source,
            "current_step": execution_record.get("current_step"),
        },
        response_payload=response_payload or {"resumed": True},
    )


async def _latest_step_status(execution_id: int, step_name: str) -> str | None:
    logs = await workflow_repo.list_step_logs_for_execution_ids([execution_id])
    for log in reversed(logs.get(execution_id, [])):
        if str(log.get("step_name") or "") == step_name:
            return str(log.get("status") or "").lower()
    return None


async def resume_paused_workflow_execution(
    *,
    execution_id: int,
    initiated_by_user_id: int | None,
    delivered_step: str | None = None,
) -> dict[str, Any]:
    """Carry a paused workflow on.

    Resuming by hand ends a wait, but runs a step that failed again. When
    ``delivered_step`` is given, that step's webhook has now been delivered:
    the step is done, and nothing happens unless the workflow waits on it."""
    execution = await workflow_repo.get_execution_by_id(execution_id)
    if delivered_step is not None:
        # A quick delivery can arrive just before the pause is recorded.
        deadline = asyncio.get_running_loop().time() + CLAIM_WAIT_SECONDS
        while (
            execution
            and str(execution.get("state") or "")
            in {STATE_PROVISIONING, STATE_OFFBOARDING_IN_PROGRESS}
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(_CLAIM_POLL_SECONDS)
            execution = await workflow_repo.get_execution_by_id(execution_id)
    if not execution:
        raise ValueError("Workflow execution not found")

    state = str(execution.get("state") or "").strip().lower()
    resumable_states = {
        STATE_WAITING_EXTERNAL,
        STATE_OFFBOARDING_WAITING_EXTERNAL,
        STATE_PAUSED_LICENSE_UNAVAILABLE,
    }
    if state not in resumable_states:
        raise ValueError(f"Execution is not in a resumable state (current: {state})")

    company_id = int(execution["company_id"])
    staff_id = int(execution["staff_id"])
    step_name = _external_checkpoint_step_name(execution)
    if delivered_step is not None:
        if state == STATE_PAUSED_LICENSE_UNAVAILABLE or step_name != delivered_step:
            return {"state": "superseded", "execution_id": execution_id}
        if await _latest_step_status(execution_id, step_name) != "success":
            await workflow_repo.append_step_log(
                execution_id=execution_id,
                step_name=step_name,
                status="success",
                attempt=1,
                request_payload={"source": "webhook_delivery"},
                response_payload={"delivered": True},
            )
    elif state != STATE_PAUSED_LICENSE_UNAVAILABLE and await _latest_step_status(
        execution_id, step_name
    ) not in {"failed", STEP_STATUS_INTERRUPTED}:
        # Resuming by hand skips a Run Script, Suspend Until or webhook step
        # that is still waiting. One that failed runs again, as does the wait
        # for a licence.
        await _mark_external_checkpoint_step_success(
            execution_record=execution,
            source="manual_resume",
            response_payload={"resumed_by_user_id": initiated_by_user_id},
        )
    if state != STATE_PAUSED_LICENSE_UNAVAILABLE:
        await workflow_repo.cancel_waiting_script_step_runs(execution_id)
        await workflow_repo.cancel_waiting_workflow_suspensions(execution_id)
    result = await resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=company_id,
        staff_id=staff_id,
        execution_id=execution_id,
        initiated_by_user_id=initiated_by_user_id,
        wait_seconds=CLAIM_WAIT_SECONDS if delivered_step is not None else 0.0,
    )
    if result.get("state") == "already_running" and delivered_step is None:
        raise ValueError("This workflow is already running")
    return result


async def report_webhook_delivery_failure(
    *, execution_id: int, step_name: str, error_message: str | None
) -> None:
    """Raise a ticket when a paused workflow's HTTP POST could not be delivered.

    The workflow stays paused: resuming it sends the request again, and so does
    retrying the event in the webhook monitor."""
    execution = await workflow_repo.get_execution_by_id(execution_id)
    if (
        not execution
        or str(execution.get("state") or "")
        not in {STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL}
        or _external_checkpoint_step_name(execution) != step_name
    ):
        return
    error_text = (
        f"The request in '{step_name}' could not be delivered: "
        f"{error_message or 'no response'}. Resume the workflow to send it again."
    )
    await workflow_repo.append_step_log(
        execution_id=execution_id,
        step_name=step_name,
        status="failed",
        attempt=1,
        request_payload={"source": "webhook_delivery"},
        response_payload={},
        error_message=error_text,
    )
    staff = await staff_repo.get_staff_by_id(int(execution["staff_id"]))
    ticket_id = (
        await _raise_workflow_ticket(
            company_id=int(execution["company_id"]),
            staff=staff,
            execution_id=execution_id,
            error_text=error_text,
            error_context={
                "execution_id": execution_id,
                "workflow_key": execution.get("workflow_key"),
                "step": step_name,
                "pause_reason": "webhook_delivery_failed",
            },
        )
        if staff
        else None
    )
    await workflow_repo.set_execution_ticket(
        execution_id, helpdesk_ticket_id=ticket_id, last_error=error_text
    )


async def confirm_external_checkpoint_and_resume(
    *,
    company_id: int,
    staff_id: int,
    confirmation_token: str,
    source: str,
    callback_timestamp: datetime,
    proof_reference_id: str | None,
    payload_hash: str | None,
    callback_payload: dict[str, Any] | None,
    confirmed_by_api_key_id: int,
) -> dict[str, Any]:
    if callback_timestamp.tzinfo is not None:
        callback_timestamp = callback_timestamp.astimezone(timezone.utc).replace(
            tzinfo=None
        )
    # Several workflows can serve one request; the token says which is meant.
    executions = await workflow_repo.list_execution_history_for_staff(staff_id)
    if not executions:
        raise ValueError("Workflow execution not found")
    if int(executions[0].get("company_id") or 0) != company_id:
        raise ValueError("Company scope mismatch")
    waiting = [
        item
        for item in executions
        if str(item.get("state") or "").strip().lower()
        in {STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL}
    ]
    if not waiting:
        raise ValueError("Workflow execution is not waiting for external confirmation")
    checkpoint: dict[str, Any] | None = None
    execution = waiting[0]
    for execution in waiting:
        checkpoint = await workflow_repo.get_pending_external_checkpoint(
            execution_id=int(execution["id"]),
            company_id=company_id,
            staff_id=staff_id,
            confirmation_token_hash=hash_api_key(confirmation_token),
        )
        if checkpoint:
            break
    if not checkpoint:
        raise ValueError("Invalid confirmation token")

    await workflow_repo.confirm_external_checkpoint(
        int(checkpoint["id"]),
        source=source,
        callback_timestamp=callback_timestamp,
        proof_reference_id=proof_reference_id,
        payload_hash=payload_hash,
        callback_payload=callback_payload,
        confirmed_by_api_key_id=confirmed_by_api_key_id,
    )
    await audit_service.log_action(
        user_id=None,
        action="staff.onboarding.workflow.external_confirmed",
        entity_type="staff",
        entity_id=staff_id,
        metadata={
            "company_id": company_id,
            "execution_id": int(execution["id"]),
            "source": source,
            "payload_hash": payload_hash,
            "proof_reference_id": proof_reference_id,
            "confirmed_by_api_key_id": confirmed_by_api_key_id,
        },
    )
    await _mark_external_checkpoint_step_success(
        execution_record=execution,
        source=source,
        response_payload={
            "proof_reference_id": proof_reference_id,
            "payload_hash": payload_hash,
        },
    )
    return await resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=company_id,
        staff_id=staff_id,
        execution_id=int(execution["id"]),
        initiated_by_user_id=None,
        wait_seconds=CLAIM_WAIT_SECONDS,
    )


WEBHOOK_OUTCOME_SUCCESS = "success"
WEBHOOK_OUTCOME_FAILED = "failed"
_WEBHOOK_VALUE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
_WEBHOOK_RESERVED_VAR_NAMES = frozenset(
    {
        "company_id",
        "company_name",
        "staff_id",
        "staff_email",
        "staff_first_name",
        "staff_last_name",
        "staff_full_name",
        "staff_custom_fields",
        "requestor_email",
    }
)
_WEBHOOK_RESERVED_VAR_PREFIXES = (
    "staff.",
    "staff_custom_fields.",
    "custom_fields.",
    "system.",
    "now.",
    "offboarding.",
)
_WEBHOOK_MAX_VALUES = 50
_WEBHOOK_MAX_VALUES_BYTES = 32_768


def _validate_webhook_value_name(name: Any) -> str:
    text = str(name or "").strip()
    if not _WEBHOOK_VALUE_NAME_PATTERN.fullmatch(text):
        raise ValueError(
            f"Invalid value name '{text}': use 1-64 letters, numbers, '_', '-' or '.'"
        )
    lowered = text.lower()
    if lowered in _WEBHOOK_RESERVED_VAR_NAMES or lowered.startswith(
        _WEBHOOK_RESERVED_VAR_PREFIXES
    ):
        raise ValueError(f"Value name '{text}' is reserved by the workflow")
    return text


def _normalise_webhook_values(
    values: dict[str, Any] | None,
    secret_values: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate callback values and split them into plain and secret sets.

    Names that look sensitive (password, token, secret...) are treated as
    secret even when sent in ``values`` so they never land in logs unredacted.
    """
    plain: dict[str, Any] = {}
    secret: dict[str, str] = {}
    for raw_name, value in (values or {}).items():
        name = _validate_webhook_value_name(raw_name)
        if _is_secret_var(name):
            secret[name] = value if isinstance(value, str) else json.dumps(value)
        else:
            plain[name] = value
    for raw_name, value in (secret_values or {}).items():
        name = _validate_webhook_value_name(raw_name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"Secret value '{name}' must be a string")
        plain.pop(name, None)
        secret[name] = value or ""
    if len(plain) + len(secret) > _WEBHOOK_MAX_VALUES:
        raise ValueError(f"No more than {_WEBHOOK_MAX_VALUES} values may be supplied")
    encoded_size = len(json.dumps(plain, default=str)) + sum(
        len(item) for item in secret.values()
    )
    if encoded_size > _WEBHOOK_MAX_VALUES_BYTES:
        raise ValueError("Callback values are too large")
    return plain, secret


async def _apply_webhook_callback_values(
    *,
    execution_id: int,
    vars_map: dict[str, Any],
    secret_vars: set[str],
) -> None:
    """Load values returned by external scripts via Pause For Webhook callbacks."""
    checkpoints = (
        await workflow_repo.list_external_checkpoints_for_execution_ids([execution_id])
    ).get(execution_id, [])
    for checkpoint in checkpoints:
        if str(checkpoint.get("status") or "") not in {"confirmed", "used"}:
            continue
        _apply_checkpoint_values(
            _checkpoint_callback_payload(checkpoint),
            execution_id=execution_id,
            vars_map=vars_map,
            secret_vars=secret_vars,
        )


def _apply_checkpoint_values(
    payload: Mapping[str, Any],
    *,
    execution_id: int,
    vars_map: dict[str, Any],
    secret_vars: set[str],
) -> None:
    plain_values = payload.get("values")
    if isinstance(plain_values, dict):
        for name, value in plain_values.items():
            vars_map[str(name)] = value
    encrypted_values = payload.get("secret_values_encrypted")
    if isinstance(encrypted_values, dict):
        for name, ciphertext in encrypted_values.items():
            try:
                vars_map[str(name)] = decrypt_secret(str(ciphertext))
            except Exception as exc:  # noqa: BLE001
                log_warning(
                    "Unable to decrypt workflow webhook secret value",
                    execution_id=execution_id,
                    name=str(name),
                    error=str(exc),
                )
                continue
            secret_vars.add(str(name))


def _workflow_webhook_url(webhook_public_id: str) -> str:
    settings = get_settings()
    base_url = (
        str(settings.public_base_url or settings.portal_url or "").strip().rstrip("/")
    )
    webhook_path = f"/api/staff/workflow-webhooks/{webhook_public_id}"
    return f"{base_url}{webhook_path}" if base_url else webhook_path


def _verify_webhook_post_key(checkpoint: dict[str, Any], post_key: str) -> None:
    expected_hash = str(checkpoint.get("webhook_post_key_hash") or "")
    if not expected_hash or not secrets.compare_digest(
        expected_hash, hash_api_key(post_key)
    ):
        raise PermissionError("Invalid webhook POST key")


def _staff_detail_for_external_script(
    staff: dict[str, Any], custom_fields: dict[str, Any]
) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "id": int(staff.get("id") or 0),
        "companyId": int(staff.get("company_id") or 0),
        "firstName": staff.get("first_name"),
        "lastName": staff.get("last_name"),
        "email": staff.get("email"),
        "mobilePhone": staff.get("mobile_phone"),
        "dateOnboarded": _serialise_dt(staff.get("date_onboarded")),
        "dateOffboarded": _serialise_dt(staff.get("date_offboarded")),
        "street": staff.get("street"),
        "city": staff.get("city"),
        "state": staff.get("state"),
        "postcode": staff.get("postcode"),
        "country": staff.get("country"),
        "department": staff.get("department"),
        "jobTitle": staff.get("job_title"),
        "onPremisesSid": _on_premises_sid(staff),
        "orgCompany": staff.get("org_company"),
        "managerName": staff.get("manager_name"),
        "accountAction": staff.get("account_action"),
        "requestNotes": staff.get("request_notes"),
        "requestedAt": _serialise_dt(staff.get("requested_at")),
        "requestedByUserId": _coerce_positive_int(staff.get("requested_by_user_id")),
        "requestedByName": staff.get("requested_by_name"),
        "requestedByEmail": staff.get("requested_by_email"),
        "approvedAt": _serialise_dt(staff.get("approved_at")),
        "customFields": dict(custom_fields or {}),
    }
    if str(staff.get("offboarding_out_of_office") or "").strip() or staff.get(
        "offboarding_email_forward_to"
    ) or staff.get("offboarding_mailbox_grant_emails"):
        grant_emails: list[str] = []
        raw_grant = staff.get("offboarding_mailbox_grant_emails")
        if isinstance(raw_grant, str) and raw_grant.strip():
            try:
                parsed_grant = json.loads(raw_grant)
            except (TypeError, json.JSONDecodeError):
                parsed_grant = []
            if isinstance(parsed_grant, list):
                grant_emails = [str(item) for item in parsed_grant if item]
        elif isinstance(raw_grant, list):
            grant_emails = [str(item) for item in raw_grant if item]
        detail["offboarding"] = {
            "outOfOfficeMessage": staff.get("offboarding_out_of_office"),
            "emailForwardTo": staff.get("offboarding_email_forward_to"),
            "mailboxGrantEmails": grant_emails,
        }
    return detail


async def _with_requested_by_details(staff: dict[str, Any]) -> dict[str, Any]:
    """Fill the requester name/email snapshot for rows created before it existed."""
    if staff.get("requested_by_name") and staff.get("requested_by_email"):
        return staff
    requester_id = _coerce_positive_int(staff.get("requested_by_user_id"))
    if requester_id is None:
        return staff
    name, email = requested_by_details(await user_repo.get_user_by_id(requester_id))
    return {
        **staff,
        "requested_by_name": staff.get("requested_by_name") or name,
        "requested_by_email": staff.get("requested_by_email") or email,
    }


async def list_pending_webhook_checkpoints(
    *,
    webhook_public_id: str,
    post_key: str,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List workflows paused on a Pause For Webhook step for an external script.

    Authenticated by the same per-step POST key used to resume the workflow, so a
    script can only see the workflows it is allowed to resume.
    """
    checkpoints = await workflow_repo.list_pending_external_checkpoints_by_webhook_id(
        webhook_public_id,
        waiting_states=(STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL),
        limit=limit,
    )
    if not checkpoints:
        return []
    for checkpoint in checkpoints:
        _verify_webhook_post_key(checkpoint, post_key)

    staff_ids_by_company: dict[int, list[int]] = {}
    for checkpoint in checkpoints:
        staff_ids_by_company.setdefault(int(checkpoint["company_id"]), []).append(
            int(checkpoint["staff_id"])
        )
    custom_fields_by_staff: dict[int, dict[str, Any]] = {}
    for company_id, staff_ids in staff_ids_by_company.items():
        custom_fields_by_staff.update(
            await staff_custom_fields_repo.get_all_staff_field_values(
                company_id, staff_ids
            )
        )
    company_names: dict[int, str | None] = {}
    for company_id in staff_ids_by_company:
        company = await company_repo.get_company_by_id(company_id)
        company_names[company_id] = (company or {}).get("name")

    webhook_url = _workflow_webhook_url(webhook_public_id)
    items: list[dict[str, Any]] = []
    for checkpoint in checkpoints:
        staff_id = int(checkpoint["staff_id"])
        staff = await staff_repo.get_staff_by_id(staff_id)
        if not staff:
            continue
        staff = await _with_requested_by_details(staff)
        company_id = int(checkpoint["company_id"])
        items.append(
            {
                "executionId": int(checkpoint["execution_id"]),
                "companyId": company_id,
                "companyName": company_names.get(company_id),
                "staffId": staff_id,
                "direction": str(
                    checkpoint.get("execution_direction") or DIRECTION_ONBOARDING
                ),
                "workflowKey": checkpoint.get("execution_workflow_key"),
                "state": checkpoint.get("execution_state"),
                "stepName": _external_checkpoint_step_name(
                    {"current_step": checkpoint.get("execution_current_step")}
                ),
                "pausedAt": _serialise_dt(checkpoint.get("created_at")),
                "requestedAt": _serialise_dt(checkpoint.get("execution_requested_at")),
                "requestedByName": staff.get("requested_by_name"),
                "requestedByEmail": staff.get("requested_by_email"),
                "onPremisesSid": _on_premises_sid(staff),
                "terminationAt": (
                    _termination_at_utc(staff)
                    if str(checkpoint.get("execution_direction") or "")
                    == DIRECTION_OFFBOARDING
                    else None
                ),
                "resumeUrl": webhook_url,
                "staff": _staff_detail_for_external_script(
                    staff, custom_fields_by_staff.get(staff_id, {})
                ),
            }
        )
    return items


def _execution_waits_on_checkpoint(
    execution: Mapping[str, Any], checkpoint: Mapping[str, Any]
) -> bool:
    """True when the execution is paused on the webhook step of ``checkpoint``.

    Checkpoints from before steps were recorded on them resume as they always did."""
    step_name = str(checkpoint.get("step_name") or "").strip()
    if not step_name:
        return True
    state = str(execution.get("state") or "").strip().lower()
    if state not in {STATE_WAITING_EXTERNAL, STATE_OFFBOARDING_WAITING_EXTERNAL}:
        return False
    return _external_checkpoint_step_name(dict(execution)) == step_name


async def confirm_webhook_checkpoint_and_resume(
    *,
    webhook_public_id: str,
    post_key: str,
    source: str,
    callback_payload: dict[str, Any] | None,
    company_id: int | None = None,
    staff_id: int | None = None,
    values: dict[str, Any] | None = None,
    secret_values: dict[str, Any] | None = None,
    outcome: str = WEBHOOK_OUTCOME_SUCCESS,
    error_message: str | None = None,
) -> dict[str, Any]:
    outcome = str(outcome or WEBHOOK_OUTCOME_SUCCESS).strip().lower()
    if outcome not in {WEBHOOK_OUTCOME_SUCCESS, WEBHOOK_OUTCOME_FAILED}:
        raise ValueError("outcome must be 'success' or 'failed'")
    plain_values, secret_value_map = _normalise_webhook_values(values, secret_values)
    checkpoint = await workflow_repo.get_pending_external_checkpoint_by_webhook_id(
        webhook_public_id=webhook_public_id,
        company_id=company_id,
        staff_id=staff_id,
    )
    if not checkpoint:
        raise ValueError("Invalid or already completed webhook URL")
    try:
        _verify_webhook_post_key(checkpoint, post_key)
    except PermissionError as exc:
        raise ValueError(str(exc)) from exc
    company_id = int(checkpoint["company_id"])
    staff_id = int(checkpoint["staff_id"])
    execution_id = int(checkpoint["execution_id"])
    stored_payload: dict[str, Any] = {
        "payload": callback_payload or {},
        "outcome": outcome,
        "values": plain_values,
        "secret_values_encrypted": {
            name: encrypt_secret(value) for name, value in secret_value_map.items()
        },
    }
    if error_message:
        stored_payload["error"] = error_message
    await workflow_repo.confirm_external_checkpoint(
        int(checkpoint["id"]),
        source=source[:128],
        callback_timestamp=_utc_now_naive(),
        proof_reference_id=webhook_public_id,
        payload_hash=None,
        callback_payload=stored_payload,
        confirmed_by_api_key_id=None,
    )
    await audit_service.log_action(
        user_id=None,
        action="staff.workflow.webhook_confirmed",
        entity_type="staff",
        entity_id=staff_id,
        metadata={
            "company_id": company_id,
            "execution_id": execution_id,
            "webhook_public_id": webhook_public_id,
            "outcome": outcome,
            "value_names": sorted([*plain_values, *secret_value_map]),
        },
    )
    execution = await workflow_repo.get_execution_by_id(execution_id) or {
        "id": execution_id
    }
    if not _execution_waits_on_checkpoint(execution, checkpoint) or (
        checkpoint.get("step_name")
        and not await workflow_repo.mark_external_checkpoint_used(int(checkpoint["id"]))
    ):
        # Called before the workflow reached this webhook step, usually by a
        # Run Script step's own script: keep the call and let the step use it
        # once the script has finished and the workflow gets there.
        log_info(
            "Workflow webhook call held until its step is reached",
            execution_id=execution_id,
            step_name=checkpoint.get("step_name"),
            outcome=outcome,
        )
        return {
            "state": "held",
            "execution_id": execution_id,
            "company_id": company_id,
            "staff_id": staff_id,
        }
    step_response = {
        "webhook_public_id": webhook_public_id,
        "outcome": outcome,
        "values": {
            **plain_values,
            **{name: "***redacted***" for name in secret_value_map},
        },
    }
    forced_failure: WorkflowStepError | None = None
    if outcome == WEBHOOK_OUTCOME_FAILED:
        step_name = _external_checkpoint_step_name(execution)
        error_text = (
            str(error_message or "").strip()
            or "External script reported failure via workflow webhook"
        )
        await workflow_repo.append_step_log(
            execution_id=execution_id,
            step_name=step_name,
            status="failed",
            attempt=1,
            request_payload={"source": source, "current_step": execution.get("current_step")},
            response_payload=step_response,
            error_message=error_text,
        )
        forced_failure = WorkflowStepError(
            error_text,
            step_name=step_name,
            request_payload={"source": source, "outcome": outcome},
        )
    else:
        await _mark_external_checkpoint_step_success(
            execution_record=execution,
            source=source,
            response_payload=step_response,
        )
    result = await resume_staff_onboarding_workflow_after_external_confirmation(
        company_id=company_id,
        staff_id=staff_id,
        execution_id=execution_id,
        initiated_by_user_id=None,
        forced_failure=forced_failure,
        wait_seconds=CLAIM_WAIT_SECONDS,
    )
    result.setdefault("company_id", company_id)
    result.setdefault("staff_id", staff_id)
    return result
