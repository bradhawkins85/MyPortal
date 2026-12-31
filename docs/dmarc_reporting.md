# DMARC and SMTP TLS reporting operations

## DNS and mailbox setup

To see the exact DMARC and TLS-RPT records each company's domains need, use
[Email domain security](wiki/compliance/Email%20Domain%20Security.md).

Enable the feature by creating or editing an account on **Microsoft 365 Mail** and
choosing **File DMARC and TLS reports** for what to do with its emails. DMARC mailbox
accounts are global and do not use a selected company. MyPortal reads each aggregate
report's `policy_published/domain` value and matches it against configured
`company_email_domains`, then stores the report under the matching company. Put the
applicable mailbox address directly in each domain's `_dmarc` TXT record, for example
`rua=mailto:dmarc@reports.customer.example` and
`ruf=mailto:dmarc@reports.customer.example`. This allows one DMARC mailbox to safely
ingest reports for multiple companies without tagged addresses or per-company mailbox
imports.

For Microsoft 365, license the shared mailbox where required, enable authenticated
IMAP (or use the Graph-backed account), and restrict access to the ingestion
identity. Microsoft Graph delegated `Mail.ReadWrite` access is required for the
signed-in user's mailbox, and `Mail.ReadWrite.Shared` is also requested so the
same user can import a shared mailbox to which they have been granted access.

Polling is registered through MyPortal's scheduled Microsoft Graph mailbox infrastructure. It
uses the provider UID/message ID, persists every attachment before moving or
marking the message, retries transient failures with backoff, and leaves failed
imports available for reprocessing.

When senders publish forensic (RUF) reports with `Delivery-Result: reject` or
`quarantine`, the `/dmarc` page shows the most recent failures and any sender or
recipient values the provider included. Aggregate (RUA) reports should still be
treated as domain-level summaries because they do not reliably contain full
message addresses.

The `/dmarc` page and its PDF export graph the emails reported for each UTC day.
Aggregate reports give one total for the period they cover, usually a day, so each
report counts towards the day in the middle of its period.

## SMTP TLS reports (TLS-RPT)

TLS reports (RFC 8460) tell you whether other mail providers could make a secure
connection when delivering email **to** your domains, and why it failed when they
could not. They complement MTA-STS and DANE, and are useful without either.

They use the same mailbox as DMARC reports. For each domain, publish a TXT record
named `_smtp._tls`:

```text
_smtp._tls.customer.example.  TXT  "v=TLSRPTv1; rua=mailto:dmarc@reports.customer.example"
```

`GET /api/dmarc/rua` returns the ready-made value in `tls_rpt_record`. Unlike DMARC,
no authorisation record is needed when the mailbox is on another domain.

MyPortal recognises a TLS report by its content, matches each
`policy-domain` against `company_email_domains`, and stores the result under the
matching company. A report the provider sends again replaces the earlier copy. The
`/dmarc` page then shows secure and failed connections by domain and organisation,
and the causes of failure. `GET /api/dmarc/tls-reports/failures` lists each failure
with the sending and receiving addresses.

Only email delivery is supported. Reports sent to an `https:` address are not
accepted.

## Formats, limits, and retention

XML (DMARC) and JSON (TLS) reports are supported, either plain, gzipped, or as flat
members of a zip. Nested archives, traversal paths, malformed XML or JSON, and inputs exceeding
the configured compressed, expanded, attachment, XML-depth, or record-count
limits are quarantined. Keep quarantine long enough to diagnose sender problems.
Processed data is retained for `DMARC_RETENTION_DAYS` (365 by default); operators
must align mailbox and database deletion jobs with their contractual obligations.

DMARC source IPs and the sender/recipient addresses present in RUF reports may
identify organisations or individuals and should be treated
as personal/security data. Limit access with `dmarc.view`, record exports in the
audit log, encrypt backups, and document the lawful purpose and retention period.

## Troubleshooting

1. Confirm each domain's DNS uses one of the configured DMARC mailbox addresses for its `rua` and `ruf` value.
2. Confirm the mailbox import purpose is DMARC and each reported policy domain exists in a company's email domains.
3. Check scheduler health, IMAP authentication, message UID, and retry state.
4. For TLS reports, confirm the record is at `_smtp._tls.<domain>`. Providers usually send one report a day, and only for days on which they sent email to the domain.
5. Inspect quarantine (not application logs) for safe failure reasons.
6. Increase a limit only after checking the archive and expected sender volume.
