# Ticket automation and notification variables

Ticket-based automations and notifications can access a `ticket` object inside 
the event context as well as pre-rendered template tokens. The context includes 
relationship metadata so filters and actions can target the correct recipients 
without manual lookups.

## Usage in automations vs notifications

- **Automations**: Receive the full ticket context directly in the `tickets.created`, 
  `tickets.updated`, and other ticket events
- **Ticket assigned** (`tickets.assigned`) runs when a ticket is given to someone, including when it
  is created for them or passed from one technician to another. It does not run when a ticket is
  unassigned or saved with the same technician. To skip tickets people take themselves, compare
  `ticket_update.actor_user_id` with the technician you care about
- **Ticket closed** (`tickets.closed`) runs once when a ticket moves to **Closed**, or to a custom status
  that customers see as "Closed". It covers every way a ticket is closed, including bulk edits, invoicing,
  scripts and other automations. It does not run for **Resolved**, for merged or imported tickets, for a
  ticket created already closed, or when a closed ticket moves to another closed status. To act on
  resolved tickets, use **Ticket updated** with a filter on `ticket.status`
- **Webhook delivered** (`webhook.delivered`) runs when a webhook reaches its destination. See
  [Webhook Monitor](Webhook%20Monitor.md#starting-an-automation-when-a-webhook-is-delivered)
- **Notifications**: When `emit_notification` is called with ticket data in the 
  `metadata` parameter, the ticket is automatically exposed at the top level of 
  the context for template rendering and module actions

## Filterable context fields

Use dotted paths in automation filters to reference specific ticket fields. Key
paths now available include:

- `ticket.number` / `ticket.ticket_number` - Ticket number (e.g., "TKT-123")
- `ticket.body` - Body associated with the current event. For reply-backed
  events this is the triggering reply; otherwise it is the initial request body
- `ticket.initial_body` - Initial request body, using the first public
  conversation entry when available and falling back to the ticket description
- `ticket.requester.email` / `ticket.requester.display_name`
- `ticket.assigned_user.email` / `ticket.assigned_user.display_name`
- `ticket.company.name`
- `ticket.category`, `ticket.priority`, and `ticket.external_reference`
- `ticket.ai_tags` for AI-generated categorisation
- `ticket.watchers_count` for the number of subscribed users
- `ticket.watchers.email` for a comma-separated list of every watcher email,
  which is useful when populating an email CC field for multiple watchers
- `ticket.watchers[0].email` (and subsequent indexes) for individual watcher
  details
- `ticket.latest_reply.body` and `ticket.latest_reply.author_email` for the most
  recent public technician reply
- `ticket.latest_customer_reply.body`, `ticket.latest_customer_reply.author_email`,
  and `ticket.latest_customer_reply.author_display_name` for the most recent
  public reply from the requester or a ticket watcher
- `ticket.sms.recipient` for the ticket's first SMS contact number, or the mobile number parsed from an SMS ticket external reference
- `ticket.sms_contact` for the ticket's SMS contact numbers, comma-separated, and `ticket.sms_numbers` for the same numbers as a list
- `ticket.sms_enabled` for whether SMS is switched on for the ticket (`true`/`false`)
- `ticket_update.actor_type` to identify whether the update originated from the
  system, an automation, the requester, a watcher, or a technician
- `ticket_update.actor_user_email` / `ticket_update.actor_user_display_name`
  expose the email and display name of the updater when available

## Ticket update actors

Ticket automations include metadata that classifies who performed an update so
filters can react to specific sources. The following actor types are emitted:

| Actor type | Description |
| --- | --- |
| `system` | Updates applied by the platform (for example AI summaries). |
| `automation` | Changes triggered by configured automation modules or imports. |
| `requester` | Updates performed by the ticket requester. |
| `watcher` | Updates performed by a user watching the ticket but not assigned. |
| `technician` | Updates performed by helpdesk staff within the portal or API. |

Arrays such as `ticket.watchers` can be indexed numerically. For example,
matching `ticket.watchers[0].email` allows a workflow to react when the first
watcher is a specific address. Referencing a field directly on an array, such
as `ticket.watchers.email`, projects that field from each watcher and returns a
comma-separated list like `watcher.one@example.com, watcher.two@example.com`.

## Template tokens

During action execution every system variable is flattened into uppercase tokens
that can be interpolated inside payloads (for example when sending outbound
emails or webhook requests). Newly added tokens include:

| Token | Description |
| --- | --- |
| `{{ TICKET_NUMBER }}` | Ticket number (e.g., "TKT-123"). Also available as `{{ TICKET_TICKET_NUMBER }}`. |
| `{{ TICKET_REQUESTER_EMAIL }}` | Requester email address. |
| `{{ TICKET_REQUESTER_DISPLAY_NAME }}` | Requester display name derived from their profile. |
| `{{ TICKET_ASSIGNED_USER_EMAIL }}` | Assigned technician email address. |
| `{{ TICKET_ASSIGNED_USER_DISPLAY_NAME }}` | Assigned technician display name. |
| `{{ TICKET_COMPANY_NAME }}` | Linked company name (also exposed as `{{ COMPANY_NAME }}`). |
| `{{ TICKET_CATEGORY }}` / `{{ TICKET_PRIORITY }}` | Ticket routing metadata. |
| `{{ TICKET_EXTERNAL_REFERENCE }}` | External system identifier such as an RMM ticket number. |
| `{{ TICKET_AI_TAGS_0 }}` ... | AI-generated tags (indexed for each tag). |
| `{{ TICKET_WATCHERS_COUNT }}` | Number of watchers subscribed to the ticket. |
| `{{ TICKET_WATCHERS_EMAIL }}` | Comma-separated list of all watcher email addresses. |
| `{{ TICKET_WATCHERS_0_EMAIL }}` ... | Indexed watcher email addresses. |
| `{{ TICKET_WATCHERS_0_USER_EMAIL }}` ... | Indexed watcher user profile email values. |
| `{{ TICKET_WATCHER_EMAILS_0 }}` ... | Flattened list of watcher emails for quick iteration. |
| `{{ TICKET_LATEST_REPLY_BODY }}` | Body of the most recent reply. |
| `{{ TICKET_LATEST_REPLY_AUTHOR_EMAIL }}` | Email for the author of the latest reply. |
| `{{ TICKET_LATEST_REPLY_AUTHOR_DISPLAY_NAME }}` | Display name for the latest reply author. |
| `{{ TICKET_LATEST_CUSTOMER_REPLY_BODY }}` | Body of the most recent public requester or watcher reply. |
| `{{ TICKET_LATEST_CUSTOMER_REPLY_AUTHOR_EMAIL }}` | Email for the author of the latest customer reply. |
| `{{ TICKET_LATEST_CUSTOMER_REPLY_AUTHOR_DISPLAY_NAME }}` | Display name for the author of the latest customer reply. |
| `{{ TICKET_SMS_RECIPIENT }}` | Mobile number parsed from an SMS ticket external reference. |
| `{{ ACTIVE_ASSETS }}` / `{{ ACTIVE_ASSETS:7 }}` | Count of assets that synced in the current month, or within the last `N` days when the `:N` suffix is provided. |
| `{{ count:asset:field-name }}` | Count of assets with a specific custom field checkbox set to true (e.g., `{{ count:asset:bitdefender }}` or `{{ count:asset:threatlocker-installed }}`). |
| `{{ list:asset:field-name }}` | Comma-separated list of asset names with a specific custom field checkbox set to true (e.g., `{{ list:asset:bitdefender }}`). |
| `{{ count:issue:slug }}` | Count of assets linked to a specific issue type (e.g., `{{ count:issue:network-outage }}`). |
| `{{ list:issue:slug }}` | Comma-separated list of asset names linked to a specific issue type (e.g., `{{ list:issue:network-outage }}`). |
| `{{ report.slug.count }}` | Count of rows returned by a saved Reporting query. Replace `slug` with the report slug from **Reporting → Manage reports**. |
| `{{ report.slug.list }}` | CSV-formatted content returned by a saved Reporting query, including a header row. Replace `slug` with the report slug. |

`{{ ACTIVE_ASSETS }}` tokens scope to the company in the current automation context when available (for example a ticket's company). When no company is present the counts cover the entire tenant. The default form returns assets with a Syncro sync timestamp in the current month; append `:N` to evaluate the past `N` days such as `{{ ACTIVE_ASSETS:1 }}` for the past day.

### Asset custom field count variables

The `{{ count:asset:field-name }}` variables allow you to count assets that have a specific checkbox custom field set to true. These variables are particularly useful for tracking security software installations, compliance status, or any other asset characteristic tracked via checkbox custom fields.

**Usage examples:**

- `{{ count:asset:bitdefender }}` - Count assets with the "bitdefender" checkbox enabled
- `{{ count:asset:threatlocker-installed }}` - Count assets with the "threatlocker-installed" checkbox enabled
- `{{ count:asset:warranty-active }}` - Count assets with the "warranty-active" checkbox enabled

**Context scoping:**

Like `ACTIVE_ASSETS`, these counters automatically scope to the company associated with the current ticket when used in ticket automations. When no company context is available, they count across all companies in the tenant.

**Field name matching:**

The field name in the variable (after `count:asset:`) must match the exact name of a checkbox custom field defined in **Admin → Asset Custom Fields**. The comparison is case-sensitive and the field must be of type "checkbox".

**Example automation use case:**

```
Subject: Security Software Status for {{ COMPANY_NAME }}
Body: You have {{ count:asset:bitdefender }} assets with Bitdefender and {{ count:asset:threatlocker-installed }} assets with ThreatLocker installed.
```

### Asset custom field list variables

The `{{ list:asset:field-name }}` variables return a comma-separated list of asset names that have a specific checkbox custom field set to true. These work similarly to the count variables but provide the actual asset names instead of just a count.

**Usage examples:**

- `{{ list:asset:bitdefender }}` - List assets with the "bitdefender" checkbox enabled
- `{{ list:asset:threatlocker-installed }}` - List assets with the "threatlocker-installed" checkbox enabled

**Context scoping and field matching:**

List variables follow the same scoping and field name matching rules as count variables. The assets are returned as a comma-separated list (e.g., "Server-01, Server-02, Workstation-03"). When no assets match, an empty string is returned.

### Saved report variables

Admins can create SELECT-only reports in **Reporting → Manage reports** and reuse their output anywhere dynamic template variables are rendered, including invoice descriptions/quantities, ticket content, automations, and message templates. Use the report slug in the token:

- `{{ report.billable-assets.count }}` returns the number of rows found by the `billable-assets` report.
- `{{ report.billable-assets.list }}` returns the report result as CSV text with a header row.

Report variables are useful when the built-in counters are not specific enough. For example, create a report that selects only assets with a particular lifecycle, contract, or custom join, then use `.count` for quantity-based billing or `.list` to include the matching records in ticket/invoice narrative text.

Saved report SQL can include `{{current.company}}` or `{{current.company_id}}` as a numeric context placeholder. At render time this is replaced with the company ID from the current ticket, invoice, automation context, or top-level company context. If no company is available, the placeholder becomes `NULL` so company-filtered reports return no rows instead of leaking tenant-wide results.

Example report SQL:

```sql
SELECT name, asset_type
FROM assets
WHERE company_id = {{current.company}}
  AND status = 'active'
ORDER BY name
```

Example template usage:

```text
Managed endpoint quantity: {{ report.managed-endpoints.count }}
Managed endpoints:
{{ report.managed-endpoints.list }}
```

Security notes: report SQL is still validated as a single read-only `SELECT`/`WITH` query, dangerous SQL keywords are rejected, result rows are capped for `.list`, and sensitive column names such as password, token, secret, API key, credential, or encrypted values are redacted. A report that renames, compares or sorts by such a column is refused, and its variable is left empty (`0` for `.count`).

### Conditional logic

Template variables support conditional expressions to dynamically return different values based on conditions. This is particularly useful for showing asset lists only when they exist, providing different messages based on counts, or any other conditional logic.

**Syntax:**

```
{{ if condition then value_if_true else value_if_false }}
```

The `else` clause is optional. If omitted and the condition is false, an empty string is returned.

**Comparison operators:**

Conditional expressions support the following comparison operators:
- `>` - Greater than
- `<` - Less than
- `>=` - Greater than or equal to
- `<=` - Less than or equal to
- `==` - Equal to
- `!=` - Not equal to

**Example use cases:**

Show asset list only when assets exist:
```
Bitdefender assets: {{ if count:asset:bitdefender > 0 then list:asset:bitdefender else "None installed" }}
```

Display different messages based on count:
```
{{ if count:asset:bitdefender >= 10 then "Many assets protected" else "Few assets protected" }}
```

Conditional subject line:
```
Subject: {{ if count:asset:bitdefender > 0 then "Action Required: Bitdefender Updates" else "No action needed" }}
```

Multiple conditionals in the same template:
```
Security Status:
- Bitdefender: {{ if count:asset:bitdefender > 0 then list:asset:bitdefender else "Not installed" }}
- ThreatLocker: {{ if count:asset:threatlocker-installed > 0 then list:asset:threatlocker-installed else "Not installed" }}
```

**Notes:**

- The `if`, `then`, and `else` keywords are case-insensitive
- Variable names in conditionals (like `count:asset:bitdefender`) are automatically detected and resolved
- Numeric comparisons are performed when both sides can be converted to numbers
- String comparisons are used as a fallback when numeric conversion fails
- Empty strings and zero values are considered "false" in boolean contexts

## Tray deployment URL

`{{ tray.deploymentUrl }}` (aliases `{{ TRAY_DEPLOYMENT_URL }}` and
`{{ tray_deployment_url }}`) is the company's tray Deployment URL, so a ticket
reply or welcome email can say "Install MyPortal Tray from
{{ tray.deploymentUrl }}". It scopes to the company in the current context,
such as the ticket's company. When the company has several active links, the
one that stays valid longest is used (no expiry first, newest on a tie). It is
empty when the company has no active link or `PORTAL_URL` is not configured.
Create and revoke links under **Admin → Tray → Deployment URLs**.

## Ticket booking link

`{{ ticket.booking_url }}` (alias `{{ TICKET_BOOKING_URL }}`) is where the
customer books time about the ticket: the ticket's own MyPortal booking link
when MyPortal booking is on, or the assigned technician's external booking
link otherwise. It is empty when the ticket has no assigned technician, or is
resolved or closed under MyPortal booking. The link is worked out only where a
template uses it, so it is not part of the ticket data that automations and
webhooks send. See [MyPortal Booking](MyPortal%20Booking.md).

## Message templates

Reusable snippets such as email bodies or webhook payloads can be defined as
message templates. Reference a template anywhere variables are supported using
either the uppercase or dotted token form:

- `{{ TEMPLATE_WELCOME_EMAIL }}`
- `{{ template.welcome_email }}`

Template content itself may include other variables like `{{ ticket.id }}` or
`{{ APP_NAME }}`. During automation execution the template is rendered with the
same context as the surrounding payload before being substituted.

All tokens resolve to empty strings when the underlying value is missing, so
payloads can safely reference them without additional guards.

## Passing results between automation steps

Ticket automation steps run in order, and each one can hand its result to the
steps after it. The automation editor shows the steps as a flow, like the staff
onboarding and offboarding workflow designer: click **+ Add a step** (or a **+**
between two steps) to pick an action, and **Edit** to open a step. The step
editor has three tabs, and a **Variable helper** beside them inserts the value
you click into the field you were last typing in.

- **What it does** holds the action's settings, as a form or as JSON.
- **What it provides** › **Save result as** names the step's result, e.g. `triage`. Names start with a
  lowercase letter and use only lowercase letters, numbers and underscores; each
  name can be used once per automation, and `ticket`, `vars`, `context`, `now`,
  `company`, `user` and `requester` are reserved.
- Later steps read the result as `{{vars.<name>.<field>}}` in any payload field,
  such as an email subject or body. Every saved result has `status`
  (`succeeded`, `failed` or `skipped`) and, when the step failed, `error`. The
  other fields are whatever the action returns; for the
  [Custom LLM Prompt Action](../tickets/Custom%20LLM%20Prompt%20Action.md) that is
  `choice`, `text` or `items`.
- **Run when** is *Always run* by default. Choose *Only when all of these are
  true* or *Only when any of these are true* and add rules such as
  `vars.triage.choice` **is** `Billing`. Conditions can check saved results or
  ticket fields (`ticket.priority`), and offer: is, is not, contains, does not
  contain, starts with, ends with, is one of / is not one of (comma-separated),
  greater/less than, is empty and is not empty. Text comparisons ignore letter
  case. A step whose conditions don't match is recorded as skipped in the
  automation history, and its saved result has `status` `skipped`.
- A condition can only check a result saved by an earlier step; the editor and
  the API reject a check on a later or unknown result. A condition that can't be
  read at run time never runs its step.

Example: an *AI custom prompt* step with `response_format` `choice` and choices
`Billing, Outage, Other` saved as `triage`, then:

1. *Update Ticket* with category `Billing`, run only if `vars.triage.choice`
   is `Billing`.
2. *Send Email* to the on-call engineer with subject
   `Outage reported: {{ticket.subject}}` and body `{{vars.triage.text}}`, run
   only if `vars.triage.choice` is `Outage`.
3. *Update Ticket* with status *Waiting on customer*, run only if
   `vars.triage.status` is `failed`.

### AI output is untrusted

AI steps read ticket text written by customers, who can try to steer the answer.

- Branch on the `choice` format: its value is always one of your own choices,
  so the AI can only pick which of your steps runs, never what they do.
- Every other text an AI step returns (`text`, `items`, classifications) is
  HTML-escaped before later steps see it, so it cannot add links or markup to an
  email or note. Read it before sending it to customers, and don't use AI text
  as an email recipient.
- An AI step's earlier output is never inserted into another AI step's
  `instructions`, `desired_outcome` or `choices`; those fields are not
  template-rendered.

## Staff onboarding/offboarding workflow variables

Staff workflow steps (onboarding and offboarding) support `${vars.*}` interpolation in step fields such as rename/display templates, email subjects, and request payload bodies.

### Staff identity tokens

| Variable | Description | Example |
| --- | --- | --- |
| `${vars.staff.first_name}` | Staff first name. | `Alex` |
| `${vars.staff.last_name}` | Staff last name. | `Morgan` |
| `${vars.staff.full_name}` | Staff full name (first + last). | `Alex Morgan` |
| `${vars.staff.email}` | Staff email address. | `alex.morgan@example.com` |

Backward-compatible aliases remain available: `${vars.staff_first_name}`, `${vars.staff_last_name}`, `${vars.staff_full_name}`, and `${vars.staff_email}`.

### Text functions

Pipe a workflow variable through one or more functions with `|` to trim or reshape it. Functions run left to right and can be chained, e.g. `${vars.staff.last_name | trim | left(1) | upper}`.

Example: for John Smith, `${vars.staff.first_name}${vars.staff.last_name | left(1)}@mycompany.com.au` renders `JohnS@mycompany.com.au`.

| Function | What it does | Example (`John Smith`) |
| --- | --- | --- |
| `left(n)` | First `n` characters. | `left(1)` → `J` |
| `right(n)` | Last `n` characters. | `right(3)` → `ith` |
| `mid(start, length)` | Characters from `start` (1 = first); length optional. | `mid(6, 2)` → `Sm` |
| `trim` / `ltrim` / `rtrim` | Remove spaces at both ends / the start / the end. | |
| `len` | Number of characters. | `10` |
| `upper` / `lower` / `proper` | Change case. | `lower` → `john smith` |
| `replace(find, with)` | Replace text; omit `with` to remove it. Quote values with spaces or commas. | `replace(" ", ".")` → `John.Smith` |
| `word(n)` | The `n`th word; negative counts from the end. | `word(2)` → `Smith` |
| `first_word` / `last_word` | First or last word. | `last_word` → `Smith` |
| `initials` | First letter of each word. | `JS` |
| `nospace` | Remove all whitespace. | `JohnSmith` |
| `alnum` | Keep only letters and digits (handy for O'Brien → OBrien). | |
| `pad_left(width, char)` | Pad on the left to `width` (default `0`). | |
| `default(text)` | Use `text` when the value is blank. | |

Unknown functions or bad arguments are rejected when the workflow is saved.

### Date/time tokens (`now.*`)

Workflow execution context always includes UTC date/time tokens:

| Variable | Format | Example |
| --- | --- | --- |
| `${vars.now.iso}` | ISO-8601 UTC datetime | `2026-03-30T14:22:01.123456+00:00` |
| `${vars.now.date}` | `YYYY-MM-DD` (UTC) | `2026-03-30` |
| `${vars.now.datetime_utc}` | Display UTC datetime | `2026-03-30 14:22:01 UTC` |

When a valid company or requester timezone is available, local tokens are also populated:

| Variable | Format | Example |
| --- | --- | --- |
| `${vars.now.local.iso}` | ISO-8601 local datetime | `2026-03-30T10:22:01.123456-04:00` |
| `${vars.now.local.date}` | `YYYY-MM-DD` (local) | `2026-03-30` |
| `${vars.now.local.display}` | Local display date (`Mon DD, YYYY`) | `Mar 30, 2026` |
| `${vars.now.local.datetime}` | Local display datetime | `2026-03-30 10:22:01 EDT` |
| `${vars.now.local.timezone}` | Resolved IANA timezone | `America/New_York` |

#### Scheduled ticket and automation payload date expressions

Scheduled ticket JSON payloads and other automation payload fields that use the shared template renderer can use `${vars.now...}` expressions anywhere a string value is accepted. These expressions are evaluated before the ticket is created, so they are safe to use in JSON fields such as `subject`, `description`, `category`, or webhook payload values.

**Common scheduled ticket examples**

```json
{
  "subject": "GMP Backup Restore Testing - ${vars.now.local.date}",
  "description": "Monthly restore test for ${vars.now.local.date}.format(\"MMMM yyyy\")",
  "priority": "normal",
  "status": "new"
}
```

If this automation runs on March 30, 2026, the subject becomes `GMP Backup Restore Testing - 2026-03-30` and the description includes `March 2026`.

**Formatting**

Append `.format("...")` after a date/time expression to control the output. The formatter supports these common Java-style tokens:

| Token | Meaning | Example output |
| --- | --- | --- |
| `yyyy` | Four-digit year | `2026` |
| `MMMM` | Full month name | `March` |
| `MMM` | Abbreviated month name | `Mar` |
| `MM` | Two-digit month | `03` |
| `dd` | Two-digit day of month | `30` |
| `EEEE` | Full weekday name | `Monday` |
| `EEE` | Abbreviated weekday name | `Mon` |
| `HH` | 24-hour hour | `14` |
| `mm` | Minutes | `22` |
| `ss` | Seconds | `01` |

Examples:

| Expression | Example output |
| --- | --- |
| `${vars.now.local.date}.format("MMMM")` | `March` |
| `${vars.now.local.date}.format("MMMM yyyy")` | `March 2026` |
| `${vars.now.local}.format("EEEE, dd MMMM yyyy")` | `Monday, 30 March 2026` |
| `${vars.now.utc}.format("yyyy-MM-dd HH:mm:ss")` | `2026-03-30 14:22:01` |

**Offsets for last month, next month, and other relative dates**

Use the built-in month shortcuts or adjustment methods when scheduled tickets need to refer to a different period than the run date:

| Expression | Description | Example output when run on March 30, 2026 |
| --- | --- | --- |
| `${vars.now.local.date.last_month}.format("MMMM yyyy")` | Previous calendar month | `February 2026` |
| `${vars.now.local.date.previous_month}.format("MMMM yyyy")` | Alias for previous calendar month | `February 2026` |
| `${vars.now.local.date.next_month}.format("MMMM yyyy")` | Next calendar month | `April 2026` |
| `${vars.now.local.date.last(months=1)}.format("MMMM yyyy")` | Subtract one month | `February 2026` |
| `${vars.now.local.date.next(months=1)}.format("MMMM yyyy")` | Add one month | `April 2026` |
| `${vars.now.local.date.add(days=7)}.format("yyyy-MM-dd")` | Add seven days | `2026-04-06` |
| `${vars.now.local.date.previous(weeks=2)}.format("yyyy-MM-dd")` | Subtract two weeks | `2026-03-16` |

Adjustment methods accept `days`, `weeks`, `months`, and `years` as integer arguments. Multiple arguments can be combined, for example `${vars.now.local.date.next(months=1, days=7)}.format("yyyy-MM-dd")`.

**Local vs UTC**

- Use `${vars.now.local...}` when the ticket text should follow the portal/server local timezone.
- Use `${vars.now.utc...}` when the ticket text must be timezone-neutral or match UTC audit/reporting periods.
- `${vars.now...}` without `local` or `utc` resolves like local time for these payload expressions.

### Huntress Managed SAT learner count variables

When the Huntress integration is enabled and a company has a Huntress organisation/account ID, the daily Huntress sync stores Managed Security Awareness Training learner snapshots from the Curricula JSON:API. Use these variables in invoice quantities, invoice descriptions, scheduled tickets, automations, and message templates:

- `{{ huntress.sat.learners.enrolled }}` – active/enrolled learner count for the current company.
- `{{ huntress_sat_enrolled_learners }}` – invoice-friendly alias for the same learner count.
- `{{ huntress_sat_learner_count }}` – legacy-style alias for the same learner count.

The value is read from the last successful Huntress sync snapshot, so rendering templates never makes live Curricula API calls.
