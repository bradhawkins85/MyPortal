# Change management

**Changes** (`/admin/changes`) plans work on a customer's systems, gets it approved by the
customer and keeps RMM quiet while it happens.

## Planning a change

**+ New change** opens the editor: the company, what is changing, the kind of change, the risk,
when it starts and ends (in the portal's time zone), what and why, the impact on users, the
rollback plan and, optionally, the affected devices. Choosing the company loads its devices.

* **Standard**: routine and pre-approved, such as monthly patching. Sending it approves it
  straight away.
* **Normal**: planned work that needs the company's approval.
* **Emergency**: urgent; it still asks for approval, and its ticket is raised as urgent.

## Approval

**Send for approval** on the change's page raises a ticket for it (category *Change*,
assigned to you, with every detail of the change) and assigns the company's first active change
approval configuration from the **Approval matrix**. The approvers decide on the ticket in the
usual way. The change moves to **Approved** once every approver approves and to **Rejected** as soon
as one denies; a rejected change can be edited and sent again. A company with no change approval
configuration has its changes approved straight away. The change page lists each approver's
decision.

## Carrying it out

With **hold RMM alerts** on, an approved change with a planned start and end gets an RMM
maintenance window over that time for each affected device (or the whole company when no devices
are chosen), so planned reboots raise no tickets. **Completed**, **Completed with problems** or
**Cancel change** records the outcome and ends the windows straight away (or removes them if the
change had not started).

## API

`GET /api/changes` (optionally `?company_id=`) and `GET /api/changes/{id}`.
Disable the feature with `DISABLED_FEATURE_PACKS=changes`.
