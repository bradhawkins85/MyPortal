# AI Insights

**AI Insights** (in the main menu, for technicians) writes short reports from the records in MyPortal: tickets, monitoring, backups, licences, feedback and more.

MyPortal collects the records and counts the figures. The AI only explains them. Every finding links to the records it came from, and a finding that names no record is thrown away. The AI can still misread a record, so check the links before you act.

## Reports

| Section | Reports |
| --- | --- |
| Every day | My day, Shift handover |
| Tickets | Shared problems, Tickets likely to miss their target |
| Devices | What is going on with devices, What to update first, Computers likely to fail, Why backups are failing |
| Security | Microsoft 365 and CIS fix plan, Risks in planned changes, Continuity plan draft |
| Customers | Progress update for a customer, Business review, What customers say, Starter or leaver checklist, Customers who may be unhappy (super admins) |
| Knowledge | Articles worth writing, Articles to check, Site summary |
| Business | Quote or scope of work, Time that may not be billed (super admins), Renewals, unused licences and old computers (super admins) |

Three more reports are about one ticket. Find them in the ticket's **Actions** menu under *Ask AI*:

- **Check before closing** looks for unanswered questions, unconfirmed fixes, open tasks and missing details.
- **Draft an incident report** builds a timeline and cause from the messages and notes.
- **Check for phishing** judges a reported email. MyPortal compares where each link goes with what it claims, and never opens a link or attachment.

A report is written in the background. You can leave the page and come back. Where it makes sense, a finding has a **Create ticket** button; the ticket lists the records behind it.

## What the AI does by itself

Super admins choose this under **AI Insights → What the AI does by itself**. Everything is off until you tick it, and each change is in the audit log.

- **Fill in new tickets from the AI's triage**: see [Ticket AI Triage](../tickets/Ticket%20AI%20Triage%20and%20Time%20Entries.md).
- **Have these reports ready every morning / every week**: written from 5 am in the portal's time zone (`CRON_TIMEZONE`). Super admins get the *AI report needs attention* notification when one finds something of high importance.

The page also shows how often technicians kept the AI's suggestions in the last 30 days. Use it to decide what to switch on.

## Privacy and cost

- Tickets and feedback from people who opted out of AI are left out.
- *My day* is only shown to the person it is about.
- *Progress update* and *Business review* are meant for customers, so internal notes, AI summaries of notes and technicians' names are not given to the AI.
- Passwords, tokens and network credentials are never read.
- Each report is one AI request, counted as **AI Insights reports** on the LLM Usage page. Scheduled reports stop when the monthly budget is used up and pausing is on; reports you ask for still run.
- Reports are deleted after six months.

## API

| Request | What it does |
| --- | --- |
| `GET /api/ai-insights` | The reports you can ask for, and recent ones |
| `POST /api/ai-insights` | Writes a report: `{"report": "handover"}`, with `subject_id` for a company or ticket and `request` where the report asks for one |
| `GET /api/ai-insights/{id}` | One report; `status` is `working`, `ready` or `failed` |
| `GET` / `PUT /api/ai-insights/options` | What the AI may do by itself (super admins) |

Turn the feature off with `DISABLED_FEATURE_PACKS=ai_insights`.
