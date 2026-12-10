"""Customer satisfaction (CSAT) surveys for resolved tickets.

Survey rule sets decide which resolved or closed tickets are surveyed: a
ticket is surveyed only when it matches an enabled rule set, and never when
its company is on the "Don't survey these companies" list. The first matching
rule set decides the share of its tickets surveyed and how long after the
resolution the survey is sent. A background job then emails the requester a
one-question survey ("How satisfied were you?", 1-5). Every way a ticket can
be resolved (technician pages, the API, bulk actions, automations, email) is
covered because the job looks for resolved tickets rather than hooking each
path. Each ticket gets at most one survey, and only tickets resolved after
surveys were switched on are sent one.

The email's rating links open a page where the requester confirms the rating
and may add a comment. Opening a link never records a rating on its own, so
mail scanners that follow links cannot answer the survey. Only the SHA-256
hash of each link's token is stored.

A response is posted to the ticket as an internal note and fires the
``tickets.csat_received`` automation event. A rating at or below the low-score
threshold opens a follow-up on the CSAT page until a technician marks it done.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from loguru import logger

from app.core.config import get_settings as get_app_settings
from app.repositories import csat as csat_repo

SURVEY_TEMPLATE_SLUG = "ticket-csat-survey"
SURVEY_SUBJECT_TEMPLATE_SLUG = "ticket-csat-survey-subject"
EVENT_NAME = "tickets.csat_received"

RATING_LABELS: dict[int, str] = {
    5: "Very satisfied",
    4: "Satisfied",
    3: "Neutral",
    2: "Dissatisfied",
    1: "Very dissatisfied",
}
SATISFIED_MIN_RATING = 4
MAX_COMMENT_LENGTH = 2000

DEFAULT_DELAY_MINUTES = 60
MAX_DELAY_MINUTES = 7 * 24 * 60
DEFAULT_EXPIRY_DAYS = 14
MAX_EXPIRY_DAYS = 90
DEFAULT_LOW_SCORE_THRESHOLD = 2
DEFAULT_SEND_PERCENTAGE = 100
# Tickets resolved longer ago than this are never surveyed, so turning surveys
# on (or recovering from an outage) does not email a backlog of old tickets.
SEND_WINDOW = timedelta(days=7)
BATCH_SIZE = 50
JOB_INTERVAL_SECONDS = 300
JOB_STARTUP_DELAY_SECONDS = 90

_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,64}")

DEFAULT_SUBJECT = "How did we do? Ticket {{ ticket.number }}: {{ ticket.subject }}"
DEFAULT_BODY = (
    "<p>Hi {{ recipient.first_name }},</p><p>We recently resolved ticket {{ ticket.number }}: "
    "<strong>{{ ticket.subject }}</strong>. How satisfied were you with the support you received?</p>"
    '<p><a href="{{ survey.link_5 }}">Very satisfied</a> &middot; <a href="{{ survey.link_4 }}">Satisfied</a> '
    '&middot; <a href="{{ survey.link_3 }}">Neutral</a> &middot; <a href="{{ survey.link_2 }}">Dissatisfied</a> '
    '&middot; <a href="{{ survey.link_1 }}">Very dissatisfied</a></p>'
    "<p>It takes a few seconds, and you can add a comment on the next page. "
    "This link works until {{ survey.expires }}.</p><p>Thank you,<br>{{ app.name }}</p>"
)


class SurveyUnavailable(Exception):
    """The survey link is unknown, expired or already answered (``str(exc)`` is the state)."""


@dataclass(frozen=True)
class CsatSettings:
    enabled: bool = False
    low_score_threshold: int = DEFAULT_LOW_SCORE_THRESHOLD
    expiry_days: int = DEFAULT_EXPIRY_DAYS
    enabled_at: datetime | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_naive_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, str) and value:
        try:
            return _as_naive_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _clamp(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def survey_url(token: str, rating: int | None = None) -> str:
    base = str(get_app_settings().portal_url or "").rstrip("/")
    url = f"{base}/csat/{token}"
    return f"{url}?rating={rating}" if rating else url


def parse_rating(value: Any) -> int | None:
    try:
        rating = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return rating if rating in RATING_LABELS else None


def is_satisfied(rating: int | None) -> bool:
    return rating is not None and rating >= SATISFIED_MIN_RATING


def csat_percent(satisfied: int, responses: int) -> int | None:
    """Share of responses rated 4 or 5, the usual CSAT score."""

    if responses <= 0:
        return None
    return round(100 * satisfied / responses)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


async def load_settings() -> CsatSettings:
    row = await csat_repo.get_settings()
    if not row:
        return CsatSettings()
    return CsatSettings(
        enabled=bool(row.get("enabled")),
        low_score_threshold=_clamp(
            row.get("low_score_threshold"), default=DEFAULT_LOW_SCORE_THRESHOLD, low=0, high=4
        ),
        expiry_days=_clamp(row.get("expiry_days"), default=DEFAULT_EXPIRY_DAYS, low=1, high=MAX_EXPIRY_DAYS),
        enabled_at=_as_naive_utc(row.get("enabled_at")),
    )


def parse_settings_form(form: Mapping[str, Any], current: CsatSettings) -> CsatSettings:
    enabled = str(form.get("enabled") or "").lower() in {"1", "true", "on", "yes"}
    enabled_at = current.enabled_at if current.enabled else None
    if enabled and enabled_at is None:
        enabled_at = _utcnow()
    return CsatSettings(
        enabled=enabled,
        low_score_threshold=_clamp(
            form.get("low_score_threshold"), default=current.low_score_threshold, low=0, high=4
        ),
        expiry_days=_clamp(form.get("expiry_days"), default=current.expiry_days, low=1, high=MAX_EXPIRY_DAYS),
        enabled_at=enabled_at if enabled else None,
    )


async def save_settings(settings: CsatSettings, excluded_company_ids: list[int]) -> None:
    await csat_repo.save_settings(
        enabled=settings.enabled,
        low_score_threshold=settings.low_score_threshold,
        expiry_days=settings.expiry_days,
        enabled_at=settings.enabled_at,
    )
    await csat_repo.replace_excluded_companies(excluded_company_ids)


# ---------------------------------------------------------------------------
# Who gets a survey: rule sets and the send percentage
# ---------------------------------------------------------------------------
#
# A rule set is a named group of conditions that must all match. Conditions
# are stored as a ticket automation filter (the same JSON the automation
# trigger filters use, e.g. {"all": [{"match": {"ticket.category": "Printers"}}]})
# and are checked with the automation filter matcher against the resolved
# ticket's automation context, plus its SLA outcome. A ticket is surveyed only
# when it matches an enabled rule set; the first match (in list order) decides
# what share of those tickets is surveyed and how long after the resolution
# the survey waits. With no enabled rule set no survey is sent, and tickets of
# companies on the "Don't survey these companies" list are never surveyed.

MAX_RULE_SET_NAME_LENGTH = 120
MAX_RULE_SET_DESCRIPTION_LENGTH = 255
MAX_CONDITIONS = 20
# The rule set itself is one group; groups inside it can hold one more level.
MAX_GROUP_DEPTH = 3
MAX_CONDITION_VALUE_LENGTH = 500
MAX_CONDITIONS_JSON_LENGTH = 20000

_FIELD_PATH_PATTERN = re.compile(r"^ticket(?:\.[A-Za-z0-9_]+){1,7}$")

TEXT_OPERATORS = (
    "equals", "not_equals", "contains", "not_contains", "starts_with", "ends_with", "in", "not_in", "regex",
)
NUMBER_OPERATORS = (
    "equals", "not_equals", "greater_than", "greater_than_or_equal", "less_than", "less_than_or_equal",
)
CHOICE_OPERATORS = ("equals", "not_equals", "in", "not_in")
BOOLEAN_OPERATORS = ("equals",)
_COMPARISON_OPERATORS = ("greater_than", "greater_than_or_equal", "less_than", "less_than_or_equal")
# Fields typed in by path ("Other automation field") can be compared as text or numbers.
CUSTOM_OPERATORS = TEXT_OPERATORS + _COMPARISON_OPERATORS

OPERATOR_LABELS: dict[str, str] = {
    "equals": "is",
    "not_equals": "is not",
    "contains": "contains",
    "not_contains": "does not contain",
    "starts_with": "starts with",
    "ends_with": "ends with",
    "in": "is one of",
    "not_in": "is not one of",
    "regex": "matches the pattern",
    "greater_than": "is more than",
    "greater_than_or_equal": "is at least",
    "less_than": "is less than",
    "less_than_or_equal": "is at most",
}
# Shown beside the comparison names in the builder's menu.
OPERATOR_SYMBOLS: dict[str, str] = {
    "greater_than": ">", "greater_than_or_equal": "≥", "less_than": "<", "less_than_or_equal": "≤",
}

# The automation filter key each operator is stored under ("match" is equals).
_OPERATOR_FILTER_KEYS: dict[str, str] = {op: ("match" if op == "equals" else op) for op in OPERATOR_LABELS}
_FILTER_KEY_OPERATORS: dict[str, str] = {
    **{key: op for op, key in _OPERATOR_FILTER_KEYS.items()},
    "gt": "greater_than", "gte": "greater_than_or_equal", "lt": "less_than", "lte": "less_than_or_equal",
}

_TYPE_OPERATORS: dict[str, tuple[str, ...]] = {
    "text": TEXT_OPERATORS,
    "number": NUMBER_OPERATORS,
    "choice": CHOICE_OPERATORS,
    "boolean": BOOLEAN_OPERATORS,
    "custom": CUSTOM_OPERATORS,
}

# The fields offered in the rule builder: the ticket automation filter fields
# that make sense for a resolved ticket, plus its SLA outcome. Any other
# ``ticket.…`` automation field can still be entered as a custom field.
CONDITION_FIELDS: tuple[dict[str, Any], ...] = (
    {"path": "ticket.category", "label": "Category", "type": "text", "group": "Ticket", "suggest": "categories"},
    {"path": "ticket.subject", "label": "Subject", "type": "text", "group": "Ticket"},
    {"path": "ticket.body", "label": "Description", "type": "text", "group": "Ticket"},
    {
        "path": "ticket.priority", "label": "Priority", "type": "choice", "group": "Ticket",
        "options": [["low", "Low"], ["normal", "Normal"], ["high", "High"], ["urgent", "Urgent"]],
    },
    {
        "path": "ticket.status", "label": "Status", "type": "choice", "group": "Ticket",
        "options": [["resolved", "Resolved"], ["closed", "Closed"]],
    },
    {"path": "ticket.labels", "label": "Labels", "type": "text", "group": "Ticket"},
    {"path": "ticket.external_reference", "label": "External reference", "type": "text", "group": "Ticket"},
    {"path": "ticket.age_days", "label": "Age (days)", "type": "number", "group": "Ticket"},
    {"path": "ticket.company_id", "label": "Company", "type": "choice", "group": "Company", "suggest": "companies"},
    {"path": "ticket.company_name", "label": "Company name", "type": "text", "group": "Company"},
    {"path": "ticket.company.is_vip", "label": "VIP company", "type": "boolean", "group": "Company"},
    {"path": "ticket.company.require_po", "label": "Company requires a purchase order", "type": "boolean", "group": "Company"},
    {"path": "ticket.company.is_demo", "label": "Demo company", "type": "boolean", "group": "Company"},
    {"path": "ticket.company.payment_method", "label": "Company payment method", "type": "text", "group": "Company"},
    {"path": "ticket.company.invoice_due_days", "label": "Company invoice due days", "type": "number", "group": "Company"},
    {"path": "ticket.company.email_domains", "label": "Company email domains", "type": "text", "group": "Company"},
    {"path": "ticket.company.address", "label": "Company address", "type": "text", "group": "Company"},
    {"path": "ticket.requester_email", "label": "Requester email", "type": "text", "group": "People"},
    {"path": "ticket.requester_display_name", "label": "Requester name", "type": "text", "group": "People"},
    {"path": "ticket.assigned_user_email", "label": "Technician email", "type": "text", "group": "People"},
    {"path": "ticket.assigned_user_display_name", "label": "Technician name", "type": "text", "group": "People"},
    {"path": "ticket.has_billable_time", "label": "Has billable time", "type": "boolean", "group": "Time and billing"},
    {"path": "ticket.billable_minutes", "label": "Billable time (minutes)", "type": "number", "group": "Time and billing"},
    {"path": "ticket.non_billable_minutes", "label": "Non-billable time (minutes)", "type": "number", "group": "Time and billing"},
    {"path": "ticket.total_minutes", "label": "Total time (minutes)", "type": "number", "group": "Time and billing"},
    {"path": "ticket.has_expenses", "label": "Has unbilled expenses", "type": "boolean", "group": "Time and billing"},
    {"path": "ticket.expense_total", "label": "Unbilled expense total", "type": "number", "group": "Time and billing"},
    {"path": "ticket.sla_breached", "label": "SLA breached", "type": "boolean", "group": "SLA"},
    {"path": "ticket.sla.response_breached", "label": "Response SLA breached", "type": "boolean", "group": "SLA"},
    {"path": "ticket.sla.resolution_breached", "label": "Resolution SLA breached", "type": "boolean", "group": "SLA"},
    {
        "path": "ticket.sla.state", "label": "SLA outcome", "type": "choice", "group": "SLA",
        "options": [["met", "Met"], ["breached", "Breached"], ["not_applicable", "No SLA"]],
    },
    {"path": "ticket.has_sla", "label": "Has an SLA", "type": "boolean", "group": "SLA"},
    {"path": "ticket.has_attachments", "label": "Has attachments", "type": "boolean", "group": "Work"},
    {"path": "ticket.has_tasks", "label": "Has tasks", "type": "boolean", "group": "Work"},
    {"path": "ticket.linked_asset_count", "label": "Linked assets", "type": "number", "group": "Work"},
)
_FIELDS_BY_PATH: dict[str, dict[str, Any]] = {field["path"]: field for field in CONDITION_FIELDS}


class RuleSetError(ValueError):
    """A rule set could not be saved; ``str(exc)`` says why in plain English."""


def _field_type(path: str) -> str:
    field = _FIELDS_BY_PATH.get(path)
    return str(field["type"]) if field else "custom"


def _typed_value(field_type: str, operator: str, raw: Any) -> Any:
    if field_type == "boolean":
        text = str(raw).strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True
        if text in {"false", "0", "no", "off"}:
            return False
        raise RuleSetError("Choose Yes or No for each yes/no condition.")
    if isinstance(raw, list):
        items = [str(item).strip() for item in raw if str(item).strip()]
        text = ", ".join(items)
    else:
        text = str(raw if raw is not None else "").strip()
    if not text:
        raise RuleSetError("Give every condition a value.")
    if len(text) > MAX_CONDITION_VALUE_LENGTH:
        raise RuleSetError(f"Condition values can be at most {MAX_CONDITION_VALUE_LENGTH} characters.")
    if field_type == "number":
        try:
            number = float(text)
        except ValueError as exc:
            raise RuleSetError("Use a number for number conditions.") from exc
        return int(number) if number.is_integer() else number
    if field_type == "choice":
        # Ids (company) compare as numbers; a list compares item by item.
        items: list[Any] = [int(part) if part.isdigit() else part for part in
                            (piece.strip() for piece in text.split(",")) if part]
        return items if operator in {"in", "not_in"} else items[0]
    if operator == "regex":
        try:
            re.compile(text)
        except re.error as exc:
            raise RuleSetError("One of the patterns is not a valid regular expression.") from exc
    return text


def _condition_node(row: Mapping[str, Any]) -> dict[str, Any]:
    path = str(row.get("field") or "").strip()
    if not _FIELD_PATH_PATTERN.fullmatch(path):
        raise RuleSetError("Choose a ticket field for every condition.")
    field_type = _field_type(path)
    operator = str(row.get("operator") or "equals").strip()
    if operator not in _TYPE_OPERATORS[field_type]:
        raise RuleSetError("One of the conditions uses a comparison that does not suit its field.")
    if field_type == "custom" and operator in _COMPARISON_OPERATORS:
        value = _typed_value("number", operator, row.get("value"))
    else:
        value = _typed_value(field_type, operator, row.get("value"))
    return {_OPERATOR_FILTER_KEYS[operator]: {path: value}}


def _is_group(node: Any) -> bool:
    return isinstance(node, Mapping) and isinstance(node.get("items"), list) and "field" not in node


def _group_node(group: Mapping[str, Any], *, depth: int, counter: list[int]) -> dict[str, Any]:
    match = str(group.get("match") or "all").strip().lower()
    if match not in {"all", "any"}:
        raise RuleSetError("Each group must match all or any of its conditions.")
    items = group.get("items")
    if not isinstance(items, list):
        raise RuleSetError("The conditions could not be read. Reload the page and try again.")
    nodes: list[dict[str, Any]] = []
    for item in items:
        if _is_group(item):
            if depth >= MAX_GROUP_DEPTH:
                raise RuleSetError(f"Groups can be nested at most {MAX_GROUP_DEPTH - 1} levels deep.")
            if not item["items"]:
                raise RuleSetError("Add a condition to every group, or remove the empty group.")
            nodes.append(_group_node(item, depth=depth + 1, counter=counter))
        elif isinstance(item, Mapping):
            counter[0] += 1
            if counter[0] > MAX_CONDITIONS:
                raise RuleSetError(f"A rule set can have at most {MAX_CONDITIONS} conditions.")
            nodes.append(_condition_node(item))
        else:
            raise RuleSetError("The conditions could not be read. Reload the page and try again.")
    return {match: nodes}


def conditions_from_tree(tree: Any) -> dict[str, Any]:
    """Turn a builder tree (``match`` all/any with nested ``items``) into an automation filter.

    A condition is ``{"field", "operator", "value"}``; a group is
    ``{"match": "all"|"any", "items": [...]}`` and may hold further groups.
    """

    if tree in (None, "", []):
        return {}
    if isinstance(tree, list):
        tree = {"match": "all", "items": tree}
    if not _is_group(tree):
        raise RuleSetError("The conditions could not be read. Reload the page and try again.")
    if not tree["items"]:
        return {}
    return _group_node(tree, depth=1, counter=[0])


def conditions_from_rows(rows: Any) -> dict[str, Any]:
    """Turn builder rows (``field``/``operator``/``value``) into an "all" automation filter."""

    if rows in (None, ""):
        return {}
    if not isinstance(rows, list):
        raise RuleSetError("The conditions could not be read. Reload the page and try again.")
    return conditions_from_tree({"match": "all", "items": rows})


def _row_from_node(node: Any) -> dict[str, Any] | None:
    if not isinstance(node, Mapping) or len(node) != 1:
        return None
    key, comparison = next(iter(node.items()))
    operator = _FILTER_KEY_OPERATORS.get(str(key))
    if operator is None or not isinstance(comparison, Mapping) or len(comparison) != 1:
        return None
    path, value = next(iter(comparison.items()))
    if not _FIELD_PATH_PATTERN.fullmatch(str(path)) or isinstance(value, Mapping):
        return None
    if operator not in _TYPE_OPERATORS[_field_type(str(path))]:
        return None
    if isinstance(value, list):
        if operator not in {"in", "not_in"} or any(isinstance(item, (Mapping, list)) for item in value):
            return None
        value = ", ".join(str(item) for item in value)
    if isinstance(value, bool):
        value = "true" if value else "false"
    return {"field": str(path), "operator": operator, "value": "" if value is None else str(value)}


def _tree_from_node(node: Any, *, depth: int) -> dict[str, Any] | None:
    if not isinstance(node, Mapping) or len(node) != 1:
        return None
    key = next(iter(node))
    if key not in {"all", "any"}:
        return None
    children = node[key]
    if not isinstance(children, list) or not children:
        return None
    items: list[dict[str, Any]] = []
    for child in children:
        if isinstance(child, Mapping) and len(child) == 1 and next(iter(child)) in {"all", "any"}:
            if depth >= MAX_GROUP_DEPTH:
                return None
            group = _tree_from_node(child, depth=depth + 1)
            if group is None:
                return None
            items.append(group)
        else:
            row = _row_from_node(child)
            if row is None:
                return None
            items.append(row)
    return {"match": key, "items": items}


def _count_conditions(tree: Mapping[str, Any]) -> int:
    return sum(_count_conditions(item) if _is_group(item) else 1 for item in tree["items"])


def tree_from_conditions(conditions: Any) -> dict[str, Any] | None:
    """The builder tree for a stored filter, or ``None`` when the builder cannot show it."""

    if not conditions:
        return {"match": "all", "items": []}
    if not isinstance(conditions, Mapping):
        return None
    if len(conditions) == 1 and next(iter(conditions)) in {"all", "any"}:
        tree = _tree_from_node(conditions, depth=1)
    else:
        row = _row_from_node(conditions)
        tree = {"match": "all", "items": [row]} if row else None
    if tree is None or _count_conditions(tree) > MAX_CONDITIONS:
        return None
    return tree


def rows_from_conditions(conditions: Any) -> list[dict[str, Any]] | None:
    """Flat builder rows for a stored "all" filter, or ``None`` when it has groups or "any"."""

    tree = tree_from_conditions(conditions)
    if tree is None or tree["match"] != "all" or any(_is_group(item) for item in tree["items"]):
        return None
    return list(tree["items"])


def validate_conditions(conditions: Any) -> dict[str, Any]:
    """Accept a builder tree, builder rows or an automation filter object (as the API may send)."""

    if isinstance(conditions, list) or conditions in (None, ""):
        return conditions_from_rows(conditions)
    if not isinstance(conditions, Mapping):
        raise RuleSetError("Conditions must be a list of conditions or an automation filter object.")
    if _is_group(conditions):
        return conditions_from_tree(conditions)
    try:
        encoded = json.dumps(conditions)
    except (TypeError, ValueError) as exc:
        raise RuleSetError("Conditions must be plain JSON.") from exc
    if len(encoded) > MAX_CONDITIONS_JSON_LENGTH:
        raise RuleSetError("The conditions are too long.")
    tree = tree_from_conditions(conditions)
    if tree is not None:
        return conditions_from_tree(tree)
    return json.loads(encoded)


def describe_condition(row: Mapping[str, Any], *, company_names: Mapping[int, str] | None = None) -> str:
    path = str(row.get("field") or "")
    field = _FIELDS_BY_PATH.get(path)
    label = field["label"] if field else path.removeprefix("ticket.")
    operator = str(row.get("operator") or "equals")
    value = str(row.get("value") or "")
    if field and field["type"] == "boolean":
        return f"{label}: {'yes' if value.lower() in {'true', '1', 'yes', 'on'} else 'no'}"
    if field and field.get("options"):
        names = {str(option[0]): option[1] for option in field["options"]}
        value = ", ".join(names.get(part.strip(), part.strip()) for part in value.split(","))
    elif path == "ticket.company_id" and company_names:
        value = ", ".join(
            company_names.get(int(part), part.strip()) if part.strip().isdigit() else part.strip()
            for part in value.split(",")
        )
    return f"{label} {OPERATOR_LABELS.get(operator, operator)} “{value}”"


def _describe_item(item: Mapping[str, Any], company_names: Mapping[int, str] | None, *, nested: bool) -> str:
    if not _is_group(item):
        return describe_condition(item, company_names=company_names)
    joiner = " and " if item.get("match") != "any" else " or "
    text = joiner.join(_describe_item(child, company_names, nested=True) for child in item["items"])
    return f"({text})" if nested and len(item["items"]) > 1 else text


def describe_rule_set(rule_set: Mapping[str, Any], *, company_names: Mapping[int, str] | None = None) -> list[str]:
    """Short plain-English lines for a rule set: one per "and" part, or one line of "or" choices."""

    tree = tree_from_conditions(rule_set.get("conditions"))
    if tree is None:
        return ["Advanced conditions set through the API"]
    if not tree["items"]:
        return ["Every resolved ticket"]
    if tree["match"] == "any" and len(tree["items"]) > 1:
        return [_describe_item(tree, company_names, nested=False)]
    return [_describe_item(item, company_names, nested=True) for item in tree["items"]]


@dataclass(frozen=True)
class RuleSetInput:
    name: str
    description: str | None
    enabled: bool
    conditions: dict[str, Any]
    send_percentage: int
    delay_minutes: int


def _whole_number(value: Any, *, low: int, high: int, default: int, message: str) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise RuleSetError(message) from exc
    if not low <= number <= high:
        raise RuleSetError(message)
    return number


def parse_rule_set(
    *,
    name: Any,
    description: Any,
    enabled: Any,
    conditions: Any,
    send_percentage: Any,
    delay_minutes: Any,
) -> RuleSetInput:
    clean_name = " ".join(str(name or "").split())
    if not clean_name:
        raise RuleSetError("Give the rule set a name.")
    if len(clean_name) > MAX_RULE_SET_NAME_LENGTH:
        raise RuleSetError(f"Rule set names can be at most {MAX_RULE_SET_NAME_LENGTH} characters.")
    clean_description = " ".join(str(description or "").split())[:MAX_RULE_SET_DESCRIPTION_LENGTH] or None
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in {"1", "true", "on", "yes"}
    return RuleSetInput(
        name=clean_name,
        description=clean_description,
        enabled=bool(enabled),
        conditions=validate_conditions(conditions),
        send_percentage=_whole_number(
            send_percentage, low=0, high=100, default=DEFAULT_SEND_PERCENTAGE,
            message="The share surveyed must be a whole number from 0 to 100.",
        ),
        delay_minutes=_whole_number(
            delay_minutes, low=0, high=MAX_DELAY_MINUTES, default=DEFAULT_DELAY_MINUTES,
            message="The wait before sending must be from 0 minutes to 7 days.",
        ),
    )


def parse_rule_set_form(form: Mapping[str, Any]) -> RuleSetInput:
    raw = str(form.get("conditions_json") or "").strip()
    try:
        rows = json.loads(raw) if raw else []
    except ValueError as exc:
        raise RuleSetError("The conditions could not be read. Reload the page and try again.") from exc
    return parse_rule_set(
        name=form.get("name"),
        description=form.get("description"),
        enabled=form.get("enabled"),
        conditions=rows,
        send_percentage=form.get("send_percentage"),
        delay_minutes=form.get("delay_minutes"),
    )


def describe_delay(minutes: Any) -> str:
    """A wait in plain English: "straight away", "45 minutes", "2 hours", "1 day 6 hours"."""

    try:
        total = max(0, int(minutes))
    except (TypeError, ValueError):
        total = DEFAULT_DELAY_MINUTES
    if total == 0:
        return "straight away"
    parts = []
    for size, unit in ((1440, "day"), (60, "hour"), (1, "minute")):
        count, total = divmod(total, size)
        if count:
            parts.append(f"{count} {unit}{'' if count == 1 else 's'}")
    return " ".join(parts[:2])


@dataclass(frozen=True)
class Selection:
    selected: bool
    reason: str
    rule_set_id: int | None = None
    percentage: int = 0
    delay_minutes: int = DEFAULT_DELAY_MINUTES


def _roll() -> int:
    """A random whole number from 0 to 99."""

    return secrets.randbelow(100)


def _sampled(percentage: int, roll: int | None) -> bool:
    if percentage >= 100:
        return True
    if percentage <= 0:
        return False
    return (roll if roll is not None else _roll()) < percentage


def choose(
    context: Mapping[str, Any] | None,
    rule_sets: list[Mapping[str, Any]],
    *,
    company_excluded: bool = False,
    roll: int | None = None,
) -> Selection:
    """Decide whether a resolved ticket gets a survey, and how long it waits."""

    from app.services import automations as automations_service

    if company_excluded:
        return Selection(False, "Its company is not surveyed.")
    for rule in rule_sets:
        if not rule.get("enabled"):
            continue
        if not automations_service._filters_match(rule.get("conditions") or None, context or {}):
            continue
        percentage = rule.get("send_percentage")
        percentage = DEFAULT_SEND_PERCENTAGE if percentage is None else int(percentage)
        delay = rule.get("delay_minutes")
        delay = DEFAULT_DELAY_MINUTES if delay is None else int(delay)
        name = rule.get("name") or "a rule set"
        if _sampled(percentage, roll):
            return Selection(True, f"Matched {name}", int(rule["id"]), percentage, delay)
        return Selection(
            False, f"Matched {name}, but was not picked ({percentage}% of its tickets are surveyed).",
            int(rule["id"]), percentage, delay,
        )
    return Selection(False, "Did not match any survey rule set.")


_COMPANY_FLAG_FIELDS = ("is_vip", "require_po", "is_demo", "archived")
_COMPANY_TEXT_FIELDS = ("name", "address", "phone", "payment_method")


def company_rule_values(company: Any) -> dict[str, Any] | None:
    """The company values rules can test: yes/no flags as booleans, and no integration secrets."""

    if not isinstance(company, Mapping):
        return None
    values: dict[str, Any] = {"id": company.get("id")}
    for key in _COMPANY_FLAG_FIELDS:
        raw = company.get(key)
        values[key] = raw.strip().lower() in {"1", "true", "yes"} if isinstance(raw, str) else bool(raw)
    for key in _COMPANY_TEXT_FIELDS:
        values[key] = company.get(key)
    due_days = company.get("invoice_due_days")
    values["invoice_due_days"] = int(due_days) if str(due_days or "").strip().isdigit() else None
    domains = company.get("email_domains")
    values["email_domains"] = [str(domain) for domain in domains] if isinstance(domains, (list, tuple)) else []
    return values


async def ticket_rule_context(ticket_id: int, *, now: datetime | None = None) -> dict[str, Any]:
    """The automation filter context for a resolved ticket, plus its SLA outcome."""

    from app.repositories import tickets as tickets_repo
    from app.services import automations as automations_service
    from app.services import slas as sla_service
    from app.services import tickets as tickets_service

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        return {}
    checked_at = (now or _utcnow()).replace(tzinfo=timezone.utc)
    record = dict(await tickets_service._enrich_ticket_context(ticket))
    record = automations_service._attach_ticket_age_context(record, now=checked_at)
    sla = dict((await sla_service.statuses_for_tickets([ticket_id])).get(ticket_id) or {})
    sla.setdefault("state", "not_applicable")
    sla["response_breached"] = bool(sla.get("response_breached"))
    sla["resolution_breached"] = bool(sla.get("resolution_breached"))
    record["sla"] = sla
    record["has_sla"] = sla["state"] != "not_applicable"
    record["sla_breached"] = sla["response_breached"] or sla["resolution_breached"]
    record["has_billable_time"] = int(record.get("billable_minutes") or 0) > 0
    record["company"] = company_rule_values(record.get("company"))
    return {"ticket": record}


async def list_rule_sets() -> list[dict[str, Any]]:
    return await csat_repo.list_rule_sets()


async def create_rule_set(rule_set: RuleSetInput) -> int:
    return await csat_repo.create_rule_set(
        name=rule_set.name,
        description=rule_set.description,
        enabled=rule_set.enabled,
        conditions=rule_set.conditions,
        send_percentage=rule_set.send_percentage,
        delay_minutes=rule_set.delay_minutes,
    )


async def update_rule_set(rule_set_id: int, rule_set: RuleSetInput) -> None:
    await csat_repo.update_rule_set(
        rule_set_id,
        name=rule_set.name,
        description=rule_set.description,
        enabled=rule_set.enabled,
        conditions=rule_set.conditions,
        send_percentage=rule_set.send_percentage,
        delay_minutes=rule_set.delay_minutes,
    )


async def move_rule_set(rule_set_id: int, direction: str) -> bool:
    rule_sets = await csat_repo.list_rule_sets()
    ids = [int(rule["id"]) for rule in rule_sets]
    if rule_set_id not in ids:
        return False
    index = ids.index(rule_set_id)
    target = index - 1 if direction == "up" else index + 1
    if 0 <= target < len(ids):
        ids[index], ids[target] = ids[target], ids[index]
        await csat_repo.reorder_rule_sets(ids)
    return True


def rule_set_payload(rule_set: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": rule_set.get("id"),
        "name": rule_set.get("name"),
        "description": rule_set.get("description"),
        "enabled": bool(rule_set.get("enabled")),
        "position": rule_set.get("position"),
        "conditions": rule_set.get("conditions") or {},
        "send_percentage": rule_set.get("send_percentage"),
        "delay_minutes": rule_set.get("delay_minutes"),
    }


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


async def _requester_contact(ticket: Mapping[str, Any]) -> dict[str, str] | None:
    from app.repositories import staff as staff_repo
    from app.repositories import users as users_repo

    if ticket.get("requester_id") is not None:
        user = await users_repo.get_user_by_id(int(ticket["requester_id"]))
        if user and user.get("email"):
            return {"email": str(user["email"]), "first_name": str(user.get("first_name") or "").strip()}
    if ticket.get("requester_staff_id") is not None:
        staff = await staff_repo.get_staff_by_id(int(ticket["requester_staff_id"]))
        if staff and staff.get("email"):
            return {"email": str(staff["email"]), "first_name": str(staff.get("first_name") or "").strip()}
    return None


async def _technician_name(user_id: Any) -> str:
    from app.repositories import users as users_repo

    if user_id is None:
        return ""
    user = await users_repo.get_user_by_id(int(user_id))
    if not user:
        return ""
    name = " ".join(part for part in (user.get("first_name"), user.get("last_name")) if part)
    return name.strip() or str(user.get("email") or "")


def _format_date(value: datetime) -> str:
    return value.strftime("%d %b %Y")


def survey_context(
    ticket: Mapping[str, Any],
    *,
    token: str,
    recipient: Mapping[str, str],
    technician_name: str,
    expires_at: datetime,
) -> dict[str, Any]:
    app_settings = get_app_settings()
    survey: dict[str, Any] = {"link": survey_url(token), "expires": _format_date(expires_at)}
    for rating in RATING_LABELS:
        survey[f"link_{rating}"] = survey_url(token, rating)
    return {
        "recipient": {"first_name": recipient.get("first_name") or "there", "email": recipient.get("email")},
        "ticket": {
            "id": ticket.get("id"),
            "number": ticket.get("ticket_number") or ticket.get("id"),
            "subject": ticket.get("subject") or "",
        },
        "technician": {"name": technician_name or "our team"},
        "survey": survey,
        "app": {"name": getattr(app_settings, "app_name", None) or "MyPortal"},
        "portal": {"url": str(app_settings.portal_url or "").rstrip("/")},
    }


async def render_survey_email(context: Mapping[str, Any]) -> tuple[str, str]:
    from app.services import message_templates as message_templates_service

    subject, _ = await message_templates_service.render_template_content(
        SURVEY_SUBJECT_TEMPLATE_SLUG, context, default_content=DEFAULT_SUBJECT, default_content_type="text/plain"
    )
    subject = " ".join(subject.split())[:255] or "How did we do?"
    body, content_type = await message_templates_service.render_template_content(
        SURVEY_TEMPLATE_SLUG, context, default_content=DEFAULT_BODY, default_content_type="text/html"
    )
    if content_type != "text/html":
        import html as html_lib

        body = "".join(
            "<p>" + "<br>".join(html_lib.escape(line) for line in part.split("\n")) + "</p>"
            for part in body.split("\n\n")
            if part.strip()
        )
    return subject, body


async def deliver_survey(survey_id: int, ticket: Mapping[str, Any], settings: CsatSettings) -> str:
    """Email the survey for a scheduled survey row. Returns the survey's status."""

    from app.services import email as email_service

    ticket_id = int(ticket["id"])
    recipient = await _requester_contact(ticket)
    if not await csat_repo.start_sending(
        survey_id, technician_user_id=ticket.get("assigned_user_id"), recipient_email=(recipient or {}).get("email")
    ):
        return "claimed"
    if not recipient:
        await csat_repo.mark_skipped(survey_id, "The ticket has no requester with an email address.")
        return "skipped"
    token = generate_token()
    now = _utcnow()
    expires_at = now + timedelta(days=settings.expiry_days)
    context = survey_context(
        ticket,
        token=token,
        recipient=recipient,
        technician_name=await _technician_name(ticket.get("assigned_user_id")),
        expires_at=expires_at,
    )
    try:
        subject, html_body = await render_survey_email(context)
        sent, _ = await email_service.send_email(
            subject=subject, recipients=[recipient["email"]], html_body=html_body
        )
    except Exception as exc:  # pragma: no cover - mail transport failures
        logger.warning("Failed to send CSAT survey for ticket {}: {}", ticket_id, exc)
        await csat_repo.mark_failed(survey_id, "The survey email could not be sent.")
        return "failed"
    if not sent:
        await csat_repo.mark_failed(survey_id, "The survey email could not be sent. Check the email settings.")
        return "failed"
    await csat_repo.mark_sent(survey_id, token_hash=hash_token(token), sent_at=now, expires_at=expires_at)
    return "sent"


async def send_due_surveys(now: datetime | None = None) -> dict[str, int]:
    """Decide newly resolved tickets, then send the scheduled surveys whose wait is over."""

    settings = await load_settings()
    counts: dict[str, int] = {}
    if not settings.enabled:
        return counts
    now = now or _utcnow()
    resolved_after = now - SEND_WINDOW
    if settings.enabled_at and settings.enabled_at > resolved_after:
        resolved_after = settings.enabled_at
    tickets = await csat_repo.list_undecided_tickets(resolved_after=resolved_after, limit=BATCH_SIZE)
    rule_sets = await csat_repo.list_rule_sets() if tickets else []
    for ticket in tickets:
        outcome = await _decide(ticket, rule_sets, now=now)
        counts[outcome] = counts.get(outcome, 0) + 1
    for row in await csat_repo.list_scheduled_due(now=now, limit=BATCH_SIZE):
        outcome = await _send_scheduled(row, settings, now=now)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


async def _decide(ticket: Mapping[str, Any], rule_sets: list[dict[str, Any]], *, now: datetime) -> str:
    """Apply the rule sets to a newly resolved ticket, once.

    A picked ticket gets a ``scheduled`` survey row, due when its rule set's
    wait is over; any other ticket gets a ``not_selected`` row, so the random
    sample is not re-drawn on the next pass.
    """

    ticket_id = int(ticket["id"])
    resolved_at = _as_naive_utc(ticket.get("status_changed_at")) or now
    try:
        if any(rule.get("enabled") for rule in rule_sets):
            context = await ticket_rule_context(ticket_id, now=now)
        else:
            context = {"ticket": dict(ticket)}
        selection = choose(context, rule_sets)
    except Exception as exc:  # pragma: no cover - defensive: never retry a broken ticket forever
        logger.warning("Failed to check CSAT rules for ticket {}: {}", ticket_id, exc)
        survey_id = await _claim(ticket, resolved_at=resolved_at)
        if survey_id is None:
            return "claimed"
        await csat_repo.mark_failed(survey_id, "The survey rules could not be checked for this ticket.")
        return "failed"
    if selection.selected:
        survey_id = await _claim(
            ticket,
            rule_set_id=selection.rule_set_id,
            status="scheduled",
            send_after=resolved_at + timedelta(minutes=selection.delay_minutes),
            resolved_at=resolved_at,
        )
        return "claimed" if survey_id is None else "scheduled"
    survey_id = await _claim(ticket, rule_set_id=selection.rule_set_id, resolved_at=resolved_at)
    if survey_id is None:
        return "claimed"
    await csat_repo.mark_not_selected(survey_id, selection.reason)
    return "not_selected"


async def _claim(
    ticket: Mapping[str, Any],
    *,
    rule_set_id: int | None = None,
    status: str = "pending",
    send_after: datetime | None = None,
    resolved_at: datetime | None = None,
) -> int | None:
    return await csat_repo.claim_ticket(
        ticket_id=int(ticket["id"]),
        company_id=ticket.get("company_id"),
        technician_user_id=ticket.get("assigned_user_id"),
        rule_set_id=rule_set_id,
        status=status,
        send_after=send_after,
        resolved_at=resolved_at,
    )


async def _send_scheduled(row: Mapping[str, Any], settings: CsatSettings, *, now: datetime) -> str:
    """Send one scheduled survey, re-checking the ticket and its company as they are now."""

    survey_id = int(row["survey_id"])
    if row.get("company_excluded"):
        await csat_repo.mark_not_selected(survey_id, "Its company is not surveyed.")
        return "not_selected"
    status = str(row.get("status") or "").lower()
    resolved_at = _as_naive_utc(row.get("resolved_at"))
    changed_at = _as_naive_utc(row.get("status_changed_at"))
    reopened = status not in {"resolved", "closed"} or row.get("merged_into_ticket_id") is not None
    if reopened or (resolved_at is not None and changed_at is not None and changed_at != resolved_at):
        # Reopened (or resolved again) during the wait: release it so the
        # ticket is decided again on its current resolution.
        await csat_repo.release_scheduled(survey_id)
        return "released"
    send_after = _as_naive_utc(row.get("send_after"))
    if send_after is not None and send_after < now - SEND_WINDOW:
        await csat_repo.mark_not_selected(survey_id, "The survey was due too long ago to send.")
        return "not_selected"
    return await deliver_survey(survey_id, row, settings)


async def survey_job() -> None:
    """Background loop: send due surveys every few minutes on one instance."""

    from app.services.singleton_jobs import singleton_run

    @singleton_run("csat_surveys", ttl_seconds=JOB_INTERVAL_SECONDS)
    async def _run_once() -> None:
        await send_due_surveys()

    await asyncio.sleep(JOB_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await _run_once()
        except Exception as exc:  # pragma: no cover - retried on the next pass
            logger.warning("CSAT survey job failed: {}", exc)
        await asyncio.sleep(JOB_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# Responding
# ---------------------------------------------------------------------------


async def get_open_survey(token: str | None, *, now: datetime | None = None) -> dict[str, Any]:
    if not token or not _TOKEN_PATTERN.fullmatch(token):
        raise SurveyUnavailable("invalid")
    survey = await csat_repo.get_by_token_hash(hash_token(token))
    if not survey:
        raise SurveyUnavailable("invalid")
    if survey.get("status") == "responded":
        raise SurveyUnavailable("answered")
    if survey.get("status") != "sent":
        raise SurveyUnavailable("invalid")
    expires_at = _as_naive_utc(survey.get("expires_at"))
    if expires_at is not None and expires_at < (now or _utcnow()):
        raise SurveyUnavailable("expired")
    return survey


def clean_comment(value: Any) -> str | None:
    text = str(value or "").replace("\r\n", "\n").strip()
    return text[:MAX_COMMENT_LENGTH] or None


def response_note(rating: int, comment: str | None) -> str:
    import html as html_lib

    lines = [f"<p><strong>Customer satisfaction:</strong> {rating}/5 ({RATING_LABELS[rating]})</p>"]
    if comment:
        lines.append("<blockquote>" + "<br>".join(html_lib.escape(line) for line in comment.split("\n")) + "</blockquote>")
    return "".join(lines)


async def submit_response(survey: Mapping[str, Any], *, rating: int, comment: str | None) -> bool:
    """Record the requester's rating; returns ``False`` if it was already answered."""

    settings = await load_settings()
    is_low = rating <= settings.low_score_threshold
    recorded = await csat_repo.record_response(
        int(survey["id"]),
        rating=rating,
        comment=comment,
        responded_at=_utcnow(),
        follow_up_status="open" if is_low else None,
    )
    if not recorded:
        return False
    await _after_response(survey, rating=rating, comment=comment, is_low=is_low)
    return True


async def _after_response(survey: Mapping[str, Any], *, rating: int, comment: str | None, is_low: bool) -> None:
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    ticket_id = int(survey["ticket_id"])
    try:
        await tickets_repo.create_reply(
            ticket_id=ticket_id,
            author_id=None,
            body=response_note(rating, comment),
            is_internal=True,
            author_display_name="Customer satisfaction survey",
        )
        await tickets_service.broadcast_ticket_event(action="reply", ticket_id=ticket_id)
    except Exception as exc:  # pragma: no cover - the rating is already stored
        logger.warning("Failed to post CSAT response to ticket {}: {}", ticket_id, exc)
    try:
        await tickets_service.emit_ticket_csat_received_event(
            ticket_id,
            csat={
                "rating": rating,
                "label": RATING_LABELS[rating],
                "comment": comment or "",
                "is_low": is_low,
                "is_satisfied": is_satisfied(rating),
            },
        )
    except Exception as exc:  # pragma: no cover - automations must not lose the response
        logger.warning("Failed to fire CSAT automation event for ticket {}: {}", ticket_id, exc)


async def close_follow_up(survey_id: int, *, user_id: int) -> bool:
    return await csat_repo.set_follow_up(survey_id, status="done", user_id=user_id, when=_utcnow())


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


PERIOD_DAYS: dict[str, int] = {"30": 30, "90": 90, "365": 365}
DEFAULT_PERIOD = "90"


def period_start(period: str | None, *, now: datetime | None = None) -> tuple[str, datetime]:
    key = period if period in PERIOD_DAYS else DEFAULT_PERIOD
    return key, (now or _utcnow()) - timedelta(days=PERIOD_DAYS[key])


def _with_scores(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for row in rows:
        responses = int(row.get("responses") or 0)
        satisfied = int(row.get("satisfied") or 0)
        row["responses"] = responses
        row["satisfied"] = satisfied
        row["csat_percent"] = csat_percent(satisfied, responses)
        average = row.get("average")
        row["average"] = round(float(average), 1) if average is not None else None
    return rows


async def build_report(*, period: str | None, company_id: int | None = None) -> dict[str, Any]:
    key, since = period_start(period)
    counts = await csat_repo.summary_counts(since=since, company_id=company_id)
    technicians = _with_scores(await csat_repo.breakdown_by_technician(since=since, company_id=company_id))
    for row in technicians:
        name = " ".join(part for part in (row.get("first_name"), row.get("last_name")) if part).strip()
        row["name"] = name or row.get("email") or "Unassigned"
    companies = [] if company_id is not None else _with_scores(await csat_repo.breakdown_by_company(since=since))
    responses = await csat_repo.list_responses(since=since, company_id=company_id)
    return {
        "period": key,
        "since": since,
        "counts": counts,
        "csat_percent": csat_percent(counts["satisfied"], counts["responded"]),
        "response_rate": csat_percent(counts["responded"], counts["sent"]),
        "technicians": technicians,
        "companies": companies,
        "responses": responses,
        "follow_ups": await csat_repo.list_responses(
            since=datetime(2000, 1, 1), company_id=company_id, follow_up_only=True
        ),
    }
