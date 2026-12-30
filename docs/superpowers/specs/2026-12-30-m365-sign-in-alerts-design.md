# Microsoft 365 sign-in alerts

## Why

A stolen mailbox is one of the commonest and costliest problems for a small
business. The portal's Microsoft 365 checks look at settings, not at what is
happening to accounts, so a takeover goes unseen until someone complains.

## What it does

Reads each connected tenant's logs and raises one ticket per person when it
sees:

| Alert | Rule | Needs |
| --- | --- | --- |
| Sign-in from a new country | A successful sign-in from a country that person hasn't used, and that isn't on the company's expected list | Entra ID P1 |
| Signed in after many wrong passwords | 10 or more wrong passwords from one address within an hour, then a successful sign-in from it | Entra ID P1 |
| Microsoft reports a risk | Medium or high risk, or confirmed compromised | Entra ID P2 |
| New administrator | A person or group is given a directory role, permanently or for a set time. Activating a role they already hold doesn't count | – |
| MFA removed | Per-user MFA is turned off, or a sign-in method is deleted and nothing but the password is left | – |
| Email forwarded outside | An inbox rule or the mailbox itself forwards to an address outside the company | – |

**Page:** Office 365 > Sign-in alerts. Alerts to review, then reviewed ones, and
which logs can be read. *Mark reviewed*, *Check now* and *Alert settings*
(on/off, open tickets, expected countries) need write access.

## Rules

- **First check of each log is quiet.** It learns the countries each person
  uses from the last 7 days. Anything else it finds, such as forwarding already
  in place, is listed on the page with one notification and no tickets.
- One open ticket per person: more alerts are added to it as internal notes.
  If one check affects more than five people, one ticket covers them all.
- Super admins are notified instead when tickets are off or can't be opened.
- A log that can't be read (no licence, or no permission) is retried daily and
  the page says why. It never hides the results of the others.
- Sign-ins and role changes are read every 15 minutes with a two-hour overlap,
  because Microsoft can log events late. Risk is read hourly, forwarding every
  six hours. The same event never raises two alerts.
- Kept: alerts for 90 days and countries for 180, then deleted. Sign-ins
  themselves aren't stored. Anonymising a person removes both.

## Approaches

1. **Poll Microsoft Graph and evaluate here (chosen).** Uses permissions the
   portal's app already has, so nobody needs to consent again.
2. **Defender or Sentinel alerts.** Better detections, but few small customers
   are licensed for them.
3. **Graph change notifications.** There are none for sign-in logs.

## Left out

Impossible travel (Microsoft's own risk result covers it, and address locations
are often wrong), automatic account blocking, app consent, forwarding through a
mail contact, and transport rules.
