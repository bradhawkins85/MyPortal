"""Technician utilisation and profitability by month.

**Utilisation** compares each technician's logged ticket time with their
capacity: the month's weekdays times the hours a technician works a day (8 by
default). Billable utilisation counts billable time only.

**Profitability** is per company. Revenue is the month's share of the
company's service agreement fees (:mod:`app.services.service_agreements`): a
monthly fee each month, a quarterly fee a third each month, a yearly fee a
twelfth, and a prepaid block's fee spread over the block's months (or all in
its first month when it has no end date), plus billable time at its labour
type's rate. The effective hourly rate is revenue over every hour worked for
the company; with an internal cost per hour the report also shows cost and
margin. Agreements never change invoicing, so this is an estimate for
reviewing contracts, not an accounting figure.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Sequence

from app.repositories import utilisation as repo

DEFAULT_HOURS_PER_DAY = 8.0
TARGET_BILLABLE_PERCENT = 70
_MONTH = re.compile(r"^(\d{4})-(\d{2})$")


def _today() -> date:
    return datetime.now(timezone.utc).date()


def parse_month(value: Any, today: date | None = None) -> date:
    current = (today or _today()).replace(day=1)
    match = _MONTH.match(str(value or "").strip())
    if not match or not 1 <= int(match.group(2)) <= 12 or int(match.group(1)) < 2000:
        return current
    return min(date(int(match.group(1)), int(match.group(2)), 1), current)


def parse_number(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(Decimal(str(value).strip()))
    except (InvalidOperation, ValueError, TypeError):
        return default
    if not math.isfinite(number):
        return default
    return max(low, min(high, number))


def next_month(start: date) -> date:
    return date(start.year + (start.month == 12), start.month % 12 + 1, 1)


def weekdays(start: date, end: date) -> int:
    """Monday to Friday from ``start`` up to (not including) ``end``."""

    days = 0
    day = start
    while day < end:
        days += day.weekday() < 5
        day += timedelta(days=1)
    return days


def _months_between(start: date, end_inclusive: date) -> int:
    return max(1, (end_inclusive.year - start.year) * 12 + end_inclusive.month - start.month + 1)


def monthly_fee(agreement: Mapping[str, Any], month: date) -> float:
    """The share of an agreement's fee that falls in ``month``."""

    fee = float(agreement.get("fee_amount") or 0)
    if agreement.get("agreement_type") == "block":
        fee += float(agreement.get("topup_fee") or 0)
    if not fee or agreement.get("is_cancelled"):
        return 0.0
    start: date = agreement["start_date"]
    end: date | None = agreement.get("end_date")
    month_end = next_month(month) - timedelta(days=1)
    if start > month_end or (end is not None and end < month):
        return 0.0
    if agreement.get("agreement_type") == "block":
        if end is None:
            return fee if (start.year, start.month) == (month.year, month.month) else 0.0
        return fee / _months_between(start, end)
    return fee / {"monthly": 1, "quarterly": 3, "annual": 12}.get(str(agreement.get("period") or "monthly"), 1)


def _pct(part: float, whole: float) -> float | None:
    return round(100 * part / whole, 1) if whole > 0 else None


def report(month: date, entries: Iterable[Mapping[str, Any]], agreements: Sequence[Mapping[str, Any]],
           technicians: Sequence[Mapping[str, Any]], *, hours_per_day: float = DEFAULT_HOURS_PER_DAY,
           cost_per_hour: float = 0.0, today: date | None = None) -> dict[str, Any]:
    """The month's utilisation per technician and profitability per company."""

    from app.services.scheduling import technician_name

    end = next_month(month)
    today = today or _today()
    capacity_end = min(end, today + timedelta(days=1)) if month <= today < end else end
    capacity_hours = weekdays(month, capacity_end) * hours_per_day
    names = {int(tech["id"]): technician_name(tech) for tech in technicians}
    by_tech: dict[int, dict[str, float]] = defaultdict(lambda: {"billable": 0.0, "non_billable": 0.0})
    by_company: dict[int, dict[str, Any]] = {}
    for entry in entries:
        minutes = float(entry.get("minutes_spent") or 0)
        if minutes <= 0:
            continue
        billable = bool(entry.get("is_billable"))
        author = entry.get("author_id")
        if author is not None:
            by_tech[int(author)]["billable" if billable else "non_billable"] += minutes
        company_id = entry.get("company_id")
        if company_id is None:
            continue
        company = by_company.setdefault(int(company_id), {"name": entry.get("company_name") or f"Company {company_id}",
                                                           "minutes": 0.0, "billable_minutes": 0.0, "billable_value": 0.0})
        company["minutes"] += minutes
        if billable:
            company["billable_minutes"] += minutes
            company["billable_value"] += minutes / 60 * float(entry.get("labour_rate") or 0)
    fees: dict[int, float] = defaultdict(float)
    agreement_names: dict[int, list[str]] = defaultdict(list)
    for agreement in agreements:
        share = monthly_fee(agreement, month)
        if share:
            company_id = int(agreement["company_id"])
            fees[company_id] += share
            agreement_names[company_id].append(str(agreement.get("name") or "Agreement"))
            by_company.setdefault(company_id, {"name": agreement.get("company_name") or f"Company {company_id}",
                                               "minutes": 0.0, "billable_minutes": 0.0, "billable_value": 0.0})
    technician_rows = []
    for user_id in sorted(set(by_tech) | set(names), key=lambda key: names.get(key, f"User {key}").casefold()):
        totals = by_tech.get(user_id, {"billable": 0.0, "non_billable": 0.0})
        logged = totals["billable"] + totals["non_billable"]
        if user_id not in names and not logged:
            continue
        billable_pct = _pct(totals["billable"] / 60, capacity_hours)
        technician_rows.append({
            "user_id": user_id, "name": names.get(user_id, f"User {user_id}"), "is_technician": user_id in names,
            "logged_hours": round(logged / 60, 1), "billable_hours": round(totals["billable"] / 60, 1),
            "non_billable_hours": round(totals["non_billable"] / 60, 1),
            "utilisation": _pct(logged / 60, capacity_hours), "billable_utilisation": billable_pct,
            "billable_share": _pct(totals["billable"], logged),
            "variant": ("neutral" if billable_pct is None else "success" if billable_pct >= TARGET_BILLABLE_PERCENT
                        else "warning" if billable_pct >= TARGET_BILLABLE_PERCENT / 2 else "danger"),
        })
    company_rows = []
    for company_id, company in by_company.items():
        hours = company["minutes"] / 60
        revenue = fees.get(company_id, 0.0) + company["billable_value"]
        cost = hours * cost_per_hour
        margin = revenue - cost if cost_per_hour else None
        company_rows.append({
            "company_id": company_id, "name": company["name"], "hours": round(hours, 1),
            "billable_hours": round(company["billable_minutes"] / 60, 1), "fees": round(fees.get(company_id, 0.0), 2),
            "billable_value": round(company["billable_value"], 2), "revenue": round(revenue, 2),
            "effective_rate": round(revenue / hours, 2) if hours else None,
            "cost": round(cost, 2) if cost_per_hour else None,
            "margin": round(margin, 2) if margin is not None else None,
            "margin_percent": _pct(margin, revenue) if margin is not None else None,
            "agreements": agreement_names.get(company_id, []),
            "variant": ("neutral" if margin is None else "success" if margin >= 0 else "danger"),
        })
    company_rows.sort(key=lambda row: (row["margin"] if row["margin"] is not None
                                       else (row["effective_rate"] if row["effective_rate"] is not None else 1e12),
                                       row["name"].casefold()))
    total_logged = sum(row["logged_hours"] for row in technician_rows)
    total_billable = sum(row["billable_hours"] for row in technician_rows)
    revenue = sum(row["revenue"] for row in company_rows)
    hours = sum(row["hours"] for row in company_rows)
    team_capacity = capacity_hours * max(1, sum(1 for row in technician_rows if row["is_technician"]))
    return {
        "month": month, "month_label": month.strftime("%B %Y"), "month_value": month.strftime("%Y-%m"),
        "in_progress": month <= today < end,
        "capacity_hours": round(capacity_hours, 1), "hours_per_day": hours_per_day, "cost_per_hour": cost_per_hour,
        "technicians": technician_rows, "companies": company_rows,
        "totals": {
            "logged_hours": round(total_logged, 1), "billable_hours": round(total_billable, 1),
            "billable_share": _pct(total_billable, total_logged), "team_utilisation": _pct(total_billable, team_capacity),
            "revenue": round(revenue, 2), "effective_rate": round(revenue / hours, 2) if hours else None,
            "unprofitable": sum(1 for row in company_rows if row["margin"] is not None and row["margin"] < 0),
        },
        "target_billable_percent": TARGET_BILLABLE_PERCENT,
    }


async def build(month: date, *, hours_per_day: float, cost_per_hour: float) -> dict[str, Any]:
    from app.repositories import service_agreements as agreements_repo
    from app.services.scheduling import list_technicians

    start = datetime.combine(month, datetime.min.time())
    end = datetime.combine(next_month(month), datetime.min.time())
    return report(month, await repo.time_entries(start, end),
                  await agreements_repo.list_agreements(include_cancelled=False), await list_technicians(),
                  hours_per_day=hours_per_day, cost_per_hour=cost_per_hour)


def csv_rows(data: Mapping[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = [["Section", "Name", "Hours", "Billable hours", "Utilisation %", "Billable utilisation %",
                              "Revenue", "Effective rate", "Margin"]]
    for row in data["technicians"]:
        rows.append(["Technician", row["name"], row["logged_hours"], row["billable_hours"], row["utilisation"],
                     row["billable_utilisation"], "", "", ""])
    for row in data["companies"]:
        rows.append(["Company", row["name"], row["hours"], row["billable_hours"], "", "", row["revenue"],
                     row["effective_rate"], row["margin"]])
    return rows


def _safe_cell(value: Any) -> Any:
    """Stop spreadsheet apps running a cell as a formula."""

    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def csv_text(data: Mapping[str, Any]) -> str:
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for row in csv_rows(data):
        writer.writerow([_safe_cell(cell) for cell in row])
    return buffer.getvalue()

