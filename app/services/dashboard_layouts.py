"""Validation and data resolution for configurable dashboard panels."""

from __future__ import annotations

from numbers import Number
import re
from typing import Any, Mapping
from urllib.parse import urlparse

from app.core.logging import log_error
from app.repositories import reporting as reporting_repo
from app.services import reporting as reporting_service
from app.services.stat_strips import build_items
from app.services.system_variables import get_system_variables

MAX_PANELS = 80
PANEL_TYPES = {"link", "stat", "stat_strip", "status", "variable", "graph"}
REPORT_PANEL_TYPES = {"stat", "stat_strip", "status", "graph"}
GRAPH_TYPES = {"bar", "line", "area", "doughnut"}
COLOUR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
GRAPH_Y_RE = re.compile(r"^Y(?:[1-9][0-9]*)?$")

DEFAULT_LAYOUT = {
    "version": 2,
    "title": "My dashboard",
    "panels": [
        {
            "id": "new-ticket",
            "type": "link",
            "title": "Need help?",
            "label": "Create a ticket",
            "url": "/tickets/new",
            "x": 0,
            "y": 0,
            "w": 4,
            "h": 2,
        },
        {
            "id": "open-tickets",
            "type": "stat",
            "title": "Open tickets",
            "report": "dashboard-open-tickets",
            "function": "count",
            "x": 4,
            "y": 0,
            "w": 4,
            "h": 2,
        },
        {
            "id": "assets",
            "type": "stat",
            "title": "Managed assets",
            "report": "dashboard-assets",
            "function": "count",
            "x": 8,
            "y": 0,
            "w": 4,
            "h": 2,
        },
    ],
}


class InvalidDashboardLayout(ValueError):
    pass


COUNT_OUTCOMES = ("less", "equal", "greater")
STATUS_RULES = ("value", "rows", "equals")
STATUS_OUTCOMES = ("positive", "negative")
STATUS_DEFAULTS = {
    "positive_label": "Active",
    "negative_label": "Not active",
    "positive_colour": "#14532d",
    "negative_colour": "#7f1d1d",
}
MAX_PANEL_ROLES = 50
_FALSE_WORDS = frozenset(
    {"", "0", "false", "no", "n", "off", "none", "null", "disabled", "inactive"}
)


def _clean_roles(value: Any) -> list[int]:
    """Return the role ids allowed to see a panel; empty means everyone."""
    if not isinstance(value, (list, tuple)):
        return []
    roles: list[int] = []
    for item in value:
        try:
            role_id = int(item)
        except (TypeError, ValueError):
            continue
        if role_id > 0 and role_id not in roles:
            roles.append(role_id)
    return roles[:MAX_PANEL_ROLES]


def panel_visible_to_role(panel: Mapping[str, Any], role_id: int | None) -> bool:
    roles = panel.get("roles") or []
    return not roles or (role_id is not None and role_id in roles)


def layout_reports(*layouts: Any) -> set[str]:
    """Every report slug a tile of ``layouts`` runs."""
    reports: set[str] = set()
    for layout in layouts:
        panels = layout.get("panels") if isinstance(layout, Mapping) else None
        for panel in panels if isinstance(panels, list) else []:
            if (
                isinstance(panel, Mapping)
                and panel.get("type") in REPORT_PANEL_TYPES
                and panel.get("report")
            ):
                reports.add(str(panel["report"]))
    return reports


async def unrunnable_reports(
    layout: Mapping[str, Any], previous: Any = None, *, user_id: int
) -> list[str]:
    """Reports ``layout`` adds over ``previous`` that ``user_id`` cannot run."""
    blocked: list[str] = []
    for slug in sorted(layout_reports(layout) - layout_reports(previous)):
        report = await reporting_repo.get_query_by_slug(slug)
        if not report or not await reporting_repo.user_has_permission(
            report["id"], user_id
        ):
            blocked.append(slug)
    return blocked


def role_grants_report(
    panel: Mapping[str, Any], role_id: int | None, role_reports: set[str] | None
) -> bool:
    """Whether a tile's audience lets ``role_id`` see its report's data.

    Choosing who sees a tile in a shared layout publishes its data to those
    roles, so they need no separate permission on the report itself.
    """
    if role_id is None or role_id not in (panel.get("roles") or []):
        return False
    return role_reports is None or panel.get("report") in role_reports


def is_truthy_value(value: Any) -> bool:
    """Whether a report value means "set": not blank, false, zero or off."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, Number):
        return value != 0
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    text = str(value).strip().lower()
    if text in _FALSE_WORDS:
        return False
    try:
        return float(text) != 0
    except ValueError:
        return True


def status_outcome(
    panel: Mapping[str, Any], rows: list[Mapping[str, Any]], columns: list[str]
) -> str:
    """Reduce a report result to ``positive`` or ``negative`` for a status tile."""
    rule = panel.get("status_rule") or "value"
    if rule == "rows":
        return "positive" if rows else "negative"
    first = rows[0].get(columns[0]) if rows and columns else None
    if rule == "equals":
        expected = str(panel.get("match_value") or "").strip().lower()
        actual = "" if first is None else str(first).strip().lower()
        return "positive" if rows and actual == expected else "negative"
    return "positive" if is_truthy_value(first) else "negative"


def _clean_url(value: Any, index: int, *, required: bool) -> str:
    url = str(value or "").strip()[:500]
    if not url and not required:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in {"", "http", "https", "mailto"} or (
        not url.startswith("/") and not parsed.scheme
    ):
        raise InvalidDashboardLayout(f"Panel {index + 1} has an invalid link URL.")
    return url


def _clean_actions(raw: Mapping[str, Any], panel: dict[str, Any], index: int) -> None:
    """Copy a panel's optional button, and per-result overrides.

    ``action_url``/``action_label`` add a button to any tile. Count statistics
    may also set ``<outcome>_action_url``/``<outcome>_action_label`` for the
    less/equal/greater comparison results, and status tiles for the
    positive/negative results; blanks fall back to the main button.
    """
    panel["action_url"] = _clean_url(raw.get("action_url"), index, required=False)
    panel["action_label"] = str(raw.get("action_label") or "").strip()[:80]
    outcomes: tuple[str, ...] = ()
    if panel.get("type") == "stat" and panel.get("function") == "count":
        outcomes = COUNT_OUTCOMES
    elif panel.get("type") == "status":
        outcomes = STATUS_OUTCOMES
    for outcome in outcomes:
        panel[f"{outcome}_action_url"] = _clean_url(
            raw.get(f"{outcome}_action_url"), index, required=False
        )
        panel[f"{outcome}_action_label"] = str(
            raw.get(f"{outcome}_action_label") or ""
        ).strip()[:80]


def count_outcome(value: Any, compare_value: Any) -> str | None:
    try:
        number, target = float(value), float(compare_value or 0)
    except (TypeError, ValueError):
        return None
    if number < target:
        return "less"
    return "greater" if number > target else "equal"


def resolve_action(panel: Mapping[str, Any]) -> dict[str, str] | None:
    """Return the button a viewer sees for ``panel``, or ``None``."""
    url = panel.get("action_url") or ""
    label = panel.get("action_label") or ""
    outcome = None
    if panel.get("type") == "stat" and panel.get("function") == "count":
        outcome = count_outcome(panel.get("value"), panel.get("compare_value"))
    elif panel.get("type") == "status":
        outcome = panel.get("status")
    if outcome in COUNT_OUTCOMES or outcome in STATUS_OUTCOMES:
        url = panel.get(f"{outcome}_action_url") or url
        label = panel.get(f"{outcome}_action_label") or label
    if not url:
        return None
    return {"url": url, "label": label or "Open"}


def clean_library_details(name: Any, description: Any) -> tuple[str, str | None]:
    clean_name = " ".join(str(name or "").split())[:100]
    if not clean_name:
        raise InvalidDashboardLayout("Give the layout a name.")
    clean_description = " ".join(str(description or "").split())[:255] or None
    return clean_name, clean_description


def clone_name(name: str, existing: set[str]) -> str:
    base = f"{name} (copy)"[:100]
    candidate, counter = base, 2
    lowered = {item.lower() for item in existing}
    while candidate.lower() in lowered:
        candidate = f"{name} (copy {counter})"[:100]
        counter += 1
    return candidate


def validate_layout(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not isinstance(value.get("panels"), list):
        raise InvalidDashboardLayout(
            "Layout must be an object containing a panels array."
        )
    if len(value["panels"]) > MAX_PANELS:
        raise InvalidDashboardLayout(
            f"A dashboard may contain at most {MAX_PANELS} panels."
        )
    clean = {
        "version": 2,
        "title": str(value.get("title") or "My dashboard")[:100],
        "panels": [],
    }
    ids: set[str] = set()
    for index, raw in enumerate(value["panels"]):
        if not isinstance(raw, Mapping):
            raise InvalidDashboardLayout(f"Panel {index + 1} must be an object.")
        panel_type = str(raw.get("type") or "")
        panel_id = str(raw.get("id") or f"panel-{index + 1}")[:80]
        if panel_type not in PANEL_TYPES or panel_id in ids:
            raise InvalidDashboardLayout(
                f"Panel {index + 1} has an invalid type or duplicate id."
            )
        ids.add(panel_id)
        panel = {
            "id": panel_id,
            "type": panel_type,
            "title": str(raw.get("title") or "Panel")[:120],
        }
        for key, default, low, high in (
            ("x", 0, 0, 11),
            ("y", index, 0, 500),
            ("w", 4, 1, 12),
            ("h", 2, 0, 12),
        ):
            try:
                panel[key] = max(low, min(high, int(raw.get(key, default))))
            except (TypeError, ValueError):
                panel[key] = default
        if panel_type == "link":
            url = _clean_url(raw.get("url"), index, required=True)
            panel.update(url=url, label=str(raw.get("label") or "Open")[:80])
        elif panel_type == "variable":
            panel["variable"] = str(raw.get("variable") or "")[:120].upper()
        else:
            panel["report"] = str(raw.get("report") or "")[:120]
            if panel_type == "stat":
                panel["detail_report"] = str(raw.get("detail_report") or "")[:120]
                panel["function"] = (
                    raw.get("function")
                    if raw.get("function") in {"list", "listall"}
                    else "count"
                )
                if panel["function"] == "count":
                    try:
                        panel["compare_value"] = float(raw.get("compare_value", 0))
                    except (TypeError, ValueError):
                        panel["compare_value"] = 0
                    for key, fallback in (
                        ("less_colour", "#7c2d12"),
                        ("equal_colour", "#1e3a8a"),
                        ("greater_colour", "#14532d"),
                    ):
                        colour = str(raw.get(key) or fallback)
                        panel[key] = colour if COLOUR_RE.fullmatch(colour) else fallback
            elif panel_type == "status":
                rule = raw.get("status_rule")
                panel["status_rule"] = rule if rule in STATUS_RULES else "value"
                panel["match_value"] = str(raw.get("match_value") or "").strip()[:120]
                for key in ("positive_label", "negative_label"):
                    label = " ".join(str(raw.get(key) or "").split())[:60]
                    panel[key] = label or STATUS_DEFAULTS[key]
                for key in ("positive_colour", "negative_colour"):
                    colour = str(raw.get(key) or "")
                    panel[key] = (
                        colour if COLOUR_RE.fullmatch(colour) else STATUS_DEFAULTS[key]
                    )
            elif panel_type == "graph":
                panel["chart"] = (
                    raw.get("chart") if raw.get("chart") in GRAPH_TYPES else "bar"
                )
        if panel_type != "link":
            _clean_actions(raw, panel, index)
        panel["roles"] = _clean_roles(raw.get("roles"))
        clean["panels"].append(panel)
    return clean


async def resolve_layout(
    layout: dict[str, Any],
    *,
    company_id: int | None,
    can_run_all: bool,
    user_id: int,
    include_restricted: bool = False,
    filter_roles: bool = False,
    role_id: int | None = None,
    role_reports: set[str] | None = None,
) -> dict[str, Any]:
    """Run each panel's data source for the viewer.

    Viewers never see panels whose report they cannot run. Editors pass
    ``include_restricted`` so those panels stay in the layout as placeholders;
    otherwise saving an edited layout would silently drop them.

    With ``filter_roles`` a panel limited to some roles is left out entirely
    unless ``role_id`` is one of them, so its data never runs for the viewer.

    A panel limited to ``role_id`` runs its report for that viewer even
    without a separate report permission; ``role_reports``, when given,
    limits that to the listed report slugs.
    """
    variables = get_system_variables()
    output = {**layout, "panels": []}
    for panel in layout["panels"]:
        if (
            filter_roles
            and not include_restricted
            and not panel_visible_to_role(panel, role_id)
        ):
            continue
        item = dict(panel)
        try:
            if panel["type"] == "variable":
                item["value"] = variables.get(
                    panel.get("variable", ""), "Not available"
                )
            elif panel["type"] in REPORT_PANEL_TYPES:
                report = await reporting_repo.get_query_by_slug(panel.get("report", ""))
                permitted = report and (
                    can_run_all
                    or role_grants_report(panel, role_id, role_reports)
                    or await reporting_repo.user_has_permission(report["id"], user_id)
                )
                # An inherited layout may contain panels its viewer cannot run.
                # Omit those panels completely rather than leaking their title,
                # report slug, or the fact that data exists.
                if not permitted:
                    if include_restricted:
                        item["restricted"] = True
                        item["error"] = (
                            "You cannot run this panel's report, so its data is "
                            "hidden here. Viewers with access still see it."
                        )
                        output["panels"].append(item)
                    continue
                result = await reporting_service.run_query_with_context(
                    report["sql_query"], company_id=company_id
                )
                rows, columns = result["rows"], result["columns"]
                if panel["type"] == "stat_strip":
                    item["stat_strip_data"] = build_items(result)
                elif panel["type"] == "status":
                    outcome = status_outcome(panel, rows, columns)
                    item["status"] = outcome
                    item["value"] = panel.get(f"{outcome}_label") or STATUS_DEFAULTS[
                        f"{outcome}_label"
                    ]
                elif panel["type"] == "stat":
                    detail_slug = panel.get("detail_report", "")
                    if detail_slug:
                        detail_report = await reporting_repo.get_query_by_slug(
                            detail_slug
                        )
                        detail_permitted = detail_report and (
                            can_run_all
                            or await reporting_repo.user_has_permission(
                                detail_report["id"], user_id
                            )
                        )
                        if detail_permitted:
                            item["detail_url"] = (
                                f"/reporting?report={int(detail_report['id'])}"
                            )
                    if panel.get("function") == "count":
                        item["value"] = len(rows)
                    elif panel.get("function") == "listall":
                        item["table_data"] = {
                            "columns": columns,
                            "rows": [
                                [row.get(column) for column in columns]
                                for row in rows[:8]
                            ],
                        }
                    else:
                        # Reports usually start with an id, which means nothing
                        # to a viewer, so list the first readable column.
                        shown = next(
                            (c for c in columns if c.lower() != "id"),
                            columns[0] if columns else None,
                        )
                        item["value"] = (
                            [row.get(shown) for row in rows[:8]] if shown else []
                        )
                else:
                    # X supplies labels and Y/Y1/Y2/... supply series. Other
                    # query columns are deliberately ignored.
                    x_column = next((c for c in columns if c == "X"), None)
                    y_columns = [c for c in columns if GRAPH_Y_RE.fullmatch(c)]
                    item["chart_data"] = {
                        "labels": (
                            [str(r.get(x_column, "")) for r in rows[:50]]
                            if x_column
                            else []
                        ),
                        "series": [
                            {
                                "name": c,
                                "values": [
                                    r.get(c) if isinstance(r.get(c), Number) else None
                                    for r in rows[:50]
                                ],
                            }
                            for c in y_columns
                        ],
                    }
                    # Columns come from the rows, so an empty result has none.
                    if rows and (not x_column or not y_columns):
                        item["error"] = (
                            "Graph queries must return columns named X and Y "
                            "(additional series may be named Y1, Y2, ...)."
                        )
        except reporting_service.ReportingQueryError as exc:
            item["error"] = str(exc)
        except Exception as exc:
            # Database errors name tables and columns; keep them in the log.
            log_error(
                "Dashboard tile report failed",
                report=panel.get("report"),
                error=str(exc),
            )
            item["error"] = (
                "This tile's report could not be run. An administrator can open "
                "the report under Reporting to see why."
            )
        if panel["type"] != "link":
            action = None if item.get("restricted") else resolve_action(item)
            if action:
                item["action"] = action
        output["panels"].append(item)
    return output
