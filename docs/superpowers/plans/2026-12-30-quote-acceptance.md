# Quote Acceptance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a customer accept, question or decline a quote from its link, with accepting placing the order.

**Architecture:** Quotes gain a locked price per line and a response record per quote. The cart's order steps move
to `app/services/shop_orders.py`, used by the cart and by `app/services/quote_acceptance.py`. Public pages live in
the quotes feature pack.

**Tech Stack:** FastAPI, Jinja2, aiomysql, pytest.

**Spec:** `docs/superpowers/specs/2026-12-30-quote-acceptance-design.md`

## Global Constraints

- Code: 6 digits, 15 minutes, 5 tries, 5 codes per quote per hour, stored only as a keyed hash.
- The page never reveals whether an email address is on file, nor who accepted.
- A declined quote can still be accepted until it expires; an accepted one cannot be accepted again.
- Every runtime SQL value is bound. Migrations are idempotent and carry the phase header.
- The page works without JavaScript and uses existing `--hf-*` / `--space-*` tokens.

## Review Focus

- Two people confirm at once: one order (Task 3, `test_only_one_acceptance_wins`).
- Stock sells out between accepting and ordering: ticket, no invoice (Task 3, `test_stock_shortfall_opens_a_ticket`).
- Freight changes after the code is sent: show the new total, ask again (Task 3, `test_changed_total_is_shown_before_ordering`).
- Customer types HTML into a name or question: shown as text (Task 3, `test_question_is_escaped`).
- An old link, or a quote saved by the previous release with no locked price: page opens and locks it (Task 3, `test_unlocked_prices_are_locked_on_first_view`).

---

### Task 1: Locked prices and storage

**Files:** Create `migrations/689_quote_acceptance.sql`, `migrations/690_quote_locked_price_backfill.sql`,
`app/repositories/quote_responses.py`, `tests/test_quote_locked_prices.py`. Modify `app/repositories/shop.py`,
`app/features/quotes/routes.py` (`save_as_quote`).

**Interfaces — Produces:**
- `shop_repo.create_quote(..., unit_price: Decimal | None = None)`; `list_quote_items` returns the locked price as
  `price`, plus `unit_price` (None when unlocked) and `vendor_sku`; `delete_quote` also removes responses and codes.
- `quote_responses`: `lock_price(row_id, price)`, `get_response(company_id, quote_number)`,
  `list_responses(company_id) -> dict[str, dict]`, `claim_accepted(values) -> bool`,
  `record_declined(values) -> bool`, `set_order_number(company_id, quote_number, order_number)`,
  `count_recent_codes(...)`, `create_code(values)`, `get_code(...)`, `take_attempt(code_id, now) -> bool`,
  `mark_used(code_id) -> bool`, `set_code_total(code_id, total)`, `purge_codes(before)`.

- [ ] Test: saving a cart passes `shop_service.get_product_price` (including a subscription's commitment price) as
  `unit_price`; the item query prefers `q.unit_price`; both migrations have headers. Run, see it fail.
- [ ] Implement, run, commit.

### Task 2: Shared order steps

**Files:** Create `app/services/shop_orders.py`. Modify `app/features/cart/routes.py` (`place_order`),
`app/services/subscription_shop_integration.py`. Test: existing `tests/test_cart_*.py`, new `tests/test_shop_orders.py`.

**Interfaces — Produces:** `Shipping`, `Requester`, `OrderFailed(ValueError)` with `.order_number`;
`create_order_records(...) -> str`; `finish_order(..., quote_number=None, freight_amount=None,
subscription_unit_prices=None)`.

- [ ] Test: `create_subscriptions_from_order(unit_prices={5: Decimal("12.00")})` uses 12.00 for the subscription and
  its first invoice. Existing cart tests stay green unchanged.
- [ ] Move the code, run cart tests, commit.

### Task 3: Accepting, asking and declining

**Files:** Create `app/services/quote_acceptance.py`, `app/templates/shop/emails/quote_*.html`,
`tests/test_quote_acceptance.py`. Modify `app/core/notifications.py` (`shop.quote_response`).

**Interfaces — Produces:** `load(token) -> QuoteView | None`, `request_code(view, form) -> str`,
`confirm(view, reference, code, *, ip, request) -> None`, `ask(view, form)`, `decline(view, form, *, ip, request)`;
`FormError(errors: dict[str, str])`, `TotalChanged(total)`.

- [ ] Tests: the five Review Focus tests above, plus wrong code, sixth try, expired quote, unknown email (no email
  sent, same outcome), missing PO when required, order at the locked price.
- [ ] Implement, run, commit.

### Task 4: Pages, docs, change log

**Files:** Create `app/features/quotes/public_routes.py`, `app/templates/shop/quote_public.html`,
`app/static/css/quote_public.css`, `docs/wiki/administration/Quotes.md`, `tests/test_quote_public_page.py`. Modify the
quotes pack, page and script, `app/api/routes/quotes.py`, `app/security/csrf.py`, `app/main.py` (rate limits),
help requirements, wiki index.

- [ ] Tests: link opens a page and `/pdf` the PDF; page has no staff names or company address; accepted quote refuses
  *Load to cart*; Quotes page shows who accepted.
- [ ] Implement; run against the real database in a browser, on a phone width too.
- [ ] Change log entry, full test suite, commit, push, pull request.
