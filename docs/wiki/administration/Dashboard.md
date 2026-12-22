# Dashboard

The portal home page (`/`) is a configurable grid of tiles (panels). Each
tile shows a reporting statistic, a status result, a stat strip, a graph, an
automation variable or a button. The page is rendered by `app/templates/dashboard.html`
and drawn by `app/static/js/dashboard.js` (graphs by `dashboard_chart.js`) from
the `/api/dashboard` API.

Only super admins and helpdesk technicians edit dashboards. They alone see
the **Actions ▾** menu in the page header (Layouts, Edit Layout, Add Panel,
Import, Export, Save), and the API refuses layout changes from anyone else.
There is no separate Dashboard permission on roles: every signed-in user can
view the dashboard.

## Which layout a user sees

The server picks the first layout that applies:

1. **Personal layout** — only for super admins and helpdesk technicians.
   Saved with *Save Layout*.
2. **Assigned layout** — the shared layout assigned to the user's active
   company (see *Shared layouts* below).
3. **Company layout** — an older per-company layout set with *Assign To
   Company* (super admins). Kept for existing installs.
4. **Default layout** — the shared layout flagged as the default.
5. **Standard layout** — the built-in layout (`DEFAULT_LAYOUT` in
   `app/services/dashboard_layouts.py`).

Other users never get a personal layout, even one saved before editing was
limited to technicians, so a centrally managed layout always reaches them.

When a shared layout is assigned to a company, it is the only dashboard
everyone in that company sees, technicians included: no personal layout, no
**Actions ▾** menu, no *Layouts* library and no editing. Only super admins
keep the editing tools while that company is active.

Tiles whose report the viewer may not run are left out of the page
completely. A tile limited to some roles (see *Who sees it*) counts as
permission for those roles, so they see its data without a separate report
permission. For a tile shown to everyone, give the role permission to run its
report under *Reporting*.

Viewers see the tiles packed up and to the left: when tiles are hidden from
them, the rest move up and left to fill the space rather than leaving blank
rows or columns. Editors see the saved positions.

## Lists and graphs

A statistic set to `.list` shows up to eight names from the report: the first
column that is not called `id`. Use `.listall` to show every column.

A graph needs a report with a column named `X` for the labels and `Y` for the
values; extra series are named `Y1`, `Y2` and so on.

- **Bar** — turns sideways when the names are too long to fit underneath.
- **Line** and **Area** — best for dates. Dates that would overlap are skipped;
  hover over a point to see its date and value.
- **Doughnut** — one slice for each `X` label. With more than eight, the
  smallest are combined into *Other*. A report with several series gets one
  slice for each series total instead.

A graph with no data says "Nothing to show yet." If a report fails, the tile
asks for it to be checked under *Reporting*, and the database error is written
to the application log.

## Status text tiles

A *Status text* tile turns a report into one word or phrase, such as
"Subscribed" or "Not subscribed", on a coloured background. Choose when the
tile shows its first result:

- **the first value is set** — the first column of the first row is not
  blank, `0`, `false`, `no`, `off`, `none`, `null`, `disabled` or
  `inactive`.
- **the report returns any rows** — useful with list reports, for example
  "companies not subscribed to Huntress".
- **the first value equals…** — a text match that ignores case.

Each result has its own label and colour (green and red by default) and can
override the tile's button. A report that returns no rows shows the second
result.

Migration 644 adds sample reports under the **Company Variables** category
of the catalogue, built on company custom variables:

| Report | Use |
| --- | --- |
| Huntress Subscribed (Company Scoped) | `1` when `HUNTRESS_SLUG` has a value for the active company |
| ThreatLocker Enabled (Company Scoped) | `1` when `THREATLOCKER_ENABLED` is true, 1, yes, on or enabled |
| Values for This Company (Company Scoped) | Every company variable and its value |
| Security Stack by Company | Huntress and ThreatLocker status for every active company |
| Companies Subscribed to Huntress | List, or `.count` for the number of companies |
| Companies Not Subscribed to Huntress | Pair with *returns any rows* to flag coverage gaps |

Copy one of these in *Reporting* and change the variable name to build a
status tile for another service.

## Who sees a tile

Every tile has a *Who sees it* list of roles. Leave every role unticked to
show the tile to everyone. Tick roles (for example *Manager*) to show the
tile only to people whose role in the active company is one of them; the
tile's report never runs for anyone else. Super admins always see every
tile, and a super admin previewing a role with the role switcher sees what
that role sees.

Role limits apply to shared, assigned, company and default layouts. A
personal layout belongs to its editor, so all of its tiles are shown. While
editing, role-limited tiles show "Shown to: …" under their title.

Ticking a role publishes the tile's data to it. An editor can therefore only
add tiles for reports they can run themselves; saving a shared layout that
adds any other report is refused. Tiles already in the layout are kept.

## Shared layouts

Admins and technicians (super admins and users with the
`helpdesk.technician` permission) open **Actions ▾ → Layouts** on the
dashboard to manage a library of named layouts:

- **Save current layout** / **Save As New Layout** — saves the tiles on
  screen as a new shared layout.
- **Open** — switches the dashboard to that layout so it can be edited.
  *Save Shared Layout* writes changes back to the library, and every company
  assigned to it sees the change. *Back To My Dashboard* returns to your own
  view.
- **Assign…** — tick the companies that should see the layout. A company can
  use one layout at a time, so ticking it here moves it from any other
  layout; unticked companies fall back to the default.
- **Duplicate** — clones a layout as "<name> (copy)".
- **Make default** — the default layout is shown to every company with no
  layout assigned. Only one layout can be the default.
- **Delete…** — companies using it fall back to the default.

Migration 643 seeds a non-default **Security posture** starter layout
(compliance and backup tiles plus a *Create a ticket* button).

While editing a shared layout, tiles whose report you cannot run, and whose
roles do not include yours, stay in the layout and show a placeholder, so
saving never drops them.

## Tile buttons

Any tile except a *Button / link* tile can have an optional button with its
own label and URL (a relative path such as `/tickets/new`, or an `http`,
`https` or `mailto` link).

A *Reporting statistic* using `.count` can change its button by result. Each
of *Less than*, *Equal to* and *Greater than* the comparison value can set
its own label and URL; blank rows use the main button. For example, a
"Failed backups" tile compared with 0 can send customers to a backup
service page when the count is greater than 0, and to the backup report
otherwise.

## API

All endpoints are listed in Swagger UI under **Dashboard**.

| Method | Path | Who | Purpose |
| --- | --- | --- | --- |
| GET | `/api/dashboard` | any user | Resolved layout, where it came from, and what the user may do |
| PUT / DELETE | `/api/dashboard` | technicians | Save or reset the personal layout |
| POST | `/api/dashboard/resolve` | technicians | Preview an unsaved layout with live data |
| GET | `/api/dashboard/catalog` | any user | Reports, variables and (for editors) roles for the tile builder |
| PUT | `/api/dashboard/companies/{company_id}` | super admins | Older per-company layout |
| GET / POST | `/api/dashboard/library` | technicians | List or create shared layouts |
| GET / PUT / DELETE | `/api/dashboard/library/{id}` | technicians | Load, update or delete a shared layout |
| POST | `/api/dashboard/library/{id}/clone` | technicians | Duplicate a shared layout |
| PUT / DELETE | `/api/dashboard/library/{id}/default` | technicians | Set or clear the default flag |
| PUT | `/api/dashboard/library/{id}/companies` | technicians | Set the companies using a layout |
| GET | `/api/dashboard/library-companies` | technicians | Companies with their assigned layout |

"Technicians" excludes anyone whose active company has an assigned layout;
those endpoints answer 403 for them. `GET /api/dashboard` reports this as
`locked: true`.

Library changes are written to the audit log as `dashboard.layout.*`.

## Storage

- `user_preferences` key `dashboard:layout:v2` — personal layouts.
- `company_dashboard_layouts` — older per-company layouts.
- `dashboard_layout_library` — shared layouts and the `is_default` flag.
- `company_dashboard_assignments` — one shared layout per company.
