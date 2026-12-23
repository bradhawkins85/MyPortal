# Ticket AI triage and time entry drafts

Two AI helpers on the ticket page save technicians routine work. Both use the
shared AI module (Administration → Modules → Ollama), change nothing on their
own unless a super admin allows it, and are turned off for tickets whose requester opted out of AI.

## Triage on arrival

A minute or so after a new ticket arrives (the same quiet period as
`TICKET_AI_REFRESH_DEBOUNCE_SECONDS`), MyPortal asks the AI to triage it once.
The **Triage this ticket** card at the top of the ticket shows:

- **Category** – chosen only from categories already used on tickets.
- **Priority** – urgent, high, normal or low.
- **Assign to** – only for unassigned tickets. MyPortal (not the AI) picks the
  technician from who fixed tickets in that category and for that company in
  the last six months, how many open tickets each has, and who is available:
  people who are out of the office or booked for the next four hours are passed
  over. Outside business hours the person on call is suggested. With no history,
  it is the available technician with the fewest open tickets.
- **Possible duplicate** – only from tickets the related-items scan already
  matched for the same company.
- **Details to ask the requester** – up to three questions. *Add these
  questions to a reply* puts them in the reply editor as a public reply.

Untick anything you don't want and click **Apply selected**, or **Dismiss** to
hide the card. Values the ticket already has are not suggested again. Applying
and dismissing are audited (`ticket.triage.apply`, `ticket.triage.dismiss`).
If the AI could not triage the ticket the card says so with **Try again**.

### Let MyPortal fill in new tickets

A super admin can let MyPortal apply the category, the priority or the
technician by itself: **AI Insights → What the AI does by itself**. It never
changes a category, technician or priority someone chose, and sets the category
and priority only when the AI says it is sure. The card then says what was set,
and the change is audited as `ticket.triage.auto_apply`. The same page shows how
often technicians kept the suggestions, so you can decide when to switch it on.

### Start an automation from triage

Use the event **Ticket triaged by AI** (`tickets.triaged`). Conditions can use
`ticket.triage.category`, `ticket.triage.priority`, `ticket.triage.confidence`
(`high`, `medium` or `low`) and `ticket.triage.duplicate_of`. The event runs
after any values were filled in.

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
