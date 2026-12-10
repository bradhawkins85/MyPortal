# SMS Gate

## What it is

SMS Gate turns an Android phone into your portal's SMS and MMS line. MyPortal
installs a private SMS Gate server on the same host as the portal. The phone
connects **directly** to your portal's address; there is no cloud relay and
nothing is sent through the SMS Gate cloud service.

## What the installer sets up

Bare-metal installs (and every upgrade) set up:

- three services: `sms-gate` (the API), `sms-gate-worker` (background tasks)
  and `sms-gate-dashboard` (the optional web dashboard), listening on
  `127.0.0.1` ports 3100, 3101 and 3102
- an nginx route that publishes only the phone's own API at
  `/sms-gate/api/mobile/v1/`; everything else under `/sms-gate/` returns 404
- a separate `sms_gate` database, encrypted at rest with MariaDB file-key
  encryption
- end-to-end encrypted message text and a 24-hour retention limit: the server
  deletes messages after one day, since MyPortal keeps its own encrypted copy

If MyPortal's database server is MySQL rather than MariaDB, the installer does
not set up encryption at rest for the `sms_gate` tables: it uses MariaDB's
file-key encryption, which MySQL does not have, so it leaves MySQL's settings
and service alone and says so in the upgrade log. SMS Gate's end-to-end
encryption and 24-hour retention still apply. To encrypt the tables at rest on
MySQL, set up MySQL's own keyring and table encryption yourself.

Docker installs run the same three parts as three containers beside MyPortal.

Installing SMS Gate does not change how MyPortal sends SMS. Notifications and
automations keep using your existing gateway (`SMS_ENDPOINT`, or the
**SMS Gateway** module's gateway URL) until you enter the phone's SMS Gate
username and password (see *Connect MyPortal*). From then on they go through
SMS Gate.

To opt out, set `SMS_GATE_PROVISION=false` in the MyPortal environment file
(`/etc/myportal.env`, or `myportal.env` for Docker). Development installs
default to no SMS Gate.

If your MyPortal database is on another server and MyPortal's database account
cannot create another database, the installer skips SMS Gate. Create a
database and account for SMS Gate on that server yourself, then set these in
the MyPortal environment file and upgrade again:

| Variable | Value |
| --- | --- |
| `SMS_GATE_DATABASE_HOST` | Database server name or address |
| `SMS_GATE_DATABASE_PORT` | Database port (usually `3306`) |
| `SMS_GATE_DATABASE_NAME` | SMS Gate's database (for example `sms_gate`) |
| `SMS_GATE_DATABASE_USER` | Account SMS Gate signs in with |
| `SMS_GATE_DATABASE_PASSWORD` | That account's password |

Before starting SMS Gate, the installer signs in as SMS Gate's account, the
same way SMS Gate does, and creates SMS Gate's database if it is missing and
the account is allowed to. If it still cannot use the database, it leaves
SMS Gate stopped and prints the database server's error code and message
(never a password), so the upgrade log says what to fix.

## Before you start

The phone needs the portal's public `https://` address, and refuses webhook
addresses that are not `https://`. Set `PORTAL_URL` to that address before you
connect the phone, then upgrade (or re-run the installer) so the settings below
are updated.

- **Server address for the phone** (`SMS_GATE_PUBLIC_URL`): the installer sets
  it to `PORTAL_URL`'s `scheme://host[:port]` followed by `/sms-gate`. While
  `PORTAL_URL` is empty or names this machine (`localhost`, `127.0.0.1` or
  `::1`) it stores nothing, warns, and the phone settings file says the
  address is not known yet. When you change `PORTAL_URL`, the next upgrade
  updates the address too, as long as it still holds the value the installer
  wrote (or names this machine). If you set `SMS_GATE_PUBLIC_URL` to a
  different address yourself, the installer keeps it.
- **Webhook address** (where the phone delivers messages): MyPortal builds it
  from `PUBLIC_BASE_URL`, or from `PORTAL_URL` when `PUBLIC_BASE_URL` is not
  set.

Until both are public `https://` addresses, the health check reports a problem.

## Connect the phone

1. Install the SMS Gate app for Android on the phone.
2. Read the settings to type in. They are in a root-only file:
   `sudo cat /etc/sms-gate/phone-setup` (Docker:
   `sudo cat /opt/myportal-docker/sms-gate-phone.txt`). The installer never
   prints them to its log.
3. In the app, choose the private server and enter the server address and the
   private token from that file.
4. Set the notification channel to **SSE only**.
5. Enter the encryption passphrase in the app's encryption settings. Never
   enter it in the web dashboard.
   Also enter the **webhook signing key** from the same file under
   **Settings → Webhooks → Signing Key**. SMS Gate does not let a program set
   this key through its server, so it has to be typed into the phone; without
   it the phone sends no signature and MyPortal refuses every incoming message.
6. Exempt the app from battery optimisation so Android keeps it running.
7. The app shows a username and password for the phone. Keep them for the next
   section.

## Connect MyPortal

1. Run the setup wizard and enter the username and password the app shows
   (`SMS_GATE_USERNAME` and `SMS_GATE_PASSWORD`):
   - bare metal: `sudo python3 scripts/onboarding_wizard.py` from the MyPortal
     directory
   - Docker: `sudo myportal-docker setup`

   MyPortal starts sending SMS through SMS Gate as soon as both are set.
2. Enable the **SMS Gate** and **Receive SMS** modules.
3. Check the connection with `GET /api/integration-modules/sms-gate/health`
   (super administrators; it is in the API docs). It reports whether the server
   is reachable, the phone has been seen recently and the webhooks are
   registered, and lists any problems in plain language.

## Web dashboard

The dashboard is reachable only from the host itself. From your own computer:

```bash
ssh -L 3102:127.0.0.1:3102 <host>
```

then open `http://127.0.0.1:3102/`. Message text shows as encrypted. Live
updates are not available because the dashboard is deliberately not published.

## Moving off Tasker

The Tasker endpoint keeps working. Switch the phone to SMS Gate, confirm
messages flow, then retire the Tasker profile.

## Reply by SMS from a ticket

Technicians can text a customer straight from a ticket's reply box.

**When *Send as SMS* appears.** The switch is shown on public replies (never on
internal notes) when the **SMS Gateway** module is enabled, SMS Gate is set up
(see *Connect MyPortal*) and the ticket has at least one number in its
**SMS contact** (Ticket details). The reply box also shows the channel as
"Email" or "Email and SMS".

**On or off by default.** The switch starts on when the ticket has SMS
contact numbers and SMS is switched on for the ticket. SMS is switched on for a
ticket when a technician sends a reply by SMS, saves a changed list of SMS
contact numbers in Ticket details, or a text arrives from a number that is added
to a ticket that had no SMS contact numbers yet. A text from a new number on a
ticket that already has numbers adds the number but leaves SMS as it was. If SMS was switched off for the ticket, the switch is still
shown but starts off; turn it on for that reply. There is no longer an "Enable
SMS for this ticket" checkbox in Ticket details: to keep a reply off SMS, leave
*Send as SMS* off. The switch is per reply, so it starts from the ticket's
default each time.

**What is sent.** The reply is texted to every number in the SMS contact as
plain text (formatting is removed). The reply is also posted to the ticket as usual.

**Pictures and other files.** Pictures attached to the reply (JPEG, PNG, GIF,
WebP, HEIC and HEIF) go as a picture message (MMS). All pictures in one message
together are limited to about 1 MB; larger JPEG, PNG, GIF and WebP pictures
are resized automatically to fit. HEIC and HEIF pictures can't be resized, so
they only go out when all the pictures together are under 1 MB.

If the pictures are still too large after resizing, the reply's status pill shows
*SMS failed* with the reason, and nothing is sent. If one picture can't be read or
resized (for example a HEIC over 1 MB) but the reply has text, the text is sent,
the pill shows *SMS sent* (or *SMS delivered*) with "picture left out", and the
picture stays on the ticket only. If that was the only picture and the reply has
no text, no empty message is sent and the pill shows *SMS failed* with the
reason. To get a HEIC photo to the customer, attach it as a JPEG instead.

HEIC and HEIF pictures can't be resized, so a HEIC or HEIF picture over 1 MB may not go out. Use a JPEG for large photos.

Other files (documents, archives and so on) are not texted; they stay
on the ticket, and the reply box warns you which files will not go by SMS.

**Delivery status and Retry.** Each reply sent by SMS shows a status pill in the
ticket conversation: *SMS sending*, *SMS sent*, *SMS delivered* or *SMS failed*.
Hover over the pill to see the status of each number; numbers are masked so
only the last digits are shown. The status updates on its own while a message is
in progress. When a message fails, the reason is shown under the reply with a
**Retry** button that sends it again to the numbers that failed. Status and Retry
are available to admin technicians only.

## SMS inbox

The SMS inbox shows every text and picture message MyPortal has sent or
received through SMS Gate as conversations, one per phone number, like a
messaging app on a phone, and lets technicians reply or start new ones.

**Who can open it.** Admin technicians (the same people who can reply to
tickets). Open **SMS** in the sidebar, or go to `/admin/sms`. Customer roles
get "forbidden" on the page and on every related address.

**Conversations.** The left pane lists conversations, newest first, 50 per
page (use *Newer* and *Older* to move between pages). Each one shows a round
badge with the contact's initials, their name, their number and company, the
time of the latest message and a short preview of it (*You:* marks a message
we sent, and *Failed* a message that wasn't delivered). Names come from the
MyPortal contact (staff member) whose mobile number matches, so
`0411 222 333` and `+61 411 222 333` find the same person; when no contact
matches, the name recorded with the message is used, and otherwise the number
itself is the title. Names are recorded with messages only for some messages
(for example those received through the older Tasker connection).

**Reading and replying.** Choose a conversation to open it on the right (the
newest one opens when the page loads). Received messages are on the left and
ours on the right, each with its time; messages we sent also show *Sending*,
*Sent*, *Delivered* or *Failed* (with the reason under the message), and a link
to the ticket a message belongs to. Pictures show inline; select one to open
it full size in a viewer, where **Download** saves a copy (pictures sent from
the inbox are saved as `sms-picture-<message>-<picture>` with their file
type's extension). Press **Esc** or **Close** to return to the conversation. The latest 200 messages are shown. Type in the box at the
bottom and press **Enter** or the send button to reply (**Shift+Enter** adds a
new line); the picture button attaches up to 5 pictures. On a phone or narrow
window the list and the conversation take turns: the back arrow returns to the
list.

**Search.** Type in *Search by name or number* to narrow the conversations on
the page as you type, and press **Enter** to search all of them. A phone number
finds its conversation however it was written. A name, email or company finds
MyPortal contacts that match, and names recorded with messages within the
latest 500 conversations; the page tells you when older ones may have been
left out. The text of messages is not searched.

**Connection banner.** A banner under the header says whether the phone is
reachable. It is checked after the page opens (the page itself never waits
for the phone) and the answer is kept for a minute. It stays hidden while the
phone is connected. The other states are:

- *SMS Gate isn't set up yet*: the phone's username and password have not been
  entered (see *Connect MyPortal*).
- *MyPortal couldn't reach the SMS Gate server*: the SMS Gate service is
  stopped or unreachable.
- *The phone hasn't connected recently, so messages may be delayed*: the
  phone is offline or has not been seen recently.
- *SMS Gate needs attention*: the health check found another problem; the
  banner shows the first one.
- *Couldn't check the connection to your phone*: the check itself failed.
  Try again in a minute.

The same details are available from the health endpoint (see *Connect
MyPortal*), and Swagger (the API docs) lists `/api/sms/connection`, which the
banner uses, along with the endpoints for a single message and its pictures.

**Messages that can't be read.** In the SMS log, the message text, phone
number, contact name and error text are stored encrypted. If a message was
saved with an encryption key that is no longer available, it shows
*Can't be read*, and a conversation whose number can't be read is titled
*Unknown contact* and can't be replied to. The rest of the list is not
affected. If no encryption key is set up on the server at all, the page
explains that conversations can't be shown until the key is set up.

**Pictures in received messages.** Pictures in a received message that is not
filed to a ticket are stored encrypted and shown in the conversation. If
a picture could not be kept (for example it was too large, not a picture type
the inbox allows, or could not be fetched from the phone in time), the
message says "Pictures weren't kept for this message."

**Send a new message.** Choose **+ New message**.

- In *To*, start typing a MyPortal contact's name, email, company or part of
  their mobile number and pick them from the list (arrow keys and **Enter**
  work too). They are added by name. To text someone who isn't a contact, type
  their number and press **Enter**. You can add up to 20 numbers, and pasted
  lists can be separated by commas, semicolons or line breaks. Each number
  needs between 6 and 15 digits. The same number written the same way twice is
  sent once; the same number written two ways (for example `0411 222 333` and
  `+61 411 222 333`) is treated as two numbers. The contact list comes from
  `/api/sms/contacts`, which lists enabled staff with a mobile number.
- Write up to 1600 characters (a line break counts as one character), attach
  up to 5 pictures, or both. A message needs text or a picture.
- Pictures can be JPEG, PNG, GIF or WebP (and HEIC or HEIF where the
  portal supports them), up to 10 MB each. Files that are not pictures are
  refused even if they are named like one. All pictures in one message must
  fit in about 1 MB together, so larger ones are resized automatically; if
  they can't be made to fit, or one can't be read or resized, nothing is sent
  and you see why. If the whole request is too large for the portal to
  accept, it is refused with a message to attach fewer or smaller pictures.
- The message goes out from the connected phone. When it goes to one number,
  its conversation opens; it shows as *Sending*, then *Sent* and *Delivered*,
  or *Failed* with a reason.

Sending needs the **SMS Gateway** module to be enabled and SMS Gate to be set
up. The list and message history stay readable when the module is switched
off.

**What is stored.** In the SMS log, the message text, phone number, contact
name and error text are encrypted in the database, and only a keyed
fingerprint of the number is kept for searching. Pictures sent from the inbox,
and pictures in received messages that are not filed to a ticket, are kept as
encrypted files (file name and contents) in `private_uploads/sms` on the
server. Messages that are filed to a ticket are also kept as ticket replies
and ticket attachments, which are not encrypted in the same way (like email).
Messages are never deleted by the page.
There is no "Create ticket" option from a message yet.

## Switch off "send SMS on technician reply" automations

SMS replies are now sent from the ticket reply box. Turn off any automation
that sends an SMS when a technician replies, or customers get each reply twice.

## Backups

Back up the MariaDB encryption key file: `/etc/mysql/encryption/keyfile` on bare
metal, or `/opt/myportal-docker/mariadb-encryption/keyfile` for Docker. Without
it the encrypted `sms_gate` tables cannot be read. Keep it somewhere separate
from database backups.

Also back up the SMS key ring: the keys in `SMS_ENCRYPTION_KEYS` (and
`SMS_ENCRYPTION_ACTIVE_KEY_ID`) and `SMS_FINGERPRINT_KEY` in the portal's
`.env`. Without them every stored message and picture in the SMS inbox shows
*Can't be read* and number search stops finding old messages, and no new
backup can bring them back. Back up `private_uploads` (which holds the
encrypted pictures) with the database.

The `sms_gate` database itself is deliberately not backed up. It holds only
short-lived, encrypted data; if it is lost, register the phone again.

## Upgrades

Each MyPortal upgrade moves SMS Gate to the pinned version (server 1.54.0,
dashboard 0.7.1) and keeps its data and settings. If a download fails, the
running version is left untouched and the next upgrade retries.

## Troubleshooting

- Bare metal logs: `journalctl -u sms-gate -u sms-gate-worker -u sms-gate-dashboard`
- Docker logs: `myportal-docker logs sms-gate`
- Run the health endpoint above and read its list of problems: unreachable
  server, no phone connected, phone not seen recently, missing webhooks, or a
  portal address that is missing, names this machine or is not `https://`.
- **"SMS Gate is not set up: enter the SMS Gate username and password shown in
  the phone app."** The server is installed but MyPortal does not have the
  phone's credentials yet, so SMS still goes through your previous gateway.
  Connect the phone, then follow *Connect MyPortal* above. If the message asks
  for the encryption passphrase instead, set `SMS_GATE_E2E_PASSPHRASE` to the
  passphrase entered in the phone app.
- **Texts send but nothing arrives, and the health endpoint lists all five
  webhooks as missing.** Webhooks are registered by MyPortal every 15 minutes.
  The health list shows why the last attempt failed. Incoming messages are only
  accepted when the phone has the same webhook signing key as MyPortal
  (`SMS_GATE_WEBHOOK_SIGNING_KEY`, also written as `webhook_signing_key` in the
  phone setup file): enter it in the app under **Settings → Webhooks → Signing
  Key**.
- **A text stays in Sending.** In **Webhooks**, open an incoming **SMS Gate
  delivery receipt**. Its request summary shows the reported status and any
  MyPortal SMS record IDs updated by that receipt. An empty list means the
  receipt did not change a message. The raw request is redacted.
- **"The phone cannot reach MyPortal yet"**: set `PORTAL_URL` (or
  `PUBLIC_BASE_URL`) to the portal's public `https://` address and upgrade.
- **The SMS inbox shows a banner or *Can't be read*.** The banner states are explained in *SMS inbox*. *Can't be read* means the message was saved with an encryption key that is no longer available; restore that key if you still have it.
- **Encryption at rest is off after an upgrade**: if MariaDB would not start
  with the encryption settings, the installer restored the previous settings
  and created `DISABLED-after-failed-restart` in the key folder
  (`/etc/mysql/encryption/`, or `/opt/myportal-docker/mariadb-encryption/` for
  Docker) so later upgrades do not restart the database again. Fix the cause
  (see the MariaDB log), delete that file, and upgrade to try again.
