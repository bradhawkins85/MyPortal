"""Storage for power-on alerts (:mod:`app.services.asset_power_alerts`).

``asset_power_on_alerts`` holds one row of settings per asset and
``asset_power_on_alert_recipients`` who it goes to: a portal user, a company
contact or typed details. ``portal_uptime_periods`` holds the stretches of time
MyPortal itself was running, so that devices reconnecting after it was down do
not count as turning on.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.database import db
from app.repositories.asset_power import signed_in_user

# A longer silence than this between ticks means MyPortal was not running.
TICK_GAP = timedelta(minutes=3)
# A device last seen this close to an outage was on when it began.
OUTAGE_MARGIN = timedelta(minutes=5)


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0)


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _naive_utc(value)
    if isinstance(value, str) and value.strip():
        try:
            return _naive_utc(datetime.fromisoformat(value.strip()))
        except ValueError:
            return None
    return None


async def get(asset_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT asset_id, mode, min_offline_minutes, channels, last_triggered_at, last_result_json, "
        "updated_by_user_id, updated_at FROM asset_power_on_alerts WHERE asset_id = ?",
        (asset_id,),
    )
    if not row:
        return None
    alert = dict(row)
    try:
        result = json.loads(alert.pop("last_result_json") or "null")
    except ValueError:
        result = None
    alert["last_result"] = result if isinstance(result, dict) else None
    alert["channels"] = [part for part in str(alert.get("channels") or "").split(",") if part]
    alert["last_triggered_at"] = _parse(alert.get("last_triggered_at"))
    return alert


async def list_recipients(asset_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, user_id, staff_id, name, email, mobile FROM asset_power_on_alert_recipients "
        "WHERE asset_id = ? ORDER BY id",
        (asset_id,),
    )
    return [dict(row) for row in rows]


async def save(
    asset_id: int,
    *,
    mode: str,
    min_offline_minutes: int,
    channels: Iterable[str],
    recipients: Iterable[Mapping[str, Any]],
    updated_by_user_id: int | None,
) -> None:
    """Create or replace the asset's alert. When it last went off is kept."""
    now = _naive_utc(datetime.now(timezone.utc))
    values = (mode, min_offline_minutes, ",".join(channels), updated_by_user_id, now, asset_id)
    if await db.fetch_one("SELECT asset_id FROM asset_power_on_alerts WHERE asset_id = ?", (asset_id,)):
        await db.execute(
            "UPDATE asset_power_on_alerts SET mode = ?, min_offline_minutes = ?, channels = ?, "
            "updated_by_user_id = ?, updated_at = ? WHERE asset_id = ?",
            values,
        )
    else:
        await db.execute(
            "INSERT INTO asset_power_on_alerts "
            "(mode, min_offline_minutes, channels, updated_by_user_id, updated_at, asset_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            values,
        )
    await db.execute("DELETE FROM asset_power_on_alert_recipients WHERE asset_id = ?", (asset_id,))
    for person in recipients:
        await db.execute(
            "INSERT INTO asset_power_on_alert_recipients (asset_id, user_id, staff_id, name, email, mobile) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (asset_id, person.get("user_id"), person.get("staff_id"),
             person.get("name"), person.get("email"), person.get("mobile")),
        )


async def delete(asset_id: int) -> None:
    await db.execute("DELETE FROM asset_power_on_alert_recipients WHERE asset_id = ?", (asset_id,))
    await db.execute("DELETE FROM asset_power_on_alerts WHERE asset_id = ?", (asset_id,))


async def claim(asset_id: int, *, seen: datetime, min_offline_minutes: int) -> bool:
    """Take the alert for the device's return at ``seen``; one caller succeeds.

    A device has to be away ``min_offline_minutes`` to alert again, so an alert
    more recent than that is for this same return.
    """
    seen = _naive_utc(seen)
    return await db.execute_rowcount(
        "UPDATE asset_power_on_alerts SET last_triggered_at = ? WHERE asset_id = ? AND mode <> 'off' "
        "AND (last_triggered_at IS NULL OR last_triggered_at <= ?)",
        (seen, asset_id, seen - timedelta(minutes=min_offline_minutes)),
    ) > 0


async def finish(asset_id: int, *, seen: datetime, result: Mapping[str, Any], sent: bool) -> None:
    """Record what was sent, and turn a "next time only" alert off if anything was."""
    seen = _naive_utc(seen)
    await db.execute(
        "UPDATE asset_power_on_alerts SET last_result_json = ? WHERE asset_id = ?",
        (json.dumps(result), asset_id),
    )
    if sent:
        # Not if someone set the alert up again while it was being sent.
        await db.execute(
            "UPDATE asset_power_on_alerts SET mode = 'off' "
            "WHERE asset_id = ? AND mode = 'once' AND last_triggered_at = ?",
            (asset_id, seen),
        )


async def record_tick(now: datetime | None = None) -> None:
    """Note that MyPortal is running, starting a new period after a gap."""
    current = _naive_utc(now or datetime.now(timezone.utc))
    latest = await db.fetch_one(
        "SELECT id, last_tick_at FROM portal_uptime_periods ORDER BY started_at DESC, id DESC LIMIT 1"
    )
    last = _parse(latest["last_tick_at"]) if latest else None
    if last is not None and current - last <= TICK_GAP:
        if current > last:
            await db.execute(
                "UPDATE portal_uptime_periods SET last_tick_at = ? WHERE id = ?", (current, latest["id"])
            )
        return
    await db.execute(
        "INSERT INTO portal_uptime_periods (started_at, last_tick_at) VALUES (?, ?)", (current, current)
    )


async def offline_since(last_seen: datetime) -> datetime:
    """When a device last seen at ``last_seen`` can first be said to be offline.

    A device seen right up until MyPortal went down may have stayed on, so its
    time offline counts from when MyPortal came back.
    """
    since = _naive_utc(last_seen)
    while True:
        period = await db.fetch_one(
            "SELECT last_tick_at FROM portal_uptime_periods WHERE started_at <= ? "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (since,),
        )
        following = await db.fetch_one(
            "SELECT started_at FROM portal_uptime_periods WHERE started_at > ? ORDER BY started_at, id LIMIT 1",
            (since,),
        )
        last_tick = _parse(period["last_tick_at"]) if period else None
        restarted = _parse(following["started_at"]) if following else None
        if last_tick is None or restarted is None or last_tick - since > OUTAGE_MARGIN:
            return since
        since = restarted


async def reported_user(device_id: int, *, since: datetime) -> str | None:
    """Who the device says is signed in, or ``None`` until it reports after ``since``.

    Only a heartbeat carries the signed-in person; ``last_seen_utc`` is its time.
    """
    device = await db.fetch_one(
        "SELECT console_user, console_user_active, last_seen_utc FROM tray_devices WHERE id = ?", (device_id,)
    )
    reported = _parse(device.get("last_seen_utc")) if device else None
    if reported is None or reported < _naive_utc(since):
        return None
    return signed_in_user(device.get("console_user"), device.get("console_user_active"))
