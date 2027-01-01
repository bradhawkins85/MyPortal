"""Charts of a device's stats for the asset page.

The samples come from the separate stats database (:mod:`app.core.stats_database`)
and are drawn as inline SVG on the server, so the page needs no chart library.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from app.core.config import get_settings
from app.core.logging import log_warning
from app.core.stats_database import stats_db
from app.repositories import rmm_inventory as inventory_repo
from app.repositories import rmm_stats as repo

RANGES = {"1h": ("Last 1 hour", timedelta(hours=1)), "24h": ("Last 24 hours", timedelta(days=1)), "7d": ("Last 7 days", timedelta(days=7)),
          "30d": ("Last 30 days", timedelta(days=30))}
DEFAULT_RANGE = "24h"
STAT_TYPES = {"all": "All stat types", "cpu": "CPU", "memory": "Memory", "disk": "Disk",
              "network": "Network", "ping": "Ping", "temperature": "Temperature"}
TYPE_METRICS = {"cpu": {"cpu_percent"}, "memory": {"memory_used_percent"},
                "disk": {"disk_free_percent"}, "network": {"net_in_bps", "net_out_bps"},
                "ping": {"ping_ms"}, "temperature": {"temperature_celsius"}}
WIDTH = 600
HEIGHT = 160
MAX_POINTS = 240
MAX_SERIES = 6
GB = 1024 ** 3
# The names Proxmox VE gives guest disks: subvol-101-disk-0 (container), vm-120-disk-1,
# and the same for templates (basevol-, base-).
_GUEST_DISK = re.compile(r"/(subvol|basevol|vm|base)-(\d+)-(disk-\d+)$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _nice_max(value: float) -> float:
    """A round axis maximum at or above ``value``."""

    if value <= 0:
        return 1.0
    magnitude = 10 ** (len(str(int(value))) - 1)
    for step in (1, 2, 2.5, 5, 10):
        if value <= step * magnitude:
            return float(step * magnitude)
    return float(10 * magnitude)


def _label(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _average(points: list[tuple[datetime, float]], since: datetime, span: float) -> list[tuple[datetime, float]]:
    """Average points into at most MAX_POINTS buckets across the range."""

    if len(points) <= MAX_POINTS:
        return points
    buckets: dict[int, list[tuple[datetime, float]]] = defaultdict(list)
    for when, value in points:
        index = min(MAX_POINTS - 1, int((when - since).total_seconds() / span * MAX_POINTS))
        buckets[index].append((when, value))
    return [
        (items[len(items) // 2][0], sum(value for _when, value in items) / len(items))
        for _index, items in sorted(buckets.items())
    ]


def chart(title: str, unit: str, series: Iterable[tuple[str, list[tuple[datetime, float]]]], *,
          since: datetime, until: datetime, gap: timedelta, fixed_max: float | None = None,
          allow_negative: bool = False, kind: str = "") -> dict[str, Any] | None:
    """One chart of stat type ``kind``: SVG polyline points for each series in a WIDTH x HEIGHT box.

    A line breaks where samples are further apart than ``gap``, so a device
    that was off shows as a gap rather than a straight line."""

    span = max((until - since).total_seconds(), 1.0)
    lines = [(name, sorted(points)) for name, points in series if points][:MAX_SERIES]
    if not lines:
        return None
    peak = max(value for _name, points in lines for _when, value in points)
    top = fixed_max if fixed_max is not None else _nice_max(peak * 1.1)
    bottom = min(0.0, min(value for _name, points in lines for _when, value in points)) if allow_negative else 0.0
    drawn = []
    for index, (name, points) in enumerate(lines):
        # Preserve real outages before averaging; long-range buckets can be
        # hours apart even when raw samples arrive every 15 minutes.
        raw_segments: list[list[tuple[datetime, float]]] = []
        previous: datetime | None = None
        for when, value in points:
            if previous is None or when - previous > gap:
                raw_segments.append([])
            raw_segments[-1].append((when, value))
            previous = when
        segments = []
        hover = []
        for raw in raw_segments:
            segment = []
            for when, value in _average(raw, since, span):
                x = (when - since).total_seconds() / span * WIDTH
                y = HEIGHT - (max(bottom, min(value, top)) - bottom) / (top - bottom) * HEIGHT
                segment.append(f"{x:.1f},{y:.1f}")
                # What the hover readout shows at this point: x, y, UTC time, value.
                hover.append([round(x, 1), round(y, 1), when.isoformat(), f"{_label(value)} {unit}".strip()])
            segments.append(segment)
        latest = points[-1][1]
        drawn.append({
            "name": name,
            "colour": index,
            "segments": [" ".join(segment) for segment in segments],
            # A single point in a segment draws as a dot.
            "dots": [segment[0] for segment in segments if len(segment) == 1],
            "points": hover,
            "latest": f"{_label(latest)} {unit}".strip(),
            "peak": f"{_label(max(value for _when, value in points))} {unit}".strip(),
        })
    return {
        "type": kind,
        "title": title,
        "unit": unit,
        "width": WIDTH,
        "height": HEIGHT,
        "top": f"{_label(top)} {unit}".strip(),
        "middle": f"{_label((top + bottom) / 2)} {unit}".strip(),
        "bottom": f"{_label(bottom)} {unit}".strip(),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "series": drawn,
    }


def _temperature_hardware(instance: Any) -> str:
    """Read the reported hardware name without guessing a category from its model."""
    try:
        sensor = json.loads(instance)
        name = sensor.get("hardware", "") if isinstance(sensor, dict) else ""
        return name if isinstance(name, str) else ""
    except (ValueError, TypeError):
        return ""


def _temperature_order(instance: str) -> tuple[Any, ...]:
    """Sort sensors by device, then name with Core 2 before Core 10.

    Stored instances start with a hashed ID, so their own order mixes the devices."""

    try:
        sensor = json.loads(instance)
        hardware, name = str(sensor["hardware"]), str(sensor["name"])
    except (ValueError, TypeError, KeyError):
        return (1, instance, [], instance)
    # Splitting on digits alternates text and number, so like compares with like.
    parts = [int(part) if index % 2 else part for index, part in enumerate(re.split(r"([0-9]+)", name.casefold()))]
    return (0, hardware.casefold(), parts, instance)


def guest_disk(mount: str) -> dict[str, Any] | None:
    """The guest a mounted Proxmox VE disk belongs to, or None for the device's own volumes."""

    match = _GUEST_DISK.search(mount)
    if not match:
        return None
    # Container disks can also be named vm-…, so only subvol says what the guest is.
    kind = "CT" if match.group(1) in ("subvol", "basevol") else "Guest"
    return {"kind": kind, "vmid": int(match.group(2)), "disk": match.group(3)}


def _guest_disk_title(disk: Mapping[str, Any], guest: Mapping[str, Any] | None) -> str:
    kind = ("CT" if guest.get("type") == "lxc" else "VM") if guest else disk["kind"]
    name = f" ({guest['name']})" if guest and guest.get("name") else ""
    return f"Disk free · {kind} {disk['vmid']}{name} · {disk['disk']}"


async def _proxmox_guests(agent_id: int | None, samples: Iterable[Mapping[str, Any]]) -> dict[int, dict[str, Any]]:
    """The host's guests by VMID, read only when there are guest disks to name."""

    mounts = {str(sample.get("instance") or "") for sample in samples if sample["metric"] == "disk_free_percent"}
    if agent_id is None or not any(guest_disk(mount) for mount in mounts):
        return {}
    inventory = await inventory_repo.get_for_agent(agent_id)
    proxmox = ((inventory or {}).get("details") or {}).get("proxmox") or {}
    return {int(guest["vmid"]): guest for guest in proxmox.get("guests") or []}


def build_charts(samples: Iterable[dict[str, Any]], *, since: datetime, until: datetime,
                 stat_type: str = "all", hardware: str = "",
                 guests: Mapping[int, Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    by_metric: dict[str, dict[str, list[tuple[datetime, float]]]] = defaultdict(lambda: defaultdict(list))
    metrics = TYPE_METRICS.get(stat_type)
    for sample in samples:
        if metrics is not None and sample["metric"] not in metrics:
            continue
        if (hardware and sample["metric"] == "temperature_celsius"
                and _temperature_hardware(sample.get("instance")) != hardware):
            continue
        by_metric[str(sample["metric"])][str(sample.get("instance") or "")].append(
            (_as_datetime(sample["sampled_at"]), float(sample["value"])))
    gap = timedelta(minutes=get_settings().stats_sample_minutes * 3)
    common = {"since": since, "until": until, "gap": gap}
    # A Proxmox VE host also mounts its guests' disks: each gets its own chart after the host's volumes.
    volumes, guest_disks = [], []
    for mount, points in sorted(by_metric["disk_free_percent"].items()):
        disk = guest_disk(mount)
        if disk:
            guest_disks.append((disk["vmid"], mount, _guest_disk_title(disk, (guests or {}).get(disk["vmid"])), points))
        else:
            volumes.append((mount, points))
    charts = [
        chart("CPU", "%", [("CPU", by_metric["cpu_percent"][""])], fixed_max=100, kind="cpu", **common),
        chart("Memory used", "%", [("Memory", by_metric["memory_used_percent"][""])], fixed_max=100, kind="memory", **common),
        chart("Disk free", "%", volumes, fixed_max=100, kind="disk", **common),
    ]
    charts += [chart(title, "%", [(mount, points)], fixed_max=100, kind="disk", **common)
               for _vmid, mount, title, points in sorted(guest_disks, key=lambda item: item[:2])]
    # Network: every interface added together, in Mbps.
    totals: dict[str, dict[datetime, float]] = {"Received": defaultdict(float), "Sent": defaultdict(float)}
    for metric, label in (("net_in_bps", "Received"), ("net_out_bps", "Sent")):
        for points in by_metric[metric].values():
            for when, value in points:
                totals[label][when] += value / 1_000_000
    charts.append(chart("Network", "Mbps", [(label, sorted(points.items())) for label, points in totals.items()],
                        kind="network", **common))
    charts.append(chart("Ping", "ms", sorted(by_metric["ping_ms"].items()), kind="ping", **common))
    # One chart per sensor: avoid silently dropping sensors at MAX_SERIES.
    # Temperature readings arrive every 15 minutes, independent of checks.
    temperature_series = sorted(by_metric["temperature_celsius"].items(), key=lambda item: _temperature_order(item[0]))
    labels = Counter()
    for instance, _points in temperature_series:
        try:
            sensor = json.loads(instance)
            labels[(sensor["hardware"], sensor["name"])] += 1
        except (ValueError, TypeError, KeyError):
            # A malformed sensor label is skipped in the duplicate-counting pass.
            pass
    numbered = Counter()
    for instance, points in temperature_series:
        try:
            sensor = json.loads(instance)
            label = (sensor["hardware"], sensor["name"])
            numbered[label] += 1
            suffix = f" · sensor {numbered[label]}" if labels[label] > 1 else ""
            title = f"Temperature · {sensor['hardware']} · {sensor['name']}{suffix}"
        except (ValueError, TypeError, KeyError):
            title = f"Temperature · {instance}"
        charts.append(chart(title, "°C", [("Temperature", points)], since=since, until=until,
                            gap=max(gap, timedelta(minutes=45)), allow_negative=True,
                            kind="temperature"))
    return [item for item in charts if item]


def group_charts(charts: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The charts under their stat type, in STAT_TYPES order, without empty types."""

    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in charts:
        by_type[item["type"]].append(item)
    return [{"key": name, "label": label, "charts": by_type[name]}
            for name, label in STAT_TYPES.items() if by_type[name]]


async def asset_stats_context(asset_id: int, range_key: str | None = None,
                              stat_type: str | None = None, hardware: str | None = None,
                              *, temperatures: bool = True, agent_id: int | None = None) -> dict[str, Any]:
    """The asset page's Machine stats section.

    ``agent_id`` is the device's agent, whose inventory names Proxmox VE guests.

    ``temperatures`` false leaves out temperature history and filters, as for
    Windows assets (see ``rmm_scripts._without_windows_temperatures``).
    """

    key = range_key if range_key in RANGES else DEFAULT_RANGE
    types = {name: label for name, label in STAT_TYPES.items() if temperatures or name != "temperature"}
    selected_type = stat_type if stat_type in types else "all"
    selected_hardware = (hardware or "")[:40] if temperatures else ""
    until = _utcnow()
    since = until - RANGES[key][1]
    status = stats_db.status()
    context: dict[str, Any] = {
        "database": {"configured": status["configured"], "connected": status["connected"]},
        "range": key,
        "ranges": [{"key": name, "label": label} for name, (label, _span) in RANGES.items()],
        "type": selected_type,
        "types": [{"key": name, "label": label} for name, label in types.items()],
        "temperatures": temperatures,
        "hardware": selected_hardware,
        "hardware_choices": [selected_hardware] if selected_hardware else [],
        "filtered": selected_type != "all" or bool(selected_hardware),
        "charts": [],
        "groups": [],
        "sample_minutes": get_settings().stats_sample_minutes,
        "retention_days": get_settings().stats_retention_days,
    }
    if not await stats_db.ensure_connected():
        return context
    context["database"]["connected"] = True
    try:
        samples = await repo.list_samples(asset_id=asset_id, since=since)
    except Exception as exc:  # the asset page must not fail with the stats database
        log_warning("Could not read RMM device stats for the asset page", asset_id=asset_id, error=str(exc))
        return context
    if not temperatures:
        samples = [sample for sample in samples if sample["metric"] != "temperature_celsius"]
    hardware_names = {_temperature_hardware(sample.get("instance")) for sample in samples
                      if sample["metric"] == "temperature_celsius"}
    if selected_hardware:
        hardware_names.add(selected_hardware)
    context["hardware_choices"] = sorted((name for name in hardware_names if name), key=str.casefold)
    context["charts"] = build_charts(samples, since=since, until=until, stat_type=selected_type,
                                     hardware=selected_hardware,
                                     guests=await _proxmox_guests(agent_id, samples))
    context["groups"] = group_charts(context["charts"])
    return context


def sample_time(now: datetime) -> datetime:
    minutes = get_settings().stats_sample_minutes
    start = now.replace(second=0, microsecond=0)
    return start - timedelta(minutes=(start.hour * 60 + start.minute) % minutes)


def thermal_samples(agent: dict[str, Any], snapshot: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Bucket check-in temperatures using server receipt time and stable sensor IDs."""
    if not agent.get("asset_id") or not agent.get("company_id"):
        return []
    rows = []
    seen = set()
    for sensor in snapshot.get("sensors") or []:
        value = float(sensor["celsius"])
        identifier = str(sensor["id"])
        if identifier in seen or not math.isfinite(value) or not -100 <= value <= 250:
            continue
        seen.add(identifier)
        # Keep a stable identity even when two CPU cores have the same label.
        instance = json.dumps({"id": hashlib.sha256(identifier.encode()).hexdigest()[:16],
                               "hardware": "".join(c for c in str(sensor["hardware"]) if c.isprintable())[:40], "name": "".join(c for c in str(sensor["name"]) if c.isprintable())[:40]},
                              ensure_ascii=False, separators=(",", ":"))
        rows.append({"company_id": agent["company_id"], "asset_id": agent["asset_id"], "agent_id": agent["id"],
                     "metric": "temperature_celsius", "instance": instance,
                     "value": round(value, 3), "sampled_at": sample_time(now)})
    return rows


async def ingest_thermal(agent: dict[str, Any], snapshot: dict[str, Any]) -> int:
    """History is best effort; a stats outage must never reject agent check-in."""
    try:
        samples = thermal_samples(agent, snapshot, _utcnow())
        if samples and await stats_db.ensure_connected():
            return await repo.insert_samples(samples)
    except Exception as exc:
        log_warning("Could not store RMM temperatures", agent_id=agent.get("id"), error=str(exc))
    return 0
