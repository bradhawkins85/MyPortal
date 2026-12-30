"""Quotes keep the price they were saved at."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features.quotes import routes
from app.repositories import shop as shop_repo
from app.services import shop_orders


def test_saving_a_cart_locks_the_price_the_cart_charges(monkeypatch):
    saved: list[dict] = []

    async def create_quote(**kwargs):
        saved.append(kwargs)
        return len(saved)

    main_module = SimpleNamespace(
        _load_company_section_context=AsyncMock(
            return_value=({"id": 1, "is_super_admin": True}, {}, {"id": 7, "is_vip": 1}, 7, None)
        )
    )
    monkeypatch.setattr(routes, "_main", lambda: main_module)
    monkeypatch.setattr(routes.session_manager, "load_session", AsyncMock(return_value=SimpleNamespace(id=9)))
    monkeypatch.setattr(routes.cart_repo, "list_items", AsyncMock(return_value=[{"product_id": 5, "quantity": 2}]))
    monkeypatch.setattr(routes.cart_repo, "clear_cart", AsyncMock())
    monkeypatch.setattr(
        routes.shop_repo,
        "list_products_by_ids",
        AsyncMock(return_value=[{"id": 5, "price": Decimal("20.00"), "vip_price": Decimal("17.50")}]),
    )
    monkeypatch.setattr(routes.shop_repo, "create_quote", create_quote)
    request = SimpleNamespace(form=AsyncMock(return_value={}), url_for=lambda name: "/cart")

    asyncio.run(routes.save_as_quote(request))
    assert [row["unit_price"] for row in saved] == [Decimal("17.50")]


def test_order_failure_says_what_was_already_saved(monkeypatch):
    calls = AsyncMock(side_effect=[(5, 4), ValueError("Insufficient stock")])
    monkeypatch.setattr(shop_repo, "create_order", calls)
    monkeypatch.setattr(shop_orders.shop_service, "maybe_send_stock_notification_by_id", AsyncMock())
    monkeypatch.setattr(shop_orders, "_send_webhook", AsyncMock())

    async def run():
        await shop_orders.create_order_records(
            items=[{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 1}],
            company_id=7, user_id=1, po_number=None,
            shipping=shop_orders.Shipping(), requester=shop_orders.Requester(),
        )

    with pytest.raises(shop_orders.OrderFailed) as caught:
        asyncio.run(run())
    assert caught.value.saved == 1
    assert caught.value.order_number.startswith("ORD")
