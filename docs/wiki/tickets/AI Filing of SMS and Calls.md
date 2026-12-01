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

## Settings

Both behaviours are on by default and can be turned off in `.env`:

| Variable | Effect |
| --- | --- |
| `RECEIVE_SMS_AI_TICKET_MATCHING` | `false` keeps the original per-number SMS threading. |
| `CALL_RECORDINGS_AI_TICKET_MATCHING` | `false` stops transcribed calls being filed automatically. The API endpoint still works. |

## Privacy and safety

- People who opted out of AI processing are never sent to the AI, and their
  tickets are never offered as candidates.
- Message, transcript and ticket text is passed to the AI as untrusted data;
  instructions inside it are ignored.
- The AI can only choose from the tickets MyPortal offered. Any other answer is
  treated as "no match".
