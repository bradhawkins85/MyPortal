# SMS Gate Stage 3: Replying from a Ticket — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Technicians can send a public ticket reply as SMS (pictures as MMS) from the ticket reply box, see each SMS reply's delivery status with a Retry on failure, and the "Enable SMS for this ticket" checkbox is gone; MMS pictures (inbound and outbound) are linked to the reply they belong to.

**Architecture:** `ticket_attachments` gains a nullable `reply_id` so pictures belong to a reply as well as a ticket. A new service `app/services/sms_gate/ticket_replies.py` decides whether the reply box offers SMS, shrinks pictures to the MMS budget, sends through the stage-1 `send_message(..., source="ticket_reply")` in a background task, aggregates per-reply status from the encrypted `sms_messages` log, and retries failed recipients. The admin reply route (tickets pack) wires the toggle; a small router in the `sms_gateway` pack serves the status JSON and the Retry post; `app/static/js/ticket_reply_sms.js` enhances the toggle, warnings, polling and Retry.

**Tech Stack:** Python 3.11, FastAPI, Jinja2, Pillow (already a dependency), vanilla JS, pytest/pytest-asyncio, MySQL/SQLite migrations.

**Spec:** `docs/superpowers/specs/2026-12-08-sms-gate-two-way-messaging-design.md` — sections 5 (MMS attachments linked to the reply), 6, 8, 9, Constraints, Anti-goals. Earlier plans: `docs/superpowers/plans/2026-12-08-sms-gate-stage-1-messaging-core.md`, `docs/superpowers/plans/2026-12-08-sms-gate-stage-2-provisioning.md`.

**This is stage 3 of 4.** Stage 4: SMS inbox page.

## Global Constraints

- `.github/agents.md` applies: async code, type hints, parameterised SQL only (review every statement in touched files before each commit; `IN` lists bind each item and generate only `?` placeholders), CSRF on every state-changing form post (`parse_csrf_form`), regression tests, Swagger summary on every new API endpoint, `data-utc` for timestamps, no inline JS (the existing `onclick` in the reply status menu is not touched), no hard-coded colours (`var(--color-…)`, `var(--space-…)`), page JS in its own file, data via `data-*` attributes.
- Migration via `/new-migration` (`python3 .claude/skills/new-migration/next_number.py` → **631** at time of writing; rerun before creating). Header `-- phase: expand`, `compatible-from: *`, `compatible-to: *`, `maintenance: false`; idempotent; runs on MySQL and SQLite.
- Change log entry via `python3 .claude/skills/changelog-entry/new_entry.py Feature "…"`; never hand-written.
- `PACK.version` bumps: `tickets` 1.11.0 → **1.12.0**, `sms_gateway` 1.2.0 → **1.3.0**, `receive_sms` 1.3.1 → **1.4.0**.
- No SMS text, phone number or picture bytes in log lines or the webhook monitor: use `app.security.sms_crypto.redact_number` and exception type names only. The `sms_messages` log is written only through `app.repositories.sms_messages` (encrypted).
- SMS sending happens only through `app.services.sms_gate.sending.send_message`; nothing calls the custom-gateway path from the reply box. The toggle is offered only when the `sms-gateway` module is enabled **and** `sending.is_enabled()` **and** the ticket has at least one number in `ticket_sms.sms_contact_numbers(ticket["sms_contact"])`.
- Toggle default: on only when the ticket has numbers **and** `ticket_sms.is_sms_enabled(ticket["sms_enabled"])`; shown but off when numbers exist and SMS is off (owner decision 1a). Never shown/sent for internal notes.
- The SMS text is `app.services.modules._sms_plain_text(<sanitised reply html>)` (lazy import inside the function to avoid an import cycle).
- Pictures = attachments whose stored `mime_type` is one of `image/jpeg`, `image/png`, `image/gif`, `image/webp`, `image/heic`, `image/heif`. MMS budget **`MMS_MAX_TOTAL_BYTES = 1_048_576`** raw bytes for all pictures together.
- `sms_enabled` is never flipped by a migration. It becomes `1` when a technician sends an SMS reply, saves a *changed* non-empty SMS contact list in Ticket details, or an inbound SMS adds the first number (existing). `ticket.sms_enabled`, `ticket.sms`, `ticket.sms_numbers` keep their meaning.
- Existing automations are not touched; the change log and wiki tell the owner to switch off "send SMS on technician reply" automations.

## Review Focus

1. **Retry clicked twice (double-click, two tabs)** → exactly one resend; the second sees the recipient already `queued` and sends nothing. Test in Task 2 (`test_retry_twice_sends_once`).
2. **Ticket with numbers but SMS previously switched off** → toggle rendered unchecked; posting the reply without `sendSms` sends nothing and leaves `sms_enabled = 0`. Tests in Tasks 2 (`test_option_opted_out_defaults_off`) and 3 (`test_reply_without_toggle_keeps_opt_out`).
3. **Stale form or no JS posts `sendSms=1` with `isInternal=true`** → internal note saved, no SMS, no `sms_enabled` change. Test in Task 3 (`test_internal_note_never_sends_sms`).
4. **Encryption keys/passphrase missing while URL+credentials are set** (`is_enabled()` true, `require_config()` raises) → reply still saved, no background task, warning flash says it wasn't texted. Test in Task 3 (`test_sms_not_configured_still_saves_reply`).
5. **Picture that cannot be shrunk under budget (e.g. HEIC Pillow can't decode, or huge PNG)** → reply saved, one `failed` log row per recipient with the "too large" error, pill shows Failed with that error. Test in Task 2 (`test_too_large_pictures_record_failure`).

---

### Task 1: Link attachments to replies (inbound MMS and reply uploads) and show them in the timeline

**Files:**
- Create: `migrations/631_ticket_attachment_reply.sql` (via `/new-migration ticket_attachment_reply`)
- Modify: `app/repositories/ticket_attachments.py` (`create_attachment`, `get_attachment`, `list_attachments` select `reply_id`; new functions), `app/services/ticket_attachments.py` (`save_uploaded_file` ~220, `save_file_bytes` ~306), `app/features/tickets/admin_routes.py` (`admin_create_ticket_reply` ~2533: link inline + uploaded attachments), `app/features/receive_sms/routes.py` (`_save_attachments` ~300, `file_inbound_sms` ~327), `app/features/receive_sms/__init__.py` (version 1.4.0), `app/main.py` (`_render_ticket_detail` ~12436–12470: group attachments per reply), `app/templates/admin/ticket_detail.html` (timeline body after `data-timeline-message-content`, ~2055), `app/static/css/app.css` (`.timeline__attachments` near the other `.timeline__*` rules)
- Test: `tests/test_ticket_attachment_reply_link.py` (new); keep `tests/test_receive_sms_filing.py`, `tests/test_receive_sms_feature_pack.py`, `tests/test_admin_ticket_detail.py` passing

**Interfaces:**
- Produces:
  - Column `ticket_attachments.reply_id INT NULL` + index `idx_ticket_attachments_reply (reply_id)`; no foreign key (replies can be moved by split/merge or deleted; a dangling id simply groups nowhere).
  - `attachments_repo.create_attachment(..., reply_id: int | None = None)`
  - `async def link_to_reply(attachment_ids: Sequence[int], reply_id: int) -> None` — no-op on empty input; `UPDATE ticket_attachments SET reply_id = ? WHERE id IN (?, …)`.
  - `async def list_reply_attachments(reply_id: int) -> list[dict[str, Any]]` — same columns as `list_attachments`, ordered `id ASC`.
  - `attachments_service.save_uploaded_file(..., reply_id: int | None = None)` and `save_file_bytes(..., reply_id: int | None = None)` pass it through.
  - `FiledSMS.reply_id` is now set for **created** tickets too: the id of the first public reply from `tickets_repo.list_replies(ticket_id, include_internal=False)` (the initial reply `create_ticket` records), else `None`.
  - Template context: each entry of `ticket_replies` carries `attachments: list[dict]` (formatted like `ticket_attachments`).

- [ ] **Step 1: Write failing tests** in `tests/test_ticket_attachment_reply_link.py`:
  - `test_migration_adds_reply_id`: file `migrations/631_ticket_attachment_reply.sql` contains `-- phase: expand`, `ADD COLUMN IF NOT EXISTS reply_id INT NULL`, `CREATE INDEX IF NOT EXISTS idx_ticket_attachments_reply`.
  - `test_link_to_reply_binds_each_id`: capture `db.execute`; `link_to_reply([4, 5], 9)` → SQL ends `WHERE id IN (?, ?)`, params `(9, 4, 5)`; `link_to_reply([], 9)` executes nothing.
  - `test_save_file_bytes_passes_reply_id`: with `create_attachment` mocked, `save_file_bytes(3, contents=<png bytes>, original_filename="a.png", mime_type="image/png", access_level="closed", uploaded_by_user_id=None, reply_id=11)` → `create_attachment` awaited with `reply_id=11`.
  - `test_inbound_mms_append_links_reply`: reuse the fixtures of `tests/test_receive_sms_filing.py`; appended MMS → `save_file_bytes` awaited with `reply_id=<created reply id>`.
  - `test_inbound_mms_new_ticket_links_initial_reply`: new ticket path, `list_replies` returns `[{"id": 70, …}]` → `save_file_bytes(..., reply_id=70)` and `FiledSMS.reply_id == 70`.
  - `test_admin_reply_links_uploads_and_inline_images`: pattern of `tests/test_admin_ticket_detail.py` ~line 460; `create_reply` returns `{"id": 81}`, `persist_inline_images_for_ticket_body` returns `(body, [{"id": 5}])` → `save_uploaded_file` awaited with `reply_id=81` and `link_to_reply([5], 81)` awaited.
  - `test_timeline_renders_reply_attachments`: render the template fragment check — `app/templates/admin/ticket_detail.html` contains `reply.attachments` and `data-reply-attachments`.
- [ ] **Step 2: Run** `pytest tests/test_ticket_attachment_reply_link.py -q` — FAIL.
- [ ] **Step 3: Implement.** Create the migration with `/new-migration`. In the reply route, call `link_to_reply` for the inline attachment ids only when `created_reply` has an id (tests mock `create_reply` returning `None`). In `_render_ticket_detail`, build `{reply_id: [formatted…]}` from the already-loaded `formatted_attachments` (no new query) and set `"attachments"` on each enriched reply. Timeline markup: `<ul class="timeline__attachments" data-reply-attachments aria-label="Attachments">` with one `<li>` per file — images as a 64 px thumbnail (`/api/tickets/{{ ticket.id }}/attachments/{{ a.id }}/download?preview=true`, `alt` = original filename, `loading="lazy"`), others as a link with the filename; CSS uses `var(--space-…)`, `var(--radius-…)`, `var(--color-border)`.
- [ ] **Step 4: Run** `pytest tests/test_ticket_attachment_reply_link.py tests/test_receive_sms_filing.py tests/test_receive_sms_feature_pack.py tests/test_sms_gate_webhook.py tests/test_admin_ticket_detail.py -q` — PASS.
- [ ] **Step 5: SQL review and commit** `git commit -m "Link ticket attachments and MMS pictures to the reply they belong to"`.

### Task 2: Ticket-reply SMS service (offer, pictures, background send, status, retry)

**Files:**
- Create: `app/services/sms_gate/ticket_replies.py`
- Modify: `app/repositories/sms_messages.py` (new list function; extract the decrypt loop of `get_message` into `_decrypt_row(row) -> dict`)
- Test: `tests/test_sms_gate_ticket_replies.py`, extend `tests/test_sms_messages_repository.py`

**Interfaces:**
- Consumes: stage 1 `send_message`, `SendResult`, `is_enabled` (`app/services/sms_gate/sending.py`), `require_config`/`SMSGateNotConfigured` (`config.py`), `OutboundAttachment` (`client.py`); Task 1 `attachments_repo.get_attachment`, `list_reply_attachments`; `attachments_service.attachment_path(attachment) -> Path`; `modules_service.get_module("sms-gateway")`; `ticket_sms.sms_contact_numbers`, `ticket_sms.is_sms_enabled`.
- Produces (`app/repositories/sms_messages.py`):
  - `async def list_ticket_reply_messages(ticket_id: int) -> list[dict[str, Any]]` — outbound rows with `ticket_id = ?` and `ticket_reply_id IS NOT NULL`, decrypted like `get_message`, ordered `id ASC`.
- Produces (`app/services/sms_gate/ticket_replies.py`):
  - `MMS_MAX_TOTAL_BYTES = 1_048_576`; `IMAGE_MIME_TYPES: frozenset[str]` (Global Constraints list)
  - `class MMSTooLarge(ValueError)`
  - `@dataclass(frozen=True) ReplySMSOption: available: bool; numbers: tuple[str, ...]; default_on: bool`
  - `async def reply_sms_option(ticket: Mapping[str, Any]) -> ReplySMSOption`
  - `def split_pictures(attachments: Sequence[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]` — `(pictures, not_sent)` by `mime_type`.
  - `def shrink_pictures(pictures: Sequence[OutboundAttachment], *, budget: int = MMS_MAX_TOTAL_BYTES) -> list[OutboundAttachment]`
  - `async def send_reply_sms(*, ticket_id: int, reply_id: int, text: str, phone_numbers: Sequence[str], attachment_ids: Sequence[int], sent_by_user_id: int | None) -> SendResult`
  - `def schedule_reply_sms(*, ticket_id: int, reply_id: int, text: str, phone_numbers: Sequence[str], attachment_ids: Sequence[int], sent_by_user_id: int | None) -> asyncio.Task[None]`
  - `@dataclass(frozen=True) ReplySMSRecipient: phone_number: str; state: Literal["sending", "sent", "delivered", "failed"]; error: str | None; at: datetime | None`
  - `@dataclass(frozen=True) ReplySMSStatus: reply_id: int; state: Literal["sending", "sent", "delivered", "failed"]; label: str; variant: Literal["info", "neutral", "success", "danger"]; error: str | None; can_retry: bool; recipients: tuple[ReplySMSRecipient, ...]`
  - `async def reply_sms_statuses(ticket_id: int) -> dict[int, ReplySMSStatus]`
  - `async def retry_reply_sms(*, ticket_id: int, reply_id: int, sent_by_user_id: int | None) -> SendResult | None`
- Behaviour:
  - `reply_sms_option`: `available` = module `sms-gateway` enabled and `is_enabled()` and numbers non-empty; `default_on` = `available and is_sms_enabled(ticket.get("sms_enabled"))`.
  - `shrink_pictures`: if the total ≤ budget return the list unchanged. Otherwise each picture gets `budget // len(pictures)`; a picture already under its share is kept as is; a larger one is opened with Pillow (`ImageOps.exif_transpose`, convert to RGB), re-encoded as JPEG trying longest edge `1600, 1280, 1024, 800, 640, 480` × quality `80, 65` until it fits; the result is renamed to `<stem>.jpg`, `image/jpeg`. Undecodable or still over its share → `MMSTooLarge`. GIF animation is not preserved.
  - `send_reply_sms`: loads each attachment id with `get_attachment`, keeps pictures (`split_pictures`), reads bytes from `attachment_path` and runs `shrink_pictures` via `asyncio.to_thread`. On `MMSTooLarge` or an unreadable file: for each number `create_message(direction="outbound", status="failed", source="ticket_reply", ticket_id, ticket_reply_id, sent_by_user_id, body=text, media_count=len(pictures))` then `update_status(id, status="failed", error=TOO_LARGE_ERROR)`; returns `SendResult("failed", None, ids, TOO_LARGE_ERROR)` where `TOO_LARGE_ERROR = "The pictures are too large to send by MMS, even after resizing (limit about 1 MB)."`. Otherwise `send_message(phone_numbers=…, text=…, source="ticket_reply", attachments=…, ticket_id=…, ticket_reply_id=…, sent_by_user_id=…)`.
  - `schedule_reply_sms`: `asyncio.create_task` kept in a module-level `set` until done (pattern: `app/services/call_recordings.py::_spawn_ticket_task`); any exception is logged with `error=type(exc).__name__`, `ticket_id`, `reply_id` only.
  - `reply_sms_statuses`: group `list_ticket_reply_messages(ticket_id)` by `ticket_reply_id`, keep the **latest row per `phone_fingerprint`**; map `queued→sending`; aggregate: any failed → `failed` / "SMS failed" / `danger`; else any sending → `sending` / "SMS sending" / `info`; else any sent → `sent` / "SMS sent" / `neutral`; else `delivered` / "SMS delivered" / `success`. `error` = first failed recipient's error, or `"SMS could not be read"` when a row has `decrypt_error`. `can_retry` = state is `failed`.
  - `retry_reply_sms`: under `db.acquire_lock(f"sms_reply_retry_{reply_id}"[:64], timeout=30)`, recompute the latest rows for that reply (must belong to `ticket_id`); recipients whose latest row is `failed` are resent with the text from that row and the reply's picture ids from `list_reply_attachments(reply_id)`, via `send_reply_sms` (awaited, not scheduled, so the lock covers row creation). No failed recipient → `None`.

- [ ] **Step 1: Write failing tests** (monkeypatch repos/`send_message`; make test images with Pillow in memory):
  - `test_option_available_and_default_on` (module enabled, configured, `sms_contact="0400111222"`, `sms_enabled=1` → `available`, `default_on`, `numbers == ("0400111222",)`).
  - `test_option_opted_out_defaults_off` (`sms_enabled=0` → `available is True`, `default_on is False`).
  - `test_option_hidden_without_numbers_or_module` (no numbers; module disabled; `is_enabled()` false → `available is False`).
  - `test_split_pictures_by_mime` (png + pdf → one each).
  - `test_shrink_keeps_small_pictures_unchanged` and `test_shrink_resizes_large_png_to_jpeg` (random-noise 3000×3000 PNG > 1 MiB → result ≤ budget, `content_type == "image/jpeg"`, name ends `.jpg`).
  - `test_too_large_pictures_record_failure` (`shrink_pictures` raises → `send_message` not called; two numbers → two `create_message(status="failed", source="ticket_reply")` + `update_status(error=TOO_LARGE_ERROR)`; result `status == "failed"`).
  - `test_send_reply_sms_passes_reply_ids_and_pictures` (`send_message` awaited with `source="ticket_reply"`, `ticket_reply_id=81`, one `OutboundAttachment` for the png, none for the pdf).
  - `test_statuses_aggregate_latest_per_number` (number A failed then queued again, B delivered → `sending`; all delivered → `delivered`/`success`; one failed with error "SMS Gate unreachable" → `failed`, `error` set, `can_retry`).
  - `test_retry_resends_only_failed_numbers` and `test_retry_twice_sends_once` (fake repo where the first retry writes a queued row; two sequential retries → `send_message` awaited once).
  - Repository: `test_list_ticket_reply_messages_decrypts_and_binds` (SQL has `ticket_id = ?`, params `("outbound", 12)` or equivalent order; body decrypted).
- [ ] **Step 2: Run** `pytest tests/test_sms_gate_ticket_replies.py tests/test_sms_messages_repository.py -q` — FAIL.
- [ ] **Step 3: Implement** the repository function and the service as specified.
- [ ] **Step 4: Run** the same command plus `tests/test_sms_gate_sending.py` — PASS.
- [ ] **Step 5: SQL review and commit** `git commit -m "Add ticket-reply SMS service with MMS picture resizing, status and retry"`.

### Task 3: "Send as SMS" in the reply box

**Files:**
- Create: `app/static/js/ticket_reply_sms.js`
- Modify: `app/features/tickets/admin_routes.py` (`admin_create_ticket_reply`), `app/features/tickets/__init__.py` (version 1.12.0), `app/main.py` (`_render_ticket_detail` extra context ~12910), `app/templates/admin/ticket_detail.html` (reply form: `.ticket-reply-context` ~1556, `.ticket-reply-flags` ~1690, script tags ~2408), `app/static/css/app.css` (`.ticket-reply-sms…` next to `.ticket-reply-flags` ~14573)
- Test: `tests/test_ticket_reply_sms_route.py` (new)

**Interfaces:**
- Consumes: Task 2 `reply_sms_option`, `split_pictures`, `schedule_reply_sms`; `config.require_config`, `SMSGateNotConfigured`; Task 1 attachment ids/linking.
- Produces: template context `ticket_reply_sms: ReplySMSOption`; form field `sendSms=1`.
- Route behaviour (after the reply, attachments and events are saved, inside the existing `try`):
  - `send_sms` = `sendSms` in `{"1","true","on","yes"}` **and not** `is_internal`.
  - If `send_sms`: `option = await reply_sms_option(ticket)`; if not `option.available` → warning flash "Reply posted, but it wasn't sent by SMS: this ticket has no SMS numbers or SMS Gate isn't set up." Else `require_config()`; on `SMSGateNotConfigured` → warning flash "Reply posted, but it wasn't sent by SMS: SMS Gate isn't fully set up." Else text = `_sms_plain_text(sanitized_body.html)`; pictures/not_sent from `split_pictures(inline + uploaded attachments)`; if text is empty and there are no pictures → warning flash "Reply posted, but there was nothing to send by SMS." Otherwise `schedule_reply_sms(...)` with all attachment ids, set `sms_enabled=1` via `tickets_repo.update_ticket` when the ticket had it off, success flash "Reply posted and sending by SMS." — with not-sent files appended: " These files stay on the ticket only: a.pdf, b.docx." Existing attachment-failure wording is kept and combined.
- Template (inside `.ticket-reply-flags`, before the internal-note checkbox, only `{% if ticket_reply_sms and ticket_reply_sms.available %}`):

```html
<div class="form-field ticket-reply-sms" data-reply-sms>
  <label class="toggle" for="ticket-reply-send-sms">
    <input type="checkbox" id="ticket-reply-send-sms" name="sendSms" value="1"
      aria-describedby="ticket-reply-sms-help" data-reply-sms-toggle
      {% if ticket_reply_sms.default_on %}checked{% endif %} />
    <span>Send as SMS</span>
  </label>
  <p class="form-help" id="ticket-reply-sms-help">…</p>
  <p class="form-help ticket-reply-sms__warning" role="status" aria-live="polite" data-reply-sms-skipped hidden></p>
</div>
```

  Help copy: default on → "Texts this reply to {{ numbers | join(', ') }}. Pictures go as a picture message; formatting is removed." Default off → "SMS was switched off for this ticket. Turn this on to text this reply to {{ numbers | join(', ') }}." Not marked `data-ticket-reply-cache-field` (the default always comes from the ticket). The context line gets `data-reply-channel` on the Channel `<span>`, server-rendered as "Email and SMS" when `default_on`.
- JS (`ticket_reply_sms.js`, IIFE, no globals): when `isInternal` is checked, hide `[data-reply-sms]` and set the toggle `disabled` (restore previous checked state when unticked); update `[data-reply-channel]` text ("Email" / "Email and SMS"); on `#ticket-reply-attachments` change or toggle change, list selected files whose `type` does not start with `image/` in `[data-reply-sms-skipped]` ("Won't go by SMS (stays on the ticket): a.pdf") and hide it when none or toggle off. Must not break when the toggle is absent.

- [ ] **Step 1: Write failing tests** in `tests/test_ticket_reply_sms_route.py` (copy the request/monkeypatch pattern of `tests/test_admin_ticket_detail.py` ~line 660; patch `ticket_replies.reply_sms_option`, `schedule_reply_sms`, `require_config`):
  - `test_send_as_sms_schedules_send_and_enables_sms` (`sendSms=1`, ticket `sms_enabled=0` with numbers, upload png + pdf → `schedule_reply_sms` called with `reply_id=81`, text from body, numbers from option; `update_ticket(…, sms_enabled=1)`; flash cookie/message mentions the pdf).
  - `test_reply_without_toggle_keeps_opt_out` (no `sendSms` → not scheduled, `update_ticket` not called with `sms_enabled`).
  - `test_internal_note_never_sends_sms` (`sendSms=1`, `isInternal=true` → not scheduled).
  - `test_sms_not_configured_still_saves_reply` (`require_config` raises → 303 redirect, reply created, not scheduled).
  - `test_nothing_to_send` (body whose plain text is empty, no pictures → not scheduled).
  - `test_template_has_send_as_sms_toggle`: template contains `name="sendSms"`, `data-reply-sms-toggle`, `ticket_reply_sms.default_on`, and `ticket_reply_sms.js`; the JS file contains `isInternal` and `data-reply-sms-skipped`.
- [ ] **Step 2: Run** `pytest tests/test_ticket_reply_sms_route.py -q` — FAIL.
- [ ] **Step 3: Implement** the route changes, `_render_ticket_detail` context (`"ticket_reply_sms": await ticket_replies.reply_sms_option(ticket)`, wrapped so a failure logs and yields `None`), template, JS, CSS (`.ticket-reply-sms`, `.ticket-reply-sms__warning` using `var(--color-warning…)` tokens present in `app.css`).
- [ ] **Step 4: Run** `pytest tests/test_ticket_reply_sms_route.py tests/test_admin_ticket_detail.py tests/test_ticket_reply_assignments.py tests/test_ticket_reply_cache.py tests/test_ticket_reply_email_recipient_choice.py -q` — PASS.
- [ ] **Step 5: SQL review and commit** `git commit -m "Add Send as SMS to the ticket reply box"`.

### Task 4: SMS status pills, polling endpoint and Retry

**Files:**
- Create: `app/features/sms_gateway/ticket_replies.py`
- Modify: `app/features/sms_gateway/__init__.py` (add router, version 1.3.0, description mentions ticket-reply status), `app/main.py` (`_render_ticket_detail`: `"ticket_reply_sms_statuses"`), `app/templates/admin/ticket_detail.html` (timeline header badge span ~1975–2012; failed notice in `.timeline__body`), `app/static/js/ticket_reply_sms.js`, `app/static/css/app.css` (`.timeline__sms-error`)
- Test: `tests/test_sms_gate_reply_status_routes.py` (new), `tests/test_sms_gateway_feature_pack.py` (version)

**Interfaces:**
- Consumes: Task 2 `reply_sms_statuses`, `retry_reply_sms`, `ReplySMSStatus`.
- Produces (`app/features/sms_gateway/ticket_replies.py`, router with `dependencies=[Depends(require_module_enabled("sms-gateway"))]` from `app.api.dependencies.modules`):
  - `GET /api/tickets/{ticket_id}/sms-status`, `tags=["SMS Gate"]`, summary "SMS delivery status of a ticket's replies", dependency `require_helpdesk_technician`; 404 when the ticket doesn't exist; response model `TicketReplySMSStatusResponse{replies: list[ReplySMSStatusModel{reply_id, state, label, variant, error, can_retry, recipients: list[{phone_number, state, error, at (ISO UTC or null)}]}]}`.
  - `POST /admin/tickets/{ticket_id}/replies/{reply_id}/sms/retry` (`include_in_schema=False`): `_main()._require_helpdesk_page`, `parse_csrf_form`, reply must belong to the ticket (`tickets_repo.get_reply_by_id(reply_id)["ticket_id"] == ticket_id`, else 404). Calls `retry_reply_sms`; with `Accept: application/json` returns `{"status": "queued" | "failed" | "nothing_to_retry", "message": …}`, otherwise `flash_redirect(f"/admin/tickets/{ticket_id}#reply-{reply_id}", …)` ("Sending the SMS again." / "Nothing to retry." / "The SMS failed again: <error>"). `SMSGateNotConfigured` → 503 JSON or warning flash "SMS Gate isn't set up."
- Template: in the header badge group, `{% set sms_status = ticket_reply_sms_statuses.get(reply.id) if ticket_reply_sms_statuses else none %}` → `<span class="status status--{{ sms_status.variant }}" data-reply-sms-status data-reply-id="{{ reply.id }}" data-state="{{ sms_status.state }}" title="<per-recipient lines>">{{ sms_status.label }}</span>`. When `sms_status.state == 'failed'`, in `.timeline__body`: `<div class="timeline__sms-error" role="status" aria-live="polite" data-reply-sms-error data-reply-id="…"><span>{{ sms_status.error }}</span><form method="post" action="/admin/tickets/{{ ticket.id }}/replies/{{ reply.id }}/sms/retry" data-reply-sms-retry>` + `_csrf` hidden input + `<button type="submit" class="button button--small button--secondary">Retry</button></form></div>`. The page root passes the status URL with `data-reply-sms-status-url="/api/tickets/{{ ticket.id }}/sms-status"` on the timeline container.
- JS additions: while any `[data-reply-sms-status]` has `data-state` `sending` or `sent`, poll the status URL every 10 s (pause while `document.hidden`, stop after 10 minutes), update pill text/variant class/`data-state`/`title`, and show/hide the error notice; Retry forms submit via `fetch(form.action, {method: "POST", body: new FormData(form), headers: {Accept: "application/json"}})`, disable the button while in flight, set the pill to "SMS sending", restart polling, show the message via `window.__portalToast` when present. Without JS the form posts and redirects.

- [ ] **Step 1: Write failing tests:**
  - `test_status_endpoint_returns_reply_statuses` (FastAPI `TestClient` on the router with `require_helpdesk_technician` and module dependency overridden; patched `reply_sms_statuses` → JSON with `reply_id`, `state`, `variant`, `recipients`).
  - `test_status_endpoint_404_for_missing_ticket`.
  - `test_retry_post_requires_reply_on_ticket` (reply belongs to ticket 99 → 404; `retry_reply_sms` not called).
  - `test_retry_post_json_and_redirect` (JSON accept → `{"status": "queued"}`; plain form → 303 to `/admin/tickets/12#reply-81`).
  - `test_retry_not_configured_returns_503`.
  - `test_timeline_template_has_sms_pill_and_retry`: template contains `data-reply-sms-status`, `data-reply-sms-retry`, `name="_csrf"` inside the retry form, `data-reply-sms-status-url`.
  - `tests/test_sms_gateway_feature_pack.py`: version `1.3.0`, the new router's paths are registered.
- [ ] **Step 2: Run** `pytest tests/test_sms_gate_reply_status_routes.py tests/test_sms_gateway_feature_pack.py -q` — FAIL.
- [ ] **Step 3: Implement** the router, pack registration, render context (`await ticket_replies.reply_sms_statuses(ticket_id)` wrapped so a failure logs and yields `{}`), template, JS and CSS.
- [ ] **Step 4: Run** `pytest tests/test_sms_gate_reply_status_routes.py tests/test_sms_gateway_feature_pack.py tests/test_sms_gate_ticket_replies.py tests/test_admin_ticket_detail.py tests/test_ticket_detail_realtime_refresh.py -q` — PASS.
- [ ] **Step 5: SQL review and commit** `git commit -m "Show SMS delivery status on ticket replies with Retry"`.

### Task 5: Remove "Enable SMS for this ticket", docs and change log

**Files:**
- Modify: `app/templates/admin/ticket_detail.html` (delete the `form-field--checkbox` block with `smsEnabledPresent`/`smsEnabled`, ~563–576; update the SMS contact help text), `app/features/tickets/admin_routes.py` (`admin_update_ticket_details` ~1679–1681 and ~1928–1929), `app/services/ticket_sms.py` (module docstring wording), `docs/wiki/integrations/SMS Gate.md` (new "Reply by SMS from a ticket" section; update "Switch off … automations"), `changes/<guid>.json` (helper)
- Test: `tests/test_admin_ticket_detail.py` (replace the two `smsEnabledPresent` tests ~604–637), `tests/test_ticket_sms_contact.py` (`test_ticket_details_form_has_sms_fields` ~170)

**Interfaces:**
- Produces: Ticket details no longer reads `smsEnabledPresent`/`smsEnabled` (posted values are ignored). When `smsContact` is posted and its normalised value is non-empty and differs from the stored `ticket["sms_contact"]` (compare `ticket_sms.normalise_sms_contact` of both, `ValueError` on the stored value → treat as different), `update_fields["sms_enabled"] = 1`. Clearing the numbers leaves `sms_enabled` unchanged.
- SMS contact help copy: "One or more mobile numbers, separated by commas. Texts from these numbers are added to this ticket when the sender isn't a MyPortal contact, and replies can be sent to them by SMS."

- [ ] **Step 1: Rewrite/add tests:**
  - `test_admin_update_ticket_details_new_sms_contact_enables_sms` (stored `sms_contact=None`, `sms_enabled=0`, post `smsContact="+61 400 000 000"` → `sms_contact == "+61400000000"`, `sms_enabled == 1`).
  - `test_admin_update_ticket_details_unchanged_contact_keeps_opt_out` (stored `"+61400000000"`, `sms_enabled=0`, post same number formatted differently → `"sms_enabled" not in fields`).
  - `test_admin_update_ticket_details_ignores_legacy_sms_enabled_fields` (post `smsEnabledPresent=1` with no `smsEnabled` and unchanged contact → `"sms_enabled" not in fields`).
  - `test_ticket_details_form_has_sms_fields`: `'name="smsContact"' in template`, `'name="smsEnabled"' not in template`, `"Enable SMS for this ticket" not in template`, `"smsEnabledPresent" not in template`; automation-flow assertions unchanged.
- [ ] **Step 2: Run** `pytest tests/test_admin_ticket_detail.py tests/test_ticket_sms_contact.py -q` — new tests FAIL.
- [ ] **Step 3: Implement** the template/route changes; write the wiki section (when the toggle appears, default on/off rule, pictures as MMS with the ~1 MB limit and automatic resizing, non-image files stay on the ticket, status pills and Retry, that switching SMS off is no longer a checkbox — leave the toggle off instead) and reword the automations section to "SMS replies are now sent from the ticket reply box; turn off any automation that sends an SMS when a technician replies, or customers get each reply twice". Then run `python3 .claude/skills/changelog-entry/new_entry.py Feature "Reply to a ticket by SMS: turn on Send as SMS in the reply box to text the reply (pictures go as MMS) and see when it is delivered — switch off any automation that texts technician replies so customers don't get them twice."`
- [ ] **Step 4: Run** the stage's full set: `pytest tests/test_ticket_attachment_reply_link.py tests/test_sms_gate_ticket_replies.py tests/test_ticket_reply_sms_route.py tests/test_sms_gate_reply_status_routes.py tests/test_admin_ticket_detail.py tests/test_ticket_sms_contact.py tests/test_sms_messages_repository.py tests/test_sms_gate_sending.py tests/test_sms_gate_webhook.py tests/test_receive_sms_filing.py tests/test_receive_sms_feature_pack.py tests/test_sms_gateway_feature_pack.py tests/test_sms_automation_context.py tests/test_ticket_reply_assignments.py tests/test_change_log_service.py -q` — all PASS.
- [ ] **Step 5: Final SQL review of every touched file, then commit** `git commit -m "Remove the Enable SMS checkbox; document replying by SMS"`.
