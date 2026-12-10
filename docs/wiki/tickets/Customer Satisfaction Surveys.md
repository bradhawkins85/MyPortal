# Customer Satisfaction Surveys

**Satisfaction** (`/admin/csat`, helpdesk technicians and super admins) shows how happy
requesters are with the support they received. Once a ticket is resolved or closed, MyPortal
emails its requester a one-question survey: *How satisfied were you with our support?* on a
scale from 1 (very dissatisfied) to 5 (very satisfied), with an optional comment.

## Turning surveys on

Surveys are off until a super admin turns them on under **Survey settings** at the bottom of the
Satisfaction page:

- **Link works for** (days, default 14). After this the survey closes.
- **Follow up ratings of** (default *2 or lower*) puts low ratings on the *Low scores to follow
  up* list until someone selects **Mark done**. Choose *Never* to turn follow-ups off.
- **Don't survey these companies** stops surveys for the companies you tick, even when their
  tickets match a survey rule set, including surveys already waiting to be sent.

Only tickets resolved after surveys were turned on are surveyed, and never tickets resolved more
than seven days ago, so turning surveys on does not email a backlog. Which tickets are surveyed,
and when, is set by the survey rule sets below. Each ticket gets at most one
survey, even if it is reopened and resolved again. Tickets with no requester email are skipped.

## Choosing which tickets are surveyed

A resolved ticket is surveyed only when it matches a **rule set** under **Which tickets are
surveyed**. With no rule set in use, no surveys are sent. Super admins add rule sets there; each
has:

- a name and an optional description;
- conditions, up to 20, that must **all** match or where **any** one is enough (none matches
  every resolved ticket), with groups for mixing the two (see below);
- **Share of matching tickets to survey** (default 100%): each matching ticket has this chance of
  being surveyed, so you can ask about a sample;
- **Wait before sending** (default 1 hour, up to 7 days): how long after the ticket is resolved or
  closed its survey is sent, which gives the requester time to reopen it first. Send some surveys
  straight away and others a day or two later.

For example: *survey 100% of tickets that breached their SLA, straight away*, and *10% of printer
tickets, 2 days after resolution*.

### Combining conditions with groups

Choose **all** or **any** at the top of the conditions. To mix the two, select **+ Add group**: a
group matches all or any of its own conditions, like brackets in a sentence. For example, to survey
printer tickets that had billable time or came from a VIP company:

> Survey tickets that match **all** of these: *Category* is `Printer`, and a group matching
> **any** of: *Billable time (minutes)* is more than `0`, *VIP company* is *Yes*

which reads as *Category is Printer and (Billable time is more than 0 or VIP company is Yes)*. A
group can hold another group, two levels deep at most. *Remove group* deletes a group and
everything in it.

Conditions use the same fields and comparisons as ticket automation filters, including:

- **Ticket**: category, subject, description, priority, status, labels, external reference, age
- **People**: requester, assigned technician
- **Company**: the company, its name, *VIP company*, *Company requires a purchase order*, *Demo
  company*, payment method, invoice due days, email domains and address
- **Time and billing**: *Has billable time*, billable, non-billable and total time in minutes,
  unbilled expenses
- **SLA**: *SLA breached*, *Response SLA breached*, *Resolution SLA breached*, *SLA outcome*
  (met, breached, no SLA), *Has an SLA*
- **Work**: attachments, tasks, linked assets
- **Other automation field…** for any other `ticket.…` automation field, such as a custom
  ticket field (`ticket.custom_fields.region`)

Number fields compare with *is more than (>)*, *is at least (≥)*, *is less than (<)* and *is at
most (≤)* as well as *is* and *is not*. Other automation fields offer these comparisons too, with a
number as the value.

Rule sets are checked from the top (reorder them with the arrows), and the first match decides the
share and the wait. A rule set with no conditions matches every ticket, so one at the bottom works
as a catch-all. Turn a rule set off to keep it without using it.

Companies under **Don't survey these companies** are never surveyed, whatever the rule sets say.
The company is checked again just before each survey is sent, so excluding a company also stops
its surveys that are still waiting.

Each resolved ticket is decided once, when it is first seen resolved. A ticket that is not picked
is not reconsidered. A picked ticket waits for its rule set's delay; if it is reopened (or resolved
again) during the wait, its survey is cancelled and the ticket is decided again when it is next
resolved. The page shows how many surveys are waiting and how many resolved tickets in the period
were passed over.

When rule sets took over the share and wait settings, existing rule sets were given the previous
*Survey this share of tickets* and *Wait before sending* values. If surveys were on with no rule
sets, an **All resolved tickets** rule set was added so the same tickets are still surveyed.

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
| `GET`/`PUT` | `/api/csat/settings` | Super admins |
| `GET`/`POST` | `/api/csat/rule-sets` | Super admins |
| `GET`/`PUT`/`DELETE` | `/api/csat/rule-sets/{rule_set_id}` | Super admins |
| `GET` | `/api/csat/tickets/{ticket_id}/rule-check` (which rule set a ticket matches, and whether its company is excluded) | Super admins |

A rule set has `send_percentage` (0-100) and `delay_minutes` (0-10080). Its `conditions` can be:

- a list of `{"field", "operator", "value"}` conditions, which must all match;
- a group, `{"match": "all"|"any", "items": [...]}`, whose items are conditions or further groups
  (two levels deep at most), for example
  `{"match": "all", "items": [{"field": "ticket.category", "operator": "equals", "value": "Printer"}, {"match": "any", "items": [{"field": "ticket.billable_minutes", "operator": "greater_than", "value": "0"}, {"field": "ticket.company.is_vip", "operator": "equals", "value": "true"}]}]}`;
- a ticket automation filter object, the same JSON as automation trigger filters (for example
  `{"any": [{"match": {"ticket.priority": "urgent"}}, {"match": {"ticket.sla_breached": true}}]}`).

Rule sets are stored as automation filters, with groups as nested `all` and `any`.
Filters that the page's builder can't show are listed as *Advanced conditions* and kept as they
are.

## Turning the feature off

Set `DISABLED_FEATURE_PACKS=csat`. No surveys are sent and the page and APIs go away; settings,
surveys and responses stay in the database.
