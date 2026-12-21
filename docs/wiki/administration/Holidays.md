# Holidays

**Administration → Holidays** (super admins only) records the periods your
business is closed, for example *Christmas 2026* from Friday 18 December 2026
to Monday 11 January 2027. Each holiday covers its first and last closed day,
judged in the portal's time zone.

While a holiday is running:

- **Customers can't book time with technicians.** Holiday days are closed in
  the portal's own business hours, and the bookings page offers no times on
  them. This applies even when no business hours have been saved.
- **Clients' business hours don't change.** A company with its own schedule is
  unaffected, even when it includes the portal's closures.
- **Message templates can change what they say.** Existing templates,
  automations and settings keep working as they are. Add a holiday check only
  to the templates that need one.

## Holiday checks in message templates

These work in every message template, both those sent by automations
(`{{template.slug}}`) and the built-in emails (sign-up, CSAT, renewals,
onboarding and so on).

| What you want | Write |
| --- | --- |
| Say something different while you're closed | `{{if holiday}}Our office is closed until {{holiday.reopens}}.{{else}}We'll reply within one business day.{{endif}}` |
| Add a message for one holiday | `{{if holiday.name == "Christmas 2026"}}Merry Christmas from the team!{{endif}}` |
| Hide a part while you're closed | `{{if not holiday}}Call us on 1300 000 000.{{endif}}` |
| Show a part only outside one holiday | `{{if holiday.name != "Christmas 2026"}}…{{endif}}` |

- `{{else}}` is optional. `{{endif}}`, `{{end if}}` and `{{/if}}` all close a block.
- Blocks can contain any amount of text or HTML, and they can be nested.
- Holiday names are matched without regard to capital letters. When two
  holidays overlap, `holiday.name == "…"` is true for either of them.
- A block with no closing `{{endif}}` is left in the message exactly as written,
  so a typo is easy to spot.
- The one-line form also works: `{{if holiday then "We're closed today."}}`.

### Values

| Variable | Value while a holiday is running | Otherwise |
| --- | --- | --- |
| `{{holiday}}` | `true` | empty |
| `{{holiday.name}}` | The holiday's name (the earliest one if several overlap) | empty |
| `{{holiday.names}}` | Every running holiday's name, separated by commas | empty |
| `{{holiday.starts}}` | First closed day, e.g. `Friday 18 December 2026` | empty |
| `{{holiday.ends}}` | Last closed day, e.g. `Monday 11 January 2027` | empty |
| `{{holiday.reopens}}` | The day after the last closed day, e.g. `Tuesday 12 January 2027` | empty |

## API

`/api/holidays` provides list, get, create (`POST`), update (`PUT`) and
delete for super admins; see the Swagger UI under the **Holidays** tag.
Each holiday has `name`, `starts_on` and `ends_on` (ISO dates, inclusive).
Changes are recorded in the audit log as `holiday.create`, `holiday.update`
and `holiday.delete`.
