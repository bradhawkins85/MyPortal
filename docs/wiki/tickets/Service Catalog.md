# Service catalog

The service catalog turns common requests into a short form, so customers send everything you
need first time and every ticket of that kind starts the same way.

## For customers

**Request something** (`/service-catalog`) lists the request types. Choosing one shows its
questions; **Send request** raises an ordinary ticket. Its subject is the request type's name and
the first short answer (for example "New starter: Sam Lee"), and its description sets out every
answer. Requests that need approval say so before they are sent.

## Setting it up

Super admins manage request types under **Service catalog** (`/admin/service-catalog`):

* **Questions**, up to 12: short text, long text, choose one (with options one per line), date,
  yes or no, or email address, each optional or required with its own help text.
* **Ticket category**, **priority** and **assign to** for the ticket raised.
* **Checklist on every ticket**: up to 15 tasks added to the ticket, such as "Create Microsoft
  365 account" and "Order laptop".
* **Needs approval**: assigns the requesting company's first active change approval
  configuration, so its approvers are asked before work starts.
* **Customers can choose it** hides a request type without deleting it; **Duplicate** copies one.

## API

`GET /api/service-catalog` lists request types and their questions;
`POST /api/service-catalog/{id}/requests` with `{"answers": {"full_name": "Sam Lee"}}` raises the
ticket for the signed-in user's company.
