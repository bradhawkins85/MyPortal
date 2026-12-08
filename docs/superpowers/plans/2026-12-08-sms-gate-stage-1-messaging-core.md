# SMS Gate Stage 1: Encrypted Messaging Core — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** MyPortal sends SMS/MMS through a self-hosted SMS Gate server with end-to-end encryption, receives signed SMS/MMS webhooks from the phone into tickets, and keeps an encrypted log of every message and its delivery status.

**Architecture:** A small `app/services/sms_gate/` package holds the E2E codec, an httpx API client and the outbound send service. A dedicated key ring (`app/security/sms_crypto.py`) encrypts the new `sms_messages` log. The Tasker filing code in `app/features/receive_sms/routes.py` is refactored into a reusable `file_inbound_sms()`; a new signed webhook route in the `sms_gateway` feature pack feeds it. Existing senders (automation "Send SMS" action, `app/services/sms.py`) route through the new send service when SMS Gate is configured.

**Tech Stack:** Python 3.11, FastAPI, httpx, `cryptography` (AES-GCM, AES-CBC, PBKDF2, HMAC), pytest/pytest-asyncio, MySQL/SQLite migrations.

**Spec:** `docs/superpowers/specs/2026-12-08-sms-gate-two-way-messaging-design.md` (sections 4, 5, 7 (log only), 9, and "Verified against SMS Gate source").

**This is stage 1 of 4.** Later plans, written after this one lands: 2 — installer/upgrade provisioning of the server, worker, dashboard and keys; 3 — ticket reply box "Send as SMS" + MMS and removing the "Enable SMS" checkbox; 4 — SMS inbox page.

## Global Constraints

- Follow `.github/agents.md`: async code, parameterised SQL only (review every statement touched), type hints, CSRF untouched for the webhook (it is an API path with signature auth), regression tests, `.env.example` documents every new variable.
- Migration via `/new-migration` (next free number at time of writing: **630**); header `phase: expand`, idempotent, runs on MySQL and SQLite.
- Change log entry via `/changelog-entry` (Feature), never hand-written.
- Bump `PACK.version`: `sms_gateway` 1.0.0 → **1.1.0**, `receive_sms` 1.2.0 → **1.3.0**.
- No SMS text, phone number or MMS bytes may be written in plaintext to `sms_messages`, `webhook_events`, the incoming-webhook log, or log lines. Log the fingerprint's first 12 hex characters or the number's last 3 digits.
- If `SMS_ENCRYPTION_KEYS`/`SMS_ENCRYPTION_ACTIVE_KEY_ID`/`SMS_FINGERPRINT_KEY` are missing or invalid, SMS Gate sending and the SMS Gate webhook refuse to work (clear error / 503); nothing falls back to plaintext.
- Never send the E2E passphrase to the SMS Gate server (no `encryption.passphrase` settings call).
- SMS Gate API base: `{SMS_GATE_URL}/api/3rdparty/v1` with HTTP Basic auth.
- Webhook signature: `X-Signature` = lowercase hex HMAC-SHA256(key=`SMS_GATE_WEBHOOK_SIGNING_KEY` UTF-8, msg=raw body text + `X-Timestamp`); reject when the timestamp is more than **300 s** from now.
- E2E format: `$aes-256-cbc/pbkdf2-sha1$i=<n>$<b64 salt>$<b64 ct>`, PBKDF2-HMAC-SHA1 32-byte key, IV = 16-byte salt, PKCS7. Use **i=75000** when encrypting.
- Email-intake convention for inbound attachments: `access_level="closed"`, `uploaded_by_user_id=None`.
- New environment variables (all in `Settings`, `.env.example` and the onboarding wizard's `sms_gateway` feature): `SMS_GATE_URL`, `SMS_GATE_USERNAME`, `SMS_GATE_PASSWORD` (secret), `SMS_GATE_WEBHOOK_SIGNING_KEY` (secret), `SMS_GATE_E2E_PASSPHRASE` (secret), `SMS_ENCRYPTION_KEYS` (secret, `id:base64-32-bytes[,…]`), `SMS_ENCRYPTION_ACTIVE_KEY_ID`, `SMS_FINGERPRINT_KEY` (secret, base64 32 bytes, never rotated).
- Plan decision (differs from spec §4 wording): SMS Gate credentials live in the environment file (edited with the onboarding wizard, picked up by workers within ~10 s), not in the integration module's DB settings, because the modules page has no settings form and this keeps secrets out of the database. The existing `sms-gateway` module stays the on/off switch and is renamed **SMS Gate**; `SMS_GATEWAY_URL`/`SMS_GATEWAY_AUTH` keep working as "custom gateway" mode when `SMS_GATE_URL` is empty.

## Review Focus

1. **The same webhook delivered twice at the same moment** (phone retry racing the first attempt) → filed exactly once; second gets 200 `duplicate`. Test in Task 6.
2. **Status event uses a differently formatted number than the send** (`+61400…` vs `0400…`) → still updates the right log row (fingerprint of digits; match by gateway message id, fall back to the only row for that id). Test in Task 6.
3. **MMS whose picture is not inline and the server fetch fails** → nothing filed, 502 returned so the phone retries; no half-filed ticket. Test in Task 6.
4. **SMS encryption keys missing at runtime** → send raises `SMSGateNotConfigured`, webhook returns 503, nothing written in plaintext. Tests in Tasks 1, 4 and 6.
5. **Emoji / non-Latin text and empty-text MMS** → round-trips through E2E and log encryption; picture-only MMS files as "Picture message". Tests in Tasks 1, 3 and 5.

---

### Task 1: SMS key ring and phone fingerprints

**Files:**
- Create: `app/security/sms_crypto.py`
- Modify: `app/core/config.py` (add fields next to `vault_keys`, ~line 145), `.env.example` (new "SMS Gate" block next to the `SMS_GATEWAY_*` lines ~257)
- Test: `tests/test_sms_crypto.py`

**Interfaces:**
- Produces:
  - `class SMSCryptoNotConfigured(RuntimeError)`
  - `def ensure_configured() -> None`
  - `def encrypt_text(plaintext: str, *, purpose: str, record_id: str) -> str` — returns `"v1:<key_id>:<b64 nonce>:<b64 ciphertext>"`
  - `def decrypt_text(token: str, *, purpose: str, record_id: str) -> str`
  - `def phone_fingerprint(number: str) -> str` — 64 hex chars, HMAC-SHA256(`SMS_FINGERPRINT_KEY`, digits of number). Use `app.repositories.phone_contacts.phone_digits`; numbers that differ only by a leading national `0` vs country code are **not** merged (out of scope).
  - `def redact_number(number: str) -> str` — `"…" + last 3 digits`
  - Settings fields: `sms_encryption_keys: str`, `sms_encryption_active_key_id: str`, `sms_fingerprint_key: str`, `sms_gate_url: str`, `sms_gate_username: str`, `sms_gate_password: str`, `sms_gate_webhook_signing_key: str`, `sms_gate_e2e_passphrase: str` (all default `""`, aliases = the env names in Global Constraints).

- [ ] **Step 1: Write the failing tests** in `tests/test_sms_crypto.py` using a fixture that monkeypatches `get_settings()` with `sms_encryption_keys="k1:<b64 32 bytes>,k0:<b64 32 bytes>"`, `sms_encryption_active_key_id="k1"`, `sms_fingerprint_key=<b64 32 bytes>`:
  - `test_round_trip_unicode`: `decrypt_text(encrypt_text("Printer 日本語 🙂", purpose="body", record_id="abc"), purpose="body", record_id="abc") == "Printer 日本語 🙂"`; token starts with `"v1:k1:"`.
  - `test_wrong_record_id_fails`: decrypting with `record_id="other"` raises `ValueError`.
  - `test_old_key_still_decrypts`: a token made while `k0` was active decrypts after `k1` becomes active.
  - `test_missing_keys_raise`: with `sms_encryption_keys=""`, `ensure_configured()` and `encrypt_text(...)` raise `SMSCryptoNotConfigured`.
  - `test_fingerprint_ignores_formatting`: `phone_fingerprint("+61 400 123 456") == phone_fingerprint("61400123456")`, length 64, and differs from `phone_fingerprint("+61400123457")`.
  - `test_redact_number`: `redact_number("+61 400 123 456") == "…456"`.
- [ ] **Step 2: Run** `pytest tests/test_sms_crypto.py -q` — expect FAIL (module not found).
- [ ] **Step 3: Implement** `app/security/sms_crypto.py` with AES-256-GCM (`cryptography.hazmat.primitives.ciphers.aead.AESGCM`), 12-byte random nonce, associated data `f"myportal-sms-v1|{purpose}|{record_id}"`. Parse the key ring the same way as `app/security/vault.py::_decode_keyring` (32-byte keys, `key-id:base64`). Wrap `InvalidTag` as `ValueError`. Add the Settings fields and the `.env.example` block (each variable with a one-line purpose; note "generated by the installer from stage 2; until then generate with `python3 -c 'import os,base64;print(base64.b64encode(os.urandom(32)).decode())'`").
- [ ] **Step 4: Run** `pytest tests/test_sms_crypto.py -q` — expect PASS.
- [ ] **Step 5: Commit** `git add app/security/sms_crypto.py app/core/config.py .env.example tests/test_sms_crypto.py && git commit -m "Add SMS encryption key ring and phone fingerprints"`

### Task 2: Encrypted SMS message log

**Files:**
- Create: `migrations/630_sms_messages.sql` (via `/new-migration sms_messages`; use the number it gives), `app/repositories/sms_messages.py`
- Test: `tests/test_sms_messages_repository.py`

**Interfaces:**
- Consumes: Task 1 `encrypt_text`, `decrypt_text`, `phone_fingerprint`.
- Produces (`app/repositories/sms_messages.py`):
  - `Direction = Literal["inbound", "outbound"]`, `Status = Literal["received", "queued", "sent", "delivered", "failed"]`, `Source = Literal["sms_gate", "tasker", "automation", "notification", "ticket_reply", "inbox"]`
  - `async def create_message(*, direction: Direction, phone_number: str, body: str, status: Status, source: Source, contact_name: str | None = None, media_count: int = 0, gateway_message_id: str | None = None, ticket_id: int | None = None, ticket_reply_id: int | None = None, sent_by_user_id: int | None = None, occurred_at: datetime | None = None) -> int`
  - `async def find_by_gateway_message(direction: Direction, gateway_message_id: str, phone_fingerprint: str | None = None) -> list[dict[str, Any]]`
  - `async def update_status(message_id: int, *, status: Status, error: str | None = None, gateway_message_id: str | None = None, at: datetime | None = None) -> None`
  - `async def link_ticket(message_id: int, *, ticket_id: int, ticket_reply_id: int | None) -> None`
  - `async def get_message(message_id: int) -> dict[str, Any] | None` — returns decrypted `phone_number`, `body`, `contact_name`, `error`
- Table `sms_messages`: `id` PK, `public_id CHAR(32) NOT NULL UNIQUE` (uuid4 hex; the encryption `record_id`), `direction VARCHAR(10)`, `phone_fingerprint CHAR(64) NOT NULL`, `phone_number_enc TEXT NOT NULL`, `contact_name_enc TEXT NULL`, `body_enc MEDIUMTEXT NOT NULL`, `media_count INT NOT NULL DEFAULT 0`, `status VARCHAR(16)`, `error_enc TEXT NULL`, `source VARCHAR(20)`, `gateway_message_id VARCHAR(128) NULL`, `ticket_id INT NULL`, `ticket_reply_id INT NULL`, `sent_by_user_id INT NULL`, `occurred_at DATETIME(6) NOT NULL`, `status_at DATETIME(6) NULL`, `created_at`/`updated_at DATETIME(6)`. Indexes: `(direction, gateway_message_id, phone_fingerprint)` UNIQUE, `(phone_fingerprint, occurred_at)`, `(ticket_id)`, `(occurred_at)`. All times UTC.

- [ ] **Step 1: Write failing tests** (pattern: monkeypatch `db.execute_returning_lastrowid`, `db.fetch_one`, `db.fetch_all`, `db.execute` to capture SQL and params, as other repository tests do):
  - `test_create_message_stores_no_plaintext`: after `create_message(direction="inbound", phone_number="+61400123456", body="secret PIN 1234", status="received", source="sms_gate")`, no captured parameter contains `"1234"` or `"400123456"`; the fingerprint param equals `phone_fingerprint("+61400123456")`.
  - `test_get_message_decrypts`: feeding back the captured row into a fake `fetch_one`, `get_message(1)["body"] == "secret PIN 1234"`.
  - `test_update_status_sql_is_parameterised`: status/error passed as params, error encrypted.
- [ ] **Step 2: Run** `pytest tests/test_sms_messages_repository.py -q` — FAIL.
- [ ] **Step 3: Create the migration** with `/new-migration` (CREATE TABLE IF NOT EXISTS + `CREATE INDEX IF NOT EXISTS`/inline keys that work on both engines — copy the style of a recent table-creating migration) **and implement the repository** with `?` placeholders.
- [ ] **Step 4: Run** `pytest tests/test_sms_messages_repository.py -q` and `pytest tests -q -k migration` — PASS.
- [ ] **Step 5: Commit** `git commit -m "Add encrypted SMS message log"` (migration, repository, test).

### Task 3: SMS Gate E2E codec and API client

**Files:**
- Create: `app/services/sms_gate/__init__.py` (empty docstring), `app/services/sms_gate/e2e.py`, `app/services/sms_gate/client.py`, `app/services/sms_gate/config.py`
- Test: `tests/test_sms_gate_e2e.py`, `tests/test_sms_gate_client.py`

**Interfaces:**
- Produces:
  - `e2e.encrypt(plaintext: str, passphrase: str, *, iterations: int = 75000) -> str`; `e2e.decrypt(token: str, passphrase: str) -> str`
  - `config.SMSGateConfig` (frozen dataclass: `base_url: str, username: str, password: str, passphrase: str, signing_key: str`); `config.load_config() -> SMSGateConfig | None` — `None` unless URL, username, password and passphrase are all set; `class SMSGateNotConfigured(RuntimeError)`; `config.require_config() -> SMSGateConfig` (raises it, also calls `sms_crypto.ensure_configured()` and re-raises as `SMSGateNotConfigured`).
  - `client.OutboundAttachment` (dataclass: `filename: str, content_type: str, data: bytes`)
  - `client.SMSGateError(RuntimeError)` with `status_code: int | None`
  - `client.SMSGateClient(config: SMSGateConfig, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0)` with:
    - `async def send(self, phone_numbers: Sequence[str], text: str, attachments: Sequence[OutboundAttachment] = ()) -> str` — returns the server's message `id`. Body: `{"phoneNumbers": [enc(n)…], "isEncrypted": true, "textMessage": {"text": enc(text)}}`, or with attachments `{"mmsMessage": {"text": enc(text), "attachments": [{"contentType", "name": enc(filename), "data": enc(base64(data))}]}}` (exact MMS field names confirmed against the server swagger in Step 3).
    - `async def get_inbox_attachment(self, message_id: str, part_id: int) -> bytes` — GET `/inbox/{message_id}/attachments/{part_id}`; if the body starts with `b"$aes-256-cbc/"` decrypt it and base64-decode the result, else return raw bytes.
    - `async def upsert_webhook(self, webhook_id: str, url: str, event: str) -> None` — POST `/webhooks` `{"id","url","event"}` (server replaces by id).
    - `async def set_webhook_signing_key(self, key: str) -> None` — PATCH `/settings` `{"webhooks": {"signing_key": key}}`.
    - `async def list_devices(self) -> list[dict[str, Any]]` — GET `/devices`.
    - Non-2xx raises `SMSGateError` with the status and a short message; never include request bodies in the error.

- [ ] **Step 1: Write failing tests.**
  - `test_e2e_decrypts_reference_vector`: `e2e.decrypt("$aes-256-cbc/pbkdf2-sha1$i=75000$obSTW6ittQvTtdAxonQKIw==$g3QFAC9CtBcPxoKlouqsyQ==", "passphrase") == "hello"`.
  - `test_e2e_round_trip_unicode` (iterations=1000 for speed) and `test_e2e_rejects_unknown_scheme` (`ValueError`).
  - Client tests with `httpx.MockTransport` capturing requests: `test_send_text_encrypts_numbers_and_text` (asserts URL `…/api/3rdparty/v1/messages`, Basic auth header, `isEncrypted is True`, decrypted text/number equal inputs, returns `"msg-1"` from `{"id": "msg-1"}`); `test_send_mms_shape`; `test_upsert_webhook_and_signing_key`; `test_inbox_attachment_decrypts_encrypted_body`; `test_http_error_raises_without_body_echo`; `test_load_config_none_when_incomplete`.
- [ ] **Step 2: Run** `pytest tests/test_sms_gate_e2e.py tests/test_sms_gate_client.py -q` — FAIL.
- [ ] **Step 3: Implement** with `cryptography` primitives (`PBKDF2HMAC(SHA1)`, `Cipher(AES, CBC)`, `padding.PKCS7(128)`). Before finalising the MMS body, confirm field names in the server's `internal/sms-gateway/openapi/docs.go` (`smsgateway.MmsMessage`) and adjust the test if they differ.
- [ ] **Step 4: Run** the two test files — PASS.
- [ ] **Step 5: Commit** `git commit -m "Add SMS Gate E2E codec and API client"`.

### Task 4: Outbound send service; route existing senders through it

**Files:**
- Create: `app/services/sms_gate/sending.py`
- Modify: `app/services/modules.py` (`_invoke_sms_gateway` ~5082; module catalogue name "Send SMS" → "SMS Gate" ~1206, description "Send and receive SMS and MMS through your SMS Gate phone."), `app/services/sms.py` (`send_sms`)
- Test: `tests/test_sms_gate_sending.py`; update `tests/test_sms_gateway_module.py`, `tests/test_sms_service.py` where they assert old behaviour in SMS Gate mode

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - `@dataclass SendResult: status: Literal["queued", "failed"]; gateway_message_id: str | None; log_ids: list[int]; error: str | None`
  - `async def send_message(*, phone_numbers: Sequence[str], text: str, source: Source, attachments: Sequence[OutboundAttachment] = (), ticket_id: int | None = None, ticket_reply_id: int | None = None, sent_by_user_id: int | None = None, client: SMSGateClient | None = None) -> SendResult`
  - `def is_enabled() -> bool` — `load_config() is not None`.
- Behaviour: de-duplicate numbers; raise `ValueError` if none. `require_config()` first. Create one `sms_messages` row per recipient (`status="queued"`), then call `client.send`; on success store the gateway id on every row; on `SMSGateError`/`httpx` error mark rows `failed` with a short error and return `status="failed"` (no raise). Record a webhook-monitor event via `webhook_monitor.create_manual_event` with **redacted** payload `{"recipients": n, "characters": len(text), "attachments": k, "encrypted": true}` and no auth header, then `_record_success`/`_record_failure` as `_invoke_sms_gateway` does today.
- `_invoke_sms_gateway`: when `is_enabled()`, call `send_message(..., source="automation")` and return the existing `_build_event_result` shape plus `gateway_message_id`; otherwise keep the custom-gateway path unchanged but replace its stored monitor payload with the same redacted shape.
- `sms.send_sms`: when `is_enabled()`, use `send_message(..., source="notification")` and return `True` on queued; otherwise unchanged except redacted monitor payload (the HTTP request body sent is unchanged; only what is stored).

- [ ] **Step 1: Write failing tests:** `test_send_message_logs_and_queues` (fake client returns `"g1"`; two log rows with gateway id `g1`, status queued); `test_send_message_failure_marks_failed`; `test_send_message_requires_config` (`SMSGateNotConfigured`, no rows written); `test_monitor_payload_redacted` (captured `create_manual_event` payload has no text/number); `test_invoke_sms_gateway_uses_sms_gate_when_configured`; `test_custom_gateway_monitor_payload_redacted`.
- [ ] **Step 2: Run** `pytest tests/test_sms_gate_sending.py tests/test_sms_gateway_module.py tests/test_sms_service.py -q` — new tests FAIL.
- [ ] **Step 3: Implement** `sending.py` and the two call-site changes.
- [ ] **Step 4: Run** the same command — all PASS.
- [ ] **Step 5: Commit** `git commit -m "Send SMS through SMS Gate with encrypted log and redacted monitoring"`.

### Task 5: Reusable inbound filing with MMS pictures; Tasker logging and redaction

**Files:**
- Modify: `app/features/receive_sms/routes.py`, `app/features/receive_sms/__init__.py` (version 1.3.0), `app/services/incoming_webhooks.py`
- Test: `tests/test_receive_sms_feature_pack.py` (existing tests must still pass), new `tests/test_receive_sms_filing.py`, `tests/test_incoming_webhook_middleware.py`

**Interfaces:**
- Produces (in `app/features/receive_sms/routes.py`):
  - `@dataclass(frozen=True) InboundAttachment: filename: str; content_type: str; data: bytes`
  - `@dataclass(frozen=True) InboundSMS: from_number: str; sender_name: str | None; text: str; received_at: datetime; attachments: tuple[InboundAttachment, ...] = ()`
  - `@dataclass FiledSMS: action: Literal["created", "appended", "reopened"]; ticket_id: int; reply_id: int | None; sms_day: date; ai_choice: dict[str, Any] | None`
  - `async def file_inbound_sms(message: InboundSMS) -> FiledSMS` — contact lookup + per-sender lock + the current `_file_inbound_sms` logic; body = sanitised text, or `"Picture message"` when text is empty and attachments exist; saves each attachment with `ticket_attachments.save_file_bytes(ticket_id, contents=…, original_filename=…, mime_type=…, access_level="closed", uploaded_by_user_id=None)` **after** the ticket/reply exists; a blocked/invalid attachment is skipped with a warning log (redacted) and does not fail filing.
  - `_normalise_phone` stays exported.
- Tasker route `receive_sms`: builds `InboundSMS` from its payload, calls `file_inbound_sms`, returns the **same dict shape as today**, and additionally writes an `sms_messages` row (`source="tasker"`, `status="received"`, linked to ticket/reply) when `sms_crypto` is configured (skip silently when not, so existing installs are unaffected).
- `incoming_webhooks.py`: add `redact_body: bool = False` to `IncomingRoute`; set it `True` for the Tasker route and the new `^/api/integration-modules/sms-gate/webhook$` route ("SMS Gate"); when set, store `{"redacted": true, "bytes": len(body)}` instead of the sanitised body.
- Log lines in this file: replace `from_number=payload.from_number` with `from_number=redact_number(...)`.

- [ ] **Step 1: Write failing tests:** `test_file_inbound_sms_picture_only_mms` (empty text + 1 attachment → ticket created with description `"Picture message"`, `save_file_bytes` called once with `access_level="closed"`); `test_blocked_attachment_does_not_fail_filing` (`save_file_bytes` raises `ValueError` → still returns `FiledSMS`); `test_tasker_route_logs_encrypted_row` (create_message called with `source="tasker"`); `test_redacted_incoming_routes_store_no_body`. Keep the autouse fixture pattern from `tests/test_receive_sms_feature_pack.py` and point its monkeypatches at the same helper names.
- [ ] **Step 2: Run** `pytest tests/test_receive_sms_feature_pack.py tests/test_receive_sms_filing.py tests/test_incoming_webhook_middleware.py tests/test_ai_sms_call_ticket_matching.py tests/test_ticket_sms_contact.py -q` — new tests FAIL, old ones PASS.
- [ ] **Step 3: Implement** the refactor (move logic, don't rewrite it), attachment saving, Tasker logging, route redaction.
- [ ] **Step 4: Run** the same command — all PASS.
- [ ] **Step 5: Commit** `git commit -m "Make inbound SMS filing reusable, add MMS pictures and redact SMS bodies"`.

### Task 6: Signed SMS Gate webhook endpoint

**Files:**
- Create: `app/features/sms_gateway/webhook.py`
- Modify: `app/features/sms_gateway/__init__.py` (add router, version 1.1.0, description), `app/core/module_capabilities.py` (`"sms-gateway"` entry gains `routes=("webhooks.sms_gate",)`, `pack="sms_gateway"`)
- Test: `tests/test_sms_gate_webhook.py`

**Interfaces:**
- Consumes: Tasks 1–5 (`file_inbound_sms`, `InboundSMS`, `InboundAttachment`, `sms_messages.*`, `SMSGateClient.get_inbox_attachment`, `require_config`).
- Produces: `router = APIRouter(prefix="/api/integration-modules/sms-gate", tags=["SMS Gate"], dependencies=[Depends(require_module_enabled("sms-gateway"))])`; `POST /webhook` (Swagger summary "Receive SMS Gate webhook events"); `def verify_signature(body: bytes, timestamp: str | None, signature: str | None, key: str, *, now: float | None = None) -> bool`.
- Behaviour, in order:
  1. `require_config()` and a non-empty signing key, else **503**.
  2. Read raw body; `verify_signature` with `hmac.compare_digest`; missing/invalid/stale (>300 s) → **401**.
  3. Parse envelope `{id, webhookId, event, deviceId, payload}` (pydantic, extra ignored); malformed → **422**.
  4. `sms:received` / `mms:downloaded`: under `db.acquire_lock(f"sms_gate_{payload.messageId}"[:64], timeout=30)`: if `find_by_gateway_message("inbound", messageId)` returns a row → **200** `{"status": "duplicate"}`. Otherwise gather attachments (inline base64 `data`, else `client.get_inbox_attachment(messageId, partId)`; any fetch failure → **502** before anything is written). Text = `message` (SMS) or `subject` + newline + `body` (MMS, empty parts dropped). If module `receive-sms` is enabled (`modules_service.get_module("receive-sms")`), call `file_inbound_sms` and write the log row linked to ticket/reply; else write the log row only (no ticket; `media_count` recorded, pictures not kept — stage 4 decides storage for unfiled media). Return **200** `{"status": <action or "logged">, "ticket_id": …}`. A filing exception → **500** (phone retries; nothing logged).
  5. `sms:sent` / `sms:delivered` / `sms:failed`: rows = `find_by_gateway_message("outbound", messageId, phone_fingerprint(recipient))`, falling back to all rows for the id when exactly one exists; `update_status` to `sent`/`delivered`/`failed` (error = `reason`, at = event time). Unknown id → 200 `{"status": "ignored"}`.
  6. Any other event → 200 `{"status": "ignored"}`.

- [ ] **Step 1: Write failing tests** (sign requests in a helper with the spec's algorithm; build a FastAPI `TestClient` on the router with the module dependency overridden; fake repo/filing/client):
  - `test_rejects_bad_signature`, `test_rejects_stale_timestamp` (timestamp now−301) → 401, nothing filed.
  - `test_503_when_not_configured` (encryption keys empty).
  - `test_sms_received_files_and_logs`; `test_duplicate_delivery_filed_once` (two concurrent `asyncio.gather` posts of the same event against a fake lock-respecting repo → `file_inbound_sms` called once, one response `duplicate`).
  - `test_mms_fetches_missing_attachment_data`; `test_mms_fetch_failure_returns_502_and_files_nothing`.
  - `test_receive_sms_disabled_logs_only`.
  - `test_delivery_status_updates_row_with_reformatted_number` (sent to `"0400123456"` stored fingerprint of `"+61400123456"` is not equal → fallback to single row by id → status `delivered`).
  - `test_failed_status_records_reason`; `test_unknown_event_ignored`.
- [ ] **Step 2: Run** `pytest tests/test_sms_gate_webhook.py -q` — FAIL.
- [ ] **Step 3: Implement** `webhook.py` and register the router in the pack.
- [ ] **Step 4: Run** `pytest tests/test_sms_gate_webhook.py tests/test_sms_gateway_feature_pack.py tests/test_module_capability_validation.py -q` — PASS.
- [ ] **Step 5: Commit** `git commit -m "Add signed SMS Gate webhook for inbound SMS/MMS and delivery status"`.

### Task 7: Webhook registration, wizard settings, change log

**Files:**
- Create: `app/services/sms_gate/registration.py`
- Modify: `app/features/sms_gateway/__init__.py` (`startup=` hook + `background_jobs` per the `FeaturePack` docstring in `app/core/features.py`), `scripts/onboarding_wizard.py` (`sms_gateway` feature ~line 626: rename to "SMS Gate", add the eight settings from Global Constraints with types `url`/`text`/`secret`; keep `SMS_GATEWAY_URL`/`SMS_GATEWAY_AUTH` as optional "custom gateway"), `.env.example` (comments), `changes/<guid>.json` via `/changelog-entry`
- Test: `tests/test_sms_gate_registration.py`, `tests/test_sms_gateway_feature_pack.py`

**Interfaces:**
- Consumes: Task 3 client, `settings.portal_url`.
- Produces: `WEBHOOK_EVENTS = ("sms:received", "mms:downloaded", "sms:sent", "sms:delivered", "sms:failed")`; `async def register_webhooks(client: SMSGateClient | None = None) -> list[str]` — no-op returning `[]` when not configured or `PORTAL_URL` unset; otherwise `set_webhook_signing_key` then `upsert_webhook(f"myportal-{event.replace(':', '-')}", f"{portal_url}/api/integration-modules/sms-gate/webhook", event)` for each; returns the ids. `async def run_registration_loop(interval_seconds: int = 900) -> None` — calls `register_webhooks` at start and every interval, logging (not raising) failures.
- [ ] **Step 1: Write failing tests:** `test_register_webhooks_ids_and_url` (five upserts with ids `myportal-sms-received`, …, URL built from `PORTAL_URL` without double slash; signing key set first); `test_register_skips_when_not_configured`; `test_pack_metadata` (version `1.1.0`, router mounted, startup/background job present).
- [ ] **Step 2: Run** `pytest tests/test_sms_gate_registration.py tests/test_sms_gateway_feature_pack.py -q` — FAIL.
- [ ] **Step 3: Implement** registration, wire the pack's background job (gate with `app.services.singleton_jobs` so one worker runs it), update the wizard and `.env.example`, then run `python3 .claude/skills/changelog-entry/new_entry.py Feature "Receive SMS and MMS from an SMS Gate phone straight into tickets, with every message encrypted in MyPortal's SMS log and delivery status tracked."`
- [ ] **Step 4: Run** `pytest tests/test_sms_gate_registration.py tests/test_sms_gateway_feature_pack.py tests/test_change_log_service.py -q` and finally the stage's full set: `pytest tests/test_sms_crypto.py tests/test_sms_messages_repository.py tests/test_sms_gate_e2e.py tests/test_sms_gate_client.py tests/test_sms_gate_sending.py tests/test_receive_sms_feature_pack.py tests/test_receive_sms_filing.py tests/test_sms_gate_webhook.py tests/test_sms_gate_registration.py tests/test_sms_gateway_module.py tests/test_sms_service.py tests/test_incoming_webhook_middleware.py -q` — all PASS.
- [ ] **Step 5: SQL review** of every statement in touched files (parameters match placeholders, no interpolation), then commit `git commit -m "Register SMS Gate webhooks and add SMS Gate settings to the setup wizard"`.
