"""Reports about customers, billing, renewals and feedback."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import timedelta

from app.repositories import ai_insight_sources as records

from . import common
from .core import Evidence, Report, Section, Source, Subject, compact, day, register, text, without_opted_out


def _company_url(company_id) -> str:
    return f"/admin/companies/{company_id}/edit"


async def _billing_gaps(subject: Subject) -> Evidence:
    from app.services import service_agreements

    today = common.now()
    unbilled = await without_opted_out(await records.closed_unbilled(today - timedelta(days=120), today - timedelta(days=7)))
    closed = await without_opted_out(await records.tickets_closed_since(today - timedelta(days=30), limit=150))
    time = await records.time_on_tickets([int(row["id"]) for row in closed])
    no_time = [row for row in closed if not int((time.get(int(row["id"])) or {}).get("minutes") or 0)
               and int((time.get(int(row["id"])) or {}).get("reply_count") or 0) >= 2]
    large = await without_opted_out(await records.large_time_entries(today - timedelta(days=30), 240))
    agreements = [row for row in await service_agreements.list_summaries() if row.get("status") in ("active", "expiring")]
    sources = [
        Source(f"ticket:{row['id']}", f"#{row.get('ticket_number') or row['id']} {text(row['subject'], 120)}", "closed ticket with unbilled time",
               compact({"company": row.get("company_name"), "hours": common.hours(row["minutes"]), "closed": day(row["closed_at"])[:10]}),
               f"/admin/tickets/{row['id']}", row.get("company_id")) for row in unbilled[:40]
    ] + [
        Source(f"entry:{row['id']}", f"{common.hours(row['minutes_spent'])} hours on #{row.get('ticket_number') or row['ticket_id']}", "unusually long time entry",
               compact({"company": row.get("company_name"), "ticket": text(row["subject"], 120), "billable": bool(row["is_billable"]),
                        "date": day(row["created_at"])[:10], "note": text(row.get("body"), 200)}),
               f"/admin/tickets/{row['ticket_id']}", row.get("company_id")) for row in large[:20]
    ] + [
        Source(f"notime:{row['id']}", f"#{row.get('ticket_number') or row['id']} {text(row['subject'], 120)}", "closed ticket with no time recorded",
               compact({"company": row.get("company_name"), "technician": common.person(row), "replies": (time.get(int(row["id"])) or {}).get("reply_count"),
                        "closed": day(row["closed_at"])[:10]}),
               f"/admin/tickets/{row['id']}", row.get("company_id")) for row in no_time[:30]
    ] + [
        Source(f"agreement:{row['id']}", f"Agreement {row.get('name')}", "service agreement this period",
               compact({key: (str(value)[:120]) for key, value in row.items() if key in {"company_name", "used_text", "allowance_text", "percent", "period_end", "overage_text"}}),
               "/admin/agreements", row.get("company_id")) for row in agreements[:30]
    ]
    return Evidence(
        figures=[("Closed tickets with unbilled time", len(unbilled)), ("Unbilled hours", common.hours(sum(float(row["minutes"] or 0) for row in unbilled))),
                 ("Closed with replies but no time", len(no_time)), ("Time entries over 4 hours", len(large))], sources=sources,
        notes=["Tickets closed in the last 7 days are left out: they may still be waiting for the next invoice run."],
    )


async def _renewals(subject: Subject) -> Evidence:
    today = common.now().date()
    ending = await records.subscriptions_ending(today + timedelta(days=90), company_id=subject.id)
    licences = await records.licenses(company_id=subject.id)
    unused = sorted((row for row in licences if int(row["count"] or 0) - int(row["assigned"] or 0) >= 2 and int(row["assigned"] or 0)),
                    key=lambda row: int(row["count"]) - int(row["assigned"]), reverse=True)
    expiring = [row for row in licences if row.get("expiry_date") and str(row["expiry_date"])[:10] <= str(today + timedelta(days=90))]
    warranties = await records.expiring_warranties(today + timedelta(days=120), company_id=subject.id)
    by_company: dict[object, list] = defaultdict(list)
    for row in warranties:
        by_company[(row["company_id"], row.get("company_name"))].append(row)
    sources = [
        Source(f"subscription:{row['id']}", f"{row.get('name') or 'Subscription'} for {row.get('company_name')}", "subscription",
               compact({"ends": str(row["end_date"])[:10], "quantity": row["quantity"], "renews_itself": bool(row["auto_renew"]), "status": row["status"]}),
               "/subscriptions", row["company_id"]) for row in ending[:40]
    ] + [
        Source(f"licence:{row['id']}", f"{row['name']} for {row.get('company_name')}", "licences bought and assigned",
               compact({"bought": row["count"], "assigned_to_staff": row["assigned"], "ends": str(row.get("expiry_date") or "")[:10], "renews_itself": bool(row.get("auto_renew"))}),
               "/licenses", row["company_id"]) for row in {int(item["id"]): item for item in [*unused[:35], *expiring[:20]]}.values()
    ] + [
        Source(f"warranty:{company_id}", f"{len(rows)} computers at {name} out of warranty or about to be", "warranty dates",
               compact({"examples": [f"{row['name']} ({row.get('os_name') or row.get('asset_type') or 'device'}), {str(row['warranty_end_date'])[:10]}" for row in rows[:12]]}),
               _company_url(company_id), company_id) for (company_id, name), rows in sorted(by_company.items(), key=lambda item: len(item[1]), reverse=True)[:20]
    ]
    return Evidence(
        figures=[("Subscriptions ending in 90 days", len(ending)),
                 ("Licences bought but not assigned", sum(int(row["count"]) - int(row["assigned"]) for row in unused)),
                 ("Computers out of warranty or ending in 120 days", len(warranties))], sources=sources,
        notes=["Assigned licences count staff in MyPortal; check Microsoft 365 before cutting any."] if unused else [],
    )


async def _business_review(subject: Subject) -> Evidence:
    company_id = int(subject.id or 0)
    since = common.ago(days=90)
    counts = await records.ticket_counts(company_id, since)
    before = (await records.ticket_volume_by_company(common.ago(days=180), since)).get(company_id, 0)
    closed = await records.tickets_closed_since(since, company_id=company_id, limit=70)
    open_now = await records.open_tickets(company_id=company_id, limit=15)
    ratings = await records.csat(since, company_id=company_id)
    vulnerable = await records.vulnerabilities(company_id=company_id, limit=10)
    failing = [row for row in await records.failed_best_practices(company_id)]
    renewals = await _renewals(Subject(id=company_id))
    # The review is shown to the customer: no internal summaries, notes or staff names.
    for row in [*closed, *open_now]:
        row.update(ai_summary=None, technician_first_name=None, technician_last_name=None)
    sources = await common.tickets(open_now) + renewals.sources[:15] + [
        Source(f"m365:{row['check_id']}", str(row["check_name"])[:160], "failed Microsoft 365 check",
               compact({"details": text(row.get("details"), 200)}), "/m365/best-practices", company_id) for row in failing[:12]
    ] + [
        Source(f"software:{row['vendor']}:{row['product']}", f"{row['product']}", "software with known vulnerabilities",
               compact({"computers": row["device_count"], "being_exploited": row["exploited_count"]}), "/rmm/vulnerabilities", company_id) for row in vulnerable
    ] + await common.tickets(closed)
    average = round(sum(int(row["rating"]) for row in ratings) / len(ratings), 1) if ratings else "No ratings"
    return Evidence(
        figures=[("Requests in 90 days", int(counts.get("created_count") or 0)), ("The 90 days before", before),
                 ("Finished in 90 days", int(counts.get("closed_count") or 0)), ("Open now", int(counts.get("open_count") or 0)),
                 ("Average rating out of 5", average), ("Failed Microsoft 365 checks", len(failing)), *renewals.figures],
        sources=sources,
    )


async def _customer_health(subject: Subject) -> Evidence:
    recent, before = await records.ticket_volume_by_company(common.ago(days=30)), await records.ticket_volume_by_company(common.ago(days=120), common.ago(days=30))
    open_now = await records.open_by_company()
    ratings: dict[int, list] = defaultdict(list)
    for row in await without_opted_out(await records.csat(common.ago(days=120), limit=400)):
        if row.get("company_id"):
            ratings[int(row["company_id"])].append(row)
    ending: dict[int, int] = defaultdict(int)
    for row in await records.subscriptions_ending(common.now().date() + timedelta(days=60)):
        ending[int(row["company_id"])] += 1
    scored = []
    for company in await records.companies():
        company_id = int(company["id"])
        low = [row for row in ratings.get(company_id, []) if int(row["rating"] or 5) <= 2]
        usual = round(before.get(company_id, 0) / 3, 1)
        now = recent.get(company_id, 0)
        signs = []
        if low:
            signs.append(f"{len(low)} low ratings in 120 days")
        if now >= 5 and now > usual * 1.75:
            signs.append("many more tickets than usual")
        if usual >= 4 and now < usual * 0.3:
            signs.append("far fewer tickets than usual")
        if open_now.get(company_id, 0) >= 8 and open_now[company_id] > max(now, 1):
            signs.append("open tickets are piling up")
        if ending.get(company_id):
            signs.append(f"{ending[company_id]} subscriptions end within 60 days")
        if not signs:
            continue
        scored.append((len(signs) + 2 * len(low), Source(
            f"company:{company_id}", str(company["name"]), "customer figures",
            compact({"signs": signs, "tickets_last_30_days": now, "usual_tickets_a_month": usual, "open_tickets": open_now.get(company_id, 0),
                     "very_important": bool(company.get("is_vip")), "comments": [text(row.get("comment"), 200) for row in low[:3] if row.get("comment")]}),
            _company_url(company_id), company_id)))
    scored.sort(key=lambda item: item[0], reverse=True)
    return Evidence(figures=[("Customers with warning signs", len(scored)), ("Low ratings in 120 days", sum(1 for rows in ratings.values() for row in rows if int(row["rating"] or 5) <= 2))],
                    sources=[source for _, source in scored[:40]])


async def _feedback(subject: Subject) -> Evidence:
    rows = await without_opted_out(await records.csat(common.ago(days=180), company_id=subject.id, limit=300))
    told = [row for row in rows if str(row.get("comment") or "").strip()]
    average = round(sum(int(row["rating"]) for row in rows) / len(rows), 2) if rows else None
    return Evidence(
        figures=[("Ratings in 180 days", len(rows)), ("Average out of 5", average if average is not None else "None"), ("With a comment", len(told)),
                 ("Low ratings waiting for follow-up", sum(1 for row in rows if row.get("follow_up_status") == "open"))],
        sources=[Source(f"survey:{row['id']}", f"{row['rating']} of 5: {text(row['subject'], 100)}", "customer feedback",
                        compact({"company": row.get("company_name"), "category": row.get("category"), "comment": text(row["comment"], 500), "date": day(row["responded_at"])[:10]}),
                        f"/admin/tickets/{row['ticket_id']}", row.get("company_id")) for row in told[:80]],
    )


_WORD = re.compile(r"[a-z0-9][a-z0-9-]{3,}")
_PLAIN = {"with", "from", "that", "this", "their", "they", "need", "want", "would", "like", "have", "will", "into", "some", "more", "customer", "quote", "scope", "work", "about", "please", "them", "also", "should", "could"}


async def _scope(subject: Subject) -> Evidence:
    from .knowledge import environment

    company_id = int(subject.id or 0)
    words = [word for word in dict.fromkeys(_WORD.findall(subject.request.lower())) if word not in _PLAIN][:8]
    similar = await records.similar_work(company_id, words)
    time = await records.time_on_tickets([int(row["id"]) for row in similar])
    figures, equipment = await environment(company_id)
    allowed = await without_opted_out(similar)
    earlier = [
        Source(f"ticket:{row['id']}", f"Similar work at {'this customer' if row.get('company_id') == company_id else 'another customer'}: {text(row['subject'], 100)}", "earlier ticket",
               compact({"hours": common.hours((time.get(int(row["id"])) or {}).get("minutes")), "steps": text(row.get("resolution_steps"), 300)}), f"/admin/tickets/{row['id']}", row.get("company_id"))
        for row in allowed
    ]
    quotes = [Source(f"quote:{row['quote_number']}", f"Earlier quote {row.get('name') or row['quote_number']}", "quote",
                     compact({"status": row["status"], "date": day(row["created_at"])[:10], "notes": text(row.get("notes"), 300)}), "/quotes", company_id) for row in await records.quotes(company_id, limit=8)]
    known = [common.hours((time.get(int(row["id"])) or {}).get("minutes")) for row in allowed if (time.get(int(row["id"])) or {}).get("minutes")]
    return Evidence(figures=[("Similar jobs found", len(earlier)), ("Hours they took", f"{min(known)} to {max(known)}" if known else "Not recorded"), *figures[:2]],
                    sources=earlier + quotes + equipment[:30])


async def _staff_checklist(subject: Subject) -> Evidence:
    company_id = int(subject.id or 0)
    templates = await records.processes(company_id)
    wanted = [row for row in templates if re.search(r"onboard|offboard|starter|leaver|new (user|staff|employee)|terminat|depart", f"{row['name']} {row.get('description')}", re.I)]
    steps: dict[int, list[str]] = defaultdict(list)
    for row in await records.process_steps([int(row["id"]) for row in wanted[:8]]):
        steps[int(row["template_id"])].append(text(row.get("title"), 160))
    earlier = await without_opted_out(await records.similar_work(company_id, ["onboard", "new starter", "new user", "new staff", "offboard", "leaver"], limit=14))
    staff = await records.staff_summary(company_id)
    sources = [
        Source(f"process:{row['id']}", f"Process {row['name']}", "process template", compact({"about": text(row.get("description"), 200), "steps": steps[int(row["id"])][:40]}), "/processes", row.get("company_id"))
        for row in wanted[:8]
    ] + [
        Source(f"licence:{row['id']}", f"Licence {row['name']}", "licences bought and assigned", compact({"bought": row["count"], "assigned": row["assigned"]}), "/licenses", company_id)
        for row in (await records.licenses(company_id=company_id))[:25]
    ] + [
        Source(f"ticket:{row['id']}", f"Earlier request: {text(row['subject'], 100)}", "earlier ticket",
               compact({"text": text(row.get("description"), 300), "steps": text(row.get("resolution_steps"), 400)}), f"/admin/tickets/{row['id']}", row.get("company_id"))
        for row in earlier if row.get("company_id") == company_id
    ]
    if staff.get("departments"):
        sources.append(Source("departments", "Departments", "staff register", {"departments": [row["department"] for row in staff["departments"]]}, "/staff", company_id))
    return Evidence(figures=[("Staff", int(staff.get("active") or 0)), ("Processes that match", len(wanted)), ("Earlier requests found", len(earlier))], sources=sources)


register(
    Report(
        key="billing_gaps", label="Time that may not be billed", group="Business", scope="portal", gather=_billing_gaps, super_admin_only=True, makes_tickets=False,
        description="Finds billable work that was never invoiced, tickets with no time, and unusual time entries.",
        instructions="Look for work that may not have been billed correctly. Group by customer. An unusual entry may be right: say what "
                     "to check, never accuse anyone. Never add up money.",
        sections=(Section("unbilled", "Not billed", "billable time that was never invoiced"),
                  Section("missing", "Time missing", "closed tickets with work but no time"),
                  Section("check", "Check these entries", "unusually long, or billable where it should not be, or the reverse")),
        nothing="Nothing looks unbilled or unusual.",
    ),
    Report(
        key="renewals", label="Renewals, unused licences and old computers", group="Business", scope="portal", gather=_renewals, super_admin_only=True,
        description="What ends soon, what is paid for but unused, and which computers are due to be replaced.",
        instructions="Advise on renewals, unused licences and replacing computers. Group by customer. Say what to decide and by when. "
                     "Computers without warranty can often wait; look for groups worth replacing together.",
        sections=(Section("renew", "Decide before it renews", "ending soon, especially those that renew by themselves"),
                  Section("waste", "Paid for but unused", "licences to reduce at renewal"),
                  Section("replace", "Computers to replace", "groups out of warranty")),
        nothing="Nothing ends soon and no licences look unused.",
    ),
    Report(
        key="business_review", label="Business review", group="Customers", scope="company", gather=_business_review, makes_tickets=False,
        description="Prepares a review meeting with a customer: how things went, what keeps happening and what to propose.",
        instructions="Prepare a quarterly review an account manager will present to this customer. Compare the two periods using only "
                     "the figures given. Find requests that keep happening and what would stop them.",
        sections=(Section("went_well", "Went well", "improvements the figures show"),
                  Section("keeps_happening", "Keeps happening", "repeated problems and their likely cause"),
                  Section("risks", "Risks", "security, renewals and old equipment"),
                  Section("propose", "Worth proposing", "specific next steps, each tied to evidence")),
        nothing="There are no records for this company in the last 90 days.",
    ),
    Report(
        key="customer_health", label="Customers who may be unhappy", group="Customers", scope="portal", gather=_customer_health, super_admin_only=True, makes_tickets=False,
        description="Customers with low ratings, unusual ticket numbers or renewals coming up.",
        instructions="Find customers who may be unhappy or thinking of leaving. Weigh the signs together; one sign alone is weak. "
                     "Suggest who should call and what to talk about. Do not claim to know how someone feels.",
        sections=(Section("call", "Call this week", "several signs together"), Section("watch", "Keep an eye on", "one clear sign")),
        nothing="No customer shows a warning sign.",
    ),
    Report(
        key="feedback_themes", label="What customers say", group="Customers", scope="portal", gather=_feedback, makes_tickets=False,
        description="The themes in customer feedback from the last six months.",
        instructions="Find the themes in customer feedback. A theme needs at least two comments. Quote a few words from a comment. "
                     "Do not name or judge individual technicians.",
        sections=(Section("praise", "What people like", "themes in good comments"), Section("improve", "What to improve", "themes in poor comments and what would help")),
        nothing="No customer has left a comment in the last six months.",
    ),
    Report(
        key="scope_draft", label="Quote or scope of work", group="Business", scope="company", gather=_scope, makes_tickets=False, needs_sources=False,
        request_label="What does the customer want?",
        description="Drafts a scope of work from a short description, using their equipment and similar past jobs.",
        instructions="Draft a scope of work for the job in the request record. Never give a price. Give hours only when similar jobs show "
                     "them, and say which. List what is not included, so nobody is surprised.",
        sections=(Section("work", "What we will do", "steps in order"), Section("needs", "What is needed", "equipment, licences and access"),
                  Section("excluded", "Not included", "things the customer may assume are included"),
                  Section("effort", "Time and risks", "hours from similar jobs, and what could go wrong"),
                  Section("ask", "Ask the customer", "questions to answer before quoting")),
    ),
    Report(
        key="staff_checklist", label="Starter or leaver checklist", group="Customers", scope="company", gather=_staff_checklist, needs_sources=False,
        request_label="Who is starting or leaving, and what is their job?",
        description="Builds a checklist for someone starting or leaving, from the customer\u2019s own processes and past requests.",
        instructions="Write a checklist for the person in the request record starting or leaving. Follow this customer\u2019s own processes "
                     "first, then what was done for earlier people. For someone leaving, put stopping access first. One step per finding.",
        sections=(Section("before", "Before the day", "things to order or arrange"), Section("day", "On the day", "accounts, access and equipment"),
                  Section("after", "Afterwards", "checks and tidying up"), Section("ask", "Ask the customer", "details you still need")),
    ),
)
