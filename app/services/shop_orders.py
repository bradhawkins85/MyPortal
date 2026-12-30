"""Turning a list of priced items into a shop order.

Shared by the cart's *Place order* and by a customer accepting a quote, so both
end up with the same order, stock change, subscriptions, invoice and ticket.
Callers check permissions, the PO number and stock first.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import escape
from typing import Any

from app.core.config import get_settings
from app.core.logging import log_error
from app.repositories import freight_rules as freight_rules_repo
from app.repositories import shop as shop_repo
from app.services import freight_rules as freight_rules_service
from app.services import invoice_generator as invoice_generator_service
from app.services import shop as shop_service
from app.services import subscription_shop_integration
from app.services import tickets as tickets_service
from app.services import webhook_monitor
from app.services.sanitization import sanitize_rich_text

SPECIFIC_ADDRESS = "specific_address"
LOCAL_PICKUP = "local_pickup"
NO_DELIVERY = "address_on_file"

_SHIPPING_LABELS = {
    SPECIFIC_ADDRESS: "Specific address",
    LOCAL_PICKUP: "Local pickup",
    NO_DELIVERY: "Nothing to deliver",
}


@dataclass(frozen=True)
class Shipping:
    option: str = SPECIFIC_ADDRESS
    street: str | None = None
    city: str | None = None
    state: str | None = None
    postcode: str | None = None
    country: str | None = None


@dataclass(frozen=True)
class Requester:
    """Who the order is for, as shown on the order, invoice and ticket."""

    name: str | None = None
    email: str | None = None
    staff_id: int | None = None
    user_id: int | None = None


class OrderFailed(ValueError):
    """An order line could not be saved. ``saved`` lines before it already were."""

    def __init__(self, message: str, *, order_number: str, saved: int) -> None:
        super().__init__(message)
        self.order_number = order_number
        self.saved = saved


def quantize_money(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value or "0"))
    except (InvalidOperation, TypeError, ValueError):
        amount = Decimal("0")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def is_truthy(value: Any) -> bool:
    """Whether a stored or posted value means yes."""
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def effective_unit_price(item: Mapping[str, Any]) -> Decimal:
    """The price charged for a line, which is the prorated one when it is co-termed."""
    coterm_price = item.get("coterm_price")
    if is_truthy(item.get("coterm_enabled")) and coterm_price is not None:
        return quantize_money(coterm_price)
    return quantize_money(item.get("unit_price"))


async def create_order_records(
    *,
    items: Sequence[Mapping[str, Any]],
    company_id: int,
    user_id: int,
    po_number: str | None,
    shipping: Shipping,
    requester: Requester,
) -> str:
    """Save the order lines, take the stock and tell the shop webhook. Returns the order number."""
    order_number = "ORD" + "".join(secrets.choice("0123456789") for _ in range(12))
    await _send_webhook(
        order_number=order_number, items=items, company_id=company_id, user_id=user_id,
        po_number=po_number, shipping=shipping, requester=requester,
    )
    for saved, item in enumerate(items):
        product_id = int(item["product_id"])
        try:
            previous_stock, new_stock = await shop_repo.create_order(
                user_id=user_id,
                company_id=company_id,
                product_id=product_id,
                quantity=int(item["quantity"]),
                order_number=order_number,
                status="pending",
                po_number=po_number,
                shipping_option=shipping.option,
                shipping_street=shipping.street,
                shipping_city=shipping.city,
                shipping_state=shipping.state,
                shipping_postcode=shipping.postcode,
                shipping_country=shipping.country,
                requested_by_staff_id=requester.staff_id,
                requested_by_name=requester.name,
                requested_by_email=requester.email,
            )
        except ValueError as exc:
            raise OrderFailed(str(exc), order_number=order_number, saved=saved) from exc
        await shop_service.maybe_send_stock_notification_by_id(product_id, previous_stock, new_stock)
    return order_number


async def _send_webhook(
    *,
    order_number: str,
    items: Sequence[Mapping[str, Any]],
    company_id: int,
    user_id: int,
    po_number: str | None,
    shipping: Shipping,
    requester: Requester,
) -> None:
    settings = get_settings()
    if not (settings.shop_webhook_url and settings.shop_webhook_api_key):
        return
    shipping_payload: dict[str, Any] = {"option": shipping.option}
    if shipping.option == SPECIFIC_ADDRESS:
        shipping_payload.update(
            street=shipping.street, city=shipping.city, state=shipping.state,
            postcode=shipping.postcode, country=shipping.country,
        )
    try:
        await webhook_monitor.enqueue_event(
            name="shop-order",
            target_url=str(settings.shop_webhook_url),
            payload={
                "cart": [
                    {
                        "productId": item.get("product_id"),
                        "quantity": item.get("quantity"),
                        "price": float(effective_unit_price(item)),
                        "name": item.get("product_name"),
                        "sku": item.get("product_sku"),
                        "vendorSku": item.get("product_vendor_sku"),
                    }
                    for item in items
                ],
                "poNumber": po_number,
                "orderNumber": order_number,
                "companyId": company_id,
                "shipping": shipping_payload,
                "requestedBy": {
                    "staffId": requester.staff_id,
                    "name": requester.name,
                    "email": requester.email,
                },
                "placedByUserId": user_id,
            },
            headers={
                "x-api-key": settings.shop_webhook_api_key,
                "Content-Type": "application/json",
            },
            max_attempts=5,
            backoff_seconds=300,
            attempt_immediately=True,
        )
    except Exception as exc:  # noqa: BLE001 - the order stands without the webhook
        log_error("Failed to enqueue shop webhook", error=str(exc))


async def finish_order(
    *,
    order_number: str,
    items: Sequence[Mapping[str, Any]],
    company_id: int,
    user_id: int,
    po_number: str | None,
    shipping: Shipping,
    requester: Requester,
    placed_by: str | None,
    invoice_name: str | None,
    on_behalf: bool = False,
    quote_number: str | None = None,
    freight_amount: Decimal | None = None,
    subscription_unit_prices: Mapping[int, Decimal] | None = None,
) -> None:
    """Start the order's subscriptions, invoice it and raise its ticket.

    Each step is logged and skipped if it fails: the order is already placed.
    ``freight_amount`` and ``subscription_unit_prices`` are what the customer
    agreed to on a quote; a cart order uses today's.
    """
    try:
        await subscription_shop_integration.create_subscriptions_from_order(
            order_number=order_number,
            company_id=company_id,
            user_id=user_id,
            cart_items=list(items),
            **({"unit_prices": subscription_unit_prices} if subscription_unit_prices else {}),
        )
    except Exception as exc:  # noqa: BLE001
        log_error(
            "Failed to create subscriptions from order",
            order_number=order_number, company_id=company_id, error=str(exc),
        )
    try:
        await _invoice(
            order_number=order_number, items=items, company_id=company_id, user_id=user_id,
            shipping=shipping, invoice_name=invoice_name, freight_amount=freight_amount,
        )
    except Exception as exc:  # noqa: BLE001
        log_error(
            "Failed to generate local invoice for shop order",
            order_number=order_number, company_id=company_id, error=str(exc),
        )
    try:
        await _raise_ticket(
            order_number=order_number, items=items, company_id=company_id, user_id=user_id,
            po_number=po_number, shipping=shipping, requester=requester, placed_by=placed_by,
            on_behalf=on_behalf, quote_number=quote_number,
        )
    except Exception as exc:  # noqa: BLE001
        log_error(
            "Order placed but its ticket could not be created; review the order in shop admin and "
            "create the follow-up ticket by hand",
            order_number=order_number, company_id=company_id, error=str(exc),
        )


async def _invoice(
    *,
    order_number: str,
    items: Sequence[Mapping[str, Any]],
    company_id: int,
    user_id: int,
    shipping: Shipping,
    invoice_name: str | None,
    freight_amount: Decimal | None,
) -> None:
    products = await shop_repo.list_products_by_ids(
        [int(item.get("product_id") or 0) for item in items], company_id=company_id
    )
    product_lookup = {int(product["id"]): product for product in products}
    if shipping.option == LOCAL_PICKUP:
        freight_amount = Decimal("0.00")
    elif freight_amount is None:
        # Worked out from current catalogue data. The freight service leaves out
        # subscriptions and keeps the physical products of a mixed order.
        summary = freight_rules_service.calculate_cart_freight(
            items, product_lookup, await freight_rules_repo.list_rules(active_only=True)
        )
        freight_amount = quantize_money(summary["freight_total"])

    physical_items = [
        dict(item)
        for item in items
        if (product_lookup.get(int(item.get("product_id") or 0)) or {}).get("subscription_category_id") is None
    ]
    result = await invoice_generator_service.generate_order_invoice(
        order_number=order_number,
        created_by=user_id,
        company_id=company_id,
        user_name=invoice_name,
        order_items=physical_items,
        freight_amount=freight_amount,
    ) or {}
    invoice_status = str(result.get("status") or "")
    if invoice_status == "succeeded":
        xero_result = result.get("xero_result") or {}
        if str(xero_result.get("status") or "") != "succeeded":
            log_error(
                "Shop order invoice created locally but not synced to Xero",
                order_number=order_number,
                company_id=company_id,
                invoice_id=result.get("invoice_id"),
                xero_status=xero_result.get("status"),
                reason=xero_result.get("reason") or xero_result.get("error"),
            )
    elif invoice_status != "skipped" or physical_items:
        log_error(
            "Shop order invoice was not generated",
            order_number=order_number,
            company_id=company_id,
            status=invoice_status,
            reason=result.get("reason"),
            error=result.get("error"),
        )


def as_text(value: Any) -> str:
    """Typed text for a ticket's HTML, so markup in it is shown rather than used."""
    return escape(str(value or ""), quote=False)


def item_lines(items: Sequence[Mapping[str, Any]]) -> tuple[list[str], Decimal]:
    """The items as numbered ticket lines, and their total."""
    lines: list[str] = []
    total = Decimal("0.00")
    for index, item in enumerate(items, start=1):
        quantity = int(item.get("quantity") or 0)
        unit_price = effective_unit_price(item)
        line_total = quantize_money(unit_price * quantity)
        total += line_total
        coterm_note = ""
        if is_truthy(item.get("coterm_enabled")) and item.get("coterm_end_date"):
            coterm_note = f" | Co-term renewal: {item.get('coterm_end_date')}"
        lines.append(
            f"{index}. {as_text(item.get('product_name') or 'Unnamed product')}"
            f" | Product ID: {item.get('product_id')}"
            f" | SKU: {item.get('product_sku') or 'N/A'}"
            f" | Vendor SKU: {item.get('product_vendor_sku') or 'N/A'}"
            f" | Quantity: {quantity}"
            f" | Unit price: ${unit_price}"
            f" | Line total: ${line_total}"
            f"{coterm_note}"
        )
    return lines, total


def shipping_lines(shipping: Shipping) -> list[str]:
    if shipping.option != SPECIFIC_ADDRESS:
        return []
    return [
        "",
        "### Shipping address",
        f"- Street: {as_text(shipping.street)}",
        f"- City: {as_text(shipping.city)}",
        f"- State: {as_text(shipping.state)}",
        f"- Postcode: {as_text(shipping.postcode)}",
        f"- Country: {as_text(shipping.country)}",
    ]


def shipping_label(shipping: Shipping) -> str:
    return _SHIPPING_LABELS.get(shipping.option, shipping.option)


async def _raise_ticket(
    *,
    order_number: str,
    items: Sequence[Mapping[str, Any]],
    company_id: int,
    user_id: int,
    po_number: str | None,
    shipping: Shipping,
    requester: Requester,
    placed_by: str | None,
    on_behalf: bool,
    quote_number: str | None,
) -> None:
    lines, total = item_lines(items)
    placed_by = placed_by or f"User #{user_id}"
    requested_by = requester.name or requester.email or placed_by
    if requester.email and requester.email != requested_by:
        requested_by = f"{requested_by} ({requester.email})"
    if on_behalf:
        requested_by = f"{requested_by} (placed on their behalf)"

    description = [
        "## Quote Accepted" if quote_number else "## Cart Order Submitted",
        "",
        f"- Order number: {order_number}",
        *([f"- Quote number: {quote_number}"] if quote_number else []),
        f"- Company ID: {company_id}",
        f"- User ID: {user_id}",
        f"- Placed by: {as_text(placed_by)}",
        f"- Requested by: {as_text(requested_by)}",
        f"- PO number: {as_text(po_number) or 'Not provided'}",
        f"- Shipping option: {shipping_label(shipping)}",
        f"- Order total: ${total}",
        "",
        "### Items",
        *lines,
        *shipping_lines(shipping),
    ]
    subject = (
        f"Quote {quote_number} accepted: order {order_number} requires processing"
        if quote_number
        else f"Cart order {order_number} requires processing"
    )
    await tickets_service.create_ticket(
        subject=subject,
        description=sanitize_rich_text("\n".join(description)).html,
        requester_id=requester.user_id if requester.user_id is not None else user_id,
        requester_staff_id=requester.staff_id,
        company_id=company_id,
        assigned_user_id=None,
        priority="normal",
        status=await tickets_service.resolve_status_or_default(None),
        category="shop-order",
        module_slug="shop",
        external_reference=order_number,
        trigger_automations=True,
        initial_reply_author_id=user_id,
    )
