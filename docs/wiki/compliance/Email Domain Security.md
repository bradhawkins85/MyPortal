# Email domain security

**Security & Compliance → Email domain security** shows whether each of the
selected company's email domains is protected against faked and intercepted
email, and exactly what to publish where it isn't.

The domains are the ones in the company's **Email domains** setting.

## What is checked

| Check | Pass | Needs attention | Fail |
| --- | --- | --- | --- |
| MX | Mail servers are found, or the domain says it doesn't receive email | Some servers can't be found, or none are published | No server can be found |
| SPF | One valid record that ends in `-all` or `~all` | | Missing, duplicated, invalid, too permissive, or over 10 DNS lookups |
| DKIM | A usable key is published | No key was found, or signing is off in Microsoft 365 | Microsoft 365 is connected but its keys aren't published, or the only keys can't be used |
| DMARC | The policy is quarantine or reject | Monitoring only (`p=none`), only part of the email is covered, or subdomains are left open (`sp=none` or `np=none`) | Missing, duplicated or invalid |
| MTA-STS | The record and policy file are valid, enforced, and cover every mail server | Testing mode | Missing, invalid, turned off, or a mail server isn't covered |
| TLS-RPT | One valid record | | Missing, duplicated or invalid |

SPF passes with `~all`, but the Australian Government's Information Security
Manual asks for `-all`. DMARC passes with quarantine, and reject is offered as
an optional next step.

Four more checks are advice on top:

| Check | Pass | Needs attention | Fail | Not set up |
| --- | --- | --- | --- | --- |
| DNSSEC | DNS answers are signed and verified | Only half set up | The signatures are broken, so many providers can't find the domain | Not signed |
| DANE | Every mail server has a usable, signed record | Some servers have no record, or one that can't be used | | No records, or the domain has no DNSSEC yet |
| Domain renewal | Registered for more than 30 days | 30 days or less | 7 days or less, ended, or suspended by the registry | |
| BIMI | The logo is published and DMARC is enforced | The record isn't valid, or DMARC is too weak | | No logo |

**Not set up** is a suggestion and never lowers a domain's overall result.

- **DANE** does the same job as MTA-STS. MyPortal checks that the records are
  published and signed, not that they match the servers' certificates.
- **Domain renewal** can't show a date when the registry doesn't publish one,
  as with `.au` domains. It still fails if the registry suspends the domain.
- **BIMI** is about branding, not security.

**Couldn't check** means a lookup didn't finish. It is not a fail.

**DKIM: Not found** means no key was found under the names MyPortal tried. DNS
can't list a domain's DKIM keys, so one may still exist. MyPortal tries the
names from Microsoft 365, the names seen in DMARC reports, and common ones.

## Publishing the records

Open a domain. Each record says whether to add, change or remove it, with a
button to copy the name and value.

- **DMARC** starts with monitoring only, so no email is blocked. Move to
  quarantine, then reject, once DMARC reports show that your own email passes.
- **MTA-STS** also needs a file at `https://mta-sts.<domain>/.well-known/mta-sts.txt`,
  on a web server with a trusted certificate. MyPortal gives you the file but
  doesn't host it. Start in testing mode, then change to enforce.
- **DMARC and TLS reports** go to the company's DMARC reports mailbox. If that
  mailbox is on another domain, an extra record appears that must be published
  in *that* domain's DNS.

MyPortal never changes DNS.

## Domains that aren't used for email

Unused domains are easy to fake. When a domain has no mail servers and no SPF
senders, its page lists every record that locks it down: an empty MX, SPF
`-all`, DMARC `reject` and an empty DKIM key. Publish them only if nothing
sends or receives email with the domain.

## Alerts

Each check is compared with its last known result.

- **A check starts failing:** MyPortal opens a high-priority ticket for the
  company. While that ticket is open, later failures on the same domain are
  added to it as internal notes.
- **A check gets worse but doesn't fail:** super admins get a notification.
  They choose how under **Notifications → Configure**.

A lookup that couldn't finish, and the first result for a new domain, never
alert. To get notifications instead of tickets for a company, choose
**Actions → Alert settings**.

## Lookalike domains

Criminals register near copies of a domain, such as `m0rning.com`, to send fake
invoices. MyPortal looks weekly for registered domains that could be mistaken
for the company's, and **Actions → Lookalike domains** lists them. To stop this
for a company, turn off **Watch for lookalike domains** in **Alert settings**.

- **Can receive email** marks the ones to look at first. Super admins get a
  notification when a new one appears after the first scan.
- Many have honest owners. Choose **Ignore** for those you own or trust.
- Names under four letters are only tried with other endings, such as `.net`.
  Lookalikes that use non-Latin letters aren't covered.

## When checks run

Every domain is checked once a day. New domains are checked within about an
hour. **Check now** and **Check all now** need write access.

## Permission and API

Give a role **Email domain security**: read access shows results, and write
access also runs checks, changes alert settings and ignores lookalikes. Super administrators always have access.

| Request | Purpose |
| --- | --- |
| `GET /api/email-security` | All domains with their latest results |
| `GET /api/email-security/{domain}` | One domain |
| `POST /api/email-security/{domain}/check` | Check one domain now |
| `GET`, `PUT /api/email-security/settings` | Alert settings |
| `GET /api/email-security/lookalikes` | Lookalike domains |
| `PUT /api/email-security/lookalikes/{id}` | Ignore a lookalike, or stop ignoring it |

Lookups go to Google Public DNS over HTTPS, then to Cloudflare if Google can't
answer, so the server needs outbound HTTPS to `dns.google` or
`cloudflare-dns.com`. It also needs HTTPS to the `mta-sts` address of each
domain, and to `rdap.org` and the domain registries for renewal dates. Turn the feature off with `DISABLED_FEATURE_PACKS=email_security`.
