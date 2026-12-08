# AI Filing of SMS and Calls

MyPortal can use the configured AI provider to put inbound SMS messages and
transcribed call recordings into the ticket they belong to. This helps capture
work when a technician is away from their computer, for example while taking a
call on the road.

## Inbound SMS

When an SMS arrives through the **Receive SMS** module:

1. MyPortal identifies the sender from their mobile number (portal user or
   company staff contact).
2. It gathers the sender's open tickets (anything not *Closed* or *Resolved*),
   including tickets earlier SMS messages from the same number were filed into.
3. The AI reads the new message alongside each ticket's subject, description
   and latest reply, and picks the ticket the message continues — answers,
   acknowledgements and status updates count — or none if it is a new request.
4. The SMS is added as a reply to the chosen ticket. If the AI says it is
   unrelated, a new ticket is created instead.

If the sender has no open tickets, opted out of AI processing, the AI provider
is unavailable, or the feature is turned off, MyPortal uses the original
behaviour: messages from the same number thread into that number's open SMS
ticket, or reopen the ticket from the same day.

The webhook response includes `ai_matched` and `ai_reason` whenever the AI made
the decision.

### Senders who aren't MyPortal contacts

When the number doesn't belong to a portal user or staff contact, the AI is not
used. MyPortal instead looks for an open ticket whose **SMS contact** lists the
number and adds the message to it, so a burst of texts from one unknown number
becomes one ticket. Numbers match in either form (`+61400000000` or
`0400 000 000`). Messages from the same number are handled one at a time, so
texts that arrive together cannot open separate tickets.

### SMS contact and Enable SMS

Every ticket's **Ticket details** has:

- **SMS contact** — one or more mobile numbers separated by commas. A new SMS
  ticket starts with the sender's number, and a sender's number is added when
  their message joins an existing ticket. Add a number here to have texts from
  that number filed into this ticket.
- **Enable SMS for this ticket** — switched on for tickets opened by SMS.

Both are available to ticket automations as `ticket.sms_contact` (the numbers as
text), `ticket.sms_numbers` (a list), `ticket.sms_enabled` (`true`/`false`) and
`ticket.sms.recipient` (the first number). For example, an automation with the
condition *ticket.sms_enabled is true* can text updates to
`{{ ticket.sms.recipient }}`, or *ticket.sms_contact contains 0400111222* can
alert someone when a particular number is on a ticket.

## Call recordings

After the scheduled **Process One Transcription** task transcribes a call,
MyPortal tries to file it:

1. It identifies who the call was with (staff contact on the recording, or a
   portal user with that phone number) and their company.
2. It offers the AI the open tickets for that person and their company.
3. If the AI finds a ticket the call is clearly about, MyPortal:
   - adds an **internal note** with the call date, number, contact, duration,
     concise call notes and why it chose the ticket;
   - adds any follow-up actions agreed on the call as **ticket tasks** (up to
     five, skipping tasks the ticket already has);
   - links the recording to the ticket so it appears in the ticket's call
     history.
4. If no open ticket matches, nothing is written. Use *Create ticket* on the
   recording as before.

Each recording keeps the outcome in `ai_match_status`: `matched`, `no_match`,
`no_candidates`, `already_linked`, `opted_out` or `failed`, with a short
`ai_match_reason`. Matching runs once per recording.

To file an existing transcribed recording, or retry one, call:

```bash
POST /api/call-recordings/{recording_id}/match-ticket
Content-Type: application/json

{ "force": true }
```

### Calls that should have become a ticket

When a call is not filed into an open ticket (`no_match` or `no_candidates`),
the AI also decides whether the call should have become a ticket: a reported
problem, a request for help, a change, an order or access, or follow-up work
somebody agreed to. Wrong numbers, sales calls, personal calls, messages
passed on with no work involved and questions fully answered on the call need
no ticket.

The **Should Create Ticket** column on **Call Recordings** shows the answer:

- **Yes**: create a ticket or link the call to one. Hover for the reason.
- **No**: the call needs no ticket.
- **Has ticket**: the call is already linked to a ticket.
- **Not assessed**: a party to the call opted out of AI processing.

Choose **Should create ticket** in the recordings filter to list only the
unlinked calls flagged *Yes*. Calls transcribed before this check existed are
assessed a few at a time while the transcription queue is idle. To check a
call again, choose *Check if ticket needed* in its *Actions* menu, or call:

```bash
POST /api/call-recordings/{recording_id}/assess-ticket-need
Content-Type: application/json

{ "force": true }
```

The answer is stored in `ai_should_create_ticket` (`true`, `false` or `null`)
with `ai_should_create_ticket_reason`.

### People on the call

After a call is transcribed, MyPortal sends only the **first 60 seconds** of
the transcript to the AI (change this with `CALL_NAME_DETECTION_SECONDS` in
`.env`, from 10 to 600 seconds) and keeps the names people give there ("Hi, it's
Sarah from Acme"). They appear in the **People on Call** column, with the
organisation when one was given, so calls from numbers that are not in
MyPortal can still be recognised. The recordings search also matches these
names.

Names are kept only when they were actually spoken in that opening. Calls
transcribed earlier are read a few at a time while the transcription queue is
idle. To read a call again, choose *Find names in call* in its *Actions* menu,
or call:

```bash
POST /api/call-recordings/{recording_id}/identify-participants
Content-Type: application/json

{ "force": true }
```

The names are stored in `ai_participant_names` as a list of `name`, `role`
(`caller`, `callee` or `unknown`) and `organisation`.

### Choosing columns

Use **Columns** in the page header to hide columns you don't need. Your choice
is saved to your account.

## Settings

Both behaviours are on by default and can be turned off in `.env`:

| Variable | Effect |
| --- | --- |
| `RECEIVE_SMS_AI_TICKET_MATCHING` | `false` keeps the original per-number SMS threading. |
| `CALL_RECORDINGS_AI_TICKET_MATCHING` | `false` stops transcribed calls being filed automatically, and stops older calls being checked for whether they need a ticket. The API endpoints still work. |

## Privacy and safety

- People who opted out of AI processing are never sent to the AI, and their
  tickets are never offered as candidates.
- Message, transcript and ticket text is passed to the AI as untrusted data;
  instructions inside it are ignored.
- The AI can only choose from the tickets MyPortal offered. Any other answer is
  treated as "no match".
