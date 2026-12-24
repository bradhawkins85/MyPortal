"""The filter in each column heading of the Assets list.

The browser holds one page of assets, so the headings' filters (tables.js) are
sent back in the address as JSON and applied here to every asset:

    {"rmm_agent": {"operator": "any_of", "values": ["Online", "Stale"]},
     "ram_gb": {"operator": "greater_equal", "value": "16"}}
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from app.features.assets.list_view import Asset, shown_text, sort_value

Column = Mapping[str, Any]

RMM_AGENT_CHOICES = {
    "connected": "Online", "stale": "Stale", "offline": "Offline", "missing": "Not installed",
}
# Columns with a handful of values, picked from a list of those in use.
_CHOICE_COLUMNS = frozenset({
    "type", "tags", "machine_type", "status", "rmm_agent_version", "windows_activation", "os_name",
    "wan_city", "wan_region_code", "wan_country", "tray_agent_version", "motherboard_manufacturer",
    "form_factor", "warranty_status",
})
_PRESENCE_OPERATORS = frozenset({"has_value", "no_value"})
_NUMBER_OPERATORS: dict[str, Callable[[float, float], bool]] = {
    "equals": lambda actual, wanted: actual == wanted,
    "not_equals": lambda actual, wanted: actual != wanted,
    "greater": lambda actual, wanted: actual > wanted,
    "greater_equal": lambda actual, wanted: actual >= wanted,
    "less": lambda actual, wanted: actual < wanted,
    "less_equal": lambda actual, wanted: actual <= wanted,
}
_DATE_OPERATORS: dict[str, Callable[[date, date], bool]] = {
    "on": lambda actual, wanted: actual == wanted,
    "before": lambda actual, wanted: actual < wanted,
    "after": lambda actual, wanted: actual > wanted,
    "on_or_before": lambda actual, wanted: actual <= wanted,
    "on_or_after": lambda actual, wanted: actual >= wanted,
}
_TEXT_OPERATORS: dict[str, Callable[[str, str], bool]] = {
    "contains": lambda actual, wanted: wanted in actual,
    "not_contains": lambda actual, wanted: wanted not in actual,
    "equals": lambda actual, wanted: actual == wanted,
    "not_equals": lambda actual, wanted: actual != wanted,
    "starts_with": lambda actual, wanted: actual.startswith(wanted),
    "ends_with": lambda actual, wanted: actual.endswith(wanted),
}
_OPERATORS: dict[str, Mapping[str, Callable[..., bool]]] = {
    "number": _NUMBER_OPERATORS, "date": _DATE_OPERATORS, "text": _TEXT_OPERATORS,
}


def _type(column: Column) -> str:
    key = column["key"]
    if key == "rmm_agent" or key in _CHOICE_COLUMNS or column.get("field_type") == "checkbox":
        return "multi"
    return column["sort"] if column["sort"] in ("number", "date") else "text"


def _labels(asset: Asset, column: Column) -> list[str]:
    """The choices an asset falls under in a pick-from-a-list column."""
    key = column["key"]
    value = asset.get(key)
    if key == "rmm_agent":
        return [RMM_AGENT_CHOICES.get(value, RMM_AGENT_CHOICES["missing"])]
    if column.get("field_type") == "checkbox":
        return ["Not set" if value is None else "Yes" if value else "No"]
    if key == "tags":
        return [str(tag["name"]) for tag in value or []]
    text = shown_text(asset, key)
    return [text] if text else []


def _choices(assets: Sequence[Asset], column: Column) -> list[str]:
    if column["key"] == "rmm_agent":
        return list(RMM_AGENT_CHOICES.values())
    if column.get("field_type") == "checkbox":
        # A custom checkbox nobody has saved is shown as a dash, not as a cross.
        unset = any(asset.get(column["key"]) is None for asset in assets)
        return ["Yes", "No", "Not set"] if unset else ["Yes", "No"]
    found = {label.casefold(): label for asset in assets for label in _labels(asset, column)}
    return [found[key] for key in sorted(found)]


def describe(assets: Sequence[Asset], columns: Sequence[Column]) -> dict[str, dict[str, Any]]:
    """The kind of filter each offered column has, and the choices of a pick list."""
    described = {}
    for column in columns:
        kind = _type(column)
        described[column["key"]] = {
            "type": kind, "values": _choices(assets, column) if kind == "multi" else [],
        }
    return described


def _zone(name: Any) -> tzinfo | None:
    try:
        return ZoneInfo(name) if isinstance(name, str) and name else None
    except (ValueError, KeyError, OSError):
        return None


def _clean(kind: str, submitted: Mapping[str, Any]) -> dict[str, Any] | None:
    """One filter with only what its column understands, or None when it says nothing."""
    operator = submitted.get("operator")
    if not isinstance(operator, str):
        return None
    if operator in _PRESENCE_OPERATORS:
        return {"type": kind, "operator": operator}
    if kind == "multi":
        values = submitted.get("values")
        if operator != "any_of" or not isinstance(values, list):
            return None
        chosen = list(dict.fromkeys(value for value in values if isinstance(value, str) and value))
        return {"type": kind, "operator": operator, "values": chosen} if chosen else None
    value = str(submitted.get("value") or "").strip()
    if operator not in _OPERATORS[kind] or not value:
        return None
    cleaned = {"type": kind, "operator": operator, "value": value}
    try:
        if kind == "number" and not math.isfinite(float(value)):
            return None
        if kind == "date":
            cleaned["value"] = date.fromisoformat(value).isoformat()
            if _zone(submitted.get("tz")):
                cleaned["tz"] = submitted["tz"]
    except ValueError:
        return None
    return cleaned


def parse(raw: str, columns: Sequence[Column]) -> dict[str, dict[str, Any]]:
    """The filters in the address, leaving out any the offered columns do not support."""
    try:
        submitted = json.loads(raw) if raw else {}
    except (ValueError, RecursionError):
        return {}
    if not isinstance(submitted, dict):
        return {}
    filters = {}
    for column in columns:
        wanted = submitted.get(column["key"])
        cleaned = _clean(_type(column), wanted) if isinstance(wanted, dict) else None
        if cleaned:
            filters[column["key"]] = cleaned
    return filters


def serialise(filters: Mapping[str, Mapping[str, Any]]) -> str:
    """The filters as they go in the address; empty when there are none."""
    return json.dumps(filters, separators=(",", ":"), ensure_ascii=False) if filters else ""


def _shown_date(value: Any, zone: tzinfo) -> date | None:
    """The calendar day the viewer sees for a stored day or UTC time."""
    text = str(value)
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(zone).date()
    except (ValueError, OverflowError):
        return None


def _matcher(column: Column, wanted: Mapping[str, Any]) -> Callable[[Asset], bool]:
    key, kind, operator = column["key"], wanted["type"], wanted["operator"]
    if operator in _PRESENCE_OPERATORS:
        def filled(asset: Asset) -> bool:
            if kind == "multi":
                return any(label != "Not set" for label in _labels(asset, column))
            if kind == "text":
                return bool(shown_text(asset, key))
            return sort_value(asset, column) is not None

        return filled if operator == "has_value" else lambda asset: not filled(asset)
    if kind == "multi":
        chosen = {value.casefold() for value in wanted["values"]}
        return lambda asset: any(label.casefold() in chosen for label in _labels(asset, column))
    compare = _OPERATORS[kind][operator]
    if kind == "text":
        text = wanted["value"].casefold()
        return lambda asset: compare(shown_text(asset, key).casefold(), text)
    if kind == "number":
        number = float(wanted["value"])
        return lambda asset: (actual := sort_value(asset, column)) is not None and compare(actual, number)
    day, zone = date.fromisoformat(wanted["value"]), _zone(wanted.get("tz")) or timezone.utc

    def on_day(asset: Asset) -> bool:
        actual = sort_value(asset, column)
        shown = _shown_date(actual, zone) if actual is not None else None
        return shown is not None and compare(shown, day)

    return on_day


def apply(
    assets: Sequence[Asset], columns: Sequence[Column], filters: Mapping[str, Mapping[str, Any]]
) -> list[Asset]:
    """Assets that meet every column's filter."""
    matchers = [_matcher(column, filters[column["key"]]) for column in columns if column["key"] in filters]
    return [asset for asset in assets if all(matches(asset) for matches in matchers)]
