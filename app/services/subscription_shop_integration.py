"""Service for integrating subscriptions with the shop/cart system."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from loguru import logger

from app.repositories import shop as shop_repo
from app.repositories import subscriptions as subscriptions_repo
from app.services import shop as shop_service
from app.services import subscription_pricing
from app.services import subscription_billing


def _is_active(item: dict[str, Any]) -> bool:
    value = item.get("active")
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


async def create_subscriptions_from_order(
    *,
    order_number: str,
    company_id: int,
    user_id: int,
    cart_items: list[dict[str, Any]] | None = None,
    unit_prices: Mapping[int, Decimal] | None = None,
) -> list[dict[str, Any]]:
    """Create subscriptions for all eligible products in an order.
    
    This should be called after an order is successfully placed.
    
    Args:
        order_number: The order number
        company_id: The customer company ID
        user_id: The user who placed the order
        unit_prices: Agreed prices by product ID (from an accepted quote), used
            instead of the current shop price

    Returns:
        List of created subscriptions
    """
    # Get order items
    order_items = await shop_repo.list_order_items(order_number, company_id)
    if not order_items:
        logger.warning("No order items found", order_number=order_number)
        return []
    
    # Get product IDs from order items
    product_ids = [int(item["product_id"]) for item in order_items]
    
    # Get product details to check which ones are subscription products
    products = await shop_repo.list_products_by_ids(product_ids, company_id=company_id)
    product_lookup: dict[int, dict[str, Any]] = {
        int(p["id"]): p for p in products if p.get("id")
    }
    
    created_subscriptions: list[dict[str, Any]] = []
    today = date.today()
    cart_item_lookup = {
        int(item.get("product_id") or 0): item
        for item in (cart_items or [])
        if int(item.get("product_id") or 0) > 0
    }
    
    for item in order_items:
        product_id = int(item["product_id"])
        product = product_lookup.get(product_id)
        
        if not product:
            logger.warning(
                "Product not found for order item",
                product_id=product_id,
                order_number=order_number,
            )
            continue
        
        # Check if this is a subscription product
        subscription_category_id = product.get("subscription_category_id")
        if subscription_category_id is None:
            # Not a subscription product, skip
            continue
        
        # Get cart metadata if available (co-term settings)
        # For v1, we'll create full-term subscriptions
        # In a full implementation, we'd check cart_repo for coterm settings
        
        quantity = int(item.get("quantity", 1))
        is_vip = bool(int(item.get("is_vip") or 0) == 1)
        unit_price = (unit_prices or {}).get(product_id)
        if unit_price is None:
            unit_price = shop_service.get_product_price(product, is_vip=is_vip)
        
        # Newer products leave the legacy commitment_type column empty and set
        # only the price option they offer, so use the effective billing plan.
        billing_plan = shop_service.get_subscription_billing_plan(product)
        commitment_type = (
            billing_plan[0]
            if billing_plan
            else str(product.get("commitment_type") or "").strip().lower()
        )
        term_days = 30 if commitment_type == "monthly" else 365
        
        # Adopt manually maintained recurring items by SKU. Their already billed
        # quantity and schedule are retained; only the newly ordered quantity is
        # added, so existing licences are never invoiced again.
        # An inactive item belongs to a deleted or cancelled subscription: it is
        # reused as the billing row but its old quantity and schedule are not.
        existing_recurring = await subscription_billing.find_existing_item(company_id, product)
        reused_recurring = existing_recurring
        if existing_recurring and not _is_active(existing_recurring):
            existing_recurring = None
        adopted_quantity = 0
        if existing_recurring:
            adopted_quantity = subscription_billing.recurring_quantity(existing_recurring)

        # Calculate subscription dates, preserving an adopted item's term.
        cart_item = cart_item_lookup.get(product_id)
        start_date = (
            existing_recurring.get("start_date")
            if existing_recurring and existing_recurring.get("start_date")
            else today
        )
        end_date = subscription_pricing.calculate_full_term_end_date(
            start_date, term_days
        )
        prorated_price = None
        if existing_recurring and existing_recurring.get("end_date"):
            end_date = existing_recurring["end_date"]
        elif (
            cart_item
            and bool(cart_item.get("coterm_enabled"))
            and cart_item.get("coterm_end_date")
            and cart_item.get("coterm_price") is not None
        ):
            end_date = cart_item["coterm_end_date"]
            prorated_price = Decimal(str(cart_item["coterm_price"]))
        
        # Create the subscription
        try:
            subscription = await subscriptions_repo.create_subscription(
                customer_id=company_id,
                product_id=product_id,
                subscription_category_id=subscription_category_id,
                start_date=start_date,
                end_date=end_date,
                quantity=adopted_quantity + quantity,
                unit_price=unit_price,
                prorated_price=prorated_price,
                status="active",
                auto_renew=True,
                created_by=user_id,
            )
            recurring_item = await subscription_billing.sync_subscription_recurring_item(
                subscription,
                existing=existing_recurring or reused_recurring,
                preserve_existing_schedule=existing_recurring is not None,
            )

            from app.services.invoice_generator import generate_subscription_invoice

            purchase_unit_price = prorated_price if prorated_price is not None else unit_price
            created_subscriptions.append(subscription)

            invoice_result = await generate_subscription_invoice(
                company_id,
                recurring_item=recurring_item,
                quantity=quantity,
                unit_amount=Decimal(str(purchase_unit_price)),
            )
            subscription["invoice_result"] = invoice_result
            
            logger.info(
                "Created subscription from order",
                subscription_id=subscription["id"],
                order_number=order_number,
                product_id=product_id,
                company_id=company_id,
                start_date=start_date,
                end_date=end_date,
            )
        
        except Exception as exc:
            logger.error(
                "Failed to create subscription from order",
                order_number=order_number,
                product_id=product_id,
                error=str(exc),
            )
            # Don't fail the whole order, continue with other items
            continue
    
    if created_subscriptions:
        logger.info(
            "Created subscriptions from order",
            order_number=order_number,
            count=len(created_subscriptions),
        )
    
    return created_subscriptions
