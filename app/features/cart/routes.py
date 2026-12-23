"""Cart routes for the ``cart`` feature pack."""

from __future__ import annotations

from datetime import date
import secrets
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, status
from fastapi.datastructures import FormData
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import URL

from app.services import invoice_generator as invoice_generator_service


router = APIRouter(tags=["Cart"])


def _quantize_money(value: Any) -> Decimal:
    """Return *value* as a two-decimal Decimal for cart money calculations."""
    if isinstance(value, Decimal):
        raw = value
    else:
        try:
            raw = Decimal(str(value or 0))
        except (InvalidOperation, TypeError, ValueError):
            raw = Decimal("0")
    try:
        return raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0.00")


def _is_truthy(value: Any) -> bool:
    """Return whether *value* should be treated as a checked/true form value."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "on", "yes"}


def _effective_cart_unit_price(item: Mapping[str, Any]) -> Decimal:
    """Return the price that should be charged for a cart line item."""
    coterm_price = item.get("coterm_price")
    if _is_truthy(item.get("coterm_enabled")) and coterm_price is not None:
        return _quantize_money(coterm_price)
    return _quantize_money(item.get("unit_price"))


@lru_cache(maxsize=1)
def _main():
    from app import main as main_module

    return main_module


def _staff_display_name(member: Mapping[str, Any]) -> str | None:
    name = " ".join(
        part
        for part in (
            str(member.get("first_name") or "").strip(),
            str(member.get("last_name") or "").strip(),
        )
        if part
    )
    return name or (str(member.get("email") or "").strip() or None)


async def _list_order_requester_options(company_id: int) -> list[dict[str, Any]]:
    """Return the active staff a technician may place an order on behalf of.

    Uses the same choices as the staff onboarding "Requested by" selector: enabled,
    current staff with an email on one of the company's domains.
    """
    from app.features.staff.helpers import _filter_staff_for_offboarding_choices

    main_module = _main()
    company_record = await main_module.company_repo.get_company_by_id(company_id)
    return _filter_staff_for_offboarding_choices(
        await main_module.staff_repo.list_active_staff_for_offboarding(company_id),
        list((company_record or {}).get("email_domains") or []),
    )


async def _resolve_order_requester(
    raw_value: Any, user: Mapping[str, Any], request: Request, company_id: int
) -> dict[str, Any] | None:
    """Validate the staff member a technician is placing an order on behalf of."""
    main_module = _main()
    value = str(raw_value or "").strip()
    if not value:
        return None
    if not await main_module._has_admin_technician_access(user, request):
        raise main_module.HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only technicians can place orders on behalf of another staff member",
        )
    try:
        staff_id = int(value)
    except ValueError:
        staff_id = 0
    for member in await _list_order_requester_options(company_id):
        try:
            member_id = int(member.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if staff_id > 0 and member_id == staff_id:
            return dict(member)
    raise main_module.HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Select an active staff member with an email address as the requester",
    )


@router.post("/cart/add", response_class=RedirectResponse, include_in_schema=False)
async def add_to_cart(request: Request) -> RedirectResponse:
    main_module = _main()
    (
        user,
        membership,
        company,
        company_id,
        redirect,
    ) = await main_module._load_company_section_context(
        request,
        permission_field="can_access_cart",
    )
    if redirect:
        return redirect

    session = await main_module.session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    form = await request.form()
    product_id_raw = form.get("productId")
    quantity_raw = form.get("quantity")
    upgrade_from_values: Sequence[str] = []
    if isinstance(form, FormData):
        upgrade_from_values = form.getlist("upgradeFrom")
    else:
        upgrade_raw = form.get("upgradeFrom")
        if upgrade_raw is not None:
            upgrade_from_values = [upgrade_raw]
    upgrade_source_candidates: list[int] = []
    seen_upgrade_sources: set[int] = set()
    for raw_value in upgrade_from_values:
        try:
            resolved = int(str(raw_value))
        except (TypeError, ValueError):
            continue
        if resolved <= 0 or resolved in seen_upgrade_sources:
            continue
        upgrade_source_candidates.append(resolved)
        seen_upgrade_sources.add(resolved)

    try:
        product_id = int(product_id_raw)
    except (TypeError, ValueError):
        message = quote("Invalid product selection.")
        return RedirectResponse(
            url=f"{request.url_for('cart_page')}?cartError={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        requested_quantity = int(quantity_raw) if quantity_raw is not None else 1
    except (TypeError, ValueError):
        requested_quantity = 1
    if requested_quantity <= 0:
        requested_quantity = 1

    product = await main_module.shop_repo.get_product_by_id(
        product_id,
        company_id=company_id,
    )
    if not product:
        message = quote("Product is unavailable.")
        return RedirectResponse(
            url=f"{request.url_for('cart_page')}?cartError={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    is_vip = bool(company and int(company.get("is_vip") or 0) == 1)
    if main_module.shop_service.is_price_below_dbp_threshold(product, is_vip=is_vip):
        message = quote("Product is unavailable.")
        return RedirectResponse(
            url=f"{request.url_for('cart_page')}?cartError={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    subscription_category_id = product.get("subscription_category_id")
    if subscription_category_id is not None:
        active_subscription_product_ids = await main_module.subscriptions_repo.get_active_subscription_product_ids(company_id)
        if product_id in active_subscription_product_ids:
            message = quote("You already have an active subscription for this product. Please manage your subscription from the Subscriptions page.")
            return RedirectResponse(
                url=f"{request.url_for('shop_page')}?cart_error={message}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

    existing = await main_module.cart_repo.get_item(session.id, product_id)
    existing_quantity = existing.get("quantity") if existing else 0

    selected_upgrade_source: int | None = None
    if upgrade_source_candidates:
        source_products = await main_module.shop_repo.list_products_by_ids(
            upgrade_source_candidates,
            company_id=company_id,
        )
        valid_upgrade_sources: dict[int, set[int]] = {}
        for source_product in source_products:
            try:
                source_id = int(source_product.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if source_id <= 0:
                continue
            related_ids: set[int] = set()
            for related_id in source_product.get("upsell_product_ids") or []:
                try:
                    resolved_related = int(related_id)
                except (TypeError, ValueError):
                    continue
                if resolved_related > 0:
                    related_ids.add(resolved_related)
            if related_ids:
                valid_upgrade_sources[source_id] = related_ids

        if valid_upgrade_sources:
            for candidate in upgrade_source_candidates:
                related = valid_upgrade_sources.get(candidate)
                if not related or product_id not in related:
                    continue
                existing_source = await main_module.cart_repo.get_item(session.id, candidate)
                if not existing_source:
                    continue
                selected_upgrade_source = candidate
                break

    unit_price = main_module.shop_service.get_product_price(product, is_vip=is_vip)
    new_quantity = existing_quantity + requested_quantity

    if selected_upgrade_source is not None:
        await main_module.cart_repo.remove_items(session.id, [selected_upgrade_source])

    await main_module.cart_repo.upsert_item(
        session_id=session.id,
        product_id=product_id,
        quantity=new_quantity,
        unit_price=unit_price,
        name=str(product.get("name") or ""),
        sku=str(product.get("sku") or ""),
        vendor_sku=product.get("vendor_sku"),
        description=product.get("description"),
        image_url=product.get("image_url"),
    )

    cart_url = request.url_for("cart_page")
    if selected_upgrade_source is not None:
        cart_message = quote("Upgrade applied.")
    else:
        cart_message = quote("Item added to cart.")
    return RedirectResponse(
        url=f"{cart_url}?cartMessage={cart_message}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/cart/add-package", response_class=RedirectResponse, include_in_schema=False)
async def add_package_to_cart(request: Request) -> RedirectResponse:
    main_module = _main()
    (
        user,
        _membership,
        company,
        company_id,
        redirect,
    ) = await main_module._load_company_section_context(
        request,
        permission_field="can_access_cart",
    )
    if redirect:
        return redirect

    session = await main_module.session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    form = await request.form()
    package_id_raw = form.get("packageId")
    quantity_raw = form.get("quantity")

    try:
        package_id = int(package_id_raw)
    except (TypeError, ValueError):
        return RedirectResponse(url=request.url_for("shop_packages_page"), status_code=status.HTTP_303_SEE_OTHER)

    try:
        requested_quantity = int(quantity_raw) if quantity_raw is not None else 1
    except (TypeError, ValueError):
        requested_quantity = 1
    if requested_quantity <= 0:
        requested_quantity = 1

    is_vip = bool(company and int(company.get("is_vip") or 0) == 1)
    packages = await main_module.shop_packages_service.load_company_packages(
        company_id=company_id,
        is_vip=is_vip,
    )
    selected_package = next((pkg for pkg in packages if int(pkg.get("id") or 0) == package_id), None)
    if not selected_package or selected_package.get("archived") or selected_package.get("is_restricted"):
        message = quote("Selected package is not currently available.")
        return RedirectResponse(
            url=f"{request.url_for('shop_packages_page')}?cart_error={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    items = list(selected_package.get("items") or [])
    if not items:
        message = quote("Package does not contain any products.")
        return RedirectResponse(
            url=f"{request.url_for('shop_packages_page')}?cart_error={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    active_subscription_product_ids = await main_module.subscriptions_repo.get_active_subscription_product_ids(company_id)

    cart_updates: list[tuple[int, int, Decimal, dict[str, Any]]] = []
    for item in items:
        resolved = item.get("resolved_product") or {}
        product_id = int(resolved.get("product_id") or 0)
        if product_id <= 0:
            message = quote("One or more products in the package are unavailable.")
            return RedirectResponse(
                url=f"{request.url_for('shop_packages_page')}?cart_error={message}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        quantity_per_package = int(item.get("quantity") or 0)
        if quantity_per_package <= 0:
            continue
        required_quantity = quantity_per_package * requested_quantity
        product = await main_module.shop_repo.get_product_by_id(
            product_id,
            company_id=company_id,
        )
        if not product:
            message = quote("One or more products in the package are unavailable.")
            return RedirectResponse(
                url=f"{request.url_for('shop_packages_page')}?cart_error={message}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

        subscription_category_id = product.get("subscription_category_id")
        if subscription_category_id is not None and product_id in active_subscription_product_ids:
            product_name = str(product.get("name") or "a product")
            message = quote(
                f"Cannot add package. You already have an active subscription for {product_name}. Please manage your subscription from the Subscriptions page."
            )
            return RedirectResponse(
                url=f"{request.url_for('shop_packages_page')}?cart_error={message}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

        existing_item = await main_module.cart_repo.get_item(session.id, product_id)
        existing_quantity = existing_item.get("quantity") if existing_item else 0

        unit_price = main_module.shop_service.get_product_price(product, is_vip=is_vip)
        new_quantity = existing_quantity + required_quantity
        cart_updates.append(
            (
                product_id,
                new_quantity,
                unit_price,
                product,
            )
        )

    for product_id, new_quantity, unit_price, product in cart_updates:
        await main_module.cart_repo.upsert_item(
            session_id=session.id,
            product_id=product_id,
            quantity=new_quantity,
            unit_price=unit_price,
            name=str(product.get("name") or ""),
            sku=str(product.get("sku") or ""),
            vendor_sku=product.get("vendor_sku"),
            description=product.get("description"),
            image_url=product.get("image_url"),
        )

    main_module.log_info(
        "Shop package added to cart",
        package_id=package_id,
        quantity=requested_quantity,
        added_by=user.get("id") if user else None,
    )

    return RedirectResponse(
        url=f"{request.url_for('shop_page')}?category=packages",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/cart", response_class=HTMLResponse, name="cart_page")
async def view_cart(
    request: Request,
    order_message: str | None = Query(None, alias="orderMessage"),
    cart_error: str | None = Query(None, alias="cartError"),
    cart_message: str | None = Query(None, alias="cartMessage"),
):
    main_module = _main()
    from app.repositories import freight_rules as freight_rules_repo
    from app.services import freight_rules as freight_rules_service
    from app.services.subscription_pricing import (
        calculate_coterm_price,
        get_coterm_anchor_for_product,
    )

    (
        user,
        membership,
        company,
        company_id,
        redirect,
    ) = await main_module._load_company_section_context(
        request,
        permission_field="can_access_cart",
    )
    if redirect:
        return redirect

    session = await main_module.session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    items = await main_module.cart_repo.list_items(session.id)
    cart_items: list[dict[str, Any]] = []
    cart_items_payload: list[dict[str, Any]] = []
    cart_product_ids: list[int] = []
    subtotal = Decimal("0")
    removed_product_ids: list[int] = []
    price_updates = 0
    cart_message_parts = [cart_message] if cart_message else []
    cart_error_parts = [cart_error] if cart_error else []

    try:
        is_vip = bool(company and int(company.get("is_vip") or 0) == 1)
    except (TypeError, ValueError):
        is_vip = False

    product_lookup: dict[int, dict[str, Any]] = {}
    if items:
        product_ids = []
        for item in items:
            try:
                product_ids.append(int(item.get("product_id") or 0))
            except (TypeError, ValueError):
                continue
        if product_ids:
            base_products = await main_module.shop_repo.list_products_by_ids(
                product_ids,
                company_id=company_id,
            )
            product_lookup = {
                int(product.get("id") or 0): product for product in base_products if product.get("id") is not None
            }

    def _resolve_product_price(product: Mapping[str, Any]) -> Decimal:
        return _quantize_money(main_module.shop_service.get_product_price(product, is_vip=is_vip))

    def _normalise_price(value: Any) -> Decimal:
        return _quantize_money(value)

    for item in items:
        quantity = int(item.get("quantity") or 0)
        product_identifier = item.get("product_id")
        try:
            resolved_product_id = int(product_identifier)
        except (TypeError, ValueError):
            resolved_product_id = 0

        product = product_lookup.get(resolved_product_id)
        if not product or resolved_product_id <= 0:
            if resolved_product_id > 0:
                removed_product_ids.append(resolved_product_id)
            continue

        current_price = _resolve_product_price(product)
        stored_price = _normalise_price(item.get("unit_price"))
        if current_price != stored_price:
            price_updates += 1

        name = str(product.get("name") or item.get("product_name") or "")
        sku = str(product.get("sku") or item.get("product_sku") or "")
        vendor_sku = product.get("vendor_sku")
        description = product.get("description")
        description_html = main_module.sanitize_rich_text(str(description or ""), allow_embeds=True).html
        image_url = product.get("image_url")
        subscription_category_id = product.get("subscription_category_id")
        stored_coterm_enabled = _is_truthy(item.get("coterm_enabled"))
        stored_coterm_end_date = item.get("coterm_end_date")
        stored_coterm_price = (
            _normalise_price(item.get("coterm_price"))
            if item.get("coterm_price") is not None
            else None
        )
        coterm_available = False
        coterm_category_name: str | None = None
        coterm_end_date = None
        coterm_price = None
        coterm_enabled = False

        if subscription_category_id is not None and company_id is not None:
            coterm_anchor = await get_coterm_anchor_for_product(
                company_id,
                resolved_product_id,
                subscription_category_id,
            )
            anchor_date = coterm_anchor.get("anchor_date") if coterm_anchor else None
            if anchor_date and anchor_date >= date.today():
                coterm_available = True
                coterm_category_name = coterm_anchor.get("category_name")
                coterm_end_date = anchor_date
                coterm_price = calculate_coterm_price(
                    current_price,
                    date.today(),
                    anchor_date,
                )
                coterm_enabled = stored_coterm_enabled

        effective_unit_price = _effective_cart_unit_price(
            {
                "unit_price": current_price,
                "coterm_enabled": coterm_enabled,
                "coterm_price": coterm_price,
            }
        )
        line_total = effective_unit_price * quantity
        subtotal += line_total

        cart_product_ids.append(resolved_product_id)

        hydrated = dict(item)
        hydrated.update(
            {
                "unit_price": current_price,
                "effective_unit_price": effective_unit_price,
                "full_term_unit_price": current_price,
                "line_total": line_total,
                "available_stock": int(product.get("stock") or 0),
                "subscription_category_id": subscription_category_id,
                "coterm_available": coterm_available,
                "coterm_category_name": coterm_category_name,
                "coterm_enabled": coterm_enabled,
                "coterm_end_date": coterm_end_date,
                "coterm_price": coterm_price,
                "product_name": name,
                "product_sku": sku,
                "product_vendor_sku": vendor_sku,
                "product_description": description,
                "product_image_url": image_url,
            }
        )
        cart_items.append(hydrated)

        if any(
            [
                current_price != stored_price,
                name != item.get("product_name"),
                sku != item.get("product_sku"),
                vendor_sku != item.get("product_vendor_sku"),
                description != item.get("product_description"),
                image_url != item.get("product_image_url"),
                stored_coterm_enabled != coterm_enabled,
                stored_coterm_end_date != coterm_end_date,
                stored_coterm_price != coterm_price,
            ]
        ):
            await main_module.cart_repo.upsert_item(
                session_id=session.id,
                product_id=resolved_product_id,
                quantity=quantity,
                unit_price=current_price,
                name=name,
                sku=sku,
                vendor_sku=vendor_sku,
                description=description,
                image_url=image_url,
                coterm_enabled=coterm_enabled,
                coterm_end_date=coterm_end_date,
                coterm_price=coterm_price,
            )

        cart_items_payload.append(
            {
                "product_id": resolved_product_id,
                "name": name,
                "sku": sku,
                "vendor_sku": vendor_sku,
                "description": description,
                "description_html": description_html,
                "image_url": image_url,
                "unit_price": f"{effective_unit_price:.2f}",
                "quantity": quantity,
                "line_total": f"{line_total:.2f}",
            }
        )

    if removed_product_ids:
        await main_module.cart_repo.remove_items(session.id, removed_product_ids)
        cart_error_parts.append("Some items were removed because they are no longer available.")

    if price_updates:
        cart_message_parts.append("Prices updated to reflect the latest catalog.")

    freight_total = Decimal("0.00")
    freight_breakdown: list[dict[str, Any]] = []
    if cart_items:
        active_freight_rules = await freight_rules_repo.list_rules(active_only=True)
        freight_summary = freight_rules_service.calculate_cart_freight(
            cart_items,
            product_lookup,
            active_freight_rules,
        )
        freight_total = _quantize_money(freight_summary["freight_total"])
        freight_breakdown = freight_summary["breakdown"]

    cart_subtotal = subtotal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    cart_total = (cart_subtotal + freight_total).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )

    recommendations: dict[str, list[dict[str, Any]]] = {"cross_sell": [], "upsell": []}
    if cart_product_ids:
        base_products = await main_module.shop_repo.list_products_by_ids(
            cart_product_ids,
            company_id=company_id,
        )
        product_lookup: dict[int, dict[str, Any]] = {}
        for product in base_products:
            try:
                product_lookup[int(product.get("id") or 0)] = product
            except (TypeError, ValueError):
                continue

        for item in cart_items:
            try:
                product_id = int(item.get("product_id") or 0)
            except (TypeError, ValueError):
                product_id = 0
            product = product_lookup.get(product_id)
            available_stock = 0
            if product:
                try:
                    available_stock = int(product.get("stock") or 0)
                except (TypeError, ValueError):
                    available_stock = 0
            item["available_stock"] = available_stock

        cart_product_id_set = {pid for pid in cart_product_ids}
        cross_sell_targets: dict[int, set[str]] = {}
        upsell_targets: dict[int, dict[str, set[str] | set[int]]] = {}
        for product in base_products:
            base_id = int(product.get("id") or 0)
            base_name = str(product.get("name") or "")
            for entry in product.get("cross_sell_products", []) or []:
                target_id = int(entry.get("id") or 0)
                if (
                    target_id > 0
                    and target_id not in cart_product_id_set
                    and target_id != base_id
                ):
                    cross_sell_targets.setdefault(target_id, set()).add(base_name)
            for entry in product.get("upsell_products", []) or []:
                target_id = int(entry.get("id") or 0)
                if (
                    target_id > 0
                    and target_id not in cart_product_id_set
                    and target_id != base_id
                ):
                    bucket = upsell_targets.setdefault(
                        target_id,
                        {"names": set(), "ids": set()},
                    )
                    bucket["names"].add(base_name)
                    bucket["ids"].add(base_id)

        target_ids = sorted(set(cross_sell_targets) | set(upsell_targets))
        if target_ids:
            related_products = await main_module.shop_repo.list_products_by_ids(
                target_ids,
                company_id=company_id,
            )
            related_map = {int(prod.get("id") or 0): prod for prod in related_products}
            is_vip = bool(company and int(company.get("is_vip") or 0) == 1)

            def _prepare_recommendation(
                *,
                target_id: int,
                source_names: Iterable[str],
                source_ids: Iterable[int] | None = None,
                kind: str,
            ) -> None:
                product = related_map.get(target_id)
                if not product:
                    return
                try:
                    stock_level = int(product.get("stock") or 0)
                except (TypeError, ValueError):
                    stock_level = 0
                if stock_level <= 0:
                    return
                price_value = _quantize_money(
                    main_module.shop_service.get_product_price(product, is_vip=is_vip)
                )
                entry = {
                    "product_id": target_id,
                    "name": product.get("name"),
                    "sku": product.get("sku"),
                    "image_url": product.get("image_url"),
                    "price": price_value,
                    "source_names": sorted({name for name in source_names if name}),
                    "source_product_ids": sorted(
                        {
                            int(pid)
                            for pid in (source_ids or [])
                            if isinstance(pid, int) and pid > 0
                        }
                    ),
                    "kind": kind,
                }
                recommendations.setdefault(kind, []).append(entry)

            for target_id, names in cross_sell_targets.items():
                _prepare_recommendation(
                    target_id=target_id,
                    source_names=names,
                    source_ids=None,
                    kind="cross_sell",
                )
            for target_id, payload in upsell_targets.items():
                _prepare_recommendation(
                    target_id=target_id,
                    source_names=payload.get("names", set()),
                    source_ids=payload.get("ids", set()),
                    kind="upsell",
                )

            for bucket in recommendations.values():
                bucket.sort(key=lambda item: str(item.get("name") or "").lower())

    normalised_cart_message = " ".join(filter(None, cart_message_parts)) or None
    normalised_cart_error = " ".join(filter(None, cart_error_parts)) or None

    try:
        from app.repositories import company_addresses as company_addresses_repo
        company_addresses = await company_addresses_repo.list_for_company(company_id) if company_id else []
    except RuntimeError as exc:  # Supports route tests without an initialised database pool.
        if "not initialised" not in str(exc):
            raise
        company_addresses = []

    can_order_on_behalf = False
    order_requester_options: list[dict[str, Any]] = []
    if company_id and await main_module._has_admin_technician_access(user, request):
        can_order_on_behalf = True
        try:
            order_requester_options = await _list_order_requester_options(company_id)
        except RuntimeError as exc:  # Supports route tests without an initialised database pool.
            if "not initialised" not in str(exc):
                raise

    extra = {
        "title": "Cart",
        "cart_items": cart_items,
        "cart_subtotal": cart_subtotal,
        "freight_total": freight_total,
        "freight_breakdown": freight_breakdown,
        "cart_total": cart_total,
        "order_message": order_message,
        "cart_error": normalised_cart_error,
        "cart_message": normalised_cart_message,
        "cart_items_payload": cart_items_payload,
        "cart_recommendations": recommendations,
        "low_stock_threshold": main_module.SHOP_LOW_STOCK_THRESHOLD,
        "payment_method": (company.get("payment_method") or "invoice_prepay") if company else "invoice_prepay",
        "require_po": bool(company.get("require_po")) if company else False,
        "company_addresses": company_addresses,
        "can_order_on_behalf": can_order_on_behalf,
        "order_requester_options": order_requester_options,
    }
    response = await main_module._render_template("shop/cart.html", request, user, extra=extra)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@router.post(
    "/cart/update",
    response_class=RedirectResponse,
    name="cart_update_items",
    include_in_schema=False,
)
async def update_cart_items(request: Request) -> RedirectResponse:
    main_module = _main()
    from app.services.subscription_pricing import (
        calculate_coterm_price,
        get_coterm_anchor_for_product,
    )

    (
        user,
        membership,
        company,
        company_id,
        redirect,
    ) = await main_module._load_company_section_context(
        request,
        permission_field="can_access_cart",
    )
    if redirect:
        return redirect

    session = await main_module.session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    form = await request.form()
    updates: dict[int, int] = {}
    coterm_updates: dict[int, bool] = {}
    removals: set[int] = set()
    invalid_entries = False
    stock_conflicts: set[int] = set()
    max_quantity = 9999
    coterm_conflicts = False
    coterm_updated_count = 0

    try:
        is_vip = bool(company and int(company.get("is_vip") or 0) == 1)
    except (TypeError, ValueError):
        is_vip = False

    if isinstance(form, FormData):
        items = form.multi_items()
    else:
        items = form.items()

    for key, raw_value in items:
        if isinstance(key, str) and key.startswith("coterm_"):
            suffix = key[len("coterm_") :]
            try:
                product_id = int(suffix)
            except (TypeError, ValueError):
                invalid_entries = True
                continue
            coterm_updates[product_id] = _is_truthy(raw_value)
            continue
        if not isinstance(key, str) or not key.startswith("quantity_"):
            continue
        suffix = key[len("quantity_") :]
        try:
            product_id = int(suffix)
        except (TypeError, ValueError):
            invalid_entries = True
            continue

        value: str | None
        if isinstance(raw_value, (list, tuple)):
            value = str(raw_value[0]).strip() if raw_value else None
        else:
            value = str(raw_value).strip() if raw_value is not None else None

        try:
            quantity = int(value) if value is not None else None
        except (TypeError, ValueError):
            invalid_entries = True
            continue

        if quantity is None:
            invalid_entries = True
            continue

        if quantity <= 0:
            removals.add(product_id)
            continue

        if quantity > max_quantity:
            quantity = max_quantity
            invalid_entries = True

        updates[product_id] = quantity

    updated_count = 0
    for product_id, desired_quantity in updates.items():
        if product_id in removals:
            continue
        existing = await main_module.cart_repo.get_item(session.id, product_id)
        if not existing:
            invalid_entries = True
            removals.add(product_id)
            continue

        current_quantity = int(existing.get("quantity") or 0)
        if current_quantity == desired_quantity:
            continue

        product = await main_module.shop_repo.get_product_by_id(
            product_id,
            company_id=company_id,
        )
        if not product:
            invalid_entries = True
            removals.add(product_id)
            continue

        await main_module.cart_repo.update_item_quantity(
            session_id=session.id,
            product_id=product_id,
            quantity=desired_quantity,
        )
        updated_count += 1

    for product_id, desired_coterm_enabled in coterm_updates.items():
        if product_id in removals:
            continue
        existing = await main_module.cart_repo.get_item(session.id, product_id)
        if not existing:
            invalid_entries = True
            continue

        product = await main_module.shop_repo.get_product_by_id(
            product_id,
            company_id=company_id,
        )
        if not product:
            invalid_entries = True
            removals.add(product_id)
            continue

        current_price = _quantize_money(
            main_module.shop_service.get_product_price(product, is_vip=is_vip)
        )
        coterm_end_date = None
        coterm_price = None

        if desired_coterm_enabled:
            subscription_category_id = product.get("subscription_category_id")
            if subscription_category_id is None:
                desired_coterm_enabled = False
                coterm_conflicts = True
            else:
                coterm_anchor = await get_coterm_anchor_for_product(
                    company_id,
                    product_id,
                    subscription_category_id,
                )
                anchor_date = coterm_anchor.get("anchor_date") if coterm_anchor else None
                if anchor_date and anchor_date >= date.today():
                    coterm_end_date = anchor_date
                    coterm_price = calculate_coterm_price(
                        current_price,
                        date.today(),
                        anchor_date,
                    )
                else:
                    desired_coterm_enabled = False
                    coterm_conflicts = True

        stored_coterm_enabled = _is_truthy(existing.get("coterm_enabled"))
        stored_coterm_end_date = existing.get("coterm_end_date")
        stored_coterm_price = (
            _quantize_money(existing.get("coterm_price"))
            if existing.get("coterm_price") is not None
            else None
        )
        if (
            stored_coterm_enabled == desired_coterm_enabled
            and stored_coterm_end_date == coterm_end_date
            and stored_coterm_price == coterm_price
        ):
            continue

        await main_module.cart_repo.upsert_item(
            session_id=session.id,
            product_id=product_id,
            quantity=int(existing.get("quantity") or 0),
            unit_price=current_price,
            name=str(product.get("name") or existing.get("product_name") or ""),
            sku=str(product.get("sku") or existing.get("product_sku") or ""),
            vendor_sku=product.get("vendor_sku"),
            description=product.get("description"),
            image_url=product.get("image_url"),
            coterm_enabled=desired_coterm_enabled,
            coterm_end_date=coterm_end_date,
            coterm_price=coterm_price,
        )
        coterm_updated_count += 1

    removed_count = 0
    if removals:
        await main_module.cart_repo.remove_items(session.id, removals)
        removed_count = len(removals)

    url = URL(str(request.url_for("cart_page")))
    params: dict[str, str] = {}

    if updated_count or coterm_updated_count:
        fragments = []
        if updated_count:
            fragments.append("Quantities updated")
        if coterm_updated_count:
            fragments.append("Co-term settings updated")
        if removed_count:
            fragments.append("items removed")
        params["cartMessage"] = ", ".join(fragments) + "."
    elif removed_count and not stock_conflicts:
        params["cartMessage"] = "Items removed."

    if stock_conflicts:
        params["cartError"] = "Unable to increase some quantities due to limited stock."
    elif coterm_conflicts:
        params["cartError"] = "Co-term is unavailable for one or more items."
    elif invalid_entries:
        if "cartMessage" in params:
            params["cartError"] = "Some quantities were adjusted."
        else:
            params["cartError"] = "No changes were applied. Please review the quantities entered."

    redirect_url = url.include_query_params(**params) if params else url
    return RedirectResponse(
        url=str(redirect_url),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/cart/remove",
    response_class=RedirectResponse,
    name="cart_remove_items",
    include_in_schema=False,
)
async def remove_cart_items(request: Request) -> RedirectResponse:
    main_module = _main()
    (
        user,
        membership,
        company,
        company_id,
        redirect,
    ) = await main_module._load_company_section_context(
        request,
        permission_field="can_access_cart",
    )
    if redirect:
        return redirect

    session = await main_module.session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    form = await request.form()
    product_ids: list[int] = []
    if isinstance(form, FormData):
        raw_values = form.getlist("remove")
    else:
        raw_value = form.get("remove")
        raw_values = raw_value if isinstance(raw_value, list) else [raw_value] if raw_value is not None else []
    for value in raw_values:
        try:
            product_ids.append(int(value))
        except (TypeError, ValueError):
            continue
    await main_module.cart_repo.remove_items(session.id, product_ids)
    return RedirectResponse(url=request.url_for("cart_page"), status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/cart/place-order",
    response_class=RedirectResponse,
    name="cart_place_order",
    include_in_schema=False,
)
async def place_order(request: Request) -> RedirectResponse:
    main_module = _main()
    (
        user,
        membership,
        company,
        company_id,
        redirect,
    ) = await main_module._load_company_section_context(
        request,
        permission_field="can_access_cart",
    )
    if redirect:
        return redirect

    session = await main_module.session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if company_id is None:
        raise main_module.HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No active company selected")

    payment_method = str((company or {}).get("payment_method") or "invoice").strip().lower()
    if payment_method == "stripe":
        message = quote("Order placement is unavailable while Stripe checkout is required.")
        return RedirectResponse(
            url=f"{request.url_for('cart_page')}?cartError={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    form = await request.form()
    po_number_raw = form.get("poNumber")
    po_number = (str(po_number_raw).strip() or None) if po_number_raw is not None else None
    if po_number and len(po_number) > 100:
        po_number = po_number[:100]

    require_po = bool(company.get("require_po")) if company else False
    if require_po and not po_number:
        message = quote("A purchase order number is required to place an order.")
        return RedirectResponse(
            url=f"{request.url_for('cart_page')}?orderMessage={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        on_behalf_of = await _resolve_order_requester(
            form.get("requestedOnBehalfOfStaffId"), user, request, company_id
        )
    except main_module.HTTPException as exc:
        if exc.status_code != status.HTTP_400_BAD_REQUEST:
            raise
        message = quote(str(exc.detail))
        return RedirectResponse(
            url=f"{request.url_for('cart_page')}?orderMessage={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    requester_portal_user_id: int | None = None
    if on_behalf_of is not None:
        requested_by_staff_id: int | None = int(on_behalf_of["id"])
        requested_by_name = _staff_display_name(on_behalf_of)
        requested_by_email = str(on_behalf_of.get("email") or "").strip() or None
        portal_user = (
            await main_module.user_repo.get_user_by_email(requested_by_email)
            if requested_by_email
            else None
        )
        if portal_user and portal_user.get("id") is not None:
            requester_portal_user_id = int(portal_user["id"])
    else:
        requested_by_staff_id = None
        placing_user = await main_module.user_repo.get_user_by_id(int(user["id"])) or user
        requested_by_name = _staff_display_name(placing_user)
        requested_by_email = str(placing_user.get("email") or "").strip() or None

    _valid_shipping_options = {"specific_address", "local_pickup"}
    shipping_option_raw = form.get("shippingOption")
    shipping_option = str(shipping_option_raw).strip() if shipping_option_raw else "specific_address"
    saved_address_id: int | None = None
    if shipping_option.startswith("saved_address_"):
        try:
            saved_address_id = int(shipping_option.removeprefix("saved_address_"))
        except ValueError:
            shipping_option = "specific_address"
    elif shipping_option not in _valid_shipping_options:
        shipping_option = "specific_address"

    shipping_street: str | None = None
    shipping_city: str | None = None
    shipping_state: str | None = None
    shipping_postcode: str | None = None
    shipping_country: str | None = None

    if saved_address_id is not None:
        from app.repositories import company_addresses as company_addresses_repo
        saved_address = await company_addresses_repo.get_for_company(company_id, saved_address_id)
        if not saved_address:
            message = quote("The selected shipping address is no longer available.")
            return RedirectResponse(
                url=f"{request.url_for('cart_page')}?orderMessage={message}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        shipping_option = "specific_address"
        shipping_street = saved_address.get("street")
        shipping_city = saved_address.get("city")
        shipping_state = saved_address.get("state")
        shipping_postcode = saved_address.get("postcode")
        shipping_country = saved_address.get("country")
    elif shipping_option == "specific_address":
        def _get_field(name: str, max_len: int) -> str | None:
            raw = form.get(name)
            value = str(raw).strip() if raw is not None else ""
            return value[:max_len] if value else None

        shipping_street = _get_field("shippingStreet", 255)
        shipping_city = _get_field("shippingCity", 100)
        shipping_state = _get_field("shippingState", 100)
        shipping_postcode = _get_field("shippingPostcode", 20)
        shipping_country = _get_field("shippingCountry", 100)

        if not shipping_street:
            message = quote("A street address is required for the shipping address.")
            return RedirectResponse(
                url=f"{request.url_for('cart_page')}?orderMessage={message}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

    items = await main_module.cart_repo.list_items(session.id)
    if not items:
        return RedirectResponse(url=request.url_for("cart_page"), status_code=status.HTTP_303_SEE_OTHER)

    out_of_stock_names: list[str] = []
    for item in items:
        try:
            product_id = int(item.get("product_id") or 0)
            quantity = int(item.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        product = await main_module.shop_repo.get_product_by_id(
            product_id,
            company_id=company_id,
        )
        if not product:
            out_of_stock_names.append(str(item.get("product_name") or "an unavailable item"))
            continue
        try:
            available_stock = int(product.get("stock") or 0)
        except (TypeError, ValueError):
            available_stock = 0
        is_subscription = product.get("subscription_category_id") is not None
        if not is_subscription and (
            available_stock <= 0 or quantity > available_stock
        ):
            out_of_stock_names.append(str(product.get("name") or item.get("product_name") or "an item"))

    if out_of_stock_names:
        unique_names = sorted({name for name in out_of_stock_names if name})
        if len(unique_names) == 1:
            stock_message = f"Cannot place order because {unique_names[0]} is out of stock or exceeds available stock. You can still save the cart as a quote."
        else:
            stock_message = "Cannot place order because some cart items are out of stock or exceed available stock: " + ", ".join(unique_names) + ". You can still save the cart as a quote."
        message = quote(stock_message)
        return RedirectResponse(
            url=f"{request.url_for('cart_page')}?orderMessage={message}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    order_number = "ORD" + "".join(secrets.choice("0123456789") for _ in range(12))

    if main_module.settings.shop_webhook_url and main_module.settings.shop_webhook_api_key:
        try:
            shipping_payload: dict[str, Any] = {"option": shipping_option}
            if shipping_option == "specific_address":
                shipping_payload.update(
                    {
                        "street": shipping_street,
                        "city": shipping_city,
                        "state": shipping_state,
                        "postcode": shipping_postcode,
                        "country": shipping_country,
                    }
                )
            await main_module.webhook_monitor.enqueue_event(
                name="shop-order",
                target_url=str(main_module.settings.shop_webhook_url),
                payload={
                    "cart": [
                        {
                            "productId": item.get("product_id"),
                            "quantity": item.get("quantity"),
                            "price": float(_effective_cart_unit_price(item)),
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
                        "staffId": requested_by_staff_id,
                        "name": requested_by_name,
                        "email": requested_by_email,
                    },
                    "placedByUserId": user.get("id"),
                },
                headers={
                    "x-api-key": main_module.settings.shop_webhook_api_key,
                    "Content-Type": "application/json",
                },
                max_attempts=5,
                backoff_seconds=300,
                attempt_immediately=True,
            )
        except Exception as exc:  # pragma: no cover - webhook safety
            main_module.log_error("Failed to enqueue shop webhook", error=str(exc))

    for item in items:
        try:
            previous_stock, new_stock = await main_module.shop_repo.create_order(
                user_id=int(user["id"]),
                company_id=company_id,
                product_id=int(item.get("product_id")),
                quantity=int(item.get("quantity")),
                order_number=order_number,
                status="pending",
                po_number=po_number,
                shipping_option=shipping_option,
                shipping_street=shipping_street,
                shipping_city=shipping_city,
                shipping_state=shipping_state,
                shipping_postcode=shipping_postcode,
                shipping_country=shipping_country,
                requested_by_staff_id=requested_by_staff_id,
                requested_by_name=requested_by_name,
                requested_by_email=requested_by_email,
            )
        except ValueError as exc:
            message = quote(str(exc))
            return RedirectResponse(
                url=f"{request.url_for('cart_page')}?orderMessage={message}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        await main_module.shop_service.maybe_send_stock_notification_by_id(
            int(item.get("product_id")),
            previous_stock,
            new_stock,
        )

    await main_module.cart_repo.clear_cart(session.id)

    if on_behalf_of is not None:
        try:
            await main_module.audit_service.log_action(
                user_id=int(user["id"]),
                action="shop.order.placed_on_behalf",
                entity_type="shop_order",
                entity_id=None,
                metadata={
                    "company_id": company_id,
                    "order_number": order_number,
                    "requested_by_staff_id": requested_by_staff_id,
                    "requested_by_user_id": requester_portal_user_id,
                },
                request=request,
            )
        except Exception as exc:  # pragma: no cover - audit safety
            main_module.log_error(
                "Failed to audit order placed on behalf of staff",
                order_number=order_number,
                error=str(exc),
            )

    try:
        await main_module.subscription_shop_integration.create_subscriptions_from_order(
            order_number=order_number,
            company_id=company_id,
            user_id=int(user["id"]),
            cart_items=items,
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        main_module.log_error(
            "Failed to create subscriptions from order",
            order_number=order_number,
            company_id=company_id,
            error=str(exc),
        )

    user_name: str | None = None
    try:
        user_record = await main_module.user_repo.get_user_by_id(int(user["id"]))
        if user_record:
            first_name = user_record.get("first_name", "").strip()
            last_name = user_record.get("last_name", "").strip()
            if first_name or last_name:
                user_name = f"{first_name} {last_name}".strip()
            elif user_record.get("email"):
                user_name = str(user_record["email"])

        # Recalculate from current catalog data at checkout. The freight
        # service excludes subscriptions while retaining physical products in
        # mixed carts.
        from app.repositories import freight_rules as freight_rules_repo
        from app.services import freight_rules as freight_rules_service

        product_ids = [int(item.get("product_id") or 0) for item in items]
        products = await main_module.shop_repo.list_products_by_ids(
            product_ids, company_id=company_id
        )
        product_lookup = {int(product["id"]): product for product in products}
        freight_summary = freight_rules_service.calculate_cart_freight(
            items,
            product_lookup,
            await freight_rules_repo.list_rules(active_only=True),
        )
        freight_amount = (
            Decimal("0.00")
            if shipping_option == "local_pickup"
            else _quantize_money(freight_summary["freight_total"])
        )

        physical_items = [
            item
            for item in items
            if (product_lookup.get(int(item.get("product_id") or 0)) or {}).get(
                "subscription_category_id"
            )
            is None
        ]

        invoice_result = await invoice_generator_service.generate_order_invoice(
            order_number=order_number,
            created_by=int(user["id"]),
            company_id=company_id,
            user_name=requested_by_name if on_behalf_of is not None else user_name,
            order_items=physical_items,
            freight_amount=freight_amount,
        )
        invoice_status = str((invoice_result or {}).get("status") or "")
        if invoice_status == "succeeded":
            xero_result = invoice_result.get("xero_result") or {}
            if str(xero_result.get("status") or "") != "succeeded":
                main_module.log_error(
                    "Cart order invoice created locally but not synced to Xero",
                    order_number=order_number,
                    company_id=company_id,
                    invoice_id=invoice_result.get("invoice_id"),
                    xero_status=xero_result.get("status"),
                    reason=xero_result.get("reason") or xero_result.get("error"),
                )
        elif invoice_status != "skipped" or physical_items:
            main_module.log_error(
                "Cart order invoice was not generated",
                order_number=order_number,
                company_id=company_id,
                status=invoice_status,
                reason=(invoice_result or {}).get("reason"),
                error=(invoice_result or {}).get("error"),
            )
    except Exception as exc:  # pragma: no cover - defensive logging
        main_module.log_error(
            "Failed to generate local invoice for cart order",
            order_number=order_number,
            company_id=company_id,
            error=str(exc),
        )

    try:
        line_items: list[str] = []
        order_total = Decimal("0.00")
        for index, item in enumerate(items, start=1):
            quantity = int(item.get("quantity") or 0)
            unit_price = _effective_cart_unit_price(item)
            line_total = (unit_price * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            order_total += line_total
            coterm_note = ""
            if _is_truthy(item.get("coterm_enabled")) and item.get("coterm_end_date"):
                coterm_note = f" | Co-term renewal: {item.get('coterm_end_date')}"
            line_items.append(
                (
                    f"{index}. {item.get('product_name') or 'Unnamed product'}"
                    f" | Product ID: {item.get('product_id')}"
                    f" | SKU: {item.get('product_sku') or 'N/A'}"
                    f" | Vendor SKU: {item.get('product_vendor_sku') or 'N/A'}"
                    f" | Quantity: {quantity}"
                    f" | Unit price: ${unit_price}"
                    f" | Line total: ${line_total}"
                    f"{coterm_note}"
                )
            )

        shipping_label = {
            "specific_address": "Specific address",
            "local_pickup": "Local pickup",
        }.get(shipping_option, shipping_option)

        placed_by_label = user_name or f"User #{user.get('id')}"
        requested_by_label = requested_by_name or requested_by_email or placed_by_label
        if requested_by_email and requested_by_email != requested_by_label:
            requested_by_label = f"{requested_by_label} ({requested_by_email})"
        if on_behalf_of is not None:
            requested_by_label = f"{requested_by_label} (placed on their behalf)"

        description_lines = [
            "## Cart Order Submitted",
            "",
            f"- Order number: {order_number}",
            f"- Company ID: {company_id}",
            f"- User ID: {user.get('id')}",
            f"- Placed by: {placed_by_label}",
            f"- Requested by: {requested_by_label}",
            f"- PO number: {po_number or 'Not provided'}",
            f"- Shipping option: {shipping_label}",
            f"- Order total: ${order_total}",
            "",
            "### Items",
            *line_items,
        ]
        if shipping_option == "specific_address":
            description_lines.extend(
                [
                    "",
                    "### Shipping address",
                    f"- Street: {shipping_street or ''}",
                    f"- City: {shipping_city or ''}",
                    f"- State: {shipping_state or ''}",
                    f"- Postcode: {shipping_postcode or ''}",
                    f"- Country: {shipping_country or ''}",
                ]
            )

        resolved_ticket_status = await main_module.tickets_service.resolve_status_or_default(None)
        ticket_description_html = main_module.sanitize_rich_text("\n".join(description_lines)).html
        await main_module.tickets_service.create_ticket(
            subject=f"Cart order {order_number} requires processing",
            description=ticket_description_html,
            requester_id=(
                requester_portal_user_id
                if requester_portal_user_id is not None
                else int(user["id"])
            ),
            requester_staff_id=requested_by_staff_id,
            company_id=company_id,
            assigned_user_id=None,
            priority="normal",
            status=resolved_ticket_status,
            category="shop-order",
            module_slug="shop",
            external_reference=order_number,
            trigger_automations=True,
            initial_reply_author_id=int(user["id"]),
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        main_module.log_error(
            "Order placed but failed to create cart order ticket; review order in shop admin and create follow-up ticket manually",
            order_number=order_number,
            company_id=company_id,
            error=str(exc),
        )

    return RedirectResponse(
        url=f"{request.url_for('order_placed_page')}?orderNumber={quote(order_number)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/cart/order-placed", response_class=HTMLResponse, name="order_placed_page")
async def order_placed_page(
    request: Request,
    order_number: str | None = Query(None, alias="orderNumber"),
):
    """Show a brief order-placed confirmation before returning the user to the shop."""
    main_module = _main()
    (
        user,
        membership,
        company,
        company_id,
        redirect,
    ) = await main_module._load_company_section_context(
        request,
        permission_field="can_access_cart",
    )
    if redirect:
        return redirect

    session = await main_module.session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    normalised_order_number = (order_number or "").strip() or None
    redirect_url = str(request.url_for("shop_page"))
    redirect_delay_ms = 5000

    extra = {
        "title": "Order placed",
        "order_number": normalised_order_number,
        "redirect_url": redirect_url,
        "redirect_delay_ms": redirect_delay_ms,
        "countdown_seconds": max(1, int(redirect_delay_ms // 1000)),
    }
    response = await main_module._render_template(
        "shop/order_placed.html", request, user, extra=extra
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


__all__ = [
    "add_package_to_cart",
    "add_to_cart",
    "order_placed_page",
    "place_order",
    "remove_cart_items",
    "router",
    "update_cart_items",
    "view_cart",
]
