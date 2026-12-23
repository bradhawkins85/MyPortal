# Company logos and Unifi Talk caller icons

Approved in conversation on 2026-12-23.

## Intent

Each company can have a wide **banner** and a square **icon**, reusable anywhere
in MyPortal. The first use is the icon on that company's Unifi Talk contacts, so
whoever answers can see which customer is calling.

## Behaviour

- Edit company has a **Branding** section: preview, upload/replace and remove
  for each image. The company's initials stand in when there is no icon.
- PNG, JPEG or WebP, up to 5 MB. No SVG (it can carry scripts). Images are
  re-encoded to PNG. Non-square icons are padded to a square, never cropped.
- Super admins (who can edit companies) change logos; signed-in users with
  access to the company can view them.
- Changing or removing an icon queues a contact sync.
- A picture added by hand in Talk is never overwritten or removed.
- A failed picture is reported and retried; names and numbers still sync.

Not included: showing logos elsewhere, and Talk contacts for company phone
numbers (only staff become contacts today).

## How Talk takes pictures (from a captured request, Talk web UI, Dec 2026)

- `PUT /proxy/talk/api/contact/{id}` takes the usual contact body plus
  `temporary_avatar`: a bare base64 PNG (300 x 300, no `data:` prefix).
  `avatar_filename` still holds the previous name. The response body is empty.
- Talk stores a JPEG under a **new** filename for that contact, readable as
  `avatar_filename` in `GET contacts`. There is no shared upload, so each
  contact gets its own copy.
- Not captured: a picture when creating a contact (so MyPortal creates, then
  updates) and clearing one (MyPortal sends `avatar_filename: null` and checks
  the result by re-reading).

## Approaches

1. **Picture state on the contact link, separate from the details fingerprint
   (chosen).** The icon hash sent and the filename Talk gave it. A different
   filename in Talk means someone set it by hand.
2. Include the icon in the existing fingerprint. Simpler, but cannot tell a
   hand-set picture from ours, and a picture failure would block details.
3. Columns on `companies`. Rejected: company rows are read everywhere.

## Picture rule

"Ours" = the link has an icon hash, and Talk's filename equals the stored one
(or none is stored because Talk could not be re-read after sending).

| Talk's picture | Company icon | Action |
| --- | --- | --- |
| none | set | send |
| ours, same icon | set | nothing |
| ours, other icon | set | send |
| ours | none | remove |
| not ours | any | nothing |
