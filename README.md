<h1 align="center">MyPortal</h1>

<p align="center">
  <strong>A self-hosted customer portal and service-desk platform for managed service providers.</strong><br />
  Tickets, dispatch, projects, assets, remote monitoring, Microsoft 365, compliance, billing and automation for every customer company, in one place.
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: AGPL v3" src="https://img.shields.io/badge/license-AGPL%20v3-blue" /></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white" />
  <img alt="MariaDB 10.10+" src="https://img.shields.io/badge/MariaDB-10.10%2B-003545?logo=mariadb&logoColor=white" />
  <img alt="Docker" src="https://img.shields.io/badge/docker-ready-2496ED?logo=docker&logoColor=white" />
</p>

<p align="center">
  <img src="docs/images/readme/tickets.png" alt="MyPortal ticket workspace" width="900" />
</p>

> [!NOTE]
> MyPortal is largely "vibe coded" and built first for my own internal use. You are welcome to run it and open
> issues, and I'll look at them when I have time. Pull requests are not being accepted at the moment. Many features
> work but have limited testing.

---

## Highlights

| | |
|---|---|
| **🎫 Service desk** | Tickets by portal, email, SMS, phone or form, with SLAs, an at-risk queue, approvals and satisfaction surveys |
| **📅 Dispatch and on call** | Drag-and-drop technician schedule, customer self-booking, on-call rotas and escalation paging |
| **📁 Projects and agreements** | Phased projects with budgets, contract hours and prepaid blocks, utilisation and margin reports |
| **🖥️ Built-in RMM** | Scripts, checks, patching, live tools, software deployment, vulnerabilities and event logs on Windows, macOS and Linux |
| **☁️ Microsoft 365** | Best-practice scoring, tenant policies, signatures, mailbox tools, org chart, and staff onboarding and offboarding |
| **🗺️ Documentation** | Assets, racks, IPAM, an interactive network map, runbooks, a knowledge base and a credential vault |
| **🛡️ Security and compliance** | SMB1001, Essential Eight, business continuity, DMARC, email domain security, Defender and internet exposure |
| **🤖 AI, your way** | Summaries, triage, troubleshooting and search on a self-hosted or OpenAI-compatible model |
| **🧩 Extensible** | More than 70 hot-reloadable feature packs, plugins, webhooks, a REST API and an MCP server |

## Contents

- [Highlights](#highlights)
- [Overview](#overview)
- [Who uses it](#who-uses-it)
- [Feature tour](#feature-tour)
  - [Dashboards and reporting](#dashboards-and-reporting)
  - [Service desk](#service-desk)
  - [Scheduling, on call and projects](#scheduling-on-call-and-projects)
  - [Remote monitoring and management](#remote-monitoring-and-management)
  - [Sales, shop and billing](#sales-shop-and-billing)
  - [Microsoft 365](#microsoft-365)
  - [Assets, network and staff](#assets-network-and-staff)
  - [Security and compliance](#security-and-compliance)
  - [Automation, AI and administration](#automation-ai-and-administration)
  - [On a phone](#on-a-phone)
- [Integrations](#integrations)
- [Architecture](#architecture)
- [Installation](#installation)
- [Development](#development)
- [Documentation](#documentation)
- [License](#license)

## Overview

MyPortal gives an MSP and its customers a shared workspace. Technicians and super admins switch between customer
companies from the company switcher in the menu. Customer users see only their own company, limited by the roles and
permissions you give them.

- **Multi-company by design.** Company switching, reusable roles, per-company permissions, a "view as role"
  preview, and impersonation for support.
- **Remote management built in.** The MyPortal RMM agent runs scripts and checks and collects inventory on Windows,
  macOS and Linux devices, and gives technicians a live terminal, task manager and file browser. On Windows it also
  handles patching and event log collection.
- **Secure by default.** TOTP two-factor enrolment is mandatory for every account. Passkeys (WebAuthn), optional
  Microsoft 365 single sign-on per company, CSRF protection, rate limiting, session management, an encrypted credential
  vault, and a full audit trail are built in. Tray and RMM agents only install signed releases.
- **Modular.** Each area of the app is a hot-reloadable *feature pack*. Integrations are switched on as *modules*,
  and you can add *plugins* without forking.
- **Operable.** Blue/green production installs, one-click upgrades from the portal, a Docker deployment script,
  Redis-backed multi-worker scaling, and a built-in scheduler.

The menu runs across the top of the page by default. Each user can move it to a left sidebar under
**My Profile → Menu position**.

There are no default credentials. On first visit you are sent to registration, and the first account created becomes
the super administrator. It needs the setup code that the installer prints, or that `python manage.py setup-code` shows on
the server.

## Who uses it

| Role | What they get |
|---|---|
| **Customers** | One place to log and track tickets, request standard services, book a technician, read help articles, shop, and see their own assets, licences, subscriptions and invoices |
| **Customer managers** | Approvals for planned changes and staff requests, a company overview report, dashboards, and compliance status |
| **Technicians** | A shared queue across every company, a personal schedule, device tools on the asset page, runbooks, and AI help on each ticket |
| **MSP owners and admins** | Agreements, utilisation and margin, satisfaction scores, branding, integrations, roles, and an audit trail |

## Feature tour

> Screenshots were taken from installs loaded with MyPortal's built-in demo data, plus sample tickets, projects and
> RMM devices. All companies and people shown are fictional. Some screenshots show the default top menu and others the
> optional left menu.

### Dashboards and reporting

<p align="center"><img src="docs/images/readme/dashboard.png" alt="Dashboard with status tiles, a vulnerability strip and report tables" width="900" /></p>

- **[Dashboards](docs/wiki/administration/Dashboard.md).** Build a layout from counts, status text such as "Subscribed",
  tables, stat strips, graphs and buttons. Save named layouts, assign them to companies, and limit tiles to chosen roles.
- **[Reports](docs/wiki/administration/Reporting%20Catalogue.md).** Hundreds of ready-made reports to run, export, clone,
  or place on a dashboard, plus a customer-ready company overview PDF.
- **Tables that remember you.** Search, sort, filter each column and choose columns on the main lists. Your column
  choices follow your account to any device.

### Service desk

| | |
|---|---|
| <img src="docs/images/readme/ticket-detail.png" alt="Ticket detail" /> | <img src="docs/images/readme/issue-tracker.png" alt="Issue tracker" /> |
| **Ticket detail:** a rich-text reply editor, internal notes, billable time and labour types, resolution steps, AI summaries, tasks, linked assets, attachments, and expenses. Conversation filters split customer, technician, internal, automation and AI replies, with billable and non-billable minutes. | **Issue tracker:** follow one problem across many companies, with a separate status for each company. |

- **[At-risk tickets](docs/wiki/tickets/At-risk%20Tickets%20and%20Report%20Summaries.md).** Open tickets ranked by SLA
  state, customer replies left waiting, and how the customer sounds, so the next one to work on is obvious.
- **Tickets.** Saved views, grouping, configurable columns, status summary cards, watchers, split and merge,
  scheduled ticket creation, SLAs and business hours, email tracking (opens, deliveries, bounces), and replies by
  email over IMAP. Automation and RMM check actions are recorded in the conversation history, internal and AI notes
  stay hidden from customers, and a task completes when its linked ticket closes.
- **Service catalog.** Give customers standard requests such as "New starter" or "New laptop". Each has its own fields,
  priority, assignee, checklist and approval.
- **Custom forms.** Build request forms from 18 field types, including signatures, star ratings, matrix grids, file
  uploads, audio recordings, and photo or video capture on mobile. Each submission becomes a ticket. Limit a form to
  chosen users, or share it publicly with an expiring magic link.
- **Client onboarding.** Send a new client a single-use magic link to a public onboarding form with your own custom
  questions and invitation email. Their company is created pending your approval, with a ticket in the New Client
  status.
- **Knowledge base.** Articles with permission scopes, conditional content, review dates, AI tags, and natural
  language search. Search runs across both documentation and the knowledge base.
- **Service status, help pages,** customer **chat** (including a [Matrix](docs/wiki/integrations/Matrix%20Chat.md)
  bridge), and an in-app **feedback** button that opens a follow-up ticket.
- **[SMS and MMS](docs/wiki/integrations/SMS%20Gate.md).** Turn an Android phone into your portal's text line, with no
  cloud relay. Read conversations in a messaging-style inbox, reply to a ticket by text, and see when it is delivered.
- **Calls and voice.** Click-to-call, and call recordings with transcription, AI summaries, redaction rules and
  automatic filing into the caller's open ticket. Works with Unifi Talk, including contact directory sync.
- **[Satisfaction surveys](docs/wiki/tickets/Customer%20Satisfaction%20Surveys.md).** A one-question survey after a
  ticket is resolved, with rules for which tickets are surveyed and a follow-up list for low scores.

| | |
|---|---|
| <img src="docs/images/readme/sms.png" alt="SMS conversations" /> | <img src="docs/images/readme/csat.png" alt="Customer satisfaction" /> |
| **SMS:** two-way conversations matched to MyPortal contacts, with delivery status. | **Satisfaction:** scores by technician and company, with low ratings flagged for follow-up. |

| | |
|---|---|
| <img src="docs/images/readme/custom-forms.png" alt="Custom forms" /> | <img src="docs/images/readme/client-onboarding.png" alt="Client onboarding" /> |
| **Custom forms:** a form builder with field ordering, required fields, access control, and magic-link sharing. | **Client onboarding:** track each link from sent to awaiting approval, then approve, decline, regenerate, or revoke it. |

<p align="center"><img src="docs/images/readme/knowledge-base.png" alt="Knowledge base" width="900" /></p>

### Scheduling, on call and projects

<p align="center"><img src="docs/images/readme/schedule.png" alt="Technician dispatch board" width="900" /></p>
<p align="center"><em>Dispatch board: see every technician's day, drag appointments to a new time or person, and book the
tickets still waiting.</em></p>

- **Scheduling.** Conflict warnings, your own booking types, and busy times from Microsoft 365 and
  [Google Calendar](docs/wiki/integrations/Google%20Calendar.md).
- **[Customer booking](docs/wiki/administration/MyPortal%20Booking.md).** Customers book, move or cancel a call or onsite
  visit from their ticket's own link, choosing from times the technician is free. Cal.com links also work.
- **[On call](docs/wiki/tickets/On%20Call.md).** Rotas with cover and swaps, and escalation policies that keep paging the
  next person until someone responds.
- **[Projects](docs/wiki/tickets/Projects.md).** Plan larger jobs as phases of task tickets, with progress, hours and
  budget. Bill for time, or a fixed fee by milestone.
- **[Change management](docs/wiki/tickets/Change%20Management.md).** Plan a change with its risk and rollback, get the
  customer's approval, and hold RMM alerts for the affected devices while the work happens.
- **Business hours and [holidays](docs/wiki/administration/Holidays.md).** Used by SLA timers, automations, bookings and
  message templates.

| | |
|---|---|
| <img src="docs/images/readme/project.png" alt="Project detail" /> | <img src="docs/images/readme/utilisation.png" alt="Utilisation and profitability" /> |
| **Projects:** phases, tasks, hours used against budget, and margin on a fixed fee. | **Utilisation:** billable hours by technician, with estimated revenue, effective rate and margin by company. |

### Remote monitoring and management

The MyPortal RMM agent is a separate service from the tray app, which installs it on Windows, macOS and
[Linux](docs/wiki/administration/Linux%20and%20Proxmox%20VE.md) (including Proxmox VE hosts). Push it to one device from
the Assets page, or turn on automatic roll-out for a whole company.
Each asset shows its agent's status, version and install history, and has a one-click repair.

| | |
|---|---|
| <img src="docs/images/readme/rmm-scripts.png" alt="RMM scripts" /> | <img src="docs/images/readme/rmm-checks.png" alt="RMM checks" /> |
| **Scripts:** a PowerShell, Bash and Zsh library kept in Gitea, with Common and per-company folders, parameters detected from each script, AI summaries, and live output. | **Checks:** disk space and health, ping, CPU, memory, services, processes, certificates, SNMP, Proxmox VE, script results, agent offline and more. A failing check can run a script, schedule one, or raise a ticket. |
| <img src="docs/images/readme/rmm-vulnerabilities.png" alt="Vulnerabilities" /> | <img src="docs/images/readme/rmm-wallboard.png" alt="Wallboard" /> |
| **Vulnerabilities:** known CVEs in installed apps, which are actively exploited, and the version that fixes them. | **Wallboard:** a self-refreshing screen for the office TV, with kiosk links for displays without a signed-in user. |

- **Scripts.** Run a script on one device or many, then retry or cancel it. Attach files that are downloaded and
  verified before the script starts. Each script runs sequentially, in parallel with others, or straight away
  ("Run Anyway") for urgent tasks such as a reboot. Schedules run scripts on a cron, and onboarding scripts run when
  the agent is first installed on a device. Technicians sign in to the bundled Gitea with their MyPortal account.
- **[Live tools](docs/wiki/administration/RMM%20Live%20Tools.md).** A real-time terminal, task manager, service manager,
  file browser, registry editor, disk usage scanner and performance graphs, opened from the asset page.
- **[Vulnerabilities](docs/wiki/administration/RMM%20Vulnerabilities.md).** Installed apps are matched against the
  US National Vulnerability Database and CISA's list of exploited vulnerabilities.
- **[Software deployment](docs/wiki/administration/RMM%20Software%20Deployment.md).** Install, upgrade and remove apps with
  winget, apt, dnf or Homebrew from one catalogue.
- **[Maintenance windows](docs/wiki/administration/RMM%20Maintenance%20Windows.md).** Planned work and snoozes hold alerts,
  then act if a problem is still there when the window ends.
- **[Availability reports](docs/wiki/administration/RMM%20Availability%20Reports.md).** Monthly uptime for each company and
  device, as a page or a PDF.
- **[Health checks](docs/wiki/administration/Health%20Check.md) and
  [minidumps](docs/wiki/administration/Minidump%20Analysis.md).** AI reviews of a computer's logs, performance and updates,
  and the likely cause of blue screens.
- **Targeting.** Checks, schedules, patch policies and event log rules can target devices with AND/OR rules on the
  operating system, installed software, tags, custom fields, and more.
- **Event logs.** Windows event logs are collected into a separate database. Event log rules can raise a ticket or
  run or schedule a script when an entry matches.
- **Inventory and machine stats.** Hardware and software inventory with application version history, temperature
  sensors, and CPU, memory, disk, network and ping graphs kept for 90 days.
- **Patch management.** One overview of missing updates across every company, with scan and install on chosen devices.
  Start from policy templates, roll out a chosen Windows 11 release, and set update categories, deferral, active hours
  and reboot behaviour. Chocolatey application policies cover third-party apps, using a Chocolatey package catalogue and per-company package sources.
- **Remote control.** Connect with [RustDesk or MeshCentral](docs/wiki/administration/Remote%20Control.md), switched on
  for each session by an activation script that also installs a missing RustDesk client.
- **Findings.** Every six hours MyPortal looks across every company's RMM data for event spikes, security events,
  software changes, performance outliers and failing checks. An LLM can add insights that link them.

| | |
|---|---|
| <img src="docs/images/readme/rmm-patching.png" alt="Patch management" /> | <img src="docs/images/readme/rmm-findings.png" alt="RMM findings" /> |
| **Patch management:** global and per-company Windows Update and Chocolatey policies, each with its own schedule and device rules. | **Findings:** severity-ranked items to acknowledge or dismiss, with the evidence behind each one. |
| <img src="docs/images/readme/rmm-patch-overview.png" alt="Windows update overview" /> | <img src="docs/images/readme/rmm-availability.png" alt="Availability report" /> |
| **Update overview:** each device's missing and important updates, restart state and last scan. | **Availability:** how much of each day a company's devices were online, least available first. |
| <img src="docs/images/readme/asset-machine-stats.png" alt="Asset machine stats" /> | <img src="docs/images/readme/rmm-event-logs.png" alt="Event logs" /> |
| **Machine stats:** per-device performance and temperature history on the redesigned asset page. | **Event logs:** search every collected entry by device, log, level, event ID and message. |

### Sales, shop and billing

| | |
|---|---|
| <img src="docs/images/readme/shop.png" alt="Shop" /> | <img src="docs/images/readme/subscriptions.png" alt="Subscriptions" /> |
| **Shop:** nested categories, packages, featured products, VIP and standard pricing, upsell and cross-sell, stock by region, and vendor feed imports. | **Subscriptions:** renewal forecasting, co-terming, licence increase and decrease requests, and auto-renew controls. |

- **Service agreements** record what each contract covers: unlimited, hours each period, or a prepaid block. They show
  hours used, left and over from ticket time, and can trigger automations before the hours run out or the term ends.
- Cart, **quotes**, and **orders** with shipping status notifications.
- **Invoices**, with approval workflow and [Xero](docs/wiki/integrations/Xero%20Integration.md) sync of billable
  ticket time, labour rates, and automatic invoice emails to customers.
- **Marketing pages and email campaigns**, with lead capture. The
  [Marketing Assistant](docs/wiki/administration/Marketing%20Assistant.md) drafts pages from the websites you choose.

| | |
|---|---|
| <img src="docs/images/readme/agreements.png" alt="Service agreements" /> | <img src="docs/images/readme/invoices.png" alt="Invoices" /> |
| **Agreements:** hours used against each company's contract, and the effective hourly rate. | **Invoices:** statuses, due dates and Xero-synced billing for each company. |

### Microsoft 365

| | |
|---|---|
| <img src="docs/images/readme/m365-best-practices.png" alt="Microsoft 365 best practices" /> | <img src="docs/images/readme/licenses.png" alt="Licences" /> |
| **Best practices:** tenant checks scored against CIS-style benchmarks, with business-impact notes and remediation. | **Licences:** per-SKU totals, allocation, expiry, and auto-renew status. |

- Guided tenant connection through an enterprise app (PKCE), with connection diagnostics. User and shared mailbox
  reporting, Secure Score, [out-of-office replies](docs/wiki/m365/Out%20of%20Office.md) set now or scheduled for later, spam search and purge, and user-reported emails from Defender.
- **Tenant policies.** Apply a baseline of standards to matching tenants and choose to report, alert on, or fix drift.
- **[Single sign-on](docs/wiki/m365/Microsoft%20365%20single%20sign-on.md).** Let a company's people sign in to MyPortal
  with their Microsoft 365 account, as an option or a requirement.
- **[Group cleanup](docs/wiki/m365/Group%20Cleanup.md)** finds groups that still contain people who have left. **Groups &
  access** copies one user's groups and shared mailboxes to another.
- **Email signatures** for new Outlook and classic Outlook, with primary and additional signatures targeted by
  staff details such as department, and import from an Outlook signature ZIP.
- **Staff onboarding and offboarding** with admin approval. This covers account provisioning, mailbox forwarding and
  delegation, and OneDrive export on offboarding. Technicians can submit a request on a staff member's behalf. Workflows
  can wait for a free licence, pause until a date, or build values such as an email address in the company's format.

<p align="center"><img src="docs/images/readme/org-chart.png" alt="Org chart" width="900" /></p>
<p align="center"><em>Org chart: drawn from each person's manager, searchable, and exportable to PDF.</em></p>

### Assets, network and staff

| | |
|---|---|
| <img src="docs/images/readme/assets.png" alt="Assets" /> | <img src="docs/images/readme/expirations.png" alt="Expirations" /> |
| **Assets:** synced from RMM tools or the MyPortal RMM agent, or added by hand, with tags, RMM agent status and version, custom fields, photos, warranty tracking, and CSV export. | **Expirations:** one view of upcoming warranty and knowledge-base expiry dates, with reminders. |
| <img src="docs/images/readme/racks.png" alt="Rack elevations" /> | <img src="docs/images/readme/network-map.png" alt="Network map" /> |
| **Racks:** front and rear elevations with device images, capacity, power draw and port patching. | **Network map:** drawn from documented ports and links. Select a device to see its addresses and connections. |

- **Asset detail:** profile, inventory, custom fields (including multi-line text), warranty, tags, hardware,
  software, scripts, checks, machine stats and event logs in one page. Warranty dates can be looked up from
  [Dell, HP and Lenovo](docs/wiki/integrations/Warranty%20Lookup.md).
- **[Power and sign-ins](docs/wiki/administration/Asset%20Power%20History.md):** when each device was on and who was signed
  in, for any date range. The asset page also covers printers, Windows activation, and an
  [age estimate from the processor](docs/wiki/integrations/CPU%20Age%20Lookup.md).
- **Applications, websites and backups** documented alongside the devices they depend on.
- **Tags** on assets and companies, alongside automatic tags such as operating system and device type. Scripts,
  checks and automations use them to pick their devices.
- **Network:** network device discovery through subnet scanners, IPAM, rack elevations with an item image library,
  an interactive network map with PDF export, and website availability and certificate monitoring.
- **Staff workspace:** a directory with Microsoft 365 sign-in data, custom fields, and onboarding workflows.
  Alongside it are **processes** (tracked runbooks) and **shared credentials** with secure one-time sharing.

| | |
|---|---|
| <img src="docs/images/readme/staff.png" alt="Staff workspace" /> | <img src="docs/images/readme/asset-power.png" alt="Asset power and sign-in history" /> |
| **Staff:** a directory for each company, with onboarding and offboarding in progress. | **Power & sign-ins:** a day-by-day view on the asset page's sectioned workspace. |

### Security and compliance

| | |
|---|---|
| <img src="docs/images/readme/smb1001-compliance.png" alt="SMB1001 compliance" /> | <img src="docs/images/readme/compliance-checks.png" alt="Compliance checks" /> |
| **SMB1001:** tiered certification tracking from Bronze to Diamond, with attestation PDF export and engagement letters. | **Compliance checks:** an assignable library of recurring checks, with status, evidence, and review dates. |

- **Essential Eight** maturity records.
- **Business continuity planning (BCP):** plans, a readiness dashboard, business impact analysis, and an
  assessment library.
- **[Email domain security](docs/wiki/compliance/Email%20Domain%20Security.md):** pass or fail for SPF, DKIM, DMARC,
  MTA-STS and TLS-RPT on each company's email domains, with the DNS records and policy file to publish. Also covers
  DNSSEC, DANE, renewal dates and BIMI, opens tickets when protection fails, and watches for lookalike domains.
- **[Access reviews](docs/wiki/compliance/Access%20Reviews.md):** every few months, someone at each customer confirms
  who should keep their accounts, groups and shared mailboxes. You get a ticket with what to remove, and a PDF as evidence.
- **[Microsoft 365 sign-in alerts](docs/wiki/m365/Sign-in%20Alerts.md):** opens a ticket when an account looks taken
  over, such as a sign-in from a new country, MFA being removed, a new administrator, or email forwarded outside.
- **[Microsoft 365 apps](docs/wiki/m365/Apps.md):** lists the apps connected to each tenant, opens a ticket when one is
  added, and alerts on every tenant that has an app you put on the alert list, such as one known to be compromised.
- **[Internet exposure](docs/wiki/integrations/Shodan.md):** open ports, services and known CVEs on each company's public
  addresses from Shodan, with optional tickets when something new appears.
- **[Fail2ban](docs/wiki/getting-started/Fail2ban%20Setup.md):** see which addresses were blocked from your portal and why,
  with their network and country.
- **Windows Defender** health and detections through the tray agent, **DMARC** and SMTP TLS reporting with PDF export, and backup job
  history and daily summaries.
- **Privacy and legal:** a Privacy Policy, Acceptable Use Policy and Terms that users must accept when they change,
  a per-user opt-out from AI processing, an account anonymisation workflow, and a blocklist of email domains that
  cannot be used for companies.
- **Reports:** a company overview PDF, saved reports, and reporting dashboards.

<p align="center"><img src="docs/images/readme/bcp.png" alt="Business continuity overview" width="900" /></p>

<p align="center"><img src="docs/images/readme/company-overview-report.png" alt="Company overview report" width="900" /></p>
<p align="center"><em>Company overview report: a customer-ready summary of staff, orders, Microsoft 365 best practices,
licences, subscriptions and compliance, with PDF download and a report designer.</em></p>

### Automation, AI and administration

| | |
|---|---|
| <img src="docs/images/readme/scheduled-tasks.png" alt="Scheduled tasks" /> | <img src="docs/images/readme/message-templates.png" alt="Message templates" /> |
| **Scheduled tasks:** background jobs with cron schedules, run history, and a calendar view to spot gaps. | **Message templates:** reusable HTML and plain-text templates with variables, used by notifications and automations. |

- **Automations:** scheduled and event-driven workflows, webhook monitoring with retries, and a variable
  system covering tickets, companies, and staff.
- **AI:** ticket summaries, tags, and resolution steps from [Ollama](https://ollama.com) or an OpenAI-compatible provider,
  with a fallback provider and a choice of fast, standard or reasoning model for each function. New tickets get triage
  suggestions for category, priority, duplicates and technician. Also a RAG index over tickets and the knowledge base, AI quality evaluation, and an
  [MCP server](docs/wiki/integrations/MCP%20Integration.md) for ChatGPT and other MCP clients. The AI ticket
  troubleshooter works in stages: it finds related articles, suggests steps, then analyses the device's stored event
  logs and log files, and posts its progress as internal notes.
- **Ask the Agent:** technicians can ask it to add a note, change a status, assign a ticket or log time. Nothing changes
  until they [confirm each action](docs/wiki/tickets/Agent%20Ticket%20Actions%20and%20Troubleshooter%20Scripts.md).
- **AI that learns from feedback:** technicians rate summaries, steps and suggestions, and admins can review and undo what
  was learned.
- **Sophia:** the AI support assistant, chat bot and ticket troubleshooter share the name **Sophia**. Set
  `AI_AGENT_NAME` in `.env` to choose another name (blank values use Sophia), then restart the application. Existing
  portal chat history and AI-authored ticket notes show the configured name when they load.
- **Administration:** companies, users, roles, sessions, impersonation, approvals, API keys, modules, feature packs,
  tags, tray app configuration, system updates, a change log, and an audit trail. Also:
  - **LLM usage:** requests and tokens for each MyPortal function and model.
  - **.env checker:** super admins can check the server's settings and format a `.env` file in the browser.
  - **Tray deployment URLs:** per-company download links that build Windows EXE and MSI installers. Tray apps
    update themselves from MyPortal.

| | |
|---|---|
| <img src="docs/images/readme/llm-usage.png" alt="LLM usage" /> | <img src="docs/images/readme/audit-trail.png" alt="Audit trail" /> |
| **LLM usage:** daily token totals, failed requests, and each function's share of tokens. | **Audit trail:** every change, with who made it and from where. |

### On a phone

<p align="center"><img src="docs/images/readme/mobile.png" alt="Projects, SMS and vulnerabilities on a phone" width="800" /></p>
<p align="center"><em>The same portal on a phone: projects, a customer text conversation, and vulnerable software.</em></p>

## Integrations

| Area | Integrations |
|---|---|
| RMM and PSA | MyPortal RMM agent, Tactical RMM, Syncro (ticket and company import), Hudu, Huntress |
| Scripts, patching and remote control | Gitea (script library), Chocolatey, winget, apt, dnf, Homebrew, RustDesk, MeshCentral |
| Accounting and time | Xero (OAuth2), Solidtime |
| Email | IMAP mailboxes and filters, SMTP and SMTP relay, SMTP2Go (delivery tracking), Microsoft 365 mail |
| Monitoring and security | Uptime Kuma, Windows Defender (via the tray agent), DMARC reports, Shodan, Fail2ban, NVD and CISA KEV |
| Calendars and booking | Microsoft 365, Google Calendar, Cal.com |
| Phones and SMS | Unifi Talk, SMS Gate (Android), other SMS gateways |
| Warranty and age | Dell, HP and Lenovo warranty lookup, processor launch dates |
| Messaging and notifications | ntfy, Matrix chat, Trello |
| AI | Ollama, OpenAI-compatible providers, ChatGPT and MCP clients |
| Other | Password Pusher, generic webhooks, and an HTTP integration for external tools |

Modules are enabled and configured under **Administration → Modules**.

## Architecture

```mermaid
flowchart LR
    users["Customers and technicians"] -->|HTTPS| nginx
    subgraph server["Your server"]
        nginx --> app["MyPortal<br/>FastAPI + scheduler"]
        app --> db[("MariaDB")]
        app --> redis[("Redis<br/>optional")]
        app --> gitea["Gitea<br/>script library"]
    end
    subgraph devices["Managed devices"]
        tray["Tray app"] -->|installs| rmm["RMM agent"]
    end
    tray --> nginx
    rmm --> nginx
    app --> ext["Microsoft 365, Xero, AI provider<br/>and other integrations"]
```

| Layer | Technology |
|---|---|
| Web and API | Python 3.11+, FastAPI, Uvicorn, Jinja2 templates; OpenAPI docs at `/docs` |
| Data | MariaDB 10.10+ through async drivers, with file-driven SQL migrations in [`migrations/`](migrations). Optional separate databases hold RMM event logs and machine stats |
| Background work | APScheduler with cron expressions; optional Redis for multi-worker coordination |
| Documents | WeasyPrint (PDF), python-docx |
| Script library | Gitea, run locally by the installers and served at `/gitea` |
| Tray agent | Go service and UI for Windows, macOS and Linux, plus an Electron chat shell ([`tray/`](tray)) |
| RMM agent | Go service for Windows, macOS and Linux ([`rmm/`](rmm)) |

```
app/
├── api/routes/     REST API endpoints
├── features/       Hot-reloadable feature packs (tickets, rmm, shop, m365_admin, compliance, …)
├── services/       Business logic and integration clients
├── repositories/   Database access
├── templates/      Jinja2 views
└── static/         CSS, JavaScript and images
plugins/            Optional plugins (examples: hello_world, custom_dashboard_widget)
rmm/                MyPortal RMM agent
tray/               Cross-platform tray application
deploy/, docker/    nginx, systemd, fail2ban and container deployment assets
```

## Installation

### Production (Ubuntu 24.04 / Debian 12)

The installer sets up nginx on port 80, MariaDB, local Redis, a local Gitea for the RMM script library, and immutable
blue/green releases. It works on bare metal, a VM, or an LXC container.

```bash
sudo git clone https://github.com/bradhawkins85/MyPortal /opt/myportal/control
sudo /opt/myportal/control/scripts/install_production.sh

# Later updates: use Administration → System Updates in the portal, or
sudo myportal-upgrade
```

See [Setup and Installation](docs/wiki/getting-started/Setup%20and%20Installation.md) and
[Zero Downtime Upgrades](docs/wiki/getting-started/Zero%20Downtime%20Upgrades.md).

### Docker

One script installs Docker if it's missing, then deploys MyPortal from GitHub releases (and later upgrades it). You
don't need to clone the repository.

```bash
curl -fsSLO https://github.com/bradhawkins85/MyPortal/releases/latest/download/myportal-docker.sh
sudo bash myportal-docker.sh install
```

See [Running MyPortal with Docker](docs/wiki/getting-started/Docker.md).

### Development server

```bash
sudo scripts/install_development.sh   # editable install, isolated database, optional service on port 8000
```

## Development

Manual setup needs Python 3.11+ and MariaDB 10.10 or newer.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env            # set DB_*, SESSION_SECRET, TOTP_ENCRYPTION_KEY, …
python manage.py migrate --target-release development
python -m uvicorn app.main:app --reload
```

- Portal UI: <http://localhost:8000>. The first visit opens registration for the super admin.
- API docs: <http://localhost:8000/docs>
- Tests: `pytest`
- Redis is optional locally and recommended for production. See [Redis](docs/wiki/getting-started/Redis.md).
- RMM event logs and machine stats need their own databases. Set `EVENT_LOG_DB_*` and `STATS_DB_*` in `.env`.

A **Demo Company** with sample staff, assets, licences, subscriptions, compliance checks, and issues is seeded
automatically. It's useful for exploring the UI, and it's what the screenshots above are based on.

## Documentation

| Topic | Where to start |
|---|---|
| Getting started | [Overview](docs/wiki/getting-started/Overview.md) · [Configuration](docs/wiki/getting-started/Configuration.md) · [Tray App](docs/wiki/getting-started/Tray%20App.md) · [Tray Build Server](docs/wiki/getting-started/Tray%20Build%20Server.md) · [Onboarding Wizard](docs/wiki/getting-started/Onboarding%20Wizard.md) |
| RMM | [Scripts](docs/wiki/administration/RMM%20Scripts.md) · [Checks](docs/wiki/administration/RMM%20Checks.md) · [Disk Space Forecasts](docs/wiki/administration/Disk%20Space%20Forecasts.md) · [Backup Monitoring](docs/wiki/administration/Backup%20Monitoring.md) · [Recovery Keys](docs/wiki/administration/Recovery%20Keys.md) · [Admin Passwords](docs/wiki/administration/Admin%20Passwords.md) · [Event Logs](docs/wiki/administration/RMM%20Event%20Logs.md) · [Inventory](docs/wiki/administration/RMM%20Inventory.md) · [Patch Management](docs/wiki/administration/RMM%20Patch%20Management.md) · [Findings](docs/wiki/administration/RMM%20Findings.md) · [Live Tools](docs/wiki/administration/RMM%20Live%20Tools.md) · [Vulnerabilities](docs/wiki/administration/RMM%20Vulnerabilities.md) · [Software Deployment](docs/wiki/administration/RMM%20Software%20Deployment.md) · [Maintenance Windows](docs/wiki/administration/RMM%20Maintenance%20Windows.md) · [Availability](docs/wiki/administration/RMM%20Availability%20Reports.md) · [Wallboard](docs/wiki/administration/RMM%20Wallboard.md) · [Remote Control](docs/wiki/administration/Remote%20Control.md) |
| Administration | [Dashboard](docs/wiki/administration/Dashboard.md) · [Reporting](docs/wiki/administration/Reporting%20Catalogue.md) · [Backups](docs/wiki/administration/Backups.md) · [Business Hours](docs/wiki/administration/Business%20Hours.md) · [Message Templates](docs/wiki/administration/Message%20Templates.md) · [Network Map](docs/wiki/administration/Network%20Map.md) · [Company Memberships](docs/wiki/administration/Company%20Memberships.md) · [API Keys](docs/wiki/administration/API%20Keys.md) · [Client Onboarding](docs/wiki/administration/Client%20Onboarding.md) · [Staff Workflows](docs/wiki/administration/Staff%20Workflows.md) · [Tags](docs/wiki/administration/Tags.md) · [LLM Usage](docs/wiki/administration/LLM%20Usage.md) · [Legal Policies](docs/wiki/administration/Legal%20Policies.md) |
| Tickets | [IMAP Setup](docs/wiki/tickets/IMAP%20Setup.md) · [Email Reply Handling](docs/wiki/tickets/Email%20Reply%20Handling.md) · [Split and Merge](docs/wiki/tickets/Ticket%20Split%20and%20Merge.md) · [On Call](docs/wiki/tickets/On%20Call.md) · [Projects](docs/wiki/tickets/Projects.md) · [Changes](docs/wiki/tickets/Change%20Management.md) · [Surveys](docs/wiki/tickets/Customer%20Satisfaction%20Surveys.md) · [Booking](docs/wiki/administration/MyPortal%20Booking.md) · [Tickets API](docs/wiki/tickets/Tickets%20API.md) · [Custom Forms API](docs/wiki/api-reference/Custom%20Forms%20API.md) |
| Compliance | [SMB1001](docs/wiki/compliance/SMB1001.md) · [Email domain security](docs/wiki/compliance/Email%20Domain%20Security.md) · [Access reviews](docs/wiki/compliance/Access%20Reviews.md) · [Microsoft 365 sign-in alerts](docs/wiki/m365/Sign-in%20Alerts.md) · [Microsoft 365 apps](docs/wiki/m365/Apps.md) · [Essential 8](docs/wiki/compliance/Essential%208%20Requirements.md) · [Security Overview](docs/wiki/compliance/Security%20Overview.md) |
| Integrations | [SMS Gate](docs/wiki/integrations/SMS%20Gate.md) · [Shodan](docs/wiki/integrations/Shodan.md) · [UniFi gateway blocking](docs/wiki/integrations/UniFi%20Gateway%20Blocking.md) · [Google Calendar](docs/wiki/integrations/Google%20Calendar.md) · [Xero](docs/wiki/integrations/Xero%20Integration.md) · [Uptime Kuma](docs/wiki/integrations/Uptime%20Kuma.md) · [MCP](docs/wiki/integrations/MCP%20Integration.md) · [Microsoft 365 app setup](docs/wiki/m365/PKCE%20App%20Setup.md) · [Warranty Lookup](docs/wiki/integrations/Warranty%20Lookup.md) |
| Developers | [Feature Packs](docs/wiki/developer/Feature%20Packs.md) · [Plugins](docs/wiki/developer/Plugins.md) · [UI Layout Standards](docs/wiki/developer/UI%20Layout%20Standards.md) · [Design Guidelines](docs/wiki/developer/Design%20Guidelines.md) |
| Security | [Passkeys](docs/passkeys.md) · [Fail2ban](docs/wiki/getting-started/Fail2ban%20Setup.md) |

## License

MyPortal is licensed under the [GNU Affero General Public License v3.0](LICENSE).

See [LICENSE](LICENSE) for the full terms.
