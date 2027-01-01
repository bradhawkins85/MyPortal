"""Backups received by a Proxmox Backup Server, and how they relate to the jobs MyPortal already has.

A virtual machine's Proxmox VE host and the server holding its backups both name the same snapshot. When they do,
the virtual machine keeps its one job and the server's copy is linked to it. Only backups that no job explains get a
job of their own. Used by :mod:`app.services.rmm_backups`, which holds the company's lock meanwhile.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Mapping

from app.repositories import backup_jobs as jobs_repo
from app.repositories import rmm_backups as repo
from app.services import audit as audit_service
from app.services import backup_jobs

PRODUCT = "pbs_backup"
# Time for the virtual machine's own host to report a backup before it counts as unexplained.
GRACE = timedelta(hours=2)
# A host names a virtual machine's newest snapshots at every check, so older ones are from backups long since matched.
SNAPSHOTS_KEPT = timedelta(days=2)
# A check looks back 8 days, so a weekly backup is matched again before this runs out.
PLACES_SHOWN = timedelta(days=9)

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_NAMED_GAPS = {"weekly": 7, "monthly": 31, "quarterly": 92, "semiannually": 184, "semi-annually": 184,
               "yearly": 366, "annually": 366}


def longest_gap(schedule: str) -> int:
    """The most days between two runs of a Proxmox calendar event, such as ``sat 18:15`` or ``*-*-1,15 02:00``."""

    text = schedule.strip().lower()
    if text in _NAMED_GAPS:
        return _NAMED_GAPS[text]
    weekdays: set[int] = set()
    first = re.split(r"[\s]+", text)[0]
    for start, end in re.findall(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*(?:(?:\.\.|-)(mon|tue|wed|thu|fri|sat|sun)[a-z]*)?", first):
        low, high = _DAYS.index(start), _DAYS.index(end or start)
        weekdays |= {day % 7 for day in range(low, (high if high >= low else high + 7) + 1)}
    gap = 1
    if weekdays:
        days = sorted(weekdays)
        gap = max((later - day) % 7 or 7 for day, later in zip(days, days[1:] + days[:1]))
    date = re.search(r"(?:^|\s)(?:[^\s:-]+-)?([^\s:-]+)-([^\s:-]+)(?=\s|$)", text)
    if date:
        month, day = date.groups()
        gap = max(gap, 366 if month != "*" else 31 if day != "*" else 1)
    return gap


def alert_days(schedule: str | None, default: int | None) -> int | None:
    """Days without a success before a ticket, so a weekly job isn't late after three."""

    return default + longest_gap(schedule) - 1 if default and schedule else default


async def save_snapshots(source: Mapping[str, Any], job: Mapping[str, Any], now: datetime) -> None:
    """Remember the snapshots a virtual machine's backups made."""

    if job["product"] == "proxmox" and job["snapshots"]:
        await repo.save_snapshots(int(source["backup_job_id"]), job["snapshots"], now=now, forget_before=now - SNAPSHOTS_KEPT)


async def link_received(agent: Mapping[str, Any], company_id: int, device: str, jobs: list[dict[str, Any]],
                        known: dict[tuple[str, str], dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Link received backups to the jobs that made them, and return the jobs still to be stored."""

    if not any(job["product"] == PRODUCT for job in jobs):
        return jobs
    agent_id = int(agent["id"])
    links = await repo.list_server_links(agent_id)
    claims: dict[str, list[dict[str, Any]]] = {}
    for claim in await repo.list_snapshot_claims():
        claims.setdefault(claim["snapshot_key"], []).append(claim)
    left = []
    for job in jobs:
        if job["product"] != PRODUCT:
            left.append(job)
            continue
        key = (PRODUCT, job["external_key"])
        found = {int(claim["backup_job_id"]): claim for snapshot in job["snapshots"] for claim in claims.get(snapshot, [])}
        ours = [claim for claim in found.values() if int(claim["company_id"]) == company_id]
        matches = ours or list(found.values())
        linked_to = links.get(job["external_key"])
        if len(matches) == 1:
            claim = matches[0]
            job_id, same_company = int(claim["backup_job_id"]), int(claim["company_id"]) == company_id
            if linked_to != job_id and key in known:
                job_id = await _combine(claim, known[key], same_company=same_company)
                if same_company:
                    del known[key]
            # Another company's server stays unnamed.
            place = f"{device}, datastore {job['place']}" if same_company else "Proxmox Backup Server"
            await repo.save_server_link(agent_id, job["external_key"], job_id=job_id, place=place[:255], now=now,
                                        fresh_after=now - PLACES_SHOWN)
        if key in known:
            left.append(job)
        elif linked_to is None and not matches and job["since"] and job["since"] <= now - GRACE:
            left.append(job)
    return left


async def _combine(claim: dict[str, Any], entry: dict[str, Any], *, same_company: bool) -> int:
    """A backup that had a job of its own turns out to be a virtual machine's. Returns the job to link to."""

    vm_id, entry_id = int(claim["backup_job_id"]), int(entry["backup_job_id"])
    if not same_company:
        # History never moves between companies, and nothing another company's device says deletes a job here.
        if entry["is_active"]:
            await backup_jobs.update_job(entry_id, is_active=False, description=(
                "Turned off because the virtual machine's own Proxmox VE host now reports this backup."))
        return vm_id
    keep, drop = (entry_id, vm_id) if entry_id < vm_id else (vm_id, entry_id)
    if bool(entry.get("archived_at")) != bool(claim.get("archived_at")):
        # A job that's still shown never disappears into an archived one.
        keep, drop = (vm_id, entry_id) if entry.get("archived_at") else (entry_id, vm_id)
    if keep == entry_id:
        await repo.remove_source(entry_id)
        await repo.move_source(vm_id, entry_id)
        if entry["name"] == backup_jobs.found_name(entry["device_name"], entry["job_name"]):
            await backup_jobs.update_job(entry_id, name=claim["name"])
    await backup_jobs.copy_history(drop, keep)
    await repo.move_server_links(drop, keep)
    await jobs_repo.delete_job(drop)
    await audit_service.record(
        action="backup_job.combine", entity_type="backup_job", entity_id=keep, after={"name": claim["name"]},
        metadata={"company_id": int(claim["company_id"]), "removed_job_id": drop, "removed_name": entry["name"] if drop == entry_id else claim["name"]},
    )
    return keep
