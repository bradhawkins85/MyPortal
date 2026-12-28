# Email domain security

Approved in conversation on 2026-12-28, then narrowed to one customer at a time.

## Intent

See, for each of a customer's configured email domains, whether the DNS
protections against spoofing and interception are in place, and hand whoever
manages the DNS exactly what to publish.

## Behaviour

- **Security & Compliance → Email domain security** (`/email-security`), scoped
  to the selected company like DMARC reports. Domains come from the company's
  existing email domains.
- One item per domain with a chip each for MX, SPF, DKIM, DMARC, MTA-STS and
  TLS-RPT: *Pass*, *Needs attention*, *Fail* or *Couldn't check*.
- Opening a domain shows what is published, what is wrong in plain English,
  the DNS records to publish with copy buttons, and the MTA-STS policy file to
  copy or download.
- Checks run daily and on **Check now**.
- Role permission `menu.email_security`: read views, write runs checks.

| Check | Pass | Needs attention | Fail |
|---|---|---|---|
| MX | Mail servers found, or a null MX | Some hosts don't resolve, or no MX | No host resolves |
| SPF | One valid record ending `-all` or `~all` | – | Missing, duplicated, invalid, too permissive, over 10 lookups |
| DKIM | A valid key found | None found (shown as *Not found*), or signing off in Microsoft 365 | Microsoft 365 is connected and no key is published, or only revoked keys |
| DMARC | `p=quarantine` or `p=reject` | `p=none`, or only part of the mail | Missing, duplicated or invalid |
| MTA-STS | Valid record and file, `enforce`, covering every MX | `testing` | Missing, invalid, or an MX not covered |
| TLS-RPT | One valid record | – | Missing, duplicated or invalid |

DKIM key names cannot be listed from DNS. They come from Microsoft 365 when
connected, DMARC reports, then common names. With none found the chip says
*Not found*, not *Fail*.

Suggested records keep existing SPF senders, use the customer's DMARC mailbox,
and start new DMARC and MTA-STS set-ups in monitoring or testing mode.

Not included: a list across all customers, changing DNS, hosting the MTA-STS
file, BIMI, DNSSEC and DANE. (BIMI, DNSSEC and DANE were added later: see
[More checks, alerts and lookalike domains](2026-12-28-email-security-monitoring-design.md).)

## Approaches

1. **Own feature pack, stored results, daily job (chosen).** The page opens
   instantly, and one slow DNS server cannot hold it up.
2. A tab on DMARC reports. Rejected: that page is about received reports and a
   date range, and has its own permission.
3. Look everything up as the page opens. Rejected: dozens of lookups a domain.

## Builder's calls

- Lookups use DNS over HTTPS (Google), as the Microsoft 365 SPF and DMARC
  checks already do, so internal split DNS never gives a false answer.
- The policy file is fetched from a verified public address only, over a
  trusted certificate, without following redirects, up to 64 KB (RFC 8461).
- A domain with no incoming mail does not need MTA-STS or TLS-RPT.
- The suggested MTA-STS `id` is derived from the policy, so it changes only
  when the policy does.
