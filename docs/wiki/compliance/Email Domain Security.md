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
| DMARC | The policy is quarantine or reject | Monitoring only (`p=none`), or only part of the email is covered | Missing, duplicated or invalid |
| MTA-STS | The record and policy file are valid, enforced, and cover every mail server | Testing mode | Missing, invalid, turned off, or a mail server isn't covered |
| TLS-RPT | One valid record | | Missing, duplicated or invalid |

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

## When checks run

Every domain is checked once a day. New domains are checked within about an
hour. **Check now** and **Check all now** need write access.

## Permission and API

Give a role **Email domain security**: read access shows results, and write
access also runs checks. Super administrators always have access.

| Request | Purpose |
| --- | --- |
| `GET /api/email-security` | All domains with their latest results |
| `GET /api/email-security/{domain}` | One domain |
| `POST /api/email-security/{domain}/check` | Check one domain now |

Lookups go to Google Public DNS over HTTPS, then to Cloudflare if Google can't
answer, so the server needs outbound HTTPS to `dns.google` or
`cloudflare-dns.com`. It also needs HTTPS to the `mta-sts` address of each
domain. Turn the feature off with `DISABLED_FEATURE_PACKS=email_security`.
