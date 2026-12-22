"""Reports about tickets and the day's work."""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import urlsplit

from app.repositories import ai_insight_sources as records
from app.repositories import slas as sla_repo

from . import common
from .core import Evidence, Report, Section, Source, Subject, compact, day, register, text, without_opted_out


def _appointments(rows, limit: int = 20) -> list[Source]:
    return [
        Source(
            f"appointment:{row['id']}", f"Appointment {day(row['starts_at'])} UTC", "scheduled appointment",
            compact({"company": row.get("company_name"), "kind": row.get("kind"), "ends": day(row.get("ends_at")),
                     "location": row.get("location"), "technician": common.person(row), "about": row.get("subject")}),
            f"/admin/tickets/{row['ticket_id']}" if row.get("ticket_id") else None, row.get("company_id"),
        )
        for row in rows[:limit]
    ]


async def _handover(subject: Subject) -> Evidence:
    since = common.ago(hours=12)
    created = await records.tickets_created_since(since)
    closed = await records.tickets_closed_since(since)
    updated = [row for row in await records.tickets_updated_since(since) if not row.get("closed_at")]
    open_now = await records.open_tickets(limit=25)
    coming = await without_opted_out(await records.appointments_between(common.now(), common.now() + timedelta(hours=24)))
    urgent = [row for row in open_now if str(row.get("priority") or "").lower() in {"urgent", "critical", "high"}]
    return Evidence(
        figures=[("Created in the last 12 hours", len(created)), ("Closed in the last 12 hours", len(closed)),
                 ("Urgent or high priority and open", len(urgent)), ("Appointments in the next 24 hours", len(coming))],
        sources=common.merged(
            await common.tickets(urgent, replies=True), _appointments(coming),
            await common.tickets(created[:30], replies=True), await common.tickets(updated[:30], replies=True),
            await common.tickets(closed[:15]),
        ),
    )


async def _major_incidents(subject: Subject) -> Evidence:
    since = common.ago(hours=48)
    recent = [row for row in await records.tickets_created_since(since, limit=80) if not row.get("closed_at")]
    alerts = await records.uptime_alerts(since, limit=20)
    sources = await common.tickets(recent)
    sources += [
        Source(f"uptime:{row['id']}", f"{row['monitor_name']}: {row['status']}", "uptime monitor alert",
               compact({"when": day(row["occurred_at"]), "message": text(row.get("message") or row.get("reason"), 200)}),
               None)
        for row in alerts
    ]
    companies = {row.get("company_id") for row in recent if row.get("company_id")}
    return Evidence(
        figures=[("Tickets created in 48 hours and still open", len(recent)), ("Companies affected", len(companies)),
                 ("Uptime alerts", len(alerts))],
        # One ticket on its own is never a shared problem.
        sources=sources if len(sources) > 1 else [],
    )


async def _sla_risk(subject: Subject) -> Evidence:
    from app.services import slas

    states = await slas.statuses_for_tickets(await sla_repo.list_active_ticket_ids())
    rows = {int(row["id"]): row for row in await records.open_tickets(limit=300)}
    workload: dict[str, int] = {}
    for row in rows.values():
        workload[common.person(row) or "nobody"] = workload.get(common.person(row) or "nobody", 0) + 1
    order = {"breached": 0, "at_risk": 1, "on_track": 2}
    tracked = sorted(
        ((state, rows[ticket_id]) for ticket_id, state in states.items()
         if ticket_id in rows and state.get("state") in order and not state.get("paused")),
        key=lambda item: (order[item[0]["state"]], str(item[0].get("due_at") or item[0].get("resolution_due_at") or "")),
    )
    by_id = {int(row["id"]): state for state, row in tracked[:45]}
    allowed = await without_opted_out(row for _, row in tracked[:45])
    newest = await records.last_replies([int(row["id"]) for row in allowed], public_only=False)
    sources = []
    for row in allowed:
        state, reply = by_id[int(row["id"])], newest.get(int(row["id"])) or {}
        sources.append(common.ticket(
            row, target=state.get("label"), response_due=day(state.get("response_due_at")),
            fix_due=day(state.get("resolution_due_at")), open_tickets_of_technician=workload[common.person(row) or "nobody"],
            last_reply=text(reply.get("body"), 200), last_reply_at=day(reply.get("created_at")),
        ))
    count = [state.get("state") for state, _ in tracked]
    return Evidence(
        figures=[("Targets already missed", count.count("breached")), ("At risk", count.count("at_risk")),
                 ("On track", count.count("on_track")), ("Time now (UTC)", day(common.now()))],
        sources=sources,
    )


async def _closing_check(subject: Subject) -> Evidence:
    from app.repositories import tickets as tickets_repo

    ticket_id = int(subject.id or 0)
    sources = await common.conversation(ticket_id, include_internal=True)
    tasks = await records.tasks(ticket_id)
    time = (await records.time_on_tickets([ticket_id])).get(ticket_id, {})
    row = await tickets_repo.get_ticket(ticket_id) or {}
    open_tasks = [task for task in tasks if not task.get("is_completed")]
    sources += [
        Source(f"task:{number}", f"Task: {task['task_name']}", "ticket task",
               {"done": bool(task.get("is_completed"))}, f"/admin/tickets/{ticket_id}", row.get("company_id"))
        for number, task in enumerate(tasks, start=1)
    ]
    return Evidence(
        figures=[("Tasks not done", len(open_tasks)), ("Time recorded (hours)", common.hours(time.get("minutes"))),
                 ("Resolution steps recorded", "Yes" if str(row.get("resolution_steps") or "").strip() else "No"),
                 ("Category", row.get("category") or "Not set")],
        sources=sources,
    )


async def _incident_report(subject: Subject) -> Evidence:
    sources = await common.conversation(int(subject.id or 0), include_internal=True, limit=80)
    return Evidence(figures=[("Messages and notes read", max(len(sources) - 1, 0))], sources=sources)


_LINK = re.compile(r"""<a\b[^>]*?href=["']?([^"'\s>]+)["']?[^>]*>(.*?)</a>""", re.I | re.S)
_URL = re.compile(r"https?://[^\s<>\"')]+", re.I)
_HOST = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b", re.I)


def link_facts(message: str) -> list[dict[str, object]]:
    """The links in a message and what is unusual about each, worked out without opening any."""

    links = [(href, re.sub(r"<[^>]+>", "", shown).strip()) for href, shown in _LINK.findall(message)]
    rest = re.sub(r"<[^>]+>", " ", _LINK.sub(" ", message))
    links += [(url, "") for url in _URL.findall(rest) if url not in {href for href, _ in links}]
    facts: list[dict[str, object]] = []
    for href, shown in dict.fromkeys(links):
        try:
            parts = urlsplit(href)
            host = (parts.hostname or "").lower()
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not host:
            continue
        unusual = []
        named = _HOST.search(shown)
        claimed = named.group().lower().removeprefix("www.") if named else ""
        if claimed and host.removeprefix("www.") != claimed and not host.endswith("." + claimed):
            unusual.append(f"the text shows {claimed} but the link goes to {host}")
        if re.fullmatch(r"[\d.]+", host) or ":" in host:
            unusual.append("goes to a bare IP address")
        if "xn--" in host:
            unusual.append("uses look-alike characters in its name")
        if parts.username:
            unusual.append("hides the real address behind an @ sign")
        if parts.scheme == "http":
            unusual.append("is not encrypted")
        facts.append({"site": host, "shown_as": shown[:120], "unusual": unusual})
    return facts[:40]


async def _phishing(subject: Subject) -> Evidence:
    from app.repositories import tickets as tickets_repo

    ticket_id = int(subject.id or 0)
    row = await tickets_repo.get_ticket(ticket_id) or {}
    url = f"/admin/tickets/{ticket_id}"
    replies = await tickets_repo.list_replies(ticket_id, include_internal=False)
    facts = link_facts("\n".join([str(row.get("description") or ""), *(str(reply.get("body") or "") for reply in replies)]))
    files = await records.attachments(ticket_id)
    risky = {".exe", ".js", ".vbs", ".scr", ".bat", ".cmd", ".ps1", ".iso", ".img", ".lnk", ".html", ".htm", ".hta", ".docm", ".xlsm", ".one"}
    sources = await common.conversation(ticket_id, include_internal=False)
    sources += [
        Source(f"link:{number}", f"Link to {fact['site']}", "link in the reported message, not opened", compact(fact), url, row.get("company_id"))
        for number, fact in enumerate(facts, start=1)
    ]
    sources += [
        Source(f"file:{number}", f"Attachment {file['original_filename']}", "attachment name, not opened",
               compact({"type": file.get("mime_type"), "can_run_code": any(str(file["original_filename"]).lower().endswith(end) for end in risky)}),
               url, row.get("company_id"))
        for number, file in enumerate(files, start=1)
    ]
    return Evidence(
        figures=[("Links", len(facts)), ("Unusual links", sum(bool(fact["unusual"]) for fact in facts)), ("Attachments", len(files))],
        sources=sources, notes=["MyPortal did not open any link or attachment."],
    )


async def _briefing(subject: Subject) -> Evidence:
    user_id = int((subject.user or {}).get("id") or 0)
    mine = await records.open_tickets(technician_id=user_id, limit=50)
    sources = await common.tickets(mine, replies=True)
    waiting = [source for source in sources if source.data.get("last_reply_from") == "customer"]
    today = await without_opted_out(
        await records.appointments_between(common.ago(hours=1), common.now() + timedelta(hours=18), technician_id=user_id))
    unassigned = [row for row in await records.open_tickets(limit=60) if not row.get("assigned_user_id")][:10]
    return Evidence(
        figures=[("My open tickets", len(mine)), ("Customers waiting on me", len(waiting)), ("Appointments today", len(today)),
                 ("Tickets nobody has taken", len(unassigned))],
        sources=common.merged(_appointments(today), waiting, sources, await common.tickets(unassigned)),
    )


async def _progress_update(subject: Subject) -> Evidence:
    company_id = int(subject.id or 0)
    open_now = await records.open_tickets(company_id=company_id, limit=40)
    closed = await records.tickets_closed_since(common.ago(days=7), company_id=company_id, limit=20)
    # Written for the customer, so it is only given what the customer can see.
    for row in [*open_now, *closed]:
        row["ai_summary"] = None
    return Evidence(
        figures=[("Open requests", len(open_now)), ("Finished in the last 7 days", len(closed))],
        sources=common.merged(await common.tickets(open_now, replies=True, public_only=True), await common.tickets(closed)),
    )


register(
    Report(
        key="briefing", label="My day", group="Every day", scope="person", gather=_briefing, makes_tickets=False,
        description="Your appointments, who is waiting for you and what to do first.",
        instructions="Write a morning briefing for one technician: what to do first and why. A customer who replied last "
                     "is waiting for an answer.",
        sections=(Section("first", "Do first", "urgent work and customers waiting longest"),
                  Section("today", "Today", "appointments, with what to know before each"),
                  Section("later", "If there is time", "tickets that have gone quiet or that nobody has taken")),
        nothing="You have no open tickets or appointments today.",
    ),
    Report(
        key="handover", label="Shift handover", group="Every day", scope="portal", gather=_handover, makes_tickets=False,
        description="What happened in the last 12 hours and what the next shift must pick up.",
        instructions="Write a shift handover for the next technician. Say what was tried, what is promised to the customer "
                     "and what happens next.",
        sections=(Section("needs_attention", "Needs attention", "open problems the next shift must act on"),
                  Section("promised", "Promised or booked", "appointments and promises to customers"),
                  Section("done", "Worth knowing", "notable things finished this shift")),
        nothing="No tickets changed in the last 12 hours.",
    ),
    Report(
        key="major_incidents", label="Shared problems", group="Tickets", scope="portal", gather=_major_incidents,
        description="Finds separate tickets and alerts that look like one bigger problem.",
        instructions="Look for separate tickets that are probably one shared problem: the same service, supplier, site or "
                     "error at about the same time. Name every ticket in the group. Two tickets that only share a common "
                     "word are not a shared problem.",
        sections=(Section("likely", "Probably one problem", "several tickets with the same cause; say what they share and what to check first"),
                  Section("watch", "Keep an eye on", "weaker signs that may become a shared problem")),
        nothing="There are not enough recent open tickets to compare.",
    ),
    Report(
        key="sla_risk", label="Tickets likely to miss their target", group="Tickets", scope="portal", gather=_sla_risk, makes_tickets=False,
        description="Which tickets are likely to miss their response or fix time, and what would prevent it.",
        instructions="Predict which tickets will miss their response or fix target, from the time left, how the work is going "
                     "and how busy the technician is. Include tickets that are still on track when the work has stalled. "
                     "Suggest one action for each.",
        sections=(Section("act_now", "Act now", "will miss the target unless something changes today"),
                  Section("may_slip", "May slip", "still on track, but stalled or with an overloaded technician"),
                  Section("missed", "Already missed", "what to tell the customer")),
        nothing="No open ticket has a service target.",
    ),
    Report(
        key="closing_check", label="Check before closing", group="Tickets", scope="ticket", gather=_closing_check, makes_tickets=False,
        description="Checks whether a ticket is ready to close: is the problem fixed, and is it recorded properly?",
        instructions="Check whether this ticket is ready to close. Look for questions the customer asked that nobody answered, "
                     "a fix nobody confirmed, promises not kept, tasks not done, missing resolution steps, missing time and "
                     "a wrong category.",
        sections=(Section("fix_first", "Do before closing", "things that make closing it now a mistake"),
                  Section("record", "Record", "details missing from the ticket"),
                  Section("ready", "Looks good", "evidence that the problem is solved")),
    ),
    Report(
        key="incident_report", label="Incident report", group="Tickets", scope="ticket", gather=_incident_report,
        description="Drafts a report of what happened, from a ticket's messages and notes.",
        instructions="Draft an incident report from one ticket. Give each timeline entry its date and time. State a cause only "
                     "when the records confirm it; otherwise call it suspected. Do not blame people.",
        sections=(Section("impact", "What was affected", "who and what, and for how long"),
                  Section("timeline", "Timeline", "dated events in order"),
                  Section("cause", "Cause", "confirmed or suspected, with the evidence"),
                  Section("prevent", "Preventing it", "steps that would stop it or shorten it next time")),
    ),
    Report(
        key="phishing", label="Check for phishing", group="Security", scope="ticket", gather=_phishing,
        description="Looks at a reported email in a ticket and says how likely it is to be phishing, and why.",
        instructions="Judge whether the message reported in this ticket is phishing. Weigh who it claims to be from, what it "
                     "asks for, urgency, and the link and attachment facts. Never say a message is safe; say that no sign was "
                     "found. Start the summary with one of: Very likely phishing, Suspicious, No clear sign of phishing.",
        sections=(Section("signs", "Signs of phishing", "each sign with the evidence"),
                  Section("genuine", "Signs it is genuine", "evidence against phishing"),
                  Section("next", "What to do", "steps in order, including what to ask anyone who clicked or replied")),
    ),
    Report(
        key="progress_update", label="Progress update for a customer", group="Customers", scope="company", gather=_progress_update, makes_tickets=False,
        description="A plain-English update on a customer\u2019s open requests, ready to check and send.",
        instructions="Write a progress update that will be sent to the customer. No jargon, no internal remarks and nothing "
                     "about other customers. Say what is happening with each request, what happens next and what you need from them. "
                     "Give no date that the records do not give.",
        sections=(Section("need_you", "We need something from you", "requests waiting for the customer"),
                  Section("working", "We are working on", "open requests and the next step"),
                  Section("finished", "Finished", "requests closed in the last week")),
        nothing="This company has no open or recently finished requests.",
    ),
)
