# Unifi Talk Contact Sync

The Unifi Talk module can keep your phone system's contact directory in step
with MyPortal staff, so callers show by name and staff can be dialled from the
Talk directory. MyPortal is the source of truth: every **enabled** staff member
with a mobile or landline number, across all companies, becomes one Talk
contact.

Ubiquiti publishes no API for Unifi Talk. MyPortal signs in to the UniFi
console and makes the same requests as the Talk web interface, so a Talk or
UniFi OS update could change them.

## What is sent

| Talk field | MyPortal staff field |
| --- | --- |
| First name, last name | First name, last name |
| Email | Email |
| Organization | Company name |
| Title | Job title |
| Numbers | Mobile (labelled *mobile*) and landline (labelled *work*), in `+61…` form |

Staff with no phone number are not sent. Talk contact lists are not used.

## What changes in Talk

- **Create**: a staff member without a Talk contact gets one.
- **Link**: if Talk already has a contact with the same phone number (or
  email), MyPortal links to it and updates it instead of adding a duplicate.
- **Update**: a linked contact is updated when the staff member's details
  change.
- **Delete**: a linked contact is deleted when its staff member is disabled,
  deleted or loses their phone numbers.

Contacts that MyPortal has not linked to a staff member are never changed or
deleted, so contacts added directly in Talk are left alone.

## Setup

1. Create a **local** UniFi OS account on the console. Ubiquiti cloud/SSO
   accounts cannot sign in this way.
2. Add the console sign-in to `.env`:

   ```
   UNIFI_TALK_CONSOLE_URL=https://192.168.1.1
   UNIFI_TALK_CONSOLE_USERNAME=
   UNIFI_TALK_CONSOLE_PASSWORD=
   UNIFI_TALK_CONSOLE_VERIFY_SSL=false
   ```

   Use the `https://` address: the console redirects `http://` sign-ins.
   Certificate checks are off by default because consoles use a self-signed
   certificate.
3. Turn on **Unifi Talk** in **Admin → Modules**.
4. From the module's **Actions** menu, choose **Preview contact sync**. It
   lists what a sync would create, link, update and delete, and changes
   nothing.
5. When the preview looks right, choose **Sync contacts now**, or turn on
   automatic sync with `UNIFI_TALK_CONTACT_SYNC_ENABLED=true`.

## Automatic sync

With `UNIFI_TALK_CONTACT_SYNC_ENABLED=true`, a sync runs in the background
whenever staff are created, edited, enabled or disabled, or deleted. Add a
**Sync Unifi Talk contacts** scheduled task (for example every 15 minutes) to
also catch anything those triggers miss. Only one
sync runs at a time; changes made during a run are picked up by a follow-up
run.

Each run reads Talk's contacts once and only sends the contacts that changed,
so unchanged staff cost nothing. Results, including any contact that failed,
are written to the application log. A failed update is also kept against
that staff member's link until a later run succeeds.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/integration-modules/unifi-talk/contacts` | Read Talk's contact endpoints as returned by the console. |
| GET | `/api/integration-modules/unifi-talk/contacts/sync-preview` | What a sync would do; changes nothing. |
| POST | `/api/integration-modules/unifi-talk/contacts/sync` | Start a sync in the background (returns 202). |

All three are for super admins and need the Unifi Talk module enabled.
