"""Search, filter and sort the Assets list by the values it shows.

Many columns combine the stored asset with what its agents last reported, so
the list is narrowed after those values are worked out, not in the database.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

Asset = Mapping[str, Any]

RMM_AGENT_LABELS = {
    "connected": "RMM agent connected",
    "offline": "RMM agent installed but not connected",
    "stale": "RMM agent stale: not connected for over 14 days",
    "missing": "RMM agent not installed",
}
_RMM_AGENT_RANKS = {"missing": 0, "stale": 1, "offline": 2, "connected": 3}
# Columns that keep the value to sort by under a name of their own.
_SORT_VALUE_KEYS = {"warranty_end_date": "warranty_end_sort"}
# Filter name in the address, and the column it narrows.
FILTER_COLUMNS = {"asset_type": "type", "asset_status": "status", "rmm_agent": "rmm_agent"}


def shown_text(asset: Asset, key: str) -> str:
    """What a column shows, as text."""
    value = asset.get(key)
    if value is None or isinstance(value, bool):
        return ""
    if key == "tags":
        return ", ".join(str(tag["name"]) for tag in value)
    if key == "rmm_agent":
        return RMM_AGENT_LABELS.get(value, "")
    if isinstance(value, Mapping):
        return str(value.get("label") or "")
    return str(value)


def search(assets: Sequence[Asset], columns: Sequence[Mapping[str, Any]], query: str) -> list[Asset]:
    """Assets with every word of ``query`` somewhere in the offered columns."""
    words = query.casefold().split()
    if not words:
        return list(assets)
    keys = [column["key"] for column in columns]

    def matches(asset: Asset) -> bool:
        shown = "\n".join(shown_text(asset, key) for key in keys).casefold()
        return all(word in shown for word in words)

    return [asset for asset in assets if matches(asset)]


def filter_options(assets: Sequence[Asset], columns: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    """The values each filter can choose from; none for a column that is not offered."""
    offered = {column["key"] for column in columns}
    return {
        key: sorted({str(asset[key]) for asset in assets if asset.get(key)}, key=str.casefold) if key in offered else []
        for key in FILTER_COLUMNS.values()
    }


def sort_value(asset: Asset, column: Mapping[str, Any]) -> Any:
    key = column["key"]
    if key == "rmm_agent":
        return _RMM_AGENT_RANKS.get(asset.get(key), 0)
    if column["sort"] not in ("number", "date"):
        return shown_text(asset, key).casefold() or None
    value = asset.get(_SORT_VALUE_KEYS.get(key, f"{key}_sort"), asset.get(key))
    if value is None or value == "":
        return None
    if column["sort"] == "date":
        return str(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def sort(assets: Sequence[Asset], column: Mapping[str, Any], *, descending: bool) -> list[Asset]:
    """Sort by one column, by name within equal values, and with blanks last either way."""
    filled, blank = [], []
    for asset in sorted(assets, key=lambda item: (shown_text(item, "name").casefold(), item.get("id") or 0)):
        value = sort_value(asset, column)
        if value is None:
            blank.append(asset)
        else:
            filled.append((value, asset))
    filled.sort(key=lambda pair: pair[0], reverse=descending)
    return [asset for _, asset in filled] + blank
