# Email domain security: more checks, alerts and lookalike domains

Approved in conversation on 2026-12-28 ("do it all"). Extends
[Email domain security](2026-12-28-email-domain-security-design.md).

## Intent

Tell someone when a customer's email protection gets worse, judge the existing
checks more usefully, and cover the standards the page left out.

## Behaviour

**Alerts.** Each check is compared with its last known result.

- A check that drops to *Fail* opens one ticket per domain. While that ticket
  is open, later failures are added to it as internal notes.
- Any other drop, such as *Pass* to *Needs attention*, sends super admins a
  notification. So does a fail when tickets are off for the company.
- *Couldn't check* is never a drop, and the first result for a domain or a new
  check never alerts.
- **Alert settings** on the page turns tickets or lookalike watching off for the
  selected company.

**Existing checks.**

- SPF ending `~all` still passes, with a note that the Australian ISM asks for `-all`.
- DMARC `quarantine` still passes and suggests `reject` as an optional next step.
- A DMARC record that leaves subdomains open (`sp=none` or `np=none`) needs attention.
- A domain that neither sends nor receives email gets the full set of lockdown
  records together: null MX, SPF `-all`, DMARC `reject` and an empty DKIM key.

**New checks.**

| Check | Pass | Needs attention | Fail | Not set up |
|---|---|---|---|---|
| DNSSEC | Signed and verified | Half set up | Signatures are broken | Not signed |
| DANE | Usable, signed records on every mail server | Unsigned, unusable, or only on some servers | – | No records, or the domain itself isn't signed |
| Domain renewal | Registered, over 30 days left | 30 days or less | 7 days or less, expired or on hold | – |
| BIMI | Valid record and an enforced DMARC policy | Invalid, or DMARC too weak | – | No record |

*Not set up* never affects a domain's overall result, and neither does a failed
lookup for these four: they are advice on top of the core six.

**Lookalike domains.** On by default, at the user's request after first shipping
off. A weekly scan tries common misspellings and other endings, and lists the
ones someone has registered, with those that can receive email first. A new one
sends a notification, except on the first scan. **Ignore** hides one that is
known.

## Approaches

1. **Extend the feature pack (chosen).** One place to look, the same daily job,
   the same permission.
2. Raise tickets through the automation engine. Rejected: every customer would
   need a rule before anything happened.
3. Alert on every DNS change. Rejected: routine changes would bury real problems.

## Builder's calls

- The last known statuses are kept in the stored result with a rules version.
  When a rule changes, the version goes up, so an upgrade never looks like a drop.
- DNSSEC trusts the validating public resolvers already used. A lookup that
  only works with validation off means the signatures are broken.
- DANE certificates aren't compared with the mail server's: that needs outbound
  port 25, which most hosts block.
- Renewal uses the registry lookup (RDAP) that website monitoring uses. Some
  registries, including `.au`, don't publish expiry dates.
- Lookalikes skip names under four letters except for other endings, and
  don't cover non-Latin letters.

Not included: checking the BIMI logo or certificate, DKIM2 (still a draft) and
ARC (nothing is published in DNS).
