# Webhook Monitor Enhancements

The webhook monitor keeps track of outbound delivery attempts, retry history,
and queue state. The following additions expand the operational tooling:

## Automatic cleanup of delivered events

- Delivered webhook events are automatically purged 24 hours after their last
  update. Cleanup runs hourly and only removes events with a `succeeded` status.
- Failed or pending events remain available for investigation until they are
  manually cleared or retried.

## Manual deletion API

- Super admins can remove webhook events directly from the queue when a
  delivery should be cancelled.
- `DELETE /scheduler/webhooks/{event_id}` removes the record (and its attempt
  history) when the event is not currently being processed. If the event status
  is `in_progress` the API returns HTTP 409 so the caller can retry once the
  delivery attempt finishes.
- Deletion cascades to attempt records via existing foreign keys; no additional
  cleanup is required.

## Retrying a delivery

- `POST /scheduler/webhooks/{event_id}/retry` (the **Retry delivery** button)
  resends the stored request. Connection headers from the original attempt
  such as `Content-Length` and `Host` are not replayed; they are recalculated
  for the resent body.
- The monitor stores at most 4,000 characters of each request body and redacts
  sensitive fields. When the stored copy is shorter or redacted (for example a
  large AI prompt sent to an LLM endpoint), the request cannot be resent
  faithfully, so the API returns HTTP 409 with an explanation instead of
  sending a broken request. Run the feature that made the request again.
- A request the server rejected because its input is larger than the model's
  context size (llama.cpp `exceed_context_size_error`, for example an embedding
  input over 512 tokens) would fail the same way if resent, so retry also
  returns HTTP 409. Rebuild the RAG index instead: indexing splits oversized
  inputs into smaller chunks automatically. The failed attempt keeps the
  provider's `n_prompt_tokens` and `n_ctx` values so the size is visible.

## Browsing the log

- The delivery log shows 50 events at a time, newest first. Choose 25, 50, 100
  or 200 per page in the toolbar and move between pages below the table.
- Search, queue state, direction and column sorting cover the whole log, not
  only the page on screen. Select a column heading to sort by it, and select
  it again to reverse the order.

## Starting an automation when a webhook is delivered

The **Webhook delivered** automation trigger runs once for each delivery the other server accepts,
including one that works on a later retry. It covers webhooks sent through the delivery queue:

| `webhook.name` | Sent when |
| --- | --- |
| `shop-order` | A shop order is placed |
| `license-change` | A licence change is requested |
| `sms.dispatch` | A notification is sent by SMS |
| `Staff workflow webhook: …` | A staff workflow step waits for its webhook to be delivered |

Other requests in the monitor (API calls, email, AI) are records, not webhooks, and don't start it.

- Add a filter on `webhook.name` so the automation only runs for the webhooks you mean.
- You can use `webhook.id`, `webhook.name`, `webhook.target_url`, `webhook.response_status`,
  `webhook.attempts` and `webhook.payload` (for example `webhook.payload.orderNumber`). Passwords and
  keys in the content are hidden, and headers and the server's reply are never included.
- An automation is never started by a webhook that it caused itself, so it can't loop.

## AI requests

- Requests to the AI module appear as `module.ollama.…` events with the model,
  prompt length, status and any error from the AI server. The prompt and reply
  are not stored, because they contain ticket and customer details, so these
  requests can't be resent from the monitor.
- To see the text while troubleshooting, set `LLM_LOG_PROMPTS=true` and restart.
  Turn it off again afterwards.
- Events recorded before this change keep their text until they are deleted.
  Use **Delete all failed** and **Delete all successful** to clear them.

## Admin UI controls

- The **Webhook delivery queue** page now includes a **Delete** action next to
  each event. For pending events the confirmation dialogue explicitly states
  that the pending request will be cancelled.
- When all events are removed the table displays the existing empty-state
  message to confirm the queue is clear.

## Bulk cleanup for completed investigations

- Super admins can bulk-delete events that no longer require attention using
  the API or the admin UI.
- `DELETE /scheduler/webhooks?status=failed` removes all failed deliveries.
- `DELETE /scheduler/webhooks?status=succeeded` removes all successful
  deliveries.
- The admin console now surfaces **Delete all failed** and **Delete all
  successful** controls alongside the delivery queue filter. Each action
  displays a confirmation prompt, reports how many records were removed, and
  refreshes the table so administrators can see the updated queue.

These changes complement the retry workflow and keep the monitor focused on
actionable events while leaving a short retention period for successful
deliveries.
