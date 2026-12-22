"""Reports about computers, monitoring, updates and backups."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import timedelta
from typing import Any

from app.repositories import ai_insight_sources as records

from . import common
from .core import Evidence, Report, Section, Source, Subject, compact, day, register, text


def _asset_url(row) -> str | None:
    return f"/assets/{row['asset_id']}" if row.get("asset_id") else None


def _finding_companies(row) -> list[int]:
    try:
        return [int(value) for value in json.loads(row.get("company_ids_json") or "[]")]
    except (TypeError, ValueError):
        return []


async def _alert_groups(subject: Subject) -> Evidence:
    company_id = subject.id
    since = common.ago(days=3)
    checks = await records.failing_checks(company_id=company_id)
    threats = [row for row in await records.threats(common.ago(days=14), company_id=company_id) if not row.get("resolved_at")]
    findings = [row for row in await records.findings() if company_id is None or company_id in _finding_companies(row)]
    uptime = await records.uptime_alerts(since) if company_id is None else []
    backups = [row for row in failing_backups(await records.backup_events(since.date(), company_id=company_id))]
    sources = [
        Source(f"threat:{row['id']}", f"{row['threat_name']} on {row['hostname']}", "antivirus detection",
               compact({"company": row.get("company_name"), "severity": row["severity"], "status": row["status"], "found": day(row["detected_at"]),
                        "has_ticket": bool(row.get("ticket_id"))}), _asset_url(row), row["company_id"]) for row in threats[:25]
    ] + [
        Source(f"finding:{row['id']}", str(row["title"])[:160], "monitoring finding",
               compact({"severity": row["severity"], "kind": row["category"], "summary": text(row["summary"], 300),
                        "advice": text(row.get("recommendation"), 200), "times_seen": row["occurrences"], "since": day(row["first_seen_at"])}),
               "/rmm/findings", next(iter(_finding_companies(row)), None) if len(_finding_companies(row)) == 1 else None) for row in findings[:35]
    ] + [
        Source(f"check:{row['check_id']}:{row['agent_id']}", f"{row['check_name']} on {row['hostname']}", "failing monitoring check",
               compact({"company": row.get("company_name"), "value": text(row.get("value_text"), 160), "since": day(row["problem_since"]),
                        "has_ticket": bool(row.get("ticket_id"))}), _asset_url(row) or "/rmm/checks", row["company_id"]) for row in checks[:60]
    ] + backups[:20] + [
        Source(f"uptime:{row['id']}", f"{row['monitor_name']}: {row['status']}", "uptime monitor alert",
               compact({"when": day(row["occurred_at"]), "message": text(row.get("message") or row.get("reason"), 160)})) for row in uptime[:25]
    ]
    return Evidence(
        figures=[("Failing checks", len(checks)), ("Open findings", len(findings)), ("Unresolved threats", len(threats)),
                 ("Failing backups", len(backups)), ("Computers with a failing check", len({row["agent_id"] for row in checks}))],
        sources=sources,
    )


def failing_backups(events: list[dict[str, Any]]) -> list[Source]:
    """Each backup whose latest result is not a success, with how long that has lasted."""

    jobs: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in events:
        jobs[int(row["backup_job_id"])].append(row)
    made = []
    for job_id, rows in jobs.items():
        rows.sort(key=lambda row: str(row["event_date"]), reverse=True)
        if rows[0]["status"] == "pass":
            continue
        good = next((row for row in rows if row["status"] == "pass"), None)
        messages = list(dict.fromkeys(text(row.get("status_message"), 200) for row in rows if row["status"] != "pass" and row.get("status_message")))
        made.append((sum(1 for row in rows if row["status"] == "fail"), Source(
            f"backupjob:{job_id}", f"Backup {rows[0]['job_name']}", "backup results",
            compact({"company": rows[0].get("company_name"), "notes": text(rows[0].get("description"), 150),
                     "latest": rows[0]["status"], "latest_date": str(rows[0]["event_date"])[:10],
                     "last_success": str(good["event_date"])[:10] if good else "none in this period",
                     "recent_results": " ".join(str(row["status"]) for row in rows[:14]), "messages": messages[:5]}),
            f"/backups/tracked/{job_id}", rows[0].get("company_id"),
        )))
    return [source for _, source in sorted(made, key=lambda item: item[0], reverse=True)]


async def _backups(subject: Subject) -> Evidence:
    events = await records.backup_events(common.ago(days=30).date(), company_id=subject.id)
    failing = failing_backups(events)
    return Evidence(figures=[("Backups with results in 30 days", len({row["backup_job_id"] for row in events})), ("Not succeeding now", len(failing))], sources=failing)


async def _patching(subject: Subject) -> Evidence:
    vulnerable = await records.vulnerabilities(company_id=subject.id)
    updates = await records.missing_updates(company_id=subject.id)
    important = [row for row in updates if str(row.get("severity") or "").lower() in {"critical", "important"}
                 or "security" in str(row.get("classification") or "").lower()]
    sources = [
        Source(f"software:{row['vendor']}:{row['product']}", f"{row['product']} ({row['vendor']})", "software with known vulnerabilities",
               compact({"computers": row["device_count"], "companies": row["company_count"], "vulnerabilities": row["cve_count"],
                        "worst_score_of_10": row["worst_score"], "being_exploited": row["exploited_count"],
                        "used_by_ransomware": bool(row["ransomware"]), "official_fix_by": str(row["fix_by"] or "")[:10],
                        "first_seen": day(row["first_seen_at"])[:10]}), "/rmm/vulnerabilities", subject.id) for row in vulnerable[:45]
    ] + [
        Source(f"update:{row['kb'] or number}", str(row["title"])[:160], "missing Windows update",
               compact({"computers": row["device_count"], "companies": row["company_count"], "severity": row["severity"],
                        "type": row["classification"], "released": day(row["released_on"])[:10]}), "/rmm/patching", subject.id)
        for number, row in enumerate(important[:40])
    ]
    return Evidence(
        figures=[("Products with open vulnerabilities", len(vulnerable)), ("Products being attacked now", sum(1 for row in vulnerable if row["exploited_count"])),
                 ("Missing security updates", len(important)), ("Other missing updates", len(updates) - len(important))],
        sources=sources,
    )


def device_worries(row: dict[str, Any], tickets: int, today) -> list[str]:
    """Plain facts that make a computer more likely to fail or slow down."""

    worries = []
    total, free = int(row.get("disk_total_bytes") or 0), row.get("system_disk_free_bytes")
    if total and free is not None and (int(free) / total < 0.1 or int(free) < 10 * 1024**3):
        worries.append(f"only {int(free) / 1024**3:.0f} GB free on the system disk")
    warranty = common.as_datetime(row.get("warranty_end_date"))
    if warranty and warranty < today:
        worries.append(f"warranty ended {warranty:%Y-%m-%d}")
    released = common.as_datetime(row.get("cpu_release_date"))
    if released and released < today - timedelta(days=365 * 6):
        worries.append(f"processor from {released.year}")
    boot = common.as_datetime(row.get("last_boot_at"))
    if boot and boot < today - timedelta(days=45):
        worries.append(f"not restarted for {(today - boot).days} days")
    if int(row.get("ram_bytes") or 0) and int(row["ram_bytes"]) < 7 * 1024**3:
        worries.append(f"{int(row['ram_bytes']) / 1024**3:.0f} GB of memory")
    if tickets >= 3:
        worries.append(f"{tickets} tickets in 90 days")
    return worries


async def _failures(subject: Subject) -> Evidence:
    today = common.now()
    tickets = await records.tickets_per_asset(common.ago(days=90))
    checks: dict[int, list[str]] = defaultdict(list)
    for row in await records.failing_checks(company_id=subject.id, limit=300):
        checks[int(row["agent_id"])].append(f"{row['check_name']}: {text(row.get('value_text'), 80)}")
    devices = await records.device_health(company_id=subject.id)
    worried = []
    for row in devices:
        worries = device_worries(row, tickets.get(int(row.get("asset_id") or 0), 0), today)
        failing = checks.get(int(row["agent_id"]), [])
        # Age or a missed restart on its own says nothing about a failure.
        if len(worries) + len(failing) >= 2 or any("disk" in sign.lower() for sign in [*worries, *failing]):
            worried.append((len(worries) + len(failing), Source(
                f"computer:{row['agent_id']}", str(row.get("hostname") or "Computer"), "computer health",
                compact({"company": row.get("company_name"), "model": " ".join(str(row.get(key) or "") for key in ("manufacturer", "model")).strip(),
                         "system": row.get("os_name"), "signs": worries, "failing_checks": failing[:6]}), _asset_url(row), row.get("company_id"))))
    worried.sort(key=lambda item: item[0], reverse=True)
    return Evidence(figures=[("Computers looked at", len(devices)), ("With warning signs", len(worried))], sources=[source for _, source in worried[:50]])


register(
    Report(
        key="alert_groups", label="What is going on with devices", group="Devices", scope="portal", gather=_alert_groups,
        description="Groups alerts, checks, findings and threats into the few problems behind them.",
        instructions="Group monitoring alerts into the problems behind them: many alerts from one cause are one finding. Name every "
                     "record in the group, the probable cause and what to check first.",
        sections=(Section("fix", "Fix now", "problems hurting people or security now"),
                  Section("plan", "Plan", "problems that can wait for a planned visit"),
                  Section("noise", "Probably noise", "alerts to tune or ignore, and why")),
        nothing="No failing checks, findings, threats, backups or uptime alerts.",
    ),
    Report(
        key="patch_priority", label="What to update first", group="Devices", scope="portal", gather=_patching,
        description="Ranks missing updates and vulnerable software by real risk, not only by score.",
        instructions="Rank updates by real risk. Being exploited now or used by ransomware outranks a high score; then the number of "
                     "computers. Say what to update, on how many computers and why it comes before the others.",
        sections=(Section("this_week", "This week", "being attacked or very likely to be"),
                  Section("next", "Next maintenance window", "serious but not known to be attacked"),
                  Section("later", "Can wait", "low risk; group these in one finding")),
        nothing="No missing security updates or open vulnerabilities.",
    ),
    Report(
        key="failure_prediction", label="Computers likely to fail", group="Devices", scope="portal", gather=_failures,
        description="Computers showing several warning signs together, and what to do before they fail.",
        instructions="Find the computers most likely to fail or stop someone working soon. Weigh the signs together: a failing disk "
                     "matters most; age alone matters little. These are warnings, not certainties: say so.",
        sections=(Section("soon", "Act soon", "signs of failing hardware or a full disk"),
                  Section("replace", "Plan a replacement", "old, out of warranty and troublesome"),
                  Section("tidy", "Simple fixes", "restart, free disk space, add memory")),
        nothing="No computer shows two or more warning signs.",
    ),
    Report(
        key="backup_failures", label="Why backups are failing", group="Devices", scope="portal", gather=_backups,
        description="Explains backups that are not succeeding, in plain English, with what to check.",
        instructions="Explain why each backup is failing in plain English, from its messages and pattern of results. Say how long the "
                     "customer has gone without a good backup and the first thing to check. When a message does not show the cause, say so.",
        sections=(Section("at_risk", "Customers at risk", "no good backup for days"),
                  Section("unreliable", "Unreliable", "sometimes works; what the pattern suggests"),
                  Section("unknown", "No results", "backups that stopped reporting")),
        nothing="Every backup\u2019s latest result is a success.",
    ),
)
