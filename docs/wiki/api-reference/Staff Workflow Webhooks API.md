# Staff workflow webhooks API

A **Pause For Webhook** step in an onboarding or offboarding workflow stops the workflow until an
external script calls back. This lets a script do work MyPortal cannot, such as creating an account
on an on-premises domain controller, and then hand results back to the workflow.

Typical onboarding flow:

1. A staff member submits a new staff request.
2. A technician approves the request.
3. The workflow runs until it reaches the Pause For Webhook step and waits.
4. The external script lists the paused workflows, including every field captured by the request.
5. The script does its work and calls the resume webhook with any values to return (for example a
   generated password or a pass/fail status).
6. MyPortal resumes the remaining steps (for example adding the user to Microsoft 365 groups).
7. The workflow completes and no longer appears in the pending list.

## Credentials

Each Pause For Webhook step has its own webhook URL and POST key. Copy both from the step in the
company's workflow editor. They are stable for that company, direction, workflow and step name, so a
script can be configured once. Treat the POST key as a secret: it both lists and resumes workflows.

## List paused workflows

```text
GET /api/staff/workflow-webhooks/{webhookId}/pending
X-Webhook-Post-Key: <post key>
```

Optional query parameter `limit` (1-500, default 100). Returns the workflows currently paused on this
step, oldest first. A wrong POST key returns `403`; an empty array means nothing is waiting.

```json
[
  {
    "executionId": 88,
    "companyId": 9,
    "companyName": "Example Pty Ltd",
    "staffId": 1001,
    "direction": "onboarding",
    "workflowKey": "staff_onboarding_m365",
    "state": "waiting_external",
    "stepName": "Create AD account",
    "pausedAt": "2026-09-30T01:00:00",
    "requestedAt": "2026-09-29T23:00:00",
    "requestedByName": "Sam Manager",
    "requestedByEmail": "sam.manager@example.com",
    "onPremisesSid": null,
    "terminationAt": null,
    "resumeUrl": "https://portal.example.com/api/staff/workflow-webhooks/{webhookId}",
    "staff": {
      "id": 1001,
      "firstName": "Jane",
      "lastName": "Starter",
      "email": "jane.starter@example.com",
      "department": "Operations",
      "jobTitle": "Analyst",
      "dateOnboarded": "2026-10-05T00:00:00",
      "requestNotes": "Needs a laptop",
      "requestedByUserId": 42,
      "requestedByName": "Sam Manager",
      "requestedByEmail": "sam.manager@example.com",
      "customFields": { "needs_vpn": true, "cost_centre": "OPS" }
    }
  }
]
```

`staff` also contains `mobilePhone`, address fields, `orgCompany`, `managerName`, `accountAction`,
`requestedAt` and `approvedAt`. `requestedByName`/`requestedByEmail` identify the MyPortal user who
submitted the onboarding or offboarding request (they are `null` when the request came from an API
key rather than a signed-in user). Offboarding items include an `offboarding` object with
`outOfOfficeMessage`, `emailForwardTo` and `mailboxGrantEmails` when they were captured. Custom
fields are keyed by their internal name.

### Identifying the account to offboard

Each item carries `onPremisesSid`, the staff member's Microsoft 365 on-premises security identifier
(the Active Directory SID, e.g. `S-1-5-21-1004336348-1177238915-682003330-1105`). It is also in
`staff.onPremisesSid`. Match on the SID rather than the name or email so the correct Active
Directory account is offboarded. It is `null` for cloud-only accounts.

Offboarding items also carry `terminationAt`, the requested termination date and time in UTC
(ISO 8601, e.g. `2026-12-18T07:00:00Z`); it is `null` for onboarding items.

MyPortal reads the SID from Microsoft 365 during the staff and licence syncs. If none is stored when an
offboarding workflow reaches a Pause For Webhook step, MyPortal looks it up for that user before
pausing. Both values are shown on the staff page while the workflow waits, and are available to
workflow steps as `${vars.staff.on_premises_sid}` and `${vars.offboarding.termination_at}`.

## Resume a workflow

```text
POST /api/staff/workflow-webhooks/{webhookId}
Content-Type: application/json
```

| JSON field | Type | Notes |
| --- | --- | --- |
| `postKey` | string | Required. The step's POST key. |
| `staffId` | integer | Recommended. Selects which paused workflow to resume; without it the most recently paused one is used. |
| `source` | string | Optional label recorded in the audit log. |
| `values` | object | Optional. Each entry becomes a workflow variable usable in later steps as `${vars.<name>}`. |
| `secretValues` | object of strings | Optional. Like `values`, but encrypted at rest and redacted from workflow logs. |
| `outcome` | `success` or `failed` | Defaults to `success`. `failed` stops the workflow, marks it failed and raises a helpdesk ticket. |
| `error` | string | Optional failure reason shown on the workflow and ticket when `outcome` is `failed`. |
| `payload` | object | Optional free-form data stored with the checkpoint for audit only. |

Value names use 1-64 letters, numbers, `_`, `-` or `.`. Names reserved by the workflow (`staff.*`,
`custom_fields.*`, `system.*`, `now.*`, `offboarding.*`, `company_id`, `staff_id` and similar) are
rejected. A value whose name contains `password`, `secret`, `token` or `key` is always treated as a
secret, even when sent in `values`. Up to 50 values (32 KB) may be sent.

```json
{
  "postKey": "<post key>",
  "staffId": 1001,
  "source": "ad-onboarding-script",
  "values": { "ad_username": "jane.starter", "ad_status": "pass" },
  "secretValues": { "ad_password": "Generated!Pass123" }
}
```

The workflow resumes immediately; the response (`202`) reports the resulting state, for example
`completed`, or `waiting_external` if it paused again at a later step. A call that arrives before
the workflow reaches its Pause For Webhook step reports `held` (see below). Later steps can then use
`${vars.ad_username}` or send `${vars.ad_password}` in an email or credential share step.

### Calling the webhook from a Run Script step

A **Run Script** step runs an RMM script on one of the company's devices and holds the workflow until
the script finishes: the workflow continues on one of the step's *continue* exit codes (`0` by
default) and the step fails on a *stop* exit code. Any other exit code either fails the step or, when
the step is set to, runs the script again after a wait until the step's time limit.

A Pause For Webhook step after a Run Script step still waits for its webhook. The script may call
that webhook itself (for example to return the account it created): while a Run Script step is still
running, or the workflow has not yet reached the Pause For Webhook step, the call is recorded and the
response reports the state `held`. The workflow does not resume early. Once the script has finished
and the workflow reaches the Pause For Webhook step, the step uses the held call (its values, or its
`failed` outcome) and carries on without pausing. If nothing called the webhook, the step pauses as
usual.

## PowerShell example

[`docs/examples/staff-workflow-webhook.ps1`](../../examples/staff-workflow-webhook.ps1) lists paused
workflows, creates each user in Active Directory, and resumes the workflow with the username and
generated password, or reports a failed outcome.

```powershell
.\staff-workflow-webhook.ps1 `
    -WebhookUrl "https://portal.example.com/api/staff/workflow-webhooks/<id>" `
    -PostKey "<post key>"
```
