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
| Picture | The company's icon (see below) |

Staff with no phone number are not sent. Talk contact lists are not used.

## What changes in Talk

- **Create**: a staff member without a Talk contact gets one.
- **Link**: if Talk already has a contact with the same phone number (or
  email), MyPortal links to it and updates it instead of adding a duplicate.
- **Update**: a linked contact is updated when the staff member's details
  change.
- **Delete**: a linked contact is deleted when its staff member is disabled,
  deleted or loses their phone numbers, unless it was linked to them as
  ex-staff (see below).
- **Keep as ex-staff**: a contact a technician linked to an ex-staff member
  stays in Talk with **(Ex Staff)** after the surname, and is kept up to date
  from the disabled staff record. It is never re-created: if it is deleted in
  Talk, the link is simply dropped. If the person is enabled again, they stop
  being kept as ex-staff straight away (even with automatic sync off) and the
  marker is removed at the next sync; disabling them later removes the
  contact as usual. If an enabled staff member shares the contact's number
  (for example someone who left one company and now works at another), the
  enabled staff member takes the contact over and it shows their company,
  without the marker.

Contacts that MyPortal has not linked to a staff member are never changed or
deleted, so contacts added directly in Talk are left alone.

## Company icons

When a company has an icon (**Edit company → Branding**), it becomes the
picture on that company's synced contacts. Changing or removing the icon
updates them at the next sync, which starts straight away when automatic sync
is on.

- A company without an uploaded icon can get one from its own website; see
  [Finding icons on company websites](#finding-icons-on-company-websites).
- A picture someone added by hand in Talk is never replaced or removed. To
  switch such a contact to the company icon, remove its picture in Talk.
- Removing a company icon's picture in Talk does not last: the next sync puts
  it back while the company has an icon.
- If Talk refuses a picture, the contact's name and numbers still sync. The
  error is logged and the picture is tried again at the next sync.
- Only staff become Talk contacts, so a call from a company's main number shows
  the icon only if a staff member has that number.

## Finding icons on company websites

When a company has no icon, MyPortal looks for one on the websites of its email
domains (`acme.com`, then `www.acme.com`). A newly onboarded client without
email domains is searched by its site contacts' email domains instead.

- It looks when an onboarded client is approved, a company is created or its
  details are saved, and every night at 04:40 for companies still without one.
  A website with no suitable icon is tried again after 30 days, or sooner if
  the company's email domains change.
- The icon the site offers to phones is preferred over its favicon. Icons under
  48 pixels, wide images, and white icons without a background are not used.
- An uploaded icon is never replaced. If you remove an icon, MyPortal does not
  look for another unless you choose **Find icon from website** under
  **Edit company → Branding**.
- Personal email providers (Gmail, Outlook, Bigpond and so on) and domains that
  redirect to sites such as Facebook are skipped.
- Only the company's own website is asked; no logo service is told who your
  clients are. The MyPortal server needs outbound web access (ports 80 and 443).

## Unmatched Talk contacts

**Talk contacts** in the sidebar (also **Review unmatched Talk contacts** in
the module's **Actions** menu) lists every Talk contact that is not linked to
a MyPortal staff member, such as contacts added directly in Talk before the
sync was turned on. Super admins and helpdesk technicians can use it while
the Unifi Talk module is on.

A contact whose numbers are all already company phone numbers (a company's
primary phone or one of its additional phone numbers) is treated as matched
to that company: it is counted under **Company phone numbers** and not listed.
A contact that also has a number of its own, such as a mobile, is still
listed.

Each contact shows a suggested match: a staff member who shares a phone
number (or, failing that, the email), and a company. A company matches when
any of the contact's numbers is the company's primary phone or one of its
additional phone numbers; failing that, when the company's name matches the
contact's Talk **Organization** (ignoring case). Suggestions only
come from enabled staff unless you tick **Include ex-staff** at the top of the
list, which also suggests ex-staff (shown as **Ex-staff: …**; enabled staff are
preferred when both match). From the row's **Actions** menu:

- **Link to staff member…** links the contact to an existing staff member.
  Tick **Include ex-staff** in the editor to also choose ex-staff (people
  whose staff record is disabled), for contacts that belong to someone who
  has left; the contact then stays in Talk marked **(Ex Staff)** instead of
  being removed. Any of the staff member's *empty* mobile, landline, email and job
  title fields are filled in from Talk; fields that already hold something are
  left alone. From then on MyPortal is the source of truth, and the next sync
  updates the Talk contact from the staff record.
- **Add to MyPortal…** creates an approved, enabled staff member from the Talk
  details (you can correct them first) in the company you choose, and links
  the contact to them. No onboarding request, accounts or licences are
  created.
- **Add number to company…** (super admins) saves one of the contact's
  numbers as an additional phone number on a company, with a label you enter
  (such as *Reception*). Use it for shared lines that belong to a company
  rather than a person; Talk contacts with that number then match the company.
- **Remove from Talk…** deletes the contact from Unifi Talk. Nothing changes
  in MyPortal.

### Contacts of people who have left

When unmatched contacts share a phone number (or email) with ex-staff, a note
above the list offers **Review and link…**. It lists each such contact and the
person it will be linked to, then links them all in one go. Use it to catch up
on contacts of staff offboarded before ex-staff could be kept in Talk:

- A contact that matches ex-staff only is linked to them and marked
  **(Ex Staff)**.
- A contact whose number also belongs to an **active** staff member, at the
  same or another company, is linked to the active person instead. It then
  shows their company and is not marked.
- Contacts are only linked to staff who have no Talk contact yet; anything
  else is left in the list for you to review. No contacts are created.

Select several contacts to use **Bulk actions**: **Add to their suggested
company** adds only the contacts that match a company by phone number or
Organization (and
skips any whose email is already a staff member there); **Remove from Talk**
deletes them. Linked contacts are never removed from this page; disable their
staff member instead. Every link, add and removal is written to the audit log.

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

## Sign-in

UniFi OS throttles repeated sign-ins, so MyPortal signs in once and reuses
the console session until shortly before it expires (each web worker keeps
its own). It signs in again only when the session has expired or the console
answers *401 Unauthorized*. If the console refuses a sign-in because of
throttling (*429*), MyPortal waits for the time the console asks (5 minutes
if it does not say) before it tries again; after a wrong username or
password it waits a minute. Until then, syncs and the Talk contacts page
report the wait instead of calling the console.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/integration-modules/unifi-talk/contacts` | Read Talk's contact endpoints as returned by the console. |
| GET | `/api/integration-modules/unifi-talk/contacts/sync-preview` | What a sync would do; changes nothing. |
| POST | `/api/integration-modules/unifi-talk/contacts/sync` | Start a sync in the background (returns 202). |

All three are for super admins and need the Unifi Talk module enabled.
