"""Customers answering a quote from its link: accept, ask a question or decline.

The link is unguessable but gets forwarded, and accepting places an order that
is invoiced. So accepting needs a 6-digit code emailed to an address belonging
to the quote's company: a current staff member or an active portal user. The
page says the same thing whether or not the address qualifies, so the link can't
be used to find out who works there. Asking and declining need no code, and
neither is final: a declined quote can still be accepted until it expires.

The acceptance is recorded first and only once. The order is then placed at the
quote's locked prices, before the page answers, so a restart can't lose it. If it can't be placed (sold out, no
longer sold, card-only payment), a ticket asks the team to sort it out.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import Request

from app.core.config import get_settings
from app.core.logging import log_error
from app.repositories import companies as company_repo
from app.repositories import freight_rules as freight_rules_repo
from app.repositories import quote_responses as repo
from app.repositories import shop as shop_repo
from app.repositories import staff as staff_repo
from app.repositories import users as user_repo
from app.services import audit as audit_service
from app.services import email as email_service
from app.services import freight_rules as freight_rules_service
from app.services import notifications, shop_orders
from app.services import shop as shop_service
from app.services import tickets as tickets_service
from app.services.background import queue_background_task

CODE_MINUTES = 15
MAX_ATTEMPTS = 5
MAX_CODES_PER_HOUR = 5
NOTIFICATION_EVENT = "shop.quote_response"

EXPIRED_MESSAGE = "This quote has expired. Ask us for an updated one."
ALREADY_ACCEPTED_MESSAGE = "This quote has already been accepted."


class FormError(ValueError):
    """What to fix on the form, by field. ``form`` is about the whole form."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__(next(iter(errors.values()), "Check the form."))
        self.errors = errors


class TotalChanged(Exception):
    """The freight estimate moved after the code was sent: show the new total first."""

    def __init__(self, total: Decimal) -> None:
        super().__init__(f"The total is now ${total:,.2f}")
        self.total = total


@dataclass
class QuoteView:
    """A quote as its link shows it."""

    quote: dict[str, Any]
    company: dict[str, Any]
    items: list[dict[str, Any]]
    freight: Decimal
    response: dict[str, Any] | None

    @property
    def number(self) -> str:
        return str(self.quote["quote_number"])

    @property
    def company_id(self) -> int:
        return int(self.quote["company_id"])

    @property
    def subtotal(self) -> Decimal:
        return sum((item["line_total"] for item in self.items), Decimal("0.00"))

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.freight

    @property
    def expired(self) -> bool:
        expires_at = as_utc(self.quote.get("expires_at"))
        return expires_at is not None and expires_at < datetime.now(timezone.utc)

    @property
    def accepted(self) -> bool:
        return (self.response or {}).get("response") == repo.ACCEPTED

    @property
    def declined(self) -> bool:
        return (self.response or {}).get("response") == repo.DECLINED

    @property
    def needs_delivery(self) -> bool:
        return any(item.get("subscription_category_id") is None for item in self.items)

    @property
    def requires_po(self) -> bool:
        return bool(int(self.company.get("require_po") or 0))

    def total_for(self, shipping: shop_orders.Shipping) -> Decimal:
        return self.total if shipping.option == shop_orders.SPECIFIC_ADDRESS else self.subtotal


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _clean(form: Mapping[str, Any], field: str, limit: int) -> str:
    """One line of typed text: trimmed, single-spaced and no longer than its column."""
    return " ".join(str(form.get(field) or "").split())[:limit]


def _clean_text(form: Mapping[str, Any], field: str, limit: int) -> str:
    return str(form.get(field) or "").replace("\r\n", "\n").strip()[:limit]


async def load(token: str) -> QuoteView | None:
    """The quote behind a link, or ``None`` when the link isn't valid."""
    quote = await shop_repo.get_quote_summary_by_magic_link_token(token) if token else None
    if not quote:
        return None
    company_id, number = int(quote["company_id"]), str(quote["quote_number"])
    company = await company_repo.get_company_by_id(company_id)
    items = await shop_repo.list_quote_items(number, company_id)
    if not company or not items:
        return None
    await _lock_prices(items, company)
    for item in items:
        item["price"] = shop_orders.quantize_money(item["price"])
        item["line_total"] = shop_orders.quantize_money(item["price"] * int(item["quantity"]))
    return QuoteView(
        quote=quote,
        company=company,
        items=items,
        freight=await freight_for(items),
        response=await repo.get_response(company_id, number),
    )


async def _lock_prices(items: list[dict[str, Any]], company: Mapping[str, Any]) -> None:
    """Lock lines saved without a price at today's shop price."""
    unlocked = [item for item in items if item.get("unit_price") is None]
    if not unlocked:
        return
    products = {
        int(product["id"]): product
        for product in await shop_repo.list_products_by_ids(
            [int(item["product_id"]) for item in unlocked], include_archived=True
        )
    }
    is_vip = bool(int(company.get("is_vip") or 0))
    for item in unlocked:
        product = products.get(int(item["product_id"]))
        price = shop_service.get_product_price(product, is_vip=is_vip) if product else item["price"]
        item["price"] = item["unit_price"] = shop_orders.quantize_money(price)
        await repo.lock_price(int(item["id"]), item["unit_price"])


async def freight_for(items: list[dict[str, Any]]) -> Decimal:
    """The current freight estimate for a quote's physical items."""
    summary = freight_rules_service.calculate_cart_freight(
        [
            {**item, "unit_price": item["price"],
             "line_total": Decimal(str(item["price"] or "0")) * int(item["quantity"] or 0)}
            for item in items
        ],
        {int(item["product_id"]): item for item in items if item.get("product_id") is not None},
        await freight_rules_repo.list_rules(active_only=True),
    )
    return shop_orders.quantize_money(summary["freight_total"])


def _ensure_open(view: QuoteView) -> None:
    if view.accepted:
        raise FormError({"form": ALREADY_ACCEPTED_MESSAGE})
    if view.expired:
        raise FormError({"form": EXPIRED_MESSAGE})


def _parse_shipping(view: QuoteView, form: Mapping[str, Any], errors: dict[str, str]) -> shop_orders.Shipping:
    if not view.needs_delivery:
        return shop_orders.Shipping(option=shop_orders.NO_DELIVERY)
    if form.get("shipping_option") == shop_orders.LOCAL_PICKUP:
        return shop_orders.Shipping(option=shop_orders.LOCAL_PICKUP)
    shipping = shop_orders.Shipping(
        street=_clean(form, "street", 255) or None,
        city=_clean(form, "city", 100) or None,
        state=_clean(form, "state", 100) or None,
        postcode=_clean(form, "postcode", 20) or None,
        country=_clean(form, "country", 100) or None,
    )
    if not shipping.street:
        errors["street"] = "Enter the street address to deliver to."
    if not shipping.city:
        errors["city"] = "Enter the suburb or city."
    if not shipping.postcode:
        errors["postcode"] = "Enter the postcode."
    return shipping


async def _person(company_id: int, email: str) -> dict[str, int | None] | None:
    """The company's current staff member or active portal user with this address."""
    staff = await staff_repo.get_staff_by_company_and_email(company_id, email)
    if staff and (not staff.get("enabled") or staff.get("is_ex_staff")):
        # Someone who has left can't accept with a portal login nobody removed.
        return None
    users = await user_repo.list_active_users_by_email_in_companies(email, [company_id])
    if not staff and not users:
        return None
    return {"staff_id": int(staff["id"]) if staff else None, "user_id": int(users[0]["id"]) if users else None}


def _hash(reference: str, code: str) -> str:
    key = str(get_settings().secret_key).encode("utf-8")
    return hmac.new(key, f"quote-code:{reference}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


async def request_code(view: QuoteView, form: Mapping[str, Any]) -> str:
    """Check the acceptance form and email a code. Returns the reference to confirm with.

    The outcome looks the same when the address isn't the company's; no email is sent.
    """
    _ensure_open(view)
    errors: dict[str, str] = {}
    name = _clean(form, "name", 255)
    email = _clean(form, "email", 255).lower()
    po_number = _clean(form, "po_number", 100) or None
    if not name:
        errors["name"] = "Enter your name."
    if "@" not in email or " " in email:
        errors["email"] = "Enter your work email address."
    if view.requires_po and not po_number:
        errors["po_number"] = "Your company needs a PO number on every order."
    shipping = _parse_shipping(view, form, errors)
    if form.get("agree") != "1":
        errors["agree"] = "Tick the box to place the order."
    if errors:
        raise FormError(errors)

    now = _utcnow()
    if await repo.count_recent_codes(view.company_id, view.number, now - timedelta(hours=1)) >= MAX_CODES_PER_HOUR:
        raise FormError({"form": "Too many codes were requested for this quote. Try again in an hour."})
    await repo.purge_codes(now - timedelta(days=1))

    person = await _person(view.company_id, email)
    reference = secrets.token_urlsafe(24)
    code = f"{secrets.randbelow(1_000_000):06d}"
    total = view.total_for(shipping)
    await repo.create_code(
        {
            "reference": reference,
            "company_id": view.company_id,
            "quote_number": view.number,
            "code_hash": _hash(reference, code),
            "eligible": person is not None,
            "name": name,
            "email": email,
            "staff_id": (person or {}).get("staff_id"),
            "user_id": (person or {}).get("user_id"),
            "po_number": po_number,
            "shipping_json": json.dumps(asdict(shipping)),
            "total": total,
            "created_at": now,
            "expires_at": now + timedelta(minutes=CODE_MINUTES),
        }
    )
    if person is not None:
        context = {"name": name, "quote_number": view.number, "company_name": view.company.get("name"),
                   "total": total, "code": code, "minutes": CODE_MINUTES}
        # In the background, so the reply takes as long whether or not an email is sent.
        queue_background_task(
            lambda: _email(email, f"Your code to accept quote {view.number}", "quote_code.html", context),
            description="quote-acceptance-code",
        )
    return reference


async def pending(view: QuoteView, reference: str) -> dict[str, Any] | None:
    """The details waiting for a code, for the page that asks for it."""
    row = await repo.get_code(view.company_id, view.number, reference) if reference else None
    if not row or row.get("used_at") is not None or row["expires_at"] <= _utcnow():
        return None
    return row


async def confirm(view: QuoteView, reference: str, code: str, *, ip: str | None, request: Request | None = None) -> None:
    """Accept the quote with the emailed code and place the order."""
    _ensure_open(view)
    row = await pending(view, reference)
    if row is None:
        raise FormError({"form": "That code has expired. Fill in the form again and we'll send a new one."})
    if not await repo.take_attempt(int(row["id"]), limit=MAX_ATTEMPTS, now=_utcnow()):
        raise FormError({"form": "Too many wrong codes. Fill in the form again and we'll send a new one."})
    typed = "".join(str(code or "").split())
    if not hmac.compare_digest(_hash(reference, typed), str(row["code_hash"])) or not row["eligible"]:
        raise FormError({"code": "That code isn't right. Check the latest email and try again."})

    shipping = shop_orders.Shipping(**json.loads(row["shipping_json"]))
    total = view.total_for(shipping)
    if shop_orders.quantize_money(row["total"]) != total:
        await repo.set_code_total(int(row["id"]), total)
        raise TotalChanged(total)
    if not await repo.mark_used(int(row["id"]), _utcnow()):
        raise FormError({"form": ALREADY_ACCEPTED_MESSAGE})

    acceptance = {
        "company_id": view.company_id,
        "quote_number": view.number,
        "name": row["name"],
        "email": row["email"],
        "staff_id": row["staff_id"],
        "user_id": row["user_id"],
        "po_number": row["po_number"],
        "total": total,
        "ip_address": ip,
        "responded_at": _utcnow(),
    }
    if not await repo.claim_accepted(acceptance):
        raise FormError({"form": ALREADY_ACCEPTED_MESSAGE})
    await audit_service.log_action(
        action="shop.quote.accepted",
        user_id=row["user_id"],
        entity_type="shop_quote",
        metadata={
            "company_id": view.company_id,
            "quote_number": view.number,
            "accepted_by_name": row["name"],
            "accepted_by_email": row["email"],
            "staff_id": row["staff_id"],
            "total": str(total),
        },
        request=request,
    )
    try:
        await place_order(view, acceptance, shipping)
    except Exception as exc:  # noqa: BLE001 - the quote stays accepted, and shows as not ordered
        log_error("Accepted quote has no order or ticket", quote_number=view.number, error=str(exc))
    queue_background_task(lambda: _confirm_to_everyone(view, acceptance), description="quote-acceptance-messages")


async def _confirm_to_everyone(view: QuoteView, acceptance: dict[str, Any]) -> None:
    await _notify_owner(
        view, f"{acceptance['name']} accepted quote {view.number} for {view.company.get('name')}.",
        skip_user_id=acceptance["user_id"],
    )
    await _email(
        acceptance["email"], f"Quote {view.number} accepted", "quote_accepted.html",
        {
            "name": acceptance["name"],
            "quote_number": view.number,
            "company_name": view.company.get("name"),
            "items": view.items,
            "freight": acceptance["total"] - view.subtotal,
            "total": acceptance["total"],
            "po_number": acceptance["po_number"],
            "quote_url": _public_url(view),
        },
    )


async def place_order(view: QuoteView, acceptance: dict[str, Any], shipping: shop_orders.Shipping) -> None:
    """Order what was accepted, or open a ticket saying why it couldn't be ordered."""
    items = [
        {
            "product_id": int(item["product_id"]),
            "quantity": int(item["quantity"]),
            "unit_price": item["price"],
            "product_name": item.get("product_name"),
            "product_sku": item.get("sku"),
            "product_vendor_sku": item.get("vendor_sku"),
        }
        for item in view.items
    ]
    requester = shop_orders.Requester(
        name=acceptance["name"], email=acceptance["email"],
        staff_id=acceptance["staff_id"], user_id=acceptance["user_id"],
    )
    user_id = await _order_owner(view, acceptance)
    order_number: str | None = None
    try:
        problem = await _why_not_orderable(view) or (
            None if user_id else "nobody with a portal login is linked to this quote"
        )
        if problem is None:
            order: dict[str, Any] = {
                "items": items, "company_id": view.company_id, "user_id": user_id,
                "po_number": acceptance["po_number"], "shipping": shipping, "requester": requester,
            }
            order_number = await shop_orders.create_order_records(**order)
            await repo.set_order_number(view.company_id, view.number, order_number)
            await shop_orders.finish_order(
                **order,
                order_number=order_number,
                placed_by=acceptance["name"],
                invoice_name=acceptance["name"],
                quote_number=view.number,
                freight_amount=acceptance["total"] - view.subtotal,
                subscription_unit_prices={item["product_id"]: item["unit_price"] for item in items},
            )
            return
    except shop_orders.OrderFailed as exc:
        problem = str(exc)
        if exc.saved:
            problem += f". The first {exc.saved} item(s) were already saved as order {exc.order_number}"
    except Exception as exc:  # noqa: BLE001 - the customer has been told it is accepted
        log_error("Accepted quote could not be ordered", quote_number=view.number, error=str(exc))
        problem = "of an unexpected error; the details are in the log"
        if order_number:
            problem += f". Check order {order_number} before ordering again"
    await _attention_ticket(view, acceptance, shipping, items, user_id, problem)


async def _order_owner(view: QuoteView, acceptance: Mapping[str, Any]) -> int | None:
    """Orders belong to a portal user: whoever accepted, else the quote's creator or assignee."""
    for user_id in (acceptance["user_id"], view.quote.get("user_id"), view.quote.get("assigned_user_id")):
        if user_id and await user_repo.get_user_by_id(int(user_id)):
            return int(user_id)
    return None


async def _why_not_orderable(view: QuoteView) -> str | None:
    if str(view.company.get("payment_method") or "").strip().lower() == "stripe":
        return "this company can only pay by card, which isn't available yet"
    needed: dict[int, int] = {}
    for item in view.items:
        needed[int(item["product_id"])] = needed.get(int(item["product_id"]), 0) + int(item["quantity"])
    problems = []
    for item in view.items:
        product_id = int(item["product_id"])
        quantity = needed.pop(product_id, None)
        if quantity is None:
            continue
        product = await shop_repo.get_product_by_id(product_id, company_id=view.company_id)
        if not product:
            problems.append(f"{item.get('product_name')} is no longer sold")
        elif product.get("subscription_category_id") is None and int(product.get("stock") or 0) < quantity:
            problems.append(f"{item.get('product_name')} has {int(product.get('stock') or 0)} in stock, {quantity} needed")
    return "; ".join(problems) or None


async def _attention_ticket(
    view: QuoteView, acceptance: Mapping[str, Any], shipping: shop_orders.Shipping,
    items: list[dict[str, Any]], user_id: int | None, problem: str,
) -> None:
    text = shop_orders.as_text
    lines, _ = shop_orders.item_lines(items)
    await _ticket(
        view,
        subject=f"Quote {view.number} accepted, but the order needs attention",
        body=[
            "The customer accepted this quote and was told we'll be in touch. "
            f"The order wasn't placed because {text(problem)}.",
            "",
            f"- Quote number: {view.number}",
            f"- Accepted by: {text(acceptance['name'])} ({text(acceptance['email'])})",
            f"- PO number: {text(acceptance['po_number']) or 'Not provided'}",
            f"- Shipping option: {shop_orders.shipping_label(shipping)}",
            f"- Total accepted: ${acceptance['total']:,.2f}",
            "",
            "### Items",
            *lines,
            *shop_orders.shipping_lines(shipping),
        ],
        user_id=acceptance["user_id"] or user_id,
        staff_id=acceptance["staff_id"],
        category="shop-order",
    )


async def _ticket(
    view: QuoteView, *, subject: str, body: list[str], user_id: int | None, staff_id: int | None,
    category: str, author_email: str | None = None, author_name: str | None = None,
) -> None:
    from app.services.sanitization import sanitize_rich_text

    await tickets_service.create_ticket(
        subject=subject,
        description=sanitize_rich_text("\n".join(body)).html,
        requester_id=user_id,
        requester_staff_id=staff_id,
        company_id=view.company_id,
        assigned_user_id=None,
        priority="normal",
        status=await tickets_service.resolve_status_or_default(None),
        category=category,
        module_slug="shop",
        external_reference=view.number,
        trigger_automations=True,
        initial_reply_author_id=user_id,
        initial_reply_author_email=author_email,
        initial_reply_author_display_name=author_name,
    )


async def ask(view: QuoteView, form: Mapping[str, Any]) -> None:
    """Open a ticket with the customer's question."""
    errors: dict[str, str] = {}
    name = _clean(form, "name", 255)
    email = _clean(form, "email", 255).lower()
    question = _clean_text(form, "question", 4000)
    if not name:
        errors["name"] = "Enter your name."
    if "@" not in email or " " in email:
        errors["email"] = "Enter an email address so we can reply."
    if not question:
        errors["question"] = "Write your question."
    if errors:
        raise FormError(errors)
    # Nothing proves the address is theirs, so the ticket says so and isn't filed under anyone's login.
    person = await _person(view.company_id, email)
    text = shop_orders.as_text
    await _ticket(
        view,
        subject=f"Question about quote {view.number}",
        body=[
            text(question),
            "",
            f"- Quote number: {view.number}",
            f"- From: {text(name)} ({text(email)}), typed on the quote's link and not verified",
        ],
        user_id=None,
        staff_id=(person or {}).get("staff_id"),
        category="shop-quote",
        author_email=email,
        author_name=name,
    )
    await _notify_owner(view, f"{name} asked a question about quote {view.number} for {view.company.get('name')}.")


async def decline(view: QuoteView, form: Mapping[str, Any], *, ip: str | None, request: Request | None = None) -> None:
    """Record that the customer declined, and tell the quote's owner."""
    _ensure_open(view)
    name = _clean(form, "name", 255) or None
    reason = _clean_text(form, "reason", 2000) or None
    if not await repo.record_declined(
        {"company_id": view.company_id, "quote_number": view.number, "name": name, "reason": reason,
         "ip_address": ip, "responded_at": _utcnow()}
    ):
        return
    await audit_service.log_action(
        action="shop.quote.declined", user_id=None, entity_type="shop_quote",
        metadata={"company_id": view.company_id, "quote_number": view.number, "name": name, "reason": reason},
        request=request,
    )
    message = f"{name or 'The customer'} declined quote {view.number} for {view.company.get('name')}."
    await _notify_owner(view, f"{message} Reason: {reason}" if reason else message)


async def _notify_owner(view: QuoteView, message: str, *, skip_user_id: int | None = None) -> None:
    for user_id in {view.quote.get("user_id"), view.quote.get("assigned_user_id")} - {None, skip_user_id}:
        try:
            await notifications.emit_notification(
                event_type=NOTIFICATION_EVENT, message=message, user_id=int(user_id),
                metadata={"quote_number": view.number, "company_id": view.company_id, "url": "/quotes"},
            )
        except Exception as exc:  # noqa: BLE001 - the answer stands without it
            log_error("Could not notify a quote's owner", quote_number=view.number, error=str(exc))


def _public_url(view: QuoteView) -> str | None:
    settings = get_settings()
    base = str(settings.public_base_url or settings.portal_url or "").strip().rstrip("/")
    token = view.quote.get("magic_link_token")
    if not base or not token:
        return None
    return f"{base if '://' in base else 'https://' + base}/quotes/magic/{token}"


async def _email(recipient: str, subject: str, template: str, context: dict[str, Any]) -> None:
    from app import main

    try:
        sent, _ = await email_service.send_email(
            subject=subject,
            recipients=[recipient],
            html_body=main.templates.env.get_template(f"shop/emails/{template}").render(**context),
        )
        if not sent:
            log_error("A quote email was not sent", subject=subject)
    except Exception as exc:  # noqa: BLE001 - nothing to undo
        log_error("Could not send a quote email", subject=subject, error=str(exc))
