# Agent ticket actions and troubleshooter scripts

## Ask the Agent to change a ticket

Technicians (super admins and people with the *All tickets*
`helpdesk.technician` permission) can ask the Agent on the search page to do
routine ticket work by naming the ticket, for example:

- "Add a note to #1234 saying the toner was replaced"
- "Set ticket 1234 to waiting on customer"
- "Make #1234 urgent and assign it to me"
- "Log 20 minutes on #1234 for replacing the toner"

Under the answer, **Suggested actions** lists what the Agent understood, each
with a plain-English preview. Nothing changes until you click **Confirm** on an
action; **Cancel** drops it. The Agent can only suggest these actions:

| Action | What it does |
|---|---|
| Add internal note | Adds the note as an internal reply from you |
| Change status | Sets a status technicians can choose |
| Change priority | Urgent, high, normal or low |
| Assign to me | Assigns the ticket to you, if you can be assigned tickets |
| Log time | Adds an internal reply with the minutes (1-480); billable follows the company's default |

Suggestions are only made for tickets named in the request, expire after 15
minutes, work once, and only for the person they were suggested to. Your
permission, the ticket and the values are checked again when you confirm.
Every confirmed action is audited (`agent.action.<type>`). Tickets whose
requester opted out of AI are left out. Usage appears on LLM Usage as *Agent
ticket actions*.

API: `POST /api/agent/actions/execute` with `{"token": "…"}` from a proposed
action in the `/api/agent/query` response (`proposed_actions`).

## Scripts for troubleshooter steps

After the AI troubleshooter posts its recommended steps, it looks through the
company's RMM script library (Common scripts and the company's own, for the
device's platform) and adds an internal note linking up to three scripts that
would carry out or check one of the steps. Nothing is run: open a script to
check its inputs and run it through the normal Scripts page.
