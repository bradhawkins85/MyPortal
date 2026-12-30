# Microsoft 365 sign-in alerts

**Office 365 → Sign-in alerts** (`/m365/sign-in-alerts`) shows signs that
someone may have taken over a Microsoft 365 account in the selected company.
Each new sign opens a ticket.

It starts by itself for every company connected to Microsoft 365.

## What raises an alert

| Alert | When | Microsoft licence |
| --- | --- | --- |
| New country | Someone signs in from a country they haven't used before, unless it is an expected country | Entra ID P1 |
| Many wrong passwords | Someone signs in after 10 or more wrong passwords from the same address within an hour | Entra ID P1 |
| Risk reported by Microsoft | Microsoft rates an account as medium or high risk, or it is confirmed as compromised | Entra ID P2 |
| New administrator | A person or group is given an administrator role, now or for them to activate later. Activating a role they already have isn't reported | None |
| MFA removed | Someone's last MFA method is deleted, or per-user MFA is turned off | None |
| Email forwarded outside | An inbox rule, or the mailbox itself, forwards to an address outside the company | None |

Business Premium includes Entra ID P1. **What is checked**, at the bottom of the
page, says which logs could be read, and what is missing where they couldn't.

Forwarding counts as outside when the address isn't on one of the tenant's own
domains or the company's **Email domains**.

## The first check

The first check looks back 7 days to learn which countries people sign in from,
so it doesn't report countries. Anything else it finds, such as forwarding that
was already there, is listed for you to review. You get one notification and no
tickets. To review them, follow the link in the email, or choose **Open** next to
the notification in MyPortal. If you have another company selected, you are asked
to switch first.

After that, sign-ins and administrator changes are checked every 15 minutes,
Microsoft's risk ratings every hour, and forwarding every 6 hours. Microsoft can
take a while to log a sign-in, so an alert can arrive later than that.

## When you get an alert

1. Ask the person if it was them. Use a phone number you already have, not
   email, because someone else may be reading the mailbox.
2. If it wasn't them, block sign-in, reset the password and sign them out
   everywhere.
3. Remove sign-in methods, inbox rules and forwarding they don't recognise.
4. Check what was sent from the mailbox.
5. Choose **Mark reviewed**.

MyPortal never blocks an account by itself.

There is one open ticket per person. Further alerts are added to it as internal
notes. If one check finds alerts for more than five people, they share a ticket.

## Settings

**Alert settings** has three choices for each company:

- **Watch for account takeovers** turns all of this on or off.
- **Open a ticket for new alerts.** When off, super admins get the notification
  *Microsoft 365: sign-in alert* instead. They also get it if a ticket can't be
  opened.
- **Expected countries** never count as a new country. Choose where people work
  or often travel.

Seeing the page and changing it are controlled by the role permission
**Sign-in alerts**, under Office 365.

## What is kept

Sign-ins themselves aren't stored. MyPortal keeps alerts for 90 days (or
until forwarding has been gone that long), and the countries each person has
used for 180 days. Anonymising a person deletes both.

## What it doesn't catch

- Someone signing in from a country that person already uses. Microsoft's risk
  ratings can still catch this.
- Forwarding through a mail contact or an Exchange transport rule.
- Apps that someone has allowed to read their mailbox.

## API

| Request | Purpose |
| --- | --- |
| `GET /api/m365/sign-in-alerts` | Alerts to review, and which logs could be read. Add `?reviewed=true` for reviewed ones |
| `PUT /api/m365/sign-in-alerts/{id}` | Mark an alert reviewed, or not |
| `POST /api/m365/sign-in-alerts/check` | Start a check |
| `GET`, `PUT /api/m365/sign-in-alerts/settings` | Alert settings |

Turn the feature off for the whole portal with
`DISABLED_FEATURE_PACKS=m365_sign_in_alerts`.
