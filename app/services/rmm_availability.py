"""RMM device availability and the monthly uptime report.

Every five minutes (:data:`SAMPLE_MINUTES`) the RMM automation tick adds the
slot to each active agent's day (:mod:`app.repositories.rmm_availability`):
observed always, online when the agent checked in within the last five
minutes. A slot is claimed in the database first, so it counts once however
many instances run the tick, and slots missed while MyPortal was down are
neither observed nor counted as offline.

The report for a company and month gives each device's availability (online
minutes over observed minutes), the company's, a day-by-day strip, Windows
patch compliance from the latest update scans and how many checks are failing
now. It renders as a page and as a PDF for quarterly reviews.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping

from app.core.logging import log_error
from app.repositories import rmm_availability as repo
from app.repositories import rmm_checks as checks_repo

SAMPLE_MINUTES = 5
ONLINE_WINDOW = timedelta(minutes=5)
KEEP_DAYS = 400
STALE_SCAN_DAYS = 14
TARGET_PERCENT = 99.0
_MONTH = re.compile(r"^(\d{4})-(\d{2})$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str) and value.strip():
        try:
            return _as_datetime(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def slot_for(now: datetime) -> datetime:
    return now.replace(minute=now.minute - now.minute % SAMPLE_MINUTES, second=0, microsecond=0)


def is_online(agent: Mapping[str, Any], now: datetime) -> bool:
    last_seen = _as_datetime(agent.get("last_seen_utc"))
    return last_seen is not None and now - last_seen <= ONLINE_WINDOW


async def sample(now: datetime | None = None) -> int:
    """Count the current slot for every active agent. Returns how many were sampled."""

    now = now or _utcnow()
    slot = slot_for(now)
    if not await repo.claim_slot(slot):
        return 0
    agents = [agent for agent in await checks_repo.list_active_agents() if agent.get("company_id") is not None]
    if agents:
        online = {int(agent["id"]) for agent in agents if is_online(agent, now)}
        await repo.add_minutes(slot.date(), agents, online, SAMPLE_MINUTES)
    if slot.hour == 0 and slot.minute == 0:
        await repo.prune(slot.date() - timedelta(days=KEEP_DAYS))
    return len(agents)


async def tick() -> None:
    try:
        await sample()
    except Exception as exc:  # noqa: BLE001 - a missed sample only lowers coverage
        log_error("RMM availability sample failed", error=str(exc))


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #


def parse_month(value: Any, now: datetime | None = None) -> date:
    """The first day of the month asked for (``YYYY-MM``), defaulting to this month."""

    today = (now or _utcnow()).date()
    current = today.replace(day=1)
    match = _MONTH.match(str(value or "").strip())
    if not match:
        return current
    year, month = int(match.group(1)), int(match.group(2))
    if not 2000 <= year <= 9999 or not 1 <= month <= 12:
        return current
    chosen = date(year, month, 1)
    return min(chosen, current)


def next_month(start: date) -> date:
    return date(start.year + (start.month == 12), start.month % 12 + 1, 1)


def previous_month(start: date) -> date:
    return date(start.year - (start.month == 1), (start.month - 2) % 12 + 1, 1)


def percent(online: Any, observed: Any) -> float | None:
    observed_value = float(observed or 0)
    if observed_value <= 0:
        return None
    return min(100.0, 100 * float(online or 0) / observed_value)


def variant(value: float | None) -> str:
    if value is None:
        return "neutral"
    if value >= TARGET_PERCENT:
        return "success"
    if value >= 95:
        return "warning"
    return "danger"


def patch_variant(value: float | None) -> str:
    if value is None:
        return "neutral"
    return "success" if value >= 95 else "warning" if value >= 80 else "danger"


def format_percent(value: float | None) -> str:
    if value is None:
        return "No data"
    if value >= 99.995:
        return "100%"
    return f"{value:.2f}%" if value >= 99 else f"{value:.1f}%"


def format_minutes(minutes: Any) -> str:
    total = max(0, int(minutes or 0))
    if total < 60:
        return f"{total} min"
    days, rest = divmod(total, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = ([f"{days} d"] if days else []) + ([f"{hours} h"] if hours else []) + ([f"{mins} min"] if mins else [])
    return " ".join(parts)


async def report(company_id: int, month: date, now: datetime | None = None) -> dict[str, Any]:
    now = now or _utcnow()
    end = next_month(month)
    devices = []
    online_total = observed_total = 0
    for row in await repo.device_totals(company_id, month, end):
        observed = int(row.get("observed_minutes") or 0)
        online = int(row.get("online_minutes") or 0)
        observed_total += observed
        online_total += online
        value = percent(online, observed)
        devices.append({
            "agent_id": int(row["agent_id"]), "asset_id": row.get("asset_id"),
            "name": row.get("asset_name") or row.get("hostname") or f"Agent {row['agent_id']}",
            "os": row.get("os") or "", "retired": str(row.get("agent_status") or "active") != "active",
            "observed_minutes": observed, "online_minutes": online, "offline_minutes": max(0, observed - online),
            "availability": value, "availability_label": format_percent(value), "variant": variant(value),
            "offline_label": format_minutes(max(0, observed - online)),
        })
    devices.sort(key=lambda item: (item["availability"] if item["availability"] is not None else 101, item["name"]))
    daily = {(_as_date(row["day"])): row for row in await repo.daily_totals(company_id, month, end)}
    days = []
    last_day = min(end - timedelta(days=1), now.date())
    for number in range(1, calendar.monthrange(month.year, month.month)[1] + 1):
        day = month.replace(day=number)
        row = daily.get(day)
        value = percent(row.get("online_minutes"), row.get("observed_minutes")) if row else None
        days.append({"day": day, "future": day > last_day, "availability": value, "variant": variant(value),
                     "label": f"{day.isoformat()}: {format_percent(value)}"})
    company_value = percent(online_total, observed_total)
    scans = await repo.update_scans(company_id)
    stale_before = now - timedelta(days=STALE_SCAN_DAYS)
    compliant = sum(1 for scan in scans if not int(scan.get("missing_count") or 0)
                    and (_as_datetime(scan.get("received_at")) or datetime.min) >= stale_before)
    missing = sum(1 for scan in scans if int(scan.get("missing_count") or 0))
    stale = sum(1 for scan in scans if (_as_datetime(scan.get("received_at")) or datetime.min) < stale_before)
    reboot = sum(1 for scan in scans if scan.get("reboot_pending"))
    patch_value = 100 * compliant / len(scans) if scans else None
    return {
        "month": month, "month_label": month.strftime("%B %Y"), "month_value": month.strftime("%Y-%m"),
        "previous_month": previous_month(month).strftime("%Y-%m"),
        "next_month": next_month(month).strftime("%Y-%m") if next_month(month) <= now.date() else None,
        "in_progress": end > now.date(),
        "devices": devices, "days": days,
        "availability": company_value, "availability_label": format_percent(company_value),
        "variant": variant(company_value), "target": TARGET_PERCENT,
        "below_target": sum(1 for item in devices if item["availability"] is not None
                            and item["availability"] < TARGET_PERCENT),
        "offline_label": format_minutes(max(0, observed_total - online_total)),
        "patch": {"scanned": len(scans), "compliant": compliant, "missing": missing, "stale": stale,
                  "reboot_pending": reboot, "percent": patch_value, "label": format_percent(patch_value),
                  "variant": patch_variant(patch_value)},
        "failing_checks": await repo.failing_checks(company_id),
        "generated_at": now,
        "latest_month": now.strftime("%Y-%m"),
    }
