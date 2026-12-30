"""Accepting, asking about and declining a quote from its link."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import quote_acceptance as acceptance
from app.services import shop_orders

FORM = {
    "name": "Sam Lee",
    "email": "Sam@Example.com",
    "street": "1 High St",
    "city": "Perth",
    "postcode": "6000",
    "agree": "1",
}


class FakeResponses:
    """The quote_responses repository, keeping its once-only claims."""

    ACCEPTED = "accepted"
    DECLINED = "declined"

    def __init__(self) -> None:
        self.response: dict[str, Any] | None = None
        self.codes: list[dict[str, Any]] = []
        self.locked: dict[int, Decimal] = {}

    async def lock_price(self, row_id, price):
        self.locked[row_id] = price

    async def get_response(self, company_id, quote_number):
        return self.response

    async def claim_accepted(self, values):
        if self.response and self.response["response"] == "accepted":
            return False
        self.response = {**values, "response": "accepted", "order_number": None}
        return True

    async def record_declined(self, values):
        if self.response:
            return False
        self.response = {**values, "response": "declined"}
        return True

    async def set_order_number(self, company_id, quote_number, order_number):
        self.response["order_number"] = order_number

    async def count_recent_codes(self, company_id, quote_number, since):
        return sum(code["created_at"] >= since for code in self.codes)

    async def create_code(self, values):
        self.codes.append({**values, "id": len(self.codes) + 1, "attempts": 0, "used_at": None})

    async def get_code(self, company_id, quote_number, reference):
        return next((dict(code) for code in self.codes if code["reference"] == reference), None)

    async def take_attempt(self, code_id, *, limit, now):
        code = self.codes[code_id - 1]
        if code["attempts"] >= limit or code["used_at"] or code["expires_at"] <= now:
            return False
        code["attempts"] += 1
        return True

    async def set_code_total(self, code_id, total):
        self.codes[code_id - 1]["total"] = total

    async def mark_used(self, code_id, now):
        if self.codes[code_id - 1]["used_at"]:
            return False
        self.codes[code_id - 1]["used_at"] = now
        return True

    async def purge_codes(self, before):
        self.codes = [code for code in self.codes if code["expires_at"] >= before]


@pytest.fixture
def world(monkeypatch):
    """One quote for two $50.00 widgets with $12.00 freight, and everything it touches recorded."""
    state = SimpleNamespace(
        repo=FakeResponses(), emails=[], tickets=[], notices=[], orders=[], finished=[], background=[],
        company={"id": 7, "name": "Example Pty Ltd", "is_vip": 0, "require_po": 0, "payment_method": "invoice"},
        staff={"id": 31, "enabled": 1, "is_ex_staff": 0}, users=[{"id": 41}],
        product={"id": 5, "name": "Widget", "price": Decimal("99.00"), "stock": 10,
                 "subscription_category_id": None},
        items=[{"id": 1, "product_id": 5, "quantity": 2, "price": Decimal("50.00"), "unit_price": Decimal("50.00"),
                "product_name": "Widget", "sku": "W-1", "vendor_sku": "V-1", "subscription_category_id": None}],
        quote={"quote_number": "QUO123", "company_id": 7, "user_id": 2, "assigned_user_id": 3,
               "magic_link_token": "tok", "po_number": None,
               "expires_at": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=5)},
        freight=Decimal("12.00"), order_error=None,
    )

    async def value(result):
        return result

    async def send_email(**kwargs):
        state.emails.append(kwargs)
        return True, {}

    async def create_ticket(**kwargs):
        state.tickets.append(kwargs)
        return {"id": len(state.tickets)}

    async def emit(**kwargs):
        state.notices.append(kwargs)

    async def create_order_records(**kwargs):
        if state.order_error:
            raise state.order_error
        state.orders.append(kwargs)
        return "ORD1"

    async def finish_order(**kwargs):
        state.finished.append(kwargs)

    async def log_action(**kwargs):
        return None

    def queue(factory, **kwargs):
        state.background.append(factory)

    monkeypatch.setattr(acceptance, "repo", state.repo)
    monkeypatch.setattr(acceptance, "queue_background_task", queue)
    monkeypatch.setattr(acceptance.shop_repo, "get_quote_summary_by_magic_link_token",
                        lambda token: value(dict(state.quote) if token == "tok" else None))
    monkeypatch.setattr(acceptance.shop_repo, "list_quote_items",
                        lambda number, company_id: value([dict(item) for item in state.items]))
    monkeypatch.setattr(acceptance.shop_repo, "list_products_by_ids", lambda ids, **kw: value([state.product]))
    monkeypatch.setattr(acceptance.shop_repo, "get_product_by_id", lambda pid, **kw: value(state.product))
    monkeypatch.setattr(acceptance.company_repo, "get_company_by_id", lambda cid: value(state.company))
    monkeypatch.setattr(acceptance.staff_repo, "get_staff_by_company_and_email", lambda cid, email: value(state.staff))
    monkeypatch.setattr(acceptance.user_repo, "list_active_users_by_email_in_companies",
                        lambda email, cids: value(state.users))
    monkeypatch.setattr(acceptance.user_repo, "get_user_by_id", lambda uid: value({"id": uid}))
    monkeypatch.setattr(acceptance, "freight_for", lambda items: value(state.freight))
    monkeypatch.setattr(acceptance.email_service, "send_email", send_email)
    monkeypatch.setattr(acceptance.tickets_service, "create_ticket", create_ticket)
    monkeypatch.setattr(acceptance.tickets_service, "resolve_status_or_default", lambda status: value("open"))
    monkeypatch.setattr(acceptance.notifications, "emit_notification", emit)
    monkeypatch.setattr(acceptance.audit_service, "log_action", log_action)
    monkeypatch.setattr(shop_orders, "create_order_records", create_order_records)
    monkeypatch.setattr(shop_orders, "finish_order", finish_order)
    monkeypatch.setattr(acceptance.secrets, "randbelow", lambda limit: 4321)
    return state


async def _drain(world) -> None:
    while world.background:
        await world.background.pop(0)()


async def _view():
    return await acceptance.load("tok")


async def _ask_for_code(world, **changes) -> str:
    reference = await acceptance.request_code(await _view(), {**FORM, **changes})
    await _drain(world)
    return reference


def test_accepting_orders_at_the_quoted_price(world):
    async def run():
        reference = await _ask_for_code(world, po_number="PO-9")
        await acceptance.confirm(await _view(), reference, " 004 321 ", ip="203.0.113.1")
        await _drain(world)

    asyncio.run(run())
    code_email, confirmation = world.emails
    assert code_email["recipients"] == ["sam@example.com"]
    assert "004321" in code_email["html_body"] and "$112.00" in code_email["html_body"]
    assert "004321" not in code_email["subject"]
    assert "$112.00" in confirmation["html_body"]

    [order] = world.orders
    assert order["items"][0]["unit_price"] == Decimal("50.00")
    assert order["po_number"] == "PO-9"
    assert order["user_id"] == 41
    assert order["requester"] == shop_orders.Requester("Sam Lee", "sam@example.com", 31, 41)
    assert order["shipping"].street == "1 High St"
    [finished] = world.finished
    assert finished["freight_amount"] == Decimal("12.00")
    assert finished["subscription_unit_prices"] == {5: Decimal("50.00")}
    assert world.repo.response["order_number"] == "ORD1"
    assert {notice["user_id"] for notice in world.notices} == {2, 3}
    assert world.tickets == []


def test_code_is_not_stored_as_typed(world):
    asyncio.run(_ask_for_code(world))
    [code] = world.repo.codes
    assert "004321" not in str(code)


def test_only_one_acceptance_wins(world):
    async def run():
        first = await _ask_for_code(world)
        second = await _ask_for_code(world)
        # Both people opened the page before either confirmed.
        view_a, view_b = await _view(), await _view()
        await acceptance.confirm(view_a, first, "004321", ip=None)
        with pytest.raises(acceptance.FormError, match="already been accepted"):
            await acceptance.confirm(view_b, second, "004321", ip=None)
        await _drain(world)

    asyncio.run(run())
    assert len(world.orders) == 1


def test_wrong_codes_run_out(world):
    async def run():
        reference = await _ask_for_code(world)
        for _ in range(acceptance.MAX_ATTEMPTS):
            with pytest.raises(acceptance.FormError) as caught:
                await acceptance.confirm(await _view(), reference, "999999", ip=None)
            assert "code" in caught.value.errors
        with pytest.raises(acceptance.FormError, match="Too many wrong codes"):
            await acceptance.confirm(await _view(), reference, "004321", ip=None)

    asyncio.run(run())
    assert world.repo.response is None


@pytest.mark.parametrize(
    "staff,users",
    [(None, []), ({"id": 31, "enabled": 0, "is_ex_staff": 0}, [{"id": 41}]),
     ({"id": 31, "enabled": 1, "is_ex_staff": 1}, [{"id": 41}])],
)
def test_unknown_or_former_staff_look_the_same_but_cannot_accept(world, staff, users):
    world.staff, world.users = staff, users

    async def run():
        reference = await _ask_for_code(world)
        assert reference
        with pytest.raises(acceptance.FormError) as caught:
            await acceptance.confirm(await _view(), reference, "004321", ip=None)
        assert caught.value.errors == {"code": "That code isn't right. Check the latest email and try again."}

    asyncio.run(run())
    assert world.emails == []
    assert world.repo.response is None


def test_codes_are_limited_per_quote(world):
    async def run():
        for _ in range(acceptance.MAX_CODES_PER_HOUR):
            await _ask_for_code(world)
        with pytest.raises(acceptance.FormError, match="Too many codes"):
            await _ask_for_code(world)

    asyncio.run(run())
    assert len(world.emails) == acceptance.MAX_CODES_PER_HOUR


def test_expired_quote_cannot_be_accepted_or_declined(world):
    async def run():
        reference = await _ask_for_code(world)
        world.quote["expires_at"] = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
        view = await _view()
        for attempt in (
            acceptance.request_code(view, FORM),
            acceptance.confirm(view, reference, "004321", ip=None),
            acceptance.decline(view, {}, ip=None),
        ):
            with pytest.raises(acceptance.FormError, match="expired"):
                await attempt

    asyncio.run(run())
    assert world.repo.response is None


def test_missing_details_are_listed_by_field(world):
    world.company["require_po"] = 1

    async def run():
        with pytest.raises(acceptance.FormError) as caught:
            await acceptance.request_code(await _view(), {})
        return caught.value.errors

    assert set(asyncio.run(run())) == {"name", "email", "po_number", "street", "city", "postcode", "agree"}


def test_changed_total_is_shown_before_ordering(world):
    async def run():
        reference = await _ask_for_code(world)
        world.freight = Decimal("20.00")
        with pytest.raises(acceptance.TotalChanged) as caught:
            await acceptance.confirm(await _view(), reference, "004321", ip=None)
        assert caught.value.total == Decimal("120.00")
        assert world.repo.response is None
        await acceptance.confirm(await _view(), reference, "004321", ip=None)
        await _drain(world)

    asyncio.run(run())
    assert world.finished[0]["freight_amount"] == Decimal("20.00")


def test_pickup_has_no_freight_or_address(world):
    async def run():
        reference = await _ask_for_code(world, shipping_option="local_pickup", street="", city="", postcode="")
        await acceptance.confirm(await _view(), reference, "004321", ip=None)
        await _drain(world)

    asyncio.run(run())
    assert world.repo.response["total"] == Decimal("100.00")
    assert world.orders[0]["shipping"] == shop_orders.Shipping(option="local_pickup")


def _accept(world) -> None:
    async def run():
        reference = await _ask_for_code(world)
        await acceptance.confirm(await _view(), reference, "004321", ip=None)
        await _drain(world)

    asyncio.run(run())


def test_stock_shortfall_opens_a_ticket(world):
    world.product["stock"] = 1
    _accept(world)
    assert world.orders == [] and world.finished == []
    assert world.repo.response["response"] == "accepted"
    [ticket] = world.tickets
    assert "needs attention" in ticket["subject"]
    assert "Widget has 1 in stock, 2 needed" in ticket["description"]
    assert len(world.emails) == 2


def test_stock_sold_while_ordering_opens_a_ticket_and_no_invoice(world):
    world.order_error = shop_orders.OrderFailed("Insufficient stock", order_number="ORD9", saved=1)
    _accept(world)
    assert world.finished == []
    assert "ORD9" in world.tickets[0]["description"]


def test_card_only_company_opens_a_ticket(world):
    world.company["payment_method"] = "stripe"
    _accept(world)
    assert world.orders == []
    assert "pay by card" in world.tickets[0]["description"]


def test_accepter_without_a_login_uses_the_quote_creator(world):
    world.users = []
    _accept(world)
    assert world.orders[0]["user_id"] == 2
    assert world.orders[0]["requester"].user_id is None


def test_question_is_escaped(world):
    async def run():
        await acceptance.ask(await _view(), {
            "name": "<b>Sam</b>", "email": "sam@example.com",
            "question": "<img src=x onerror=alert(1)> Is this in <strong>black</strong>?",
        })

    asyncio.run(run())
    [ticket] = world.tickets
    assert ticket["subject"] == "Question about quote QUO123"
    assert "<img" not in ticket["description"] and "<strong>" not in ticket["description"]
    assert "&lt;strong&gt;black" in ticket["description"]
    # Typed on an open link, so it is not filed as if a signed-in user had raised it.
    assert ticket["requester_id"] is None
    assert "not verified" in ticket["description"]


def test_declined_quote_can_still_be_accepted(world):
    async def run():
        await acceptance.decline(await _view(), {"reason": "Too dear"}, ip=None)
        assert (await _view()).declined

    asyncio.run(run())
    assert "Too dear" in world.notices[0]["message"]
    _accept(world)
    assert world.repo.response["response"] == "accepted"
    assert len(world.orders) == 1


def test_unlocked_prices_are_locked_on_first_view(world):
    world.items[0]["unit_price"] = None
    world.items[0]["price"] = Decimal("1.00")
    view = asyncio.run(_view())
    assert world.repo.locked == {1: Decimal("99.00")}
    assert view.subtotal == Decimal("198.00")


def test_unknown_link(world):
    assert asyncio.run(acceptance.load("nope")) is None
    assert asyncio.run(acceptance.load("")) is None
