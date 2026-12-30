# Access reviews

## Why

People leave, change jobs or finish a project, and their access stays. The person who knows who should still have it
is at the customer, not at the service desk. An access review asks that person, on a schedule, and keeps the answer
as evidence for SMB1001, insurance forms and audits.

## What it does

1. Each company chooses a **reviewer** (one of its staff), how often to ask (3, 6 or 12 months) and the next date.
   It is off until someone turns it on, because it emails a customer. A review can also be started at any time.
2. MyPortal takes a snapshot: active Microsoft 365 accounts (with administrator roles, guests and last sign-in), the
   members of each group, and who can open each shared mailbox. Without Microsoft 365 it lists the company's staff.
3. The reviewer gets an email with a link. Opening it emails a 6-digit code to the same address. They go through one
   short list at a time, tick anyone who should lose access, and finish.
4. If anyone was ticked, or a comment was left, one ticket lists what to remove. MyPortal never removes access itself.
   Technicians mark each removal as done on the review.
5. The finished review can be downloaded as a PDF.

## Approaches considered

- **Emailed link and code (chosen).** Reviewers are often owners or managers with no portal login. The quote page
  already works this way.
- Portal login only: simpler, but most reviewers would need an account first.
- Microsoft Entra access reviews: needs Entra ID Governance licences in every tenant, and leaves out companies
  without Microsoft 365.
- Removing access automatically: a wrong tick would lock someone out, and mail-enabled groups, synced groups and
  mailboxes each need a different tool. A ticket keeps a person in between.

## Rules

- The page shows names, so the link alone shows nothing but the company's name. It needs a code, sent only to the
  reviewer. Five tries per code, five codes an hour. The session lasts 8 hours and only opens that review.
- A reviewer who has left the company, or been disabled, can't open the review.
- One review per company at a time. If the next one is due and the last was never finished, that one is closed as
  "Not finished" and stays in the list.
- 14 days to answer. A reminder is sent after 7 days and on the last day, when super admins are told too. The link keeps
  working after that.
- Every list must be checked before finishing. "Keep everyone" is still a deliberate press on each list.
- If accounts or groups can't be read, the review isn't sent with a gap in it. It is tried three times, then marked as failed and
  super admins are told. Shared mailbox access comes from the regular mailbox sync. If that has never fully worked,
  mailboxes are left out and the reviewer, the page and the PDF all say so.
- Dynamic groups are left out: a rule decides who is in them. Blocked accounts are left out: they can't sign in.
- Ticket, email and snapshot work is retried by the background job and safe to repeat.
- Erasing a person removes their name and address from past reviews.

## Pieces

- `app/features/access_reviews/`: portal pages and API (`/access-reviews`, `/api/access-reviews`), and the reviewer's pages
  (`/access-reviews/link/{token}`).
- `app/services/access_reviews.py`: schedule, emails, codes, finishing. `app/services/access_review_sources.py`: the snapshot.
- `app/repositories/access_reviews.py`, migration 695.
- Permission `menu.access_reviews` (Compliance).
