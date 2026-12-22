"""Reports about security posture, changes and continuity."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from app.repositories import ai_insight_sources as records

from . import common
from .core import Evidence, Report, Section, Source, Subject, compact, day, register, text
from .knowledge import environment


async def _fix_plan(subject: Subject) -> Evidence:
    company_id = int(subject.id or 0)
    practices, cis = await records.failed_best_practices(company_id), await records.failed_cis(company_id)
    sources = [
        Source(f"m365:{row['check_id']}", str(row["check_name"])[:160], "failed Microsoft 365 check",
               compact({"details": text(row.get("details"), 350), "accounts_affected": _count(row.get("affected_accounts")),
                        "fix_status": row.get("remediation_status"), "note": text(row.get("notes"), 150)}), "/m365/best-practices", company_id)
        for row in practices
    ] + [
        Source(f"cis:{row['check_id']}", str(row["check_name"])[:160], "failed CIS benchmark check",
               compact({"area": row["benchmark_category"], "details": text(row.get("details"), 250)}), "/compliance", company_id) for row in cis
    ]
    return Evidence(figures=[("Failed Microsoft 365 checks", len(practices)), ("Failed CIS checks", len(cis))], sources=sources)


def _count(value) -> int | None:
    import json

    try:
        accounts = json.loads(value or "[]")
    except (TypeError, ValueError):
        return None
    return len(accounts) or None if isinstance(accounts, list) else None


async def _change_risk(subject: Subject) -> Evidence:
    changes = await records.upcoming_changes(common.now())
    history = await records.finished_changes(common.ago(days=180))
    outcomes = Counter(str(row["status"]) for row in history)
    problems = [row for row in history if row["status"] == "failed"]
    booked = await records.appointments_between(common.now(), common.now() + timedelta(days=14))
    busy = Counter((row.get("company_id"), str(row["starts_at"])[:10]) for row in booked if row.get("company_id"))
    sources = [
        Source(f"change:{row['id']}", f"Change {row['id']}: {str(row['title'])[:140]}", "planned change",
               compact({"company": row.get("company_name"), "what": text(row.get("description"), 600), "type": row["change_type"], "stated_risk": row["risk"],
                        "impact": text(row.get("impact"), 300), "how_to_undo": text(row.get("rollback_plan"), 300) or "not given",
                        "starts": day(row.get("planned_start")), "ends": day(row.get("planned_end")), "status": row["status"],
                        "appointments_that_day": busy.get((row["company_id"], str(row.get("planned_start"))[:10]))}),
               f"/admin/changes?change={row['id']}", row["company_id"]) for row in changes
    ]
    if sources:
        sources += [
            Source(f"past:{row['id']}", f"Earlier change {row['id']}: {str(row['title'])[:140]}", "earlier change that had problems",
                   compact({"type": row["change_type"], "stated_risk": row["risk"], "outcome": text(row.get("outcome"), 300)}),
                   f"/admin/changes?change={row['id']}", row["company_id"]) for row in problems[:15]
        ]
    return Evidence(figures=[("Changes planned", len(changes)), ("Finished in 180 days", sum(outcomes.values())),
                             ("Of those, had problems", outcomes.get("failed", 0))], sources=sources)


async def _continuity(subject: Subject) -> Evidence:
    company_id = int(subject.id or 0)
    figures, sources = await environment(company_id)
    plans = await records.continuity_plans(company_id)
    failing = [row for row in await records.backup_events(common.ago(days=14).date(), company_id=company_id) if row["status"] == "fail"]
    staff = await records.staff_summary(company_id)
    sources = [
        Source(f"plan:{row['id']}", f"Current plan: {str(row['title'])[:140]}", "existing continuity plan",
               compact({"status": row["status"], "last_reviewed": day(row.get("last_reviewed_at"))[:10], "text": text(row.get("content"), 2500)}),
               "/bcp", company_id) for row in plans[:3]
    ] + sources
    return Evidence(figures=[("Staff", int(staff.get("active") or 0)), ("Existing plans", len(plans)), ("Failed backups in 14 days", len(failing)), *figures], sources=sources)


register(
    Report(
        key="security_fix_plan", label="Microsoft 365 and CIS fix plan", group="Security", scope="company", gather=_fix_plan,
        description="Turns failed security checks into an ordered plan: what to fix first, and who will notice.",
        instructions="Turn failed security checks into a plan. Order by how much each protects against account takeover and data loss, "
                     "then by effort. Join checks fixed by one change. Say who will notice the change and what to tell them first.",
        sections=(Section("first", "Fix first", "protects most, or is easy and safe"),
                  Section("plan", "Needs planning", "people will notice; what to prepare"),
                  Section("accept", "Discuss with the customer", "may be a deliberate choice")),
        nothing="No failed Microsoft 365 or CIS checks for this company.",
    ),
    Report(
        key="change_risk", label="Risks in planned changes", group="Security", scope="portal", gather=_change_risk, makes_tickets=False,
        description="Reads planned changes for risks, clashes and missing undo steps before they start.",
        instructions="Review planned changes before they start. Look for two changes that clash in time or touch the same thing, a stated "
                     "risk that looks too low for what is described, and a missing or vague way to undo it. Learn from earlier changes that had problems.",
        sections=(Section("stop", "Sort out before starting", "clashes, missing undo steps, understated risk"),
                  Section("prepare", "Prepare", "things that would make it go better")),
        nothing="No changes are planned.",
    ),
    Report(
        key="continuity_draft", label="Continuity plan draft", group="Security", scope="company", gather=_continuity, makes_tickets=False, needs_sources=False,
        description="Drafts a continuity plan from a customer\u2019s real equipment, backups and websites, with the questions to ask them.",
        instructions="Draft a business continuity plan for this customer from their records. Where the business must decide, write the "
                     "question to ask instead of guessing, for example how long they can work without a system.",
        sections=(Section("critical", "What the business depends on", "systems and services"),
                  Section("risks", "Main risks", "what could stop each and how it is protected today"),
                  Section("recover", "Getting working again", "steps in order for the main risks"),
                  Section("ask", "Ask the customer", "decisions only they can make"),
                  Section("gaps", "Weak points", "missing protection shown by the records")),
        nothing="MyPortal has no equipment, backup or website records for this company.",
    ),
)
