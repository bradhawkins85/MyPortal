# At-risk tickets and report executive summaries

## At-risk tickets

**Tickets → At-risk tickets** (`/admin/tickets/at-risk`) lists the open tickets
most likely to breach their SLA or upset the customer, worst first. Each ticket
gets a risk score from:

| Signal | Points |
|---|---|
| SLA breached / at risk | 50 / 30 |
| Each customer reply waiting since the last technician reply | 10 (up to 30) |
| Oldest waiting reply is a day or more old | 15 |
| Customer sounds concerned / frustrated / angry | 10 / 25 / 40 |

Tickets scoring under 10 are left out. The *Why* column shows the reasons as
chips. The 300 most recently updated open tickets are considered.

**Check customer mood** asks the AI how customers sound in their latest
unanswered reply, for up to 15 tickets at a time. The result is kept until the
customer writes again. Customers who opted out of AI are never sent. Usage
shows on LLM Usage as *Customer mood*.

To have this done for you, a super admin can turn on **Notice when a customer
sounds upset** under **AI Insights → What the AI does by itself**. New customer
replies are then read about every ten minutes. A ticket whose customer sounds
concerned, frustrated or angry says so beside its subject until a technician
answers. A frustrated or angry reply also starts automations with the event
**Customer sounds frustrated or angry** (`tickets.customer_upset`), where
`ticket.mood.sentiment` is `frustrated` or `angry`.

## Executive summary on the company overview report

People who can design the company overview report (super admins and company
admins) see an **Executive summary** card at the top of the report. **Write
summary** sends the figures the report shows right now, with email addresses
replaced, to the AI, which writes two or three short paragraphs, up to five
highlights and up to five recommendations. The summary appears on the report
and in its PDF for everyone who can see the report, until it is rewritten
(**Rewrite summary**) or removed. Writing and removing are audited
(`report.company_overview.summary_written` / `summary_removed`). Check the
summary before sharing the report. Usage shows on LLM Usage as *Report
executive summaries*.
