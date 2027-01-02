"""Synology NAS devices, read over SNMP, and the **Synology NAS** check type.

A device on the NAS's network walks the subtrees in :func:`roots` and reports
every value it found, or an error when it could not read them all. Synology
describes them in its SYSTEM, DISK and RAID MIBs: the system, power and fan
status, temperature and DSM version; each drive's status, health and
temperature; and each volume's and storage pool's status and size.

:func:`parse` turns the values into a NAS and :func:`evaluate` judges one check
against it. A check watches one :data:`CONDITIONS` entry, so that each kind of
problem has its own ticket.
"""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Mapping

CONDITIONS = {
    "space": "Disk space is running low",
    "health": "A drive, RAID, fan or power fault",
    "temperature": "The NAS or a drive is too hot",
    "update": "A DSM update is available",
}
METRICS = {"free_percent": "free space (%)", "free_gb": "free space (GB)"}
# Synology's volume sizes are 64-bit counters, which SNMP v1 cannot carry.
SNMP_VERSIONS = ("v2c", "v3")
RESULT_EXAMPLES = ("free", "degraded", "crashed", "health", "No SNMP answer")
DEFAULT_SPACE_PERCENT = 15.0
DEFAULT_TEMPERATURE = 60.0
MAX_VALUES = 2000

_SYSTEM = "1.3.6.1.4.1.6574.1"
_DISK = "1.3.6.1.4.1.6574.2.1.1"
_RAID = "1.3.6.1.4.1.6574.3.1.1"
_SYSTEM_FIELDS = {
    "1.0": "status", "2.0": "temperature", "3.0": "power", "4.1.0": "system_fan", "4.2.0": "cpu_fan",
    "5.1.0": "model", "5.3.0": "version", "5.4.0": "update",
}
_DISK_FIELDS = {"2": "name", "5": "status", "6": "temperature", "13": "health"}
_RAID_FIELDS = {"2": "name", "3": "status", "4": "free", "5": "total"}
_ROOTS = {
    "space": [f"{_RAID}.2", f"{_RAID}.4", f"{_RAID}.5"],
    "health": [_SYSTEM, f"{_RAID}.2", f"{_RAID}.3", f"{_DISK}.2", f"{_DISK}.5", f"{_DISK}.13"],
    "temperature": [_SYSTEM, f"{_DISK}.2", f"{_DISK}.6"],
    "update": [_SYSTEM],
}

_SYSTEM_FAULTS = {"status": "System fault", "power": "Power supply failed", "system_fan": "System fan failed",
                  "cpu_fan": "CPU fan failed"}
_RAID_FAULTS = {11: "degraded", 12: "crashed"}
_RAID_ACTIVITY = {
    2: "repairing", 3: "migrating", 4: "expanding", 5: "being deleted", 6: "being created", 7: "syncing",
    8: "parity checking", 9: "assembling", 10: "cancelling", 13: "scrubbing",
}
_DISK_FAULTS = {4: "system partition failed", 5: "crashed"}
_DISK_HEALTH_FAULTS = {2: "health warning", 3: "health critical", 4: "failing"}
# What sits beside the volumes in the RAID table; its free space is what no volume uses yet.
_NOT_VOLUMES = ("pool", "group", "cache")
GB = 1024 ** 3


# In the vendor of a NAS's network card, its default host name or its scanned operating system.
_SIGNS = ("synology", "diskstation", "rackstation")


def is_synology(device: Mapping[str, Any]) -> bool:
    """Whether a device found by the network scanner looks like a Synology NAS."""

    return any(sign in str(device.get(field) or "").casefold() for sign in _SIGNS
               for field in ("mac_vendor", "hostname", "os_details", "device_type_name"))


def roots(condition: str) -> list[str]:
    """The subtrees the agent reads for a condition."""

    return list(_ROOTS.get(condition, ()))


def volume_name(value: Any) -> str:
    """A volume as Synology names it: "2" is "Volume 2", and blank is every volume (``*``)."""

    name = str(value or "").strip()
    return f"Volume {int(name)}" if re.fullmatch(r"[0-9]{1,4}", name) else name or "*"


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _round(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _size(value: float) -> str:
    return f"{_round(value / GB / 1024)} TB" if value >= 1024 * GB else f"{_round(value / GB)} GB"


def _table(values: Mapping[str, str], prefix: str, fields: Mapping[str, str]) -> list[dict[str, str]]:
    """A MIB table's rows in index order; rows without a name are left out."""

    rows: dict[str, dict[str, str]] = {}
    for column, field in fields.items():
        start = f"{prefix}.{column}."
        for oid, value in values.items():
            if oid.startswith(start):
                rows.setdefault(oid[len(start):], {})[field] = value
    return [row for _index, row in sorted(rows.items(), key=lambda item: (len(item[0]), item[0])) if row.get("name")]


def parse(values: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The reported values as the NAS's ``system`` fields, ``disks`` and ``raids``."""

    found = {str(item.get("oid") or "").strip().lstrip("."): str(item.get("value") if item.get("value") is not None else "")
             .strip()[:255] for item in values}
    return {
        "system": {field: found[f"{_SYSTEM}.{oid}"] for oid, field in _SYSTEM_FIELDS.items() if f"{_SYSTEM}.{oid}" in found},
        "disks": _table(found, _DISK, _DISK_FIELDS),
        "raids": _table(found, _RAID, _RAID_FIELDS),
    }


def describe(host: str, settings: Mapping[str, Any]) -> str:
    """When the check fails, in words."""

    condition = settings.get("condition")
    if condition == "space":
        volume = volume_name(settings.get("volume"))
        unit = " GB" if settings.get("metric") == "free_gb" else "%"
        return (f"Free space on {'any volume' if volume == '*' else volume} of {host} is below "
                f"{_round(_number(settings.get('threshold')) or 0)}{unit}")
    if condition == "temperature":
        limit = _number(settings.get("max_temperature_c")) or DEFAULT_TEMPERATURE
        return f"{host} or one of its drives is above {_round(limit)} °C"
    if condition == "update":
        return f"{host} has a DSM update available"
    return f"{host} has a RAID, drive, fan, power or system fault"


def volume_results(settings: Mapping[str, Any], item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each watched volume's own result, as :func:`app.services.rmm_checks.drive_results` has them."""

    volumes = [raid for raid in parse(item.get("values") or [])["raids"]
               if not any(word in raid["name"].casefold() for word in _NOT_VOLUMES)]
    wanted = volume_name(settings.get("volume")).casefold()
    percent = (settings.get("metric") or "free_percent") == "free_percent"
    limit = _number(settings.get("threshold")) or 0.0
    results = []
    for raid in volumes:
        if wanted not in ("*", raid["name"].casefold()):
            continue
        free, total = _number(raid.get("free")), _number(raid.get("total"))
        if free is None or not total or total < 0:
            results.append({"drive": raid["name"], "problem": True, "value": -1.0, "text": "reports no size"})
            continue
        share = 100 * free / total
        value = share if percent else free / GB
        results.append({"drive": raid["name"], "problem": value < limit, "value": value,
                        "text": f"{_size(free)} free ({_round(share)}%)"})
    return results


def _space(settings: Mapping[str, Any], item: Mapping[str, Any]) -> tuple[bool, str]:
    volumes = volume_results(settings, item)
    if not volumes:
        wanted = volume_name(settings.get("volume"))
        return True, "No volumes were found on the NAS" if wanted == "*" else f"{wanted} was not found on the NAS"

    def label(volume: Mapping[str, Any]) -> str:
        return f"{volume['drive']}: {volume['text']}"

    low = [label(volume) for volume in volumes if volume["problem"]]
    if low:
        return True, "; ".join(low)
    lowest = label(min(volumes, key=lambda volume: volume["value"]))
    return False, lowest if len(volumes) == 1 else f"Lowest: {lowest}"


def _health(nas: Mapping[str, Any]) -> tuple[bool, str]:
    system, disks, raids = nas["system"], nas["disks"], nas["raids"]
    known = [raid for raid in raids if _number(raid.get("status")) is not None]
    if "status" not in system and not known and not any("status" in disk for disk in disks):
        return True, "The NAS does not report its hardware status"
    faults = [text for field, text in _SYSTEM_FAULTS.items() if _number(system.get(field)) == 2]
    faults += [f"{raid['name']}: {_RAID_FAULTS[int(status)]}" for raid in known
               if (status := _number(raid["status"])) in _RAID_FAULTS]
    for disk in disks:
        found = [words[int(code)] for words, field in ((_DISK_FAULTS, "status"), (_DISK_HEALTH_FAULTS, "health"))
                 if (code := _number(disk.get(field))) in words]
        if found:
            faults.append(f"{disk['name']}: {', '.join(found)}")
    if faults:
        return True, "; ".join(faults)
    text = f"{system.get('model') or 'NAS'} healthy, {len(disks)} drive{'s' if len(disks) != 1 else ''}"
    activity = [f"{raid['name']} {_RAID_ACTIVITY[int(status)]}" for raid in known
                if (status := _number(raid["status"])) in _RAID_ACTIVITY]
    return False, "; ".join([text, *activity])


def _temperature(settings: Mapping[str, Any], nas: Mapping[str, Any]) -> tuple[bool, str]:
    readings = [("NAS", _number(nas["system"].get("temperature")))]
    readings += [(disk["name"], _number(disk.get("temperature"))) for disk in nas["disks"]]
    found = [(name, value) for name, value in readings if value is not None]
    if not found:
        return True, "The NAS does not report its temperature"
    limit = _number(settings.get("max_temperature_c")) or DEFAULT_TEMPERATURE
    hot = [f"{name}: {_round(value)} °C" for name, value in found if value > limit]
    if hot:
        return True, "; ".join(hot)
    name, value = max(found, key=lambda reading: reading[1])
    return False, f"Hottest: {name}: {_round(value)} °C"


def _update(nas: Mapping[str, Any]) -> tuple[bool, str]:
    status = _number(nas["system"].get("update"))
    version = nas["system"].get("version") or "DSM"
    if status is None:
        return True, "The NAS does not report whether an update is available"
    if status == 1:
        return True, f"DSM update available (running {version})"
    return False, f"{version} is up to date" if status == 2 else f"{version}; it could not check for updates"


def evaluate(host: str, settings: Mapping[str, Any], item: Mapping[str, Any] | None) -> tuple[bool, str] | None:
    """Whether the NAS has the check's problem, and the result in words.

    ``item`` is what the agent read for the check; None waits for one."""

    if item is None:
        return None
    if item.get("error"):
        return True, f"No SNMP answer from {host}: {str(item['error'])[:200]}"
    nas = parse(item.get("values") or [])
    if not any(nas.values()):
        return True, f"{host} answered, but without a Synology NAS's details"
    condition = settings.get("condition")
    if condition == "space":
        return _space(settings, item)
    if condition == "temperature":
        return _temperature(settings, nas)
    if condition == "update":
        return _update(nas)
    return _health(nas)
