"""Power and sign-in history for assets (like MeshCentral's power state).

Each row of ``asset_power_sessions`` is one stretch of time the device's tray
agent was checking in, with the person signed in at the console during it
(``''`` when nobody was). A check-in within :data:`SESSION_GAP` of the latest
stretch extends it; a longer silence means the device was off (or offline) and
the next check-in starts a new stretch. A change of signed-in user ends the
stretch and starts another at the same moment. Only on/off and who was signed
in are kept, never what anyone did.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.config import get_settings
from app.core.database import db
from app.core.logging import log_warning

# The tray agent's WebSocket touches presence every ~15 seconds and its
# console user check runs every minute, so five minutes of silence means the
# device went off (or lost its connection).
SESSION_GAP = timedelta(minutes=5)
# Extending a stretch rewrites its row at most this often.
WRITE_INTERVAL = timedelta(seconds=30)
HISTORY_DAYS = 7


def retention_days() -> int:
    """Days of history kept (``ASSET_POWER_HISTORY_RETENTION_DAYS``); 0 keeps it forever."""
    return max(0, int(get_settings().asset_power_history_retention_days))


def _naive_utc(value: datetime | None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0)


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _naive_utc(value)
    if isinstance(value, str) and value.strip():
        try:
            return _naive_utc(datetime.fromisoformat(value.strip().replace(" ", "T", 1)))
        except ValueError:
            return None
    return None


def signed_in_user(console_user: Any, console_user_active: Any) -> str:
    """The person a tray device reports at the console, or ``''`` for nobody."""
    if console_user_active in (0, False, "0"):
        return ""
    user = str(console_user or "").strip()
    # Older tray services reported their own SYSTEM / machine account.
    if user.endswith("$") or user.upper() in {"SYSTEM", "ROOT"}:
        return ""
    return user[:255]


async def record_check_in(asset_id: int, seen_at: datetime | None, console_user: str) -> None:
    """Extend or start the asset's power stretch for a check-in at ``seen_at``."""
    seen = _naive_utc(seen_at)
    latest = await db.fetch_one(
        "SELECT id, started_at, ended_at, console_user FROM asset_power_sessions "
        "WHERE asset_id = ? ORDER BY ended_at DESC, id DESC LIMIT 1",
        (asset_id,),
    )
    if latest:
        ended = _parse(latest.get("ended_at"))
        if ended is not None and seen <= ended:
            return
        if ended is not None and seen - ended <= SESSION_GAP:
            if str(latest.get("console_user") or "") == console_user:
                if seen - ended >= WRITE_INTERVAL:
                    await db.execute(
                        "UPDATE asset_power_sessions SET ended_at = ? WHERE id = ?",
                        (seen, latest["id"]),
                    )
                return
            # Someone signed in or out: close this stretch and start the next.
            await db.execute(
                "UPDATE asset_power_sessions SET ended_at = ? WHERE id = ?",
                (seen, latest["id"]),
            )
    await db.execute(
        "INSERT INTO asset_power_sessions (asset_id, started_at, ended_at, console_user) "
        "VALUES (?, ?, ?, ?)",
        (asset_id, seen, seen, console_user),
    )
    retention = retention_days()
    if retention > 0:
        await db.execute(
            "DELETE FROM asset_power_sessions WHERE asset_id = ? AND ended_at < ?",
            (asset_id, seen - timedelta(days=retention)),
        )


async def prune(now: datetime | None = None) -> int:
    """Remove every asset's sessions older than the retention period.

    Covers devices that no longer check in. Does nothing when history is kept
    forever (retention 0). Returns the number of sessions removed.
    """
    retention = retention_days()
    if retention <= 0:
        return 0
    return await db.execute_rowcount(
        "DELETE FROM asset_power_sessions WHERE ended_at < ?",
        (_naive_utc(now) - timedelta(days=retention),),
    )


async def record_tray_check_in(device_id: int, seen_at: datetime | None = None) -> None:
    """Record a tray agent check-in in its asset's power history. Best effort."""
    try:
        device = await db.fetch_one(
            "SELECT asset_id, console_user, console_user_active FROM tray_devices "
            "WHERE id = ? AND status = 'active'",
            (device_id,),
        )
        if not device or not device.get("asset_id"):
            return
        await record_check_in(
            int(device["asset_id"]),
            seen_at,
            signed_in_user(device.get("console_user"), device.get("console_user_active")),
        )
    except Exception as exc:  # noqa: BLE001 - history must never fail a check-in
        log_warning("Could not record asset power history", device_id=device_id, error=str(exc))


async def list_sessions(
    asset_id: int, *, days: int = HISTORY_DAYS, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Power stretches overlapping the last ``days`` days, oldest first."""
    since = _naive_utc(now) - timedelta(days=days + 1)
    rows = await db.fetch_all(
        "SELECT started_at, ended_at, console_user FROM asset_power_sessions "
        "WHERE asset_id = ? AND ended_at >= ? ORDER BY started_at, id",
        (asset_id, since),
    )
    return [dict(row) for row in rows]
