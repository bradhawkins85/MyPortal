# Ticket AI triage and time entry drafts

Two AI helpers on the ticket page save technicians routine work. Both use the
shared AI module (Administration → Modules → Ollama), never change anything on
their own, and are turned off for tickets whose requester opted out of AI.

## Triage on arrival

A minute or so after a new ticket arrives (the same quiet period as
`TICKET_AI_REFRESH_DEBOUNCE_SECONDS`), MyPortal asks the AI to triage it once.
The **Triage this ticket** card at the top of the ticket shows:

- **Category** – chosen only from categories already used on tickets.
- **Priority** – urgent, high, normal or low.
- **Assign to** – only for unassigned tickets. MyPortal (not the AI) picks the
  technician who closed the most tickets in that category over the last six
  months (or, without a category, for that company), preferring the one with
  fewer open tickets. Only people who can be assigned tickets are suggested.
- **Possible duplicate** – only from tickets the related-items scan already
  matched for the same company.
- **Details to ask the requester** – up to three questions. *Add these
  questions to a reply* puts them in the reply editor as a public reply.

Untick anything you don't want and click **Apply selected**, or **Dismiss** to
hide the card. Values the ticket already has are not suggested again. Applying
and dismissing are audited (`ticket.triage.apply`, `ticket.triage.dismiss`).
If the AI could not triage the ticket the card says so with **Try again**.

Tickets created by imports or with automations turned off are not triaged. Set
`TICKET_AI_TRIAGE_ENABLED=false` to turn triage off. Usage shows on LLM Usage
as *Ticket triage* (Fast tier by default).

## Draft time entry

In the reply form's **Time & billing** section, **Draft time entry** looks at
your own replies and internal notes on the ticket since your last reply with
logged minutes, and how long you had the ticket open in that time. The AI
writes a one- or two-sentence invoice-ready note and estimates the minutes
(rounded up to 5, between 5 and 480, and capped at the time the ticket was open
when the estimate is far above it). It picks a labour type only from the
configured labour types.

The draft fills the reply as an internal note with the minutes and labour type
set. Check it, then post it as usual; nothing is saved until you do. Usage shows
on LLM Usage as *Time entry drafts*.
