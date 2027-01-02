# Microsoft 365 apps

**Office 365 → Apps** (`/m365/apps`) lists the apps and integrations connected
to the selected company's Microsoft 365, and opens a ticket when one is added.
Super admins also keep one alert list for all companies, so an app known to be
compromised opens a ticket wherever it is found.

It starts by itself for every company connected to Microsoft 365.

## What is listed

The apps are what Microsoft Entra ID calls **enterprise applications**. One is
created when someone connects an app to the tenant, or signs in to an app and
accepts what it asks for. Teams apps and Outlook add-ins that don't use Microsoft
sign-in, and software installed on computers, aren't included.

| Column | What it shows |
| --- | --- |
| App ID | Also called the client ID. The same in every tenant |
| Object ID | The app's own ID in this tenant. Turn it on under **Columns** |
| Made by | *Another organisation*, *This company* (its own app registrations), *Microsoft*, or *Azure resource* (managed identities) |
| Status | *Active*, *Sign-in off*, *Disabled by Microsoft*, or *Removed*. Removed apps stay listed for 90 days |
| First seen | When MyPortal first found it. Apps that were there at the first check say so |

Search by name, app ID or object ID at the top of the page. Each tenant is read
every hour. **Check now** reads it straight away.

## New apps

The first check learns which apps are already there, and opens no tickets. After
that, each new app opens a ticket. If one check finds more than five, they share
a ticket. An app that is removed and added again counts as new.

Apps Microsoft adds by itself, and identities of Azure resources, are listed but
don't count as new.

**New app alerts** sets what happens for the selected company: open a ticket,
notify super admins, or nothing.

## The alert list

**Alert list for all companies** (`/m365/apps/alert-list`) holds the apps you
never want to see. Only super admins can open it.

1. Choose **+ Add app**, or **Add to alert list** next to an app.
2. Find the app by its **App ID**, its **whole name**, or **part of its name**.
   Use the app ID where you can, because anyone can give their app the same name.
3. Say why it is listed. This is shown in each ticket.
4. Check **Where it is now**, which shows the companies that have it, then save.

Saving opens an urgent ticket for each company where the app is active. MyPortal
keeps looking, and opens one when the app is added to another tenant or turned
back on. This doesn't depend on a company's **New app alerts** setting, and also
applies to Microsoft's own apps and to the first check of a new company.

An app is active unless it is removed, sign-in to it is turned off, or Microsoft
disabled it. If a ticket can't be opened, super admins get the notification
*Microsoft 365: app alert*, and MyPortal keeps trying.

MyPortal never blocks or removes an app. The ticket lists the steps to take.

## Reports

These are under **Reporting**, in the *Microsoft 365* category. Each also has a
*(Company Scoped)* copy for the selected company.

| Report | What it shows |
| --- | --- |
| Microsoft 365 Apps: All Apps | Every app in every company's tenant |
| Microsoft 365 Apps: Find by Name | Clone it and replace `app name` with the name, or part of it |
| Microsoft 365 Apps: Find by App ID | Clone it and replace the zeros with the app ID or object ID |

A report shows up to 5,000 rows, and Microsoft's own apps come last. If *All
Apps* reaches the limit, use one of the others.

## Access and permissions

The **Apps** menu permission gives read access to the list. Write access also
allows checks and changes to **New app alerts**.

The Microsoft 365 connection needs the `Application.Read.All` permission, which
MyPortal asks for when you connect a company. The page says so if it is missing.

## API

| Endpoint | Purpose |
| --- | --- |
| `GET /api/m365/apps` | The company's apps. Add `?q=` to find a name or ID, and `include_removed=true` for removed apps |
| `GET`, `PUT /api/m365/apps/settings` | What happens when an app is added |
| `POST /api/m365/apps/check` | Start a check |
| `GET /api/m365/apps/search?q=` | Find an app in every company (super admins) |
| `GET`, `POST /api/m365/apps/alert-list` | The alert list (super admins) |
| `PUT`, `DELETE /api/m365/apps/alert-list/{id}` | Change or remove an entry (super admins) |
| `GET /api/m365/apps/alert-list/preview` | What an entry would find, before saving it (super admins) |

To turn the feature off for the whole portal, set
`DISABLED_FEATURE_PACKS=m365_apps`.
