# On call

**On call** (`/admin/on-call`) makes sure tickets that arrive out of hours reach someone, and
keeps paging until someone responds.

## Rotas

A rota hands on-call duty between technicians in order: every **shift length** days (7 for a
weekly rota) at the **handover time** in the rota's time zone, starting on the day you choose.
Handover stays at the same local time across daylight saving. **On call now** shows who is on
call on each rota, until when, and who is next; each rota card lists the next few shifts.

**Add cover** puts someone else on call for a while, such as a holiday or a swap; cover wins over
the rota. Technicians can add and remove cover for themselves; super admins can add it for anyone.
Only super admins add, change and delete rotas.

## Escalation policies

A policy chooses tickets and who to page:

* **Tickets for** every company or one company, with the **priorities** it covers (none ticked is
  every priority), optionally **only tickets raised outside business hours**. That uses each
  company's business hours; a company without business hours is never paged by such a policy.
* **Steps**, up to five: page **whoever is on call**, **the next person on the rota** or **a named
  technician**. Step 1 pages as soon as a matching ticket arrives; each later step waits its minutes
  after the step before.

Paging stops as soon as a technician replies to or adds a note on the ticket, the ticket is
resolved or closed, or someone presses **Acknowledge** under **Open pages**. A ticket is paged once
per policy, and only tickets raised after the policy was made (and in the last 24 hours) are paged.

Pages are **On-call page** notifications: in the portal and by email by default, and by SMS for
technicians who switch it on in their notification settings.

## API

`GET /api/on-call/now`, `GET /api/on-call/pages` and `POST /api/on-call/pages/{id}/acknowledge`.
Disable the feature with `DISABLED_FEATURE_PACKS=on_call`.
