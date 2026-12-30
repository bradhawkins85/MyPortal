# Access reviews

Every few months, someone at the customer confirms who should still have access to their accounts, groups and shared
mailboxes. You get a ticket with what to remove, and a PDF to keep as evidence for SMB1001, insurance forms and audits.

Open **Access reviews** under **Security & Compliance**.

## Set it up

1. Choose the company, then **Access reviews → Set up access reviews**.
2. Choose the **Reviewer**: a staff member who knows who works there, such as the owner or office manager. They need an
   email address in **Staff**, but no portal login.
3. Tick **Start reviews automatically**, then choose the date of the next review and how often to repeat it.
4. Choose whether to include groups and shared mailboxes.

Nothing is sent until you turn this on or press **Start a review**. Emails need `PUBLIC_BASE_URL` (or `PORTAL_URL`) and
a working email connection.

## What is reviewed

| List | Who is on it |
| --- | --- |
| Accounts | Everyone who can sign in to Microsoft 365, with administrator roles, guests and last sign-in |
| Each group | Its members. Groups whose members are chosen by a rule are left out |
| Each shared mailbox | Who can open it, from the regular mailbox sync |

Accounts that are blocked from signing in are left out. If Microsoft 365 isn't connected, the review lists the company's
current staff instead.

The lists are a copy from when the review started. If accounts or groups can't be read, MyPortal tries three times and
then marks the review **Couldn't start**, so the customer never gets a review with a gap in it. If mailbox access has
never been read in full, mailboxes are left out, and the review and its PDF say so.

## What the reviewer sees

1. An email with a link. The link alone shows only the company's name.
2. A 6-digit code, sent to the same address, opens the review for 8 hours.
3. One list at a time. They tick anyone who should lose access, and everyone else stays. Answers are saved as they go.
4. **Finish review**, with an optional comment.

They have 14 days. MyPortal sends a reminder after 7 days and on the last day, when super admins are told too. The link
keeps working after that. A reviewer who has left the company can't open it.

**To hand a review to someone else,** change the reviewer in **Settings**, then use **Email the link again** on the
review. The old link stops working, answers so far are kept, and the new reviewer gets the full 14 days.

## After the review

- If anyone was ticked, or a comment was left, one ticket lists what to do.
- MyPortal doesn't remove access itself. Remove it, then press **Mark as done** on the review.
- **Download PDF** gives the reviewer, dates, every list, each answer and what has been removed.

If the next review is due and the last one was never finished, the old one is closed as **Not finished** and stays in
the list.

## Permissions

**Access reviews** (Compliance) controls this. Read access views reviews and PDFs. Write access also starts and cancels
reviews, changes the settings and marks removals as done.

## API

| Request | What it does |
| --- | --- |
| `GET /api/access-reviews` | List reviews |
| `POST /api/access-reviews` | Start a review and email the reviewer |
| `GET /api/access-reviews/{id}` | One review with everyone on its lists |
| `POST /api/access-reviews/{id}/send` | Email the link again |
| `POST /api/access-reviews/{id}/cancel` | Cancel a review |
| `PUT /api/access-reviews/{id}/people/{person_id}` | Mark a removal as done, or not done |
| `GET`, `PUT /api/access-reviews/settings` | Read or change the settings |

## Privacy

Reviews hold names, account addresses, job titles and last sign-in dates. Erasing a person replaces their name in past
reviews and removes the rest.
