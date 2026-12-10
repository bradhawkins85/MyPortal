# Customer Satisfaction Surveys

**Satisfaction** (`/admin/csat`, helpdesk technicians and super admins) shows how happy
requesters are with the support they received. Once a ticket is resolved or closed, MyPortal
emails its requester a one-question survey: *How satisfied were you with our support?* on a
scale from 1 (very dissatisfied) to 5 (very satisfied), with an optional comment.

## Turning surveys on

Surveys are off until a super admin turns them on under **Survey settings** at the bottom of the
Satisfaction page:

- **Survey this share of tickets** (percentage, default 100) gives each eligible ticket that
  chance of being surveyed, so you can ask about a sample instead of every ticket. A rule set
  can use its own share.
- **Wait before sending** (minutes, default 60) gives the requester time to reopen the ticket
  before being asked to rate it.
- **Link works for** (days, default 14). After this the survey closes.
- **Follow up ratings of** (default *2 or lower*) puts low ratings on the *Low scores to follow
  up* list until someone selects **Mark done**. Choose *Never* to turn follow-ups off.
- **Don't survey these companies** stops surveys for the companies you tick.

Only tickets resolved after surveys were turned on are surveyed, and never tickets resolved more
than seven days ago, so turning surveys on does not email a backlog. Each ticket gets at most one
survey, even if it is reopened and resolved again. Tickets with no requester email are skipped.

## Choosing which tickets are surveyed

With no rule sets, every resolved ticket can be surveyed (subject to the share above). Under
**Which tickets are surveyed**, super admins can add **rule sets** to survey only the tickets that
matter. Each rule set has a name, any number of conditions that must all match, and either the
default share or its own share of matching tickets (for example *survey 100% of tickets that
breached their SLA, but only 10% of printer tickets*).

Conditions use the same fields and comparisons as ticket automation filters, including:

- **Ticket**: category, subject, description, priority, status, labels, external reference, age
- **People**: company, requester, assigned technician
- **Time and billing**: *Has billable time*, billable, non-billable and total minutes, unbilled
  expenses
- **SLA**: *SLA breached*, *Response SLA breached*, *Resolution SLA breached*, *SLA outcome*
  (met, breached, no SLA), *Has an SLA*
- **Work**: attachments, tasks, linked assets
- **Other automation field…** for any other `ticket.…` automation field, such as a custom
  ticket field (`ticket.custom_fields.region`)

When any rule set is on, a ticket is surveyed only if it matches one of them. Rule sets are
checked from the top (reorder them with the arrows), and the first match decides the share. A
rule set with no conditions matches every ticket, so one at the bottom works as a catch-all.
Turn a rule set off to keep it without using it.

Each resolved ticket is decided once. A ticket that is not picked is not reconsidered later, and
the page shows how many resolved tickets in the period were passed over.

## What the requester sees

The email has a link for each rating. A link opens a page with that rating already picked, where
the requester can change it, add a comment and select **Send feedback**. Opening a link does not
record a rating on its own, so email security scanners that follow links can't answer the survey.
Only a hash of each link's token is stored.

The survey email comes from two message templates, *Ticket satisfaction survey* and *Ticket
satisfaction survey subject*, under **Message Templates** (**Edit survey email** on the
Satisfaction page). Available variables: `{{ recipient.first_name }}`, `{{ ticket.number }}`,
`{{ ticket.subject }}`, `{{ technician.name }}`, `{{ survey.link }}`, `{{ survey.link_1 }}` to
`{{ survey.link_5 }}`, `{{ survey.expires }}` and `{{ app.name }}`.

## Reading the results

- **CSAT score** is the share of responses rated 4 or 5.
- **Response rate** is responses as a share of surveys sent.
- **By technician** scores each response against the technician assigned when the ticket was
  resolved; **By company** links to that company's own view.
- Pick a period (30 days, 90 days or 12 months) and a company in the page header.

Every response is also posted to its ticket as an internal note.

## Automations

A response fires the **Ticket satisfaction survey answered** (`tickets.csat_received`) automation
trigger. Alongside the usual `ticket` context it carries `csat.rating`, `csat.label`,
`csat.comment`, `csat.is_low` and `csat.is_satisfied`, so you can, for example, notify a team lead
or reopen the ticket when `csat.is_low` is true.

## API

| Method | Path | Who |
| --- | --- | --- |
| `GET` | `/api/csat/summary?period=90&company_id=` | Helpdesk technicians |
| `GET` | `/api/csat/responses?period=90&company_id=&follow_up_only=false` | Helpdesk technicians |
| `GET` | `/api/csat/tickets/{ticket_id}` | Helpdesk technicians |
| `POST` | `/api/csat/responses/{survey_id}/follow-up` | Helpdesk technicians |
| `GET`/`PUT` | `/api/csat/settings` (includes `send_percentage`) | Super admins |
| `GET`/`POST` | `/api/csat/rule-sets` | Super admins |
| `GET`/`PUT`/`DELETE` | `/api/csat/rule-sets/{rule_set_id}` | Super admins |
| `GET` | `/api/csat/tickets/{ticket_id}/rule-check` (which rule set a ticket matches) | Super admins |

A rule set's `conditions` can be a list of `{"field", "operator", "value"}` conditions or a ticket
automation filter object, the same JSON as automation trigger filters (for example
`{"any": [{"match": {"ticket.priority": "urgent"}}, {"match": {"ticket.sla_breached": true}}]}`).
Filters that the page's builder can't show are listed as *Advanced conditions* and kept as they
are.

## Turning the feature off

Set `DISABLED_FEATURE_PACKS=csat`. No surveys are sent and the page and APIs go away; settings,
surveys and responses stay in the database.
