from __future__ import annotations

from dataclasses import dataclass
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
import re
from typing import Any, Iterable, Literal, Mapping, Sequence

import aiomysql

from app.core.database import db

#: Marks an optional update argument the caller did not supply.
UNSET: Any = object()

_FULLTEXT_MIN_SEARCH_LENGTH = 3


def _prepare_product_search_term(search: str | None) -> tuple[str | None, str | None]:
    term = (search or "").strip()
    if not term:
        return None, None

    if len(term) < _FULLTEXT_MIN_SEARCH_LENGTH:
        return "prefix", f"{term}%"

    # MySQL full-text indexes split identifiers at punctuation.  Build the
    # boolean query from the same kind of segments so SKUs such as
    # ``NBL-14-I516512G9`` can match their indexed tokens.
    tokens = re.findall(r"[0-9A-Za-z]+", term)
    boolean_tokens: list[str] = []
    for token in tokens:
        cleaned = re.sub(r"[^0-9A-Za-z]", "", token)
        if len(cleaned) < _FULLTEXT_MIN_SEARCH_LENGTH:
            continue
        boolean_tokens.append(f"+{cleaned}*")

    if boolean_tokens:
        return "fulltext", " ".join(boolean_tokens)
    return "prefix", f"{term}%"


def _append_product_search_filter(
    conditions: list[str], params: list[Any], search: str | None
) -> None:
    mode, value = _prepare_product_search_term(search)
    if not mode or value is None:
        return

    if mode == "fulltext":
        conditions.append(
            "MATCH (p.name, p.sku, p.vendor_sku) AGAINST (%s IN BOOLEAN MODE)"
        )
        params.append(value)
        return

    conditions.append("(p.name LIKE %s OR p.sku LIKE %s OR p.vendor_sku LIKE %s)")
    params.extend([value, value, value])


@dataclass(slots=True)
class ProductFilters:
    include_archived: bool = False
    company_id: int | None = None
    category_id: int | None = None
    category_ids: list[int] | None = None
    search_term: str | None = None
    in_stock_only: bool = False
    include_out_of_stock: bool = False
    limit: int | None = None
    offset: int | None = None
    sort: str = "name_asc"

    @property
    def require_in_stock(self) -> bool:
        """Return whether listing queries should add the stock availability filter."""

        return self.in_stock_only


@dataclass(slots=True)
class PackageFilters:
    include_archived: bool = False
    search_term: str | None = None


async def list_categories() -> list[dict[str, Any]]:
    rows = await db.fetch_all("""
        SELECT id, name, parent_id, display_order 
        FROM shop_categories 
        ORDER BY name
        """)
    categories = [
        {
            "id": int(row["id"]),
            "name": row["name"],
            "parent_id": _coerce_optional_int(row.get("parent_id")),
            "display_order": _coerce_int(row.get("display_order"), default=0),
        }
        for row in rows
    ]

    # Build hierarchical structure
    parent_map: dict[int | None, list[dict[str, Any]]] = {}
    for category in categories:
        parent_id = category.get("parent_id")
        parent_map.setdefault(parent_id, []).append(category)

    # Sort all children alphabetically by name
    for children_list in parent_map.values():
        children_list.sort(key=lambda c: c["name"].lower())

    # Attach children to parents
    for category in categories:
        category_id = category["id"]
        category["children"] = parent_map.get(category_id, [])

    # Return only top-level categories (those without parents), already sorted alphabetically
    return parent_map.get(None, [])


async def _fetch_all_categories_raw() -> list[dict[str, Any]]:
    """Fetch all categories from the database as a flat list ordered by name."""
    rows = await db.fetch_all("""
        SELECT id, name, parent_id, display_order 
        FROM shop_categories 
        ORDER BY name
        """)
    return [
        {
            "id": int(row["id"]),
            "name": row["name"],
            "parent_id": _coerce_optional_int(row.get("parent_id")),
            "display_order": _coerce_int(row.get("display_order"), default=0),
        }
        for row in rows
    ]


async def list_all_categories_flat() -> list[dict[str, Any]]:
    """List all categories in a flat structure for admin purposes.

    Returns categories ordered alphabetically with children grouped under their parents.
    Parent categories are sorted alphabetically, and each parent's children are also
    sorted alphabetically and appear immediately after their parent. This handles
    all levels of nesting (grandchildren, great-grandchildren, etc.).
    """
    categories = await _fetch_all_categories_raw()

    # Build parent-child map
    parent_map: dict[int | None, list[dict[str, Any]]] = {}
    for category in categories:
        parent_id = category.get("parent_id")
        parent_map.setdefault(parent_id, []).append(category)

    # Sort all groups alphabetically by name
    for children_list in parent_map.values():
        children_list.sort(key=lambda c: c["name"].lower())

    # Recursively build flat list: parent followed by all its descendants
    def add_category_and_descendants(cat_id: int, result: list[dict[str, Any]]) -> None:
        """Add a category and all its descendants to the result list."""
        for child in parent_map.get(cat_id, []):
            result.append(child)
            # Recursively add this child's children
            add_category_and_descendants(child["id"], result)

    result: list[dict[str, Any]] = []
    # Start with top-level categories (no parent)
    for parent in parent_map.get(None, []):
        result.append(parent)
        # Add all descendants of this parent
        add_category_and_descendants(parent["id"], result)

    return result


async def list_categories_with_products() -> list[dict[str, Any]]:
    """List only categories that have at least one product in them.

    Returns categories in the same flat structure as list_all_categories_flat(),
    but limited to categories that contain at least one product (directly).
    Parent categories are included when any of their descendants have products,
    to preserve the hierarchical display.
    """
    all_categories = await _fetch_all_categories_raw()

    # Find category IDs that have at least one product
    product_rows = await db.fetch_all("""
        SELECT DISTINCT category_id FROM shop_products WHERE category_id IS NOT NULL
        """)
    category_ids_with_products: set[int] = {
        int(row["category_id"]) for row in product_rows
    }

    # Build parent-child map for all categories
    parent_map: dict[int | None, list[dict[str, Any]]] = {}
    for category in all_categories:
        parent_id = category.get("parent_id")
        parent_map.setdefault(parent_id, []).append(category)

    # Determine which category IDs to include: those with products plus their ancestors
    def get_ancestor_ids(
        cat: dict[str, Any], cat_by_id: dict[int, dict[str, Any]]
    ) -> list[int]:
        """Return ancestor IDs for a category (not including itself)."""
        ancestors: list[int] = []
        current = cat
        while current.get("parent_id") is not None:
            parent_id = current["parent_id"]
            ancestors.append(parent_id)
            current = cat_by_id.get(parent_id, {})
        return ancestors

    cat_by_id: dict[int, dict[str, Any]] = {c["id"]: c for c in all_categories}
    included_ids: set[int] = set(category_ids_with_products)
    for cat_id in category_ids_with_products:
        cat = cat_by_id.get(cat_id)
        if cat:
            included_ids.update(get_ancestor_ids(cat, cat_by_id))

    # Sort all groups alphabetically by name
    for children_list in parent_map.values():
        children_list.sort(key=lambda c: c["name"].lower())

    # Recursively build flat list including only categories in included_ids
    def add_category_and_descendants(cat_id: int, result: list[dict[str, Any]]) -> None:
        for child in parent_map.get(cat_id, []):
            if child["id"] in included_ids:
                result.append(child)
                add_category_and_descendants(child["id"], result)

    result: list[dict[str, Any]] = []
    for parent in parent_map.get(None, []):
        if parent["id"] in included_ids:
            result.append(parent)
            add_category_and_descendants(parent["id"], result)

    return result


async def get_category_descendants(category_id: int) -> list[int]:
    """Get all descendant category IDs for a given category.

    Returns a list of category IDs including the category itself and all its descendants
    (children, grandchildren, etc.).
    """
    rows = await db.fetch_all("""
        SELECT id, parent_id 
        FROM shop_categories
        """)

    # Build parent-child map
    parent_map: dict[int, list[int]] = {}
    for row in rows:
        parent_id = _coerce_optional_int(row.get("parent_id"))
        child_id = int(row["id"])
        if parent_id is not None:
            parent_map.setdefault(parent_id, []).append(child_id)

    # Recursively collect all descendants with cycle detection
    def collect_descendants(
        cat_id: int, result: set[int], visited: set[int], depth: int = 0
    ) -> None:
        """Recursively add all descendants to the result set.

        Args:
            cat_id: Category ID to process
            result: Set of all descendant IDs found
            visited: Set of IDs currently being processed (for cycle detection)
            depth: Current recursion depth (for safety limit)
        """
        # Safety limits to prevent infinite recursion
        if depth > 50:  # Reasonable max depth for category hierarchies
            return
        if cat_id in visited:  # Cycle detection
            return

        visited.add(cat_id)
        for child_id in parent_map.get(cat_id, []):
            result.add(child_id)
            collect_descendants(child_id, result, visited, depth + 1)
        visited.remove(cat_id)

    descendants: set[int] = {category_id}
    collect_descendants(category_id, descendants, set(), 0)

    return list(descendants)


async def get_category_ids_with_available_products(
    company_id: int | None = None,
    include_out_of_stock: bool = False,
) -> set[int]:
    """Get IDs of categories that have at least one available product.

    A product is considered available if it is not archived, is not excluded
    for the given company, and (unless include_out_of_stock is True) has
    stock > 0.
    """
    query_parts: list[str] = [
        "SELECT DISTINCT p.category_id",
        "FROM shop_products AS p",
    ]
    params: list[Any] = []

    if company_id is not None:
        query_parts.append(
            "LEFT JOIN shop_product_exclusions AS e "
            "ON e.product_id = p.id AND e.company_id = %s"
        )
        params.append(company_id)

    conditions: list[str] = ["p.archived = 0", "p.category_id IS NOT NULL"]
    if company_id is not None:
        conditions.append("e.product_id IS NULL")
    if not include_out_of_stock:
        # Subscriptions are not inventory-backed.  ``stock`` is retained for
        # backwards compatibility, but must never hide an available plan.
        conditions.append("(p.stock > 0 OR p.subscription_category_id IS NOT NULL)")

    query_parts.append("WHERE " + " AND ".join(conditions))

    sql = " ".join(query_parts)
    rows = await db.fetch_all(sql, tuple(params) if params else None)
    return {int(row["category_id"]) for row in rows}


async def list_products(filters: ProductFilters) -> list[dict[str, Any]]:
    query_parts: list[str] = [
        "SELECT",
        "    p.*,",
        "    c.name AS category_name",
        "FROM shop_products AS p",
        "LEFT JOIN shop_categories AS c ON c.id = p.category_id",
    ]
    params: list[Any] = []

    if filters.company_id is not None:
        query_parts.append(
            "LEFT JOIN shop_product_exclusions AS e "
            "ON e.product_id = p.id AND e.company_id = %s"
        )
        params.append(filters.company_id)

    conditions: list[str] = []
    if not filters.include_archived:
        conditions.append("p.archived = 0")
    if filters.company_id is not None:
        conditions.append("e.product_id IS NULL")
    if filters.category_id is not None:
        conditions.append("p.category_id = %s")
        params.append(filters.category_id)
    elif filters.category_ids is not None and filters.category_ids:
        placeholders = ", ".join(["%s"] * len(filters.category_ids))
        conditions.append(f"p.category_id IN ({placeholders})")
        params.extend(filters.category_ids)
    _append_product_search_filter(conditions, params, filters.search_term)
    if filters.require_in_stock:
        conditions.append("(p.stock > 0 OR p.subscription_category_id IS NOT NULL)")

    if conditions:
        query_parts.append("WHERE " + " AND ".join(conditions))

    sort_map = {
        "name_asc": "p.name ASC",
        "name_desc": "p.name DESC",
        "price_asc": "p.price ASC, p.name ASC",
        "price_desc": "p.price DESC, p.name ASC",
        "stock_asc": "p.stock ASC, p.name ASC",
        "stock_desc": "p.stock DESC, p.name ASC",
        "created_desc": "p.created_at DESC, p.name ASC",
    }
    order_by = sort_map.get(filters.sort, sort_map["name_asc"])
    query_parts.append(f"ORDER BY {order_by}")

    if filters.limit is not None:
        query_parts.append("LIMIT %s")
        params.append(max(1, int(filters.limit)))
        if filters.offset is not None:
            query_parts.append("OFFSET %s")
            params.append(max(0, int(filters.offset)))

    sql = " ".join(query_parts)

    rows = await db.fetch_all(sql, tuple(params) if params else None)
    products = [_normalise_product(row) for row in rows]
    products = await _attach_features_to_products(products)
    await _populate_product_recommendations(products)
    return products


async def list_products_summary(filters: ProductFilters) -> list[dict[str, Any]]:
    query_parts: list[str] = [
        "SELECT",
        "    p.id,",
        "    p.name,",
        "    p.sku,",
        "    p.vendor_sku,",
        "    p.image_url,",
        "    p.price,",
        "    p.vip_price,",
        "    p.buy_price,",
        "    p.stock,",
        "    p.archived,",
        "    p.category_id,",
        "    p.subscription_category_id,",
        "    p.display_subscription_category_id,",
        "    p.price_monthly_commitment,",
        "    p.price_annual_monthly_payment,",
        "    p.price_annual_annual_payment,",
        "    p.subscription_per_user,",
        "    c.name AS category_name,",
        "    sf.duplicate_sku_import,",
        "    sf.duplicate_sku_count",
        "FROM shop_products AS p",
        "LEFT JOIN shop_categories AS c ON c.id = p.category_id",
        "LEFT JOIN stock_feed AS sf ON sf.sku = COALESCE(NULLIF(p.vendor_sku, ''), p.sku)",
    ]
    params: list[Any] = []

    if filters.company_id is not None:
        query_parts.append(
            "LEFT JOIN shop_product_exclusions AS e "
            "ON e.product_id = p.id AND e.company_id = %s"
        )
        params.append(filters.company_id)

    conditions: list[str] = []
    if not filters.include_archived:
        conditions.append("p.archived = 0")
    if filters.company_id is not None:
        conditions.append("e.product_id IS NULL")
    if filters.category_id is not None:
        conditions.append("p.category_id = %s")
        params.append(filters.category_id)
    elif filters.category_ids is not None and filters.category_ids:
        placeholders = ", ".join(["%s"] * len(filters.category_ids))
        conditions.append(f"p.category_id IN ({placeholders})")
        params.extend(filters.category_ids)
    _append_product_search_filter(conditions, params, filters.search_term)
    if filters.require_in_stock:
        conditions.append("(p.stock > 0 OR p.subscription_category_id IS NOT NULL)")

    if conditions:
        query_parts.append("WHERE " + " AND ".join(conditions))

    sort_map = {
        "name_asc": "p.name ASC",
        "name_desc": "p.name DESC",
        "price_asc": "p.price ASC, p.name ASC",
        "price_desc": "p.price DESC, p.name ASC",
        "stock_asc": "p.stock ASC, p.name ASC",
        "stock_desc": "p.stock DESC, p.name ASC",
        "created_desc": "p.created_at DESC, p.name ASC",
    }
    order_by = sort_map.get(filters.sort, sort_map["name_asc"])
    # Products sharing a name must keep their order from one page to the next.
    query_parts.append(f"ORDER BY {order_by}, p.id")

    if filters.limit is not None:
        query_parts.append("LIMIT %s")
        params.append(max(1, int(filters.limit)))
        if filters.offset is not None:
            query_parts.append("OFFSET %s")
            params.append(max(0, int(filters.offset)))

    sql = " ".join(query_parts)
    rows = await db.fetch_all(sql, tuple(params) if params else None)
    return [_normalise_product_summary(row) for row in rows]


async def count_products(filters: ProductFilters) -> int:
    query_parts: list[str] = [
        "SELECT COUNT(*) AS total_count",
        "FROM shop_products AS p",
    ]
    params: list[Any] = []

    if filters.company_id is not None:
        query_parts.append(
            "LEFT JOIN shop_product_exclusions AS e "
            "ON e.product_id = p.id AND e.company_id = %s"
        )
        params.append(filters.company_id)

    conditions: list[str] = []
    if not filters.include_archived:
        conditions.append("p.archived = 0")
    if filters.company_id is not None:
        conditions.append("e.product_id IS NULL")
    if filters.category_id is not None:
        conditions.append("p.category_id = %s")
        params.append(filters.category_id)
    elif filters.category_ids is not None and filters.category_ids:
        placeholders = ", ".join(["%s"] * len(filters.category_ids))
        conditions.append(f"p.category_id IN ({placeholders})")
        params.extend(filters.category_ids)
    _append_product_search_filter(conditions, params, filters.search_term)
    if filters.require_in_stock:
        # Subscription plans are available based on their configured pricing,
        # not an inventory count.
        conditions.append("(p.stock > 0 OR p.subscription_category_id IS NOT NULL)")

    if conditions:
        query_parts.append("WHERE " + " AND ".join(conditions))

    row = await db.fetch_one(" ".join(query_parts), tuple(params) if params else None)
    if not row:
        return 0
    return int(row.get("total_count") or 0)


async def list_all_products(include_archived: bool = False) -> list[dict[str, Any]]:
    filters = ProductFilters(include_archived=include_archived)
    return await list_products(filters)


async def list_product_description_refresh_ids(
    *, include_archived: bool = False
) -> list[int]:
    """Return every catalogue product eligible for description refreshing.

    Subscription plans share the product table, but their descriptions are managed
    separately and must not be rewritten by the catalogue bulk action.
    """

    if include_archived:
        sql = (
            "SELECT id FROM shop_products "
            "WHERE subscription_category_id IS NULL "
            "ORDER BY id ASC"
        )
    else:
        sql = (
            "SELECT id FROM shop_products "
            "WHERE subscription_category_id IS NULL AND archived = 0 "
            "ORDER BY id ASC"
        )
    rows = await db.fetch_all(sql)
    return [int(row["id"]) for row in rows]


async def list_product_features(product_id: int) -> list[dict[str, Any]]:
    features = await list_features_for_products([product_id])
    return features.get(int(product_id), [])


async def list_features_for_products(
    product_ids: Iterable[int],
) -> dict[int, list[dict[str, Any]]]:
    identifiers = sorted({int(pid) for pid in product_ids if int(pid) > 0})
    if not identifiers:
        return {}

    placeholders = ", ".join(["%s"] * len(identifiers))
    sql = f"""
        SELECT
            id,
            product_id,
            feature_name,
            feature_value,
            position
        FROM shop_product_features
        WHERE product_id IN ({placeholders})
        ORDER BY product_id ASC, position ASC, id ASC
    """  # nosec B608
    rows = await db.fetch_all(sql, tuple(identifiers))

    features_map: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        feature = _normalise_feature(row)
        product_id = feature["product_id"]
        features_map.setdefault(product_id, []).append(feature)
    return features_map


async def list_products_by_ids(
    product_ids: Sequence[int],
    *,
    include_archived: bool = False,
    company_id: int | None = None,
) -> list[dict[str, Any]]:
    identifiers = sorted({int(pid) for pid in product_ids if int(pid) > 0})
    if not identifiers:
        return []

    placeholders = ", ".join(["%s"] * len(identifiers))
    query_parts: list[str] = [
        "SELECT",
        "    p.*,",
        "    c.name AS category_name",
        "FROM shop_products AS p",
        "LEFT JOIN shop_categories AS c ON c.id = p.category_id",
    ]
    params: list[Any] = []
    if company_id is not None:
        query_parts.append(
            "LEFT JOIN shop_product_exclusions AS e "
            "ON e.product_id = p.id AND e.company_id = %s"
        )
        params.append(company_id)

    conditions: list[str] = [f"p.id IN ({placeholders})"]
    if not include_archived:
        conditions.append("p.archived = 0")
    if company_id is not None:
        conditions.append("e.product_id IS NULL")

    query_parts.append("WHERE " + " AND ".join(conditions))
    query_parts.append("ORDER BY p.name ASC")

    params.extend(identifiers)
    rows = await db.fetch_all(" ".join(query_parts), tuple(params))
    products = [_normalise_product(row) for row in rows]
    products = await _attach_features_to_products(products)
    await _populate_product_recommendations(products)
    return products


async def list_packages(filters: PackageFilters) -> list[dict[str, Any]]:
    query = [
        "SELECT",
        "    pkg.id,",
        "    pkg.sku,",
        "    pkg.name,",
        "    pkg.description,",
        "    pkg.archived,",
        "    pkg.created_at,",
        "    pkg.updated_at,",
        "    COUNT(items.id) AS product_count",
        "FROM shop_packages AS pkg",
        "LEFT JOIN shop_package_items AS items ON items.package_id = pkg.id",
    ]
    params: list[Any] = []
    conditions: list[str] = []
    if not filters.include_archived:
        conditions.append("pkg.archived = 0")
    if filters.search_term:
        search = f"%{filters.search_term.strip()}%"
        if search.strip("%"):
            conditions.append(
                "(pkg.name LIKE %s OR pkg.sku LIKE %s OR pkg.description LIKE %s)"
            )
            params.extend([search, search, search])
    if conditions:
        query.append("WHERE " + " AND ".join(conditions))
    query.append("GROUP BY pkg.id")
    query.append("ORDER BY pkg.name ASC")
    sql = "\n".join(query)
    rows = await db.fetch_all(sql, tuple(params) if params else None)
    return [_normalise_package(row) for row in rows]


async def get_package(
    package_id: int, *, include_archived: bool = False
) -> dict[str, Any] | None:
    sql = [
        "SELECT",
        "    pkg.id,",
        "    pkg.sku,",
        "    pkg.name,",
        "    pkg.description,",
        "    pkg.archived,",
        "    pkg.created_at,",
        "    pkg.updated_at,",
        "    COUNT(items.id) AS product_count",
        "FROM shop_packages AS pkg",
        "LEFT JOIN shop_package_items AS items ON items.package_id = pkg.id",
        "WHERE pkg.id = %s",
    ]
    params: list[Any] = [package_id]
    if not include_archived:
        sql.append("AND pkg.archived = 0")
    sql.append("GROUP BY pkg.id")
    row = await db.fetch_one("\n".join(sql), tuple(params))
    return _normalise_package(row) if row else None


async def get_package_by_sku(sku: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, sku, name, description, archived, created_at, updated_at FROM shop_packages WHERE sku = %s",
        (sku,),
    )
    if not row:
        return None
    row["product_count"] = 0
    return _normalise_package(row)


async def create_package(*, sku: str, name: str, description: str | None = None) -> int:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                """
                INSERT INTO shop_packages (sku, name, description)
                VALUES (%s, %s, %s)
                """,
                (sku, name, description),
            )
            package_id = int(cursor.lastrowid)
    return package_id


async def update_package(
    package_id: int,
    *,
    sku: str,
    name: str,
    description: str | None,
) -> bool:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                """
                UPDATE shop_packages
                SET sku = %s,
                    name = %s,
                    description = %s
                WHERE id = %s
                """,
                (sku, name, description, package_id),
            )
            return cursor.rowcount > 0


async def set_package_archived(package_id: int, *, archived: bool) -> bool:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                "UPDATE shop_packages SET archived = %s WHERE id = %s",
                (1 if archived else 0, package_id),
            )
            return cursor.rowcount > 0


async def delete_package(package_id: int) -> bool:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                "DELETE FROM shop_packages WHERE id = %s",
                (package_id,),
            )
            return cursor.rowcount > 0


async def list_package_items(package_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            items.id AS item_id,
            items.package_id,
            items.product_id,
            items.quantity,
            products.name AS product_name,
            products.sku AS product_sku,
            products.vendor_sku AS product_vendor_sku,
            products.price AS product_price,
            products.vip_price AS product_vip_price,
            products.stock AS product_stock,
            products.archived AS product_archived,
            products.image_url AS product_image_url,
            products.description AS product_description
        FROM shop_package_items AS items
        INNER JOIN shop_products AS products ON products.id = items.product_id
        WHERE items.package_id = %s
        ORDER BY products.name ASC
        """,
        (package_id,),
    )
    items = [_normalise_package_item(row) for row in rows]
    await _attach_package_item_alternates(items)
    return items


async def list_package_items_for_packages(
    package_ids: Sequence[int],
) -> dict[int, list[dict[str, Any]]]:
    identifiers = [int(identifier) for identifier in package_ids if int(identifier) > 0]
    if not identifiers:
        return {}
    placeholders = ", ".join(["%s"] * len(identifiers))
    rows = await db.fetch_all(
        f"""
        SELECT
            items.id AS item_id,
            items.package_id,
            items.product_id,
            items.quantity,
            products.name AS product_name,
            products.sku AS product_sku,
            products.vendor_sku AS product_vendor_sku,
            products.price AS product_price,
            products.vip_price AS product_vip_price,
            products.stock AS product_stock,
            products.archived AS product_archived,
            products.image_url AS product_image_url,
            products.description AS product_description
        FROM shop_package_items AS items
        INNER JOIN shop_products AS products ON products.id = items.product_id
        WHERE items.package_id IN ({placeholders})
        ORDER BY items.package_id ASC, products.name ASC
        """,  # nosec B608
        tuple(identifiers),
    )
    items = [_normalise_package_item(row) for row in rows]
    await _attach_package_item_alternates(items)
    grouped: dict[int, list[dict[str, Any]]] = {}
    for item in items:
        package_id = _coerce_int(item.get("package_id"))
        grouped.setdefault(package_id, []).append(item)
    return grouped


async def _attach_package_item_alternates(items: list[dict[str, Any]]) -> None:
    identifiers: list[int] = []
    for item in items:
        item_id = _coerce_int(item.get("id"), default=0)
        if item_id > 0:
            identifiers.append(item_id)
        else:
            item.setdefault("alternates", [])
    if not identifiers:
        return
    alternates_map = await list_package_item_alternates_for_items(identifiers)
    for item in items:
        item_id = _coerce_int(item.get("id"), default=0)
        item["alternates"] = alternates_map.get(item_id, [])


async def list_package_item_alternates_for_items(
    item_ids: Sequence[int],
) -> dict[int, list[dict[str, Any]]]:
    identifiers = [int(identifier) for identifier in item_ids if int(identifier) > 0]
    if not identifiers:
        return {}
    placeholders = ", ".join(["%s"] * len(identifiers))
    rows = await db.fetch_all(
        f"""
        SELECT
            alternates.id AS alternate_id,
            alternates.package_item_id,
            alternates.alternate_product_id,
            alternates.priority,
            products.name AS product_name,
            products.sku AS product_sku,
            products.vendor_sku AS product_vendor_sku,
            products.price AS product_price,
            products.vip_price AS product_vip_price,
            products.stock AS product_stock,
            products.archived AS product_archived,
            products.image_url AS product_image_url,
            products.description AS product_description
        FROM shop_package_item_alternates AS alternates
        INNER JOIN shop_products AS products ON products.id = alternates.alternate_product_id
        WHERE alternates.package_item_id IN ({placeholders})
        ORDER BY alternates.package_item_id ASC, alternates.priority ASC, products.name ASC
        """,  # nosec B608
        tuple(identifiers),
    )
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        package_item_id = _coerce_int(row.get("package_item_id"))
        grouped.setdefault(package_item_id, []).append(
            _normalise_package_item_alternate(row)
        )
    return grouped


async def upsert_package_item(
    *,
    package_id: int,
    product_id: int,
    quantity: int,
) -> None:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                """
                INSERT INTO shop_package_items (package_id, product_id, quantity)
                VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    quantity = VALUES(quantity),
                    updated_at = CURRENT_TIMESTAMP
                """,
                (package_id, product_id, quantity),
            )


async def remove_package_item(package_id: int, product_id: int) -> None:
    await db.execute(
        "DELETE FROM shop_package_items WHERE package_id = %s AND product_id = %s",
        (package_id, product_id),
    )


async def upsert_package_item_alternate(
    *,
    package_id: int,
    product_id: int,
    alternate_product_id: int,
    priority: int,
) -> bool:
    row = await db.fetch_one(
        """
        SELECT id
        FROM shop_package_items
        WHERE package_id = %s AND product_id = %s
        LIMIT 1
        """,
        (package_id, product_id),
    )
    if not row:
        return False
    item_id = _coerce_int(row.get("id"), default=0)
    if item_id <= 0:
        return False
    await db.execute(
        """
        INSERT INTO shop_package_item_alternates (package_item_id, alternate_product_id, priority)
        VALUES (%s, %s, %s)
        ON DUPLICATE KEY UPDATE
            priority = VALUES(priority),
            updated_at = CURRENT_TIMESTAMP
        """,
        (item_id, alternate_product_id, priority),
    )
    return True


async def remove_package_item_alternate(
    package_id: int, product_id: int, alternate_product_id: int
) -> bool:
    async with db.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                DELETE alternates
                FROM shop_package_item_alternates AS alternates
                INNER JOIN shop_package_items AS items ON items.id = alternates.package_item_id
                WHERE items.package_id = %s
                  AND items.product_id = %s
                  AND alternates.alternate_product_id = %s
                """,
                (package_id, product_id, alternate_product_id),
            )
            return cursor.rowcount > 0


async def get_restricted_product_ids(
    *,
    company_id: int,
    product_ids: Iterable[int],
) -> set[int]:
    identifiers = sorted({int(pid) for pid in product_ids if int(pid) > 0})
    if not identifiers:
        return set()
    placeholders = ", ".join(["%s"] * len(identifiers))
    rows = await db.fetch_all(
        f"""
        SELECT product_id
        FROM shop_product_exclusions
        WHERE company_id = %s AND product_id IN ({placeholders})
        """,  # nosec B608
        tuple([company_id, *identifiers]),
    )
    return {
        _coerce_int(row.get("product_id"))
        for row in rows
        if row.get("product_id") is not None
    }


async def list_product_restrictions() -> list[dict[str, Any]]:
    rows = await db.fetch_all("""
        SELECT e.product_id, e.company_id, c.name AS company_name
        FROM shop_product_exclusions AS e
        INNER JOIN companies AS c ON c.id = e.company_id
        ORDER BY c.name
        """)
    restrictions: list[dict[str, Any]] = []
    for row in rows:
        restrictions.append(
            {
                "product_id": int(row["product_id"]),
                "company_id": int(row["company_id"]),
                "company_name": row["company_name"],
            }
        )
    return restrictions


async def list_product_restrictions_for_product(
    product_id: int,
) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT e.product_id, e.company_id, c.name AS company_name
        FROM shop_product_exclusions AS e
        INNER JOIN companies AS c ON c.id = e.company_id
        WHERE e.product_id = %s
        ORDER BY c.name
        """,
        (product_id,),
    )
    restrictions: list[dict[str, Any]] = []
    for row in rows:
        restrictions.append(
            {
                "product_id": int(row["product_id"]),
                "company_id": int(row["company_id"]),
                "company_name": row["company_name"],
            }
        )
    return restrictions


async def list_product_featured_companies_for_product(
    product_id: int,
) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT f.product_id, f.company_id, c.name AS company_name
        FROM shop_product_featured_companies AS f
        INNER JOIN companies AS c ON c.id = f.company_id
        WHERE f.product_id = %s
        ORDER BY c.name
        """,
        (product_id,),
    )
    return [
        {
            "product_id": _coerce_int(row.get("product_id")),
            "company_id": _coerce_int(row.get("company_id")),
            "company_name": row.get("company_name") or "",
        }
        for row in rows
    ]


async def list_featured_product_ids() -> set[int]:
    """Return the IDs of products featured for at least one company."""

    rows = await db.fetch_all(
        "SELECT DISTINCT product_id FROM shop_product_featured_companies"
    )
    return {int(row["product_id"]) for row in rows}


async def list_featured_products_for_company(
    company_id: int,
    *,
    include_out_of_stock: bool = True,
) -> list[dict[str, Any]]:
    query_parts: list[str] = [
        "SELECT",
        "    p.*,",
        "    c.name AS category_name",
        "FROM shop_product_featured_companies AS f",
        "INNER JOIN shop_products AS p ON p.id = f.product_id",
        "LEFT JOIN shop_categories AS c ON c.id = p.category_id",
        "LEFT JOIN shop_product_exclusions AS e ON e.product_id = p.id AND e.company_id = %s",
        "WHERE f.company_id = %s",
        "  AND p.archived = 0",
        "  AND e.product_id IS NULL",
    ]
    params: list[Any] = [company_id, company_id]
    if not include_out_of_stock:
        query_parts.append(
            "  AND (p.stock > 0 OR p.subscription_category_id IS NOT NULL)"
        )
    query_parts.append("ORDER BY p.name ASC, p.id")
    rows = await db.fetch_all(" ".join(query_parts), tuple(params))
    products = [_normalise_product(row) for row in rows]
    products = await _attach_features_to_products(products)
    await _populate_product_recommendations(products)
    return products


async def list_optional_accessory_products() -> list[dict[str, Any]]:
    """Return all non-archived products that are referenced as optional accessories.

    A product is considered an optional accessory when it appears as
    ``related_product_id`` in the ``shop_product_cross_sells`` table.  The
    result includes the names and SKUs of the parent products that reference
    each accessory.
    """
    rows = await db.fetch_all("""
        SELECT
            p.id,
            p.name,
            p.sku,
            p.vendor_sku,
            p.image_url,
            p.price,
            p.vip_price,
            p.stock,
            p.archived,
            p.category_id,
            c.name AS category_name,
            GROUP_CONCAT(parent.name ORDER BY parent.name SEPARATOR ', ') AS parent_product_names,
            GROUP_CONCAT(parent.id ORDER BY parent.name SEPARATOR ',') AS parent_product_ids
        FROM shop_product_cross_sells AS cs
        INNER JOIN shop_products AS p ON p.id = cs.related_product_id AND p.archived = 0
        INNER JOIN shop_products AS parent ON parent.id = cs.product_id
        LEFT JOIN shop_categories AS c ON c.id = p.category_id
        GROUP BY p.id, p.name, p.sku, p.vendor_sku, p.image_url, p.price,
                 p.vip_price, p.stock, p.archived, p.category_id, c.name
        ORDER BY p.name ASC
        """)
    return [_normalise_optional_accessory_product(row) for row in rows]


def _normalise_optional_accessory_product(row: dict[str, Any]) -> dict[str, Any]:
    normalised = {
        "id": _coerce_int(row.get("id")),
        "name": row.get("name") or "",
        "sku": row.get("sku") or "",
        "vendor_sku": row.get("vendor_sku") or None,
        "image_url": row.get("image_url") or None,
        "price": _coerce_optional_decimal(row.get("price")),
        "vip_price": _coerce_optional_decimal(row.get("vip_price")),
        "stock": _coerce_int(row.get("stock")),
        "archived": bool(row.get("archived")),
        "category_id": _coerce_optional_int(row.get("category_id")),
        "category_name": row.get("category_name") or None,
        "parent_product_names": row.get("parent_product_names") or "",
        "parent_product_ids": [
            int(pid.strip())
            for pid in str(row.get("parent_product_ids") or "").split(",")
            if pid.strip().isdigit()
        ],
    }
    return normalised


# ---------------------------------------------------------------------------
# Pending optional accessories staging table
# ---------------------------------------------------------------------------


async def sync_pending_optional_accessories() -> int:
    """Populate ``shop_optional_accessories`` with accessory SKUs that appear
    in the stock-feed ``opt_accessori`` field of existing shop products but
    are not yet present in ``shop_products``.

    Only shop products that have a matching entry in the stock feed are
    considered.  For each such product the ``opt_accessori`` field is split
    on commas and each referenced SKU that is absent from ``shop_products``
    is upserted into the staging table together with whatever metadata is
    available in the stock feed.

    Returns the number of rows inserted or updated.
    """
    # Fetch all stock-feed items that have opt_accessori populated
    rows = await db.fetch_all("""
        SELECT
            sf.sku AS parent_sku,
            sf.opt_accessori,
            sf2.sku AS acc_sku,
            sf2.product_name AS acc_name,
            sf2.category_name AS acc_category,
            sf2.rrp AS acc_rrp,
            sf2.image_url AS acc_image_url,
            sf2.manufacturer AS acc_manufacturer
        FROM stock_feed AS sf
        INNER JOIN shop_products AS sp ON sp.sku = sf.sku AND sp.archived = 0
        CROSS JOIN stock_feed AS sf2
        WHERE sf.opt_accessori IS NOT NULL
          AND FIND_IN_SET(sf2.sku, REPLACE(sf.opt_accessori, ' ', '')) > 0
          AND NOT EXISTS (
              SELECT 1 FROM shop_products WHERE sku = sf2.sku AND archived = 0
          )
        """)

    if not rows:
        return 0

    # Aggregate: for each accessory SKU collect all parent SKUs
    acc_data: dict[str, dict[str, Any]] = {}
    acc_parents: dict[str, list[str]] = defaultdict(list)

    for row in rows:
        acc_sku = str(row["acc_sku"]).strip()
        parent_sku = str(row["parent_sku"]).strip()
        if not acc_sku:
            continue
        if acc_sku not in acc_data:
            acc_data[acc_sku] = {
                "product_name": row.get("acc_name") or None,
                "category_name": row.get("acc_category") or None,
                "rrp": row.get("acc_rrp"),
                "image_url": row.get("acc_image_url") or None,
                "manufacturer": row.get("acc_manufacturer") or None,
            }
        acc_parents[acc_sku].append(parent_sku)

    count = 0
    for acc_sku, meta in acc_data.items():
        referenced_by = ",".join(sorted(set(acc_parents[acc_sku])))
        await db.execute(
            """
            INSERT INTO shop_optional_accessories
                (sku, product_name, category_name, rrp, image_url, manufacturer,
                 referenced_by_skus, discovered_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, UTC_TIMESTAMP())
            ON DUPLICATE KEY UPDATE
                product_name      = VALUES(product_name),
                category_name     = VALUES(category_name),
                rrp               = VALUES(rrp),
                image_url         = CASE WHEN image_url LIKE '/%%' THEN image_url ELSE VALUES(image_url) END,
                manufacturer      = VALUES(manufacturer),
                referenced_by_skus = VALUES(referenced_by_skus)
            """,
            (
                acc_sku,
                meta["product_name"],
                meta["category_name"],
                meta["rrp"],
                meta["image_url"],
                meta["manufacturer"],
                referenced_by,
            ),
        )
        count += 1

    # Remove entries that have since been imported into shop_products
    await db.execute("""
        DELETE soa FROM shop_optional_accessories AS soa
        INNER JOIN shop_products AS sp ON sp.sku = soa.sku AND sp.archived = 0
        """)

    return count


async def list_pending_optional_accessories() -> list[dict[str, Any]]:
    """Return non-dismissed rows from the ``shop_optional_accessories`` staging table."""
    rows = await db.fetch_all("""
        SELECT id, sku, product_name, category_name, rrp, image_url,
               manufacturer, referenced_by_skus, discovered_at
        FROM shop_optional_accessories
        WHERE dismissed = 0
        ORDER BY product_name ASC, sku ASC
        """)
    return [_normalise_pending_optional_accessory(row) for row in rows]


async def list_dismissed_optional_accessories() -> list[dict[str, Any]]:
    """Return dismissed rows from the ``shop_optional_accessories`` staging table."""
    rows = await db.fetch_all("""
        SELECT id, sku, product_name, category_name, rrp, image_url,
               manufacturer, referenced_by_skus, discovered_at, dismissed_at
        FROM shop_optional_accessories
        WHERE dismissed = 1
        ORDER BY dismissed_at DESC, product_name ASC, sku ASC
        """)
    return [_normalise_pending_optional_accessory(row) for row in rows]


async def get_pending_optional_accessory(
    accessory_id: int,
) -> dict[str, Any] | None:
    """Return a single pending optional accessory row by id."""
    row = await db.fetch_one(
        """
        SELECT id, sku, product_name, category_name, rrp, image_url,
               manufacturer, referenced_by_skus, discovered_at
        FROM shop_optional_accessories
        WHERE id = %s AND dismissed = 0
        """,
        (accessory_id,),
    )
    if not row:
        return None
    return _normalise_pending_optional_accessory(row)


async def dismiss_pending_optional_accessory(accessory_id: int) -> bool:
    """Soft-dismiss a pending optional accessory (sets dismissed=1).

    Returns ``True`` if a row was updated.
    """
    result = await db.execute_rowcount(
        "UPDATE shop_optional_accessories SET dismissed = 1, dismissed_at = UTC_TIMESTAMP() WHERE id = %s AND dismissed = 0",
        (accessory_id,),
    )
    return bool(result)


async def bulk_dismiss_pending_optional_accessories(ids: list[int]) -> int:
    """Soft-dismiss multiple pending optional accessories by id.

    Returns the number of rows updated.
    """
    if not ids:
        return 0
    placeholders = ",".join(["%s"] * len(ids))
    # The IN placeholders are derived only from the supplied accessory id count; values remain bound.
    result = await db.execute_rowcount(
        f"UPDATE shop_optional_accessories SET dismissed = 1, dismissed_at = UTC_TIMESTAMP() WHERE id IN ({placeholders}) AND dismissed = 0",  # nosec B608
        tuple(ids),
    )
    return result


async def restore_dismissed_optional_accessory(accessory_id: int) -> bool:
    """Restore a dismissed optional accessory back to pending (sets dismissed=0).

    Returns ``True`` if a row was updated.
    """
    result = await db.execute_rowcount(
        "UPDATE shop_optional_accessories SET dismissed = 0, dismissed_at = NULL WHERE id = %s AND dismissed = 1",
        (accessory_id,),
    )
    return bool(result)


async def update_pending_accessory_image_url(sku: str, image_url: str) -> None:
    """Persist a locally-downloaded image path for a pending optional accessory."""
    await db.execute(
        "UPDATE shop_optional_accessories SET image_url = %s WHERE sku = %s",
        (image_url, sku),
    )


def _normalise_pending_optional_accessory(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": _coerce_int(row.get("id")),
        "sku": row.get("sku") or "",
        "product_name": row.get("product_name") or "",
        "category_name": row.get("category_name") or None,
        "rrp": _coerce_optional_decimal(row.get("rrp")),
        "image_url": row.get("image_url") or None,
        "manufacturer": row.get("manufacturer") or None,
        "referenced_by_skus": row.get("referenced_by_skus") or "",
        "discovered_at": row.get("discovered_at"),
        "dismissed_at": row.get("dismissed_at"),
    }


async def get_category(category_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, name, parent_id, display_order FROM shop_categories WHERE id = %s",
        (category_id,),
    )
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "parent_id": _coerce_optional_int(row.get("parent_id")),
        "display_order": _coerce_int(row.get("display_order"), default=0),
    }


async def get_product_by_id(
    product_id: int,
    *,
    include_archived: bool = False,
    company_id: int | None = None,
) -> dict[str, Any] | None:
    query = [
        "SELECT",
        "    p.*,",
        "    c.name AS category_name",
        "FROM shop_products AS p",
        "LEFT JOIN shop_categories AS c ON c.id = p.category_id",
    ]
    params: list[Any] = []
    if company_id is not None:
        query.append(
            "LEFT JOIN shop_product_exclusions AS e ON e.product_id = p.id AND e.company_id = %s"
        )
        params.append(company_id)
    query.append("WHERE p.id = %s")
    params.append(product_id)
    if not include_archived:
        query.append("AND p.archived = 0")
    if company_id is not None:
        query.append("AND e.product_id IS NULL")
    sql = " ".join(query)
    row = await db.fetch_one(sql, tuple(params))
    if not row:
        return None
    product = _normalise_product(row)
    features = await list_product_features(product_id)
    product["features"] = features
    await _populate_product_recommendations([product])
    return product


async def get_product_by_sku(
    sku: str,
    *,
    include_archived: bool = False,
) -> dict[str, Any] | None:
    sql = [
        "SELECT",
        "    p.*,",
        "    c.name AS category_name",
        "FROM shop_products AS p",
        "LEFT JOIN shop_categories AS c ON c.id = p.category_id",
        "WHERE p.sku = %s",
    ]
    params: list[Any] = [sku]
    if not include_archived:
        sql.append("AND p.archived = 0")
    sql.append("LIMIT 1")
    row = await db.fetch_one(" ".join(sql), tuple(params))
    if not row:
        return None
    product = _normalise_product(row)
    if product["id"]:
        features = await list_product_features(product["id"])
        product["features"] = features
    else:
        product["features"] = []
    await _populate_product_recommendations([product])
    return product


async def create_product(
    *,
    name: str,
    sku: str,
    vendor_sku: str,
    microsoft_sku: str | None = None,
    price: Decimal,
    stock: int,
    description: str | None = None,
    invoice_description: str | None = None,
    vip_price: Decimal | None = None,
    category_id: int | None = None,
    image_url: str | None = None,
    cross_sell_product_ids: Iterable[int] | None = None,
    upsell_product_ids: Iterable[int] | None = None,
    subscription_category_id: int | None = None,
    commitment_type: str | None = None,
    payment_frequency: str | None = None,
    price_monthly_commitment: Decimal | None = None,
    price_annual_monthly_payment: Decimal | None = None,
    price_annual_annual_payment: Decimal | None = None,
    voice_monitor_calls_per_day: int | None = None,
    product_link: str | None = None,
    subscription_per_user: bool = False,
    display_subscription_category_id: int | None = None,
) -> dict[str, Any]:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                """
                INSERT INTO shop_products
                    (name, sku, vendor_sku, microsoft_sku, description, invoice_description, image_url, price, vip_price, stock,
                     category_id, subscription_category_id, commitment_type, payment_frequency,
                     price_monthly_commitment, price_annual_monthly_payment, price_annual_annual_payment,
                     product_link, voice_monitor_calls_per_day, subscription_per_user,
                     display_subscription_category_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    name,
                    sku,
                    vendor_sku,
                    microsoft_sku,
                    description,
                    invoice_description,
                    image_url,
                    price,
                    vip_price,
                    stock,
                    category_id,
                    subscription_category_id,
                    commitment_type,
                    payment_frequency,
                    price_monthly_commitment,
                    price_annual_monthly_payment,
                    price_annual_annual_payment,
                    product_link,
                    voice_monitor_calls_per_day,
                    1 if subscription_per_user else 0,
                    (
                        None
                        if subscription_category_id is not None
                        else display_subscription_category_id
                    ),
                ),
            )
            product_id = int(cursor.lastrowid)
    await replace_product_recommendations(
        product_id,
        cross_sell_ids=cross_sell_product_ids,
        upsell_ids=upsell_product_ids,
    )
    product = await get_product_by_id(product_id)
    if not product:
        raise RuntimeError("Failed to create product")
    return product


async def replace_product_features(
    product_id: int,
    features: Sequence[dict[str, Any]],
) -> None:
    ordered: list[tuple[int, str, str, int]] = []
    for index, feature in enumerate(features):
        name_value = feature.get("name")
        value_value = feature.get("value")
        position_value = feature.get("position")
        try:
            position = int(position_value)
        except (TypeError, ValueError):
            position = index
        name = "" if name_value is None else str(name_value)
        value = "" if value_value is None else str(value_value)
        ordered.append((product_id, name, value, position))

    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await conn.begin()
            try:
                await cursor.execute(
                    "DELETE FROM shop_product_features WHERE product_id = %s",
                    (product_id,),
                )
                if ordered:
                    await cursor.executemany(
                        """
                        INSERT INTO shop_product_features
                            (product_id, feature_name, feature_value, position)
                        VALUES (%s, %s, %s, %s)
                        """,
                        ordered,
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise


ProductDeleteResult = Literal["deleted", "archived", "missing"]


def _is_foreign_key_constraint_error(exc: BaseException) -> bool:
    code = exc.args[0] if exc.args else None
    return code == 1451


async def delete_product(product_id: int) -> ProductDeleteResult:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            try:
                await cursor.execute(
                    "DELETE FROM shop_products WHERE id = %s",
                    (product_id,),
                )
            except aiomysql.IntegrityError as exc:
                if not _is_foreign_key_constraint_error(exc):
                    raise
                await cursor.execute(
                    "UPDATE shop_products SET archived = 1 WHERE id = %s",
                    (product_id,),
                )
                return "archived" if cursor.rowcount > 0 else "missing"
            return "deleted" if cursor.rowcount > 0 else "missing"


async def create_order(
    *,
    user_id: int,
    company_id: int,
    product_id: int,
    quantity: int,
    order_number: str,
    status: str,
    po_number: str | None,
    shipping_option: str = "address_on_file",
    shipping_street: str | None = None,
    shipping_city: str | None = None,
    shipping_state: str | None = None,
    shipping_postcode: str | None = None,
    shipping_country: str | None = None,
    requested_by_staff_id: int | None = None,
    requested_by_name: str | None = None,
    requested_by_email: str | None = None,
) -> tuple[int | None, int | None]:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await conn.begin()
            try:
                await cursor.execute(
                    "SELECT stock, subscription_category_id "
                    "FROM shop_products WHERE id = %s FOR UPDATE",
                    (product_id,),
                )
                row = await cursor.fetchone()
                previous_stock: int | None = None
                new_stock: int | None = None
                is_subscription = bool(
                    row and row.get("subscription_category_id") is not None
                )
                if not is_subscription and row and row.get("stock") is not None:
                    previous_stock = int(row["stock"])
                    if previous_stock < quantity:
                        raise ValueError(
                            "Insufficient stock available for this product"
                        )
                    new_stock = previous_stock - quantity
                await cursor.execute(
                    """
                    INSERT INTO shop_orders (
                        user_id,
                        company_id,
                        product_id,
                        quantity,
                        order_number,
                        status,
                        notes,
                        po_number,
                        shipping_option,
                        shipping_street,
                        shipping_city,
                        shipping_state,
                        shipping_postcode,
                        shipping_country,
                        requested_by_staff_id,
                        requested_by_name,
                        requested_by_email
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        user_id,
                        company_id,
                        product_id,
                        quantity,
                        order_number,
                        status,
                        None,
                        po_number,
                        shipping_option,
                        shipping_street,
                        shipping_city,
                        shipping_state,
                        shipping_postcode,
                        shipping_country,
                        requested_by_staff_id,
                        requested_by_name[:255] if requested_by_name else None,
                        requested_by_email[:255] if requested_by_email else None,
                    ),
                )
                if not is_subscription:
                    await cursor.execute(
                        "UPDATE shop_products SET stock = stock - %s WHERE id = %s",
                        (quantity, product_id),
                    )
                await conn.commit()
                return previous_stock, new_stock
            except Exception:
                await conn.rollback()
                raise


async def list_order_summaries(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            order_number,
            company_id,
            MAX(user_id) AS user_id,
            MAX(order_date) AS order_date,
            MAX(status) AS status,
            MAX(shipping_status) AS shipping_status,
            MAX(notes) AS notes,
            MAX(po_number) AS po_number,
            MAX(requested_by_staff_id) AS requested_by_staff_id,
            MAX(requested_by_name) AS requested_by_name,
            MAX(requested_by_email) AS requested_by_email,
            MAX(consignment_id) AS consignment_id,
            MAX(eta) AS eta
        FROM shop_orders
        WHERE company_id = %s
        GROUP BY order_number, company_id
        ORDER BY order_date DESC
        """,
        (company_id,),
    )
    return [_normalise_order_summary(row) for row in rows]


async def get_order_summary(
    order_number: str, company_id: int
) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT
            order_number,
            company_id,
            MAX(user_id) AS user_id,
            MAX(order_date) AS order_date,
            MAX(status) AS status,
            MAX(shipping_status) AS shipping_status,
            MAX(notes) AS notes,
            MAX(po_number) AS po_number,
            MAX(shipping_option) AS shipping_option,
            MAX(shipping_street) AS shipping_street,
            MAX(shipping_city) AS shipping_city,
            MAX(shipping_state) AS shipping_state,
            MAX(shipping_postcode) AS shipping_postcode,
            MAX(shipping_country) AS shipping_country,
            MAX(requested_by_staff_id) AS requested_by_staff_id,
            MAX(requested_by_name) AS requested_by_name,
            MAX(requested_by_email) AS requested_by_email,
            MAX(consignment_id) AS consignment_id,
            MAX(eta) AS eta
        FROM shop_orders
        WHERE order_number = %s AND company_id = %s
        GROUP BY order_number, company_id
        """,
        (order_number, company_id),
    )
    if not row:
        return None
    return _normalise_order_summary(row)


async def update_order(
    order_number: str,
    company_id: int,
    **updates: Any,
) -> dict[str, Any] | None:
    existing = await get_order_summary(order_number, company_id)
    if not existing:
        return None

    if not updates:
        return existing

    allowed_fields = {
        "status",
        "shipping_status",
        "notes",
        "po_number",
        "consignment_id",
        "eta",
    }
    updates = {key: value for key, value in updates.items() if key in allowed_fields}
    if not updates:
        return existing

    if "eta" in updates:
        updates["eta"] = _ensure_naive_utc(updates["eta"])

    if updates:
        set_clause = ", ".join(f"{column} = %s" for column in updates)
        params: list[Any] = list(updates.values())
        params.extend([order_number, company_id])
        # `updates` is filtered against the fixed order-field allowlist above; values remain bound.
        await db.execute(
            f"UPDATE shop_orders SET {set_clause} WHERE order_number = %s AND company_id = %s",  # nosec B608
            tuple(params),
        )

    return await get_order_summary(order_number, company_id)


async def delete_order(order_number: str, company_id: int) -> None:
    await db.execute(
        "DELETE FROM shop_orders WHERE order_number = %s AND company_id = %s",
        (order_number, company_id),
    )


async def list_order_items(order_number: str, company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            o.*, 
            p.name AS product_name,
            p.sku,
            p.description,
            p.image_url,
            p.product_link,
            p.stock,
            p.stock_nsw,
            p.stock_qld,
            p.stock_vic,
            p.stock_sa,
            p.stock_wa,
            p.subscription_category_id,
            p.commitment_type,
            p.payment_frequency,
            p.price_monthly_commitment,
            p.price_annual_monthly_payment,
            p.price_annual_annual_payment,
            p.vip_price,
            c.is_vip AS is_vip,
            IF(c.is_vip = 1 AND p.vip_price IS NOT NULL, p.vip_price, p.price) AS price
        FROM shop_orders AS o
        INNER JOIN shop_products AS p ON p.id = o.product_id
        INNER JOIN companies AS c ON c.id = o.company_id
        WHERE o.order_number = %s AND o.company_id = %s
        ORDER BY o.id ASC
        """,
        (order_number, company_id),
    )
    return [_normalise_order_item(row) for row in rows]


async def get_category_by_name(name: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, name, parent_id, display_order FROM shop_categories WHERE name = %s",
        (name,),
    )
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "parent_id": _coerce_optional_int(row.get("parent_id")),
        "display_order": _coerce_int(row.get("display_order"), default=0),
    }


async def create_category(
    name: str, parent_id: int | None = None, display_order: int = 0
) -> int:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                "INSERT INTO shop_categories (name, parent_id, display_order) VALUES (%s, %s, %s)",
                (name, parent_id, display_order),
            )
            category_id = int(cursor.lastrowid)
    return category_id


async def update_category(
    category_id: int, name: str, parent_id: int | None = None, display_order: int = 0
) -> bool:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                "UPDATE shop_categories SET name = %s, parent_id = %s, display_order = %s WHERE id = %s",
                (name, parent_id, display_order, category_id),
            )
            return cursor.rowcount > 0


async def delete_category(category_id: int) -> bool:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                "DELETE FROM shop_categories WHERE id = %s",
                (category_id,),
            )
            return cursor.rowcount > 0


async def update_product_description(
    product_id: int, description: str | None
) -> dict[str, Any] | None:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                "UPDATE shop_products SET description = %s WHERE id = %s",
                (description, product_id),
            )
    return await get_product_by_id(product_id, include_archived=True)


_PRODUCT_FREIGHT_COLUMNS: tuple[str, ...] = ("item_size", "weight", "length", "width", "height")


async def update_product(
    product_id: int,
    *,
    name: str,
    sku: str,
    vendor_sku: str,
    microsoft_sku: str | None = None,
    description: str | None,
    invoice_description: str | None = None,
    price: Decimal,
    stock: int,
    vip_price: Decimal | None,
    category_id: int | None,
    image_url: str | None,
    cross_sell_product_ids: Iterable[int] | None,
    upsell_product_ids: Iterable[int] | None,
    subscription_category_id: int | None = None,
    commitment_type: str | None = None,
    payment_frequency: str | None = None,
    price_monthly_commitment: Decimal | None = None,
    price_annual_monthly_payment: Decimal | None = None,
    price_annual_annual_payment: Decimal | None = None,
    voice_monitor_calls_per_day: int | None = None,
    subscription_per_user: bool = False,
    scheduled_price: Decimal | None = None,
    scheduled_vip_price: Decimal | None = None,
    scheduled_buy_price: Decimal | None = None,
    price_change_date: Any | None = None,
    product_link: str | None = None,
    freight: Mapping[str, Any] | None = None,
    display_subscription_category_id: int | None | object = UNSET,
) -> dict[str, Any] | None:
    # Freight fields (item size, weight and dimensions) are only written when
    # supplied so callers that do not edit them leave stock-feed values intact.
    freight_assignments = ""
    freight_params: list[Any] = []
    if freight is not None:
        for column in _PRODUCT_FREIGHT_COLUMNS:
            freight_assignments += f"{column} = %s,\n"
            freight_params.append(freight.get(column))
    # A subscription is grouped by its own category, so the display-only
    # category is cleared; otherwise it is written only when supplied.
    if subscription_category_id is not None:
        display_subscription_category_id = None
    if display_subscription_category_id is not UNSET:
        freight_assignments += "display_subscription_category_id = %s,\n"
        freight_params.append(display_subscription_category_id)
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                """
                UPDATE shop_products
                SET
                    """  # nosec B608 - column names come from a fixed allow-list
                + freight_assignments
                + """
                    name = %s,
                    sku = %s,
                    vendor_sku = %s,
                    microsoft_sku = %s,
                    description = %s,
                    invoice_description = %s,
                    image_url = %s,
                    product_link = %s,
                    price = %s,
                    vip_price = %s,
                    stock = %s,
                    category_id = %s,
                    subscription_category_id = %s,
                    commitment_type = %s,
                    payment_frequency = %s,
                    price_monthly_commitment = %s,
                    price_annual_monthly_payment = %s,
                    price_annual_annual_payment = %s,
                    voice_monitor_calls_per_day = %s,
                    subscription_per_user = %s,
                    scheduled_price = %s,
                    scheduled_vip_price = %s,
                    scheduled_buy_price = %s,
                    price_change_date = %s,
                    price_change_notified = CASE
                        WHEN %s IS NULL THEN 0
                        WHEN price_change_date <> %s THEN 0
                        ELSE price_change_notified
                    END
                WHERE id = %s
                """,
                (
                    *freight_params,
                    name,
                    sku,
                    vendor_sku,
                    microsoft_sku,
                    description,
                    invoice_description,
                    image_url,
                    product_link,
                    price,
                    vip_price,
                    stock,
                    category_id,
                    subscription_category_id,
                    commitment_type,
                    payment_frequency,
                    price_monthly_commitment,
                    price_annual_monthly_payment,
                    price_annual_annual_payment,
                    voice_monitor_calls_per_day,
                    1 if subscription_per_user else 0,
                    scheduled_price,
                    scheduled_vip_price,
                    scheduled_buy_price,
                    price_change_date,
                    price_change_date,
                    price_change_date,
                    product_id,
                ),
            )
    await replace_product_recommendations(
        product_id,
        cross_sell_ids=cross_sell_product_ids,
        upsell_ids=upsell_product_ids,
    )
    return await get_product_by_id(product_id, include_archived=True)


async def set_product_buy_price(product_id: int, buy_price: Decimal | None) -> None:
    await db.execute(
        "UPDATE shop_products SET buy_price = %s WHERE id = %s",
        (buy_price, product_id),
    )


async def set_product_archived(product_id: int, *, archived: bool) -> bool:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                "UPDATE shop_products SET archived = %s WHERE id = %s",
                (1 if archived else 0, product_id),
            )
            return cursor.rowcount > 0


async def replace_product_recommendations(
    product_id: int,
    *,
    cross_sell_ids: Iterable[int] | None = None,
    upsell_ids: Iterable[int] | None = None,
    auto_linked: bool = False,
) -> None:
    cross_ids = (
        sorted(
            {
                int(pid)
                for pid in cross_sell_ids
                if int(pid) > 0 and int(pid) != product_id
            }
        )
        if cross_sell_ids is not None
        else None
    )
    upsell_ids_clean = (
        sorted(
            {int(pid) for pid in upsell_ids if int(pid) > 0 and int(pid) != product_id}
        )
        if upsell_ids is not None
        else None
    )

    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await conn.begin()
            try:
                if auto_linked:
                    # Only manage auto-linked rows so that manually-added accessories
                    # added by admins are not removed during feed synchronisation.
                    if cross_ids is not None:
                        await cursor.execute(
                            "DELETE FROM shop_product_cross_sells WHERE product_id = %s AND is_auto_linked = 1",
                            (product_id,),
                        )
                        if cross_ids:
                            await cursor.executemany(
                                # ON DUPLICATE KEY UPDATE is a defensive no-op: if a
                                # manually-added row (is_auto_linked=0) already exists
                                # for this (product_id, related_product_id) pair it
                                # will not be overwritten.
                                "INSERT INTO shop_product_cross_sells"
                                " (product_id, related_product_id, is_auto_linked)"
                                " VALUES (%s, %s, 1)"
                                " ON DUPLICATE KEY UPDATE is_auto_linked = is_auto_linked",
                                [(product_id, related_id) for related_id in cross_ids],
                            )
                    if upsell_ids_clean is not None:
                        await cursor.execute(
                            "DELETE FROM shop_product_upsells WHERE product_id = %s AND is_auto_linked = 1",
                            (product_id,),
                        )
                        if upsell_ids_clean:
                            await cursor.executemany(
                                # ON DUPLICATE KEY UPDATE is a defensive no-op: if a
                                # manually-added row (is_auto_linked=0) already exists
                                # for this (product_id, related_product_id) pair it
                                # will not be overwritten.
                                "INSERT INTO shop_product_upsells"
                                " (product_id, related_product_id, is_auto_linked)"
                                " VALUES (%s, %s, 1)"
                                " ON DUPLICATE KEY UPDATE is_auto_linked = is_auto_linked",
                                [
                                    (product_id, related_id)
                                    for related_id in upsell_ids_clean
                                ],
                            )
                else:
                    # Admin-driven replacement: replace all recommendations for the
                    # product regardless of how they were previously added.
                    cross_ids_for_insert = cross_ids if cross_ids is not None else []
                    await cursor.execute(
                        "DELETE FROM shop_product_cross_sells WHERE product_id = %s",
                        (product_id,),
                    )
                    if cross_ids_for_insert:
                        await cursor.executemany(
                            "INSERT INTO shop_product_cross_sells (product_id, related_product_id) VALUES (%s, %s)",
                            [
                                (product_id, related_id)
                                for related_id in cross_ids_for_insert
                            ],
                        )

                    upsell_ids_for_insert = (
                        upsell_ids_clean if upsell_ids_clean is not None else []
                    )
                    await cursor.execute(
                        "DELETE FROM shop_product_upsells WHERE product_id = %s",
                        (product_id,),
                    )
                    if upsell_ids_for_insert:
                        await cursor.executemany(
                            "INSERT INTO shop_product_upsells (product_id, related_product_id) VALUES (%s, %s)",
                            [
                                (product_id, related_id)
                                for related_id in upsell_ids_for_insert
                            ],
                        )
            except Exception:
                await conn.rollback()
                raise
            else:
                await conn.commit()


async def _populate_product_recommendations(products: list[dict[str, Any]]) -> None:
    product_ids = [
        _coerce_int(product.get("id"), default=0)
        for product in products
        if product.get("id") is not None
    ]
    identifiers = [pid for pid in product_ids if pid > 0]
    if not identifiers:
        for product in products:
            product.setdefault("cross_sell_products", [])
            product.setdefault("cross_sell_product_ids", [])
            product.setdefault("upsell_products", [])
            product.setdefault("upsell_product_ids", [])
        return

    cross_map = await _fetch_recommendation_map("shop_product_cross_sells", identifiers)
    upsell_map = await _fetch_recommendation_map("shop_product_upsells", identifiers)

    for product in products:
        product_id = _coerce_int(product.get("id"), default=0)
        cross_entries = cross_map.get(product_id, [])
        upsell_entries = upsell_map.get(product_id, [])
        product["cross_sell_products"] = cross_entries
        product["cross_sell_product_ids"] = [entry["id"] for entry in cross_entries]
        product["upsell_products"] = upsell_entries
        product["upsell_product_ids"] = [entry["id"] for entry in upsell_entries]


async def _fetch_inbound_recommendation_map(
    table_name: str, product_ids: Sequence[int]
) -> dict[int, list[dict[str, Any]]]:
    """Return source products that recommend each supplied target product."""
    ids = sorted({int(pid) for pid in product_ids if int(pid) > 0})
    if not ids:
        return {}

    placeholders = ", ".join(["%s"] * len(ids))
    query = (
        "SELECT rel.related_product_id, p.id, p.name, p.sku, p.archived "  # nosec B608
        f"FROM {table_name} AS rel "
        "JOIN shop_products AS p ON p.id = rel.product_id "
        f"WHERE rel.related_product_id IN ({placeholders}) "
        "ORDER BY p.name ASC"
    )
    rows = await db.fetch_all(query, tuple(ids))
    mapping: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        target_id = _coerce_int(row.get("related_product_id"), default=0)
        source_id = _coerce_int(row.get("id"), default=0)
        if target_id > 0 and source_id > 0:
            mapping[target_id].append(
                {
                    "id": source_id,
                    "name": row.get("name") or "",
                    "sku": row.get("sku") or "",
                    "archived": bool(_coerce_int(row.get("archived"), default=0)),
                }
            )
    return mapping


async def populate_product_inbound_recommendations(product: dict[str, Any]) -> None:
    """Attach reverse recommendation links for an admin product detail view."""
    product_id = _coerce_int(product.get("id"), default=0)
    cross_map = await _fetch_inbound_recommendation_map(
        "shop_product_cross_sells", [product_id]
    )
    upsell_map = await _fetch_inbound_recommendation_map(
        "shop_product_upsells", [product_id]
    )
    product["linked_from_cross_sell_products"] = cross_map.get(product_id, [])
    product["linked_from_upsell_products"] = upsell_map.get(product_id, [])


async def remove_inbound_product_recommendations(
    product_id: int,
    *,
    cross_sell_source_ids: Iterable[int] = (),
    upsell_source_ids: Iterable[int] = (),
) -> None:
    """Remove selected products that currently recommend ``product_id``."""
    relations = (
        ("shop_product_cross_sells", cross_sell_source_ids),
        ("shop_product_upsells", upsell_source_ids),
    )
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            for table_name, raw_ids in relations:
                source_ids = sorted({int(value) for value in raw_ids if int(value) > 0})
                if not source_ids:
                    continue
                placeholders = ", ".join(["%s"] * len(source_ids))
                # `table_name` comes from the fixed `relations` mapping in this function and product ids are integer-normalised.
                await cursor.execute(
                    f"DELETE FROM {table_name} WHERE related_product_id = %s "  # nosec B608
                    f"AND product_id IN ({placeholders})",
                    (product_id, *source_ids),
                )


async def _fetch_recommendation_map(
    table_name: str, product_ids: Sequence[int]
) -> dict[int, list[dict[str, Any]]]:
    ids = sorted({int(pid) for pid in product_ids if int(pid) > 0})
    if not ids:
        return {}

    placeholders = ", ".join(["%s"] * len(ids))
    rows = await db.fetch_all(
        f"""
        SELECT
            rel.product_id,
            rel.related_product_id,
            p.name,
            p.sku,
            p.archived,
            p.image_url,
            p.price,
            p.vip_price,
            p.stock,
            p.category_id,
            c.name AS category_name
        FROM {table_name} AS rel
        JOIN shop_products AS p ON p.id = rel.related_product_id
        LEFT JOIN shop_categories AS c ON c.id = p.category_id
        WHERE rel.product_id IN ({placeholders})
        ORDER BY p.name ASC
        """,  # nosec B608
        tuple(ids),
    )

    mapping: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        product_id = _coerce_int(row.get("product_id"), default=0)
        related_id = _coerce_int(row.get("related_product_id"), default=0)
        if product_id <= 0 or related_id <= 0:
            continue
        entry = {
            "id": related_id,
            "name": row.get("name"),
            "sku": row.get("sku"),
            "image_url": row.get("image_url"),
            "price": _coerce_decimal(row.get("price")),
            "vip_price": _coerce_decimal(row.get("vip_price")),
            "stock": _coerce_int(row.get("stock"), default=0),
            "category_id": _coerce_optional_int(row.get("category_id")),
            "category_name": row.get("category_name"),
            "archived": bool(_coerce_int(row.get("archived"), default=0)),
        }
        mapping[product_id].append(entry)
    return mapping


async def list_products_with_exclusion_status_for_company(
    company_id: int,
) -> list[dict[str, Any]]:
    """Return all non-archived products with a flag indicating whether each is
    hidden from the given company (i.e. present in shop_product_exclusions)."""
    rows = await db.fetch_all(
        """
        SELECT
            p.id,
            p.name,
            p.sku,
            p.category_id,
            c.name AS category_name,
            CASE WHEN e.product_id IS NOT NULL THEN 1 ELSE 0 END AS is_hidden
        FROM shop_products AS p
        LEFT JOIN shop_categories AS c ON c.id = p.category_id
        LEFT JOIN shop_product_exclusions AS e
            ON e.product_id = p.id AND e.company_id = %s
        WHERE p.archived = 0
        ORDER BY c.name ASC, p.name ASC
        """,
        (company_id,),
    )
    return [
        {
            "id": _coerce_int(row.get("id")),
            "name": row.get("name") or "",
            "sku": row.get("sku") or "",
            "category_id": _coerce_optional_int(row.get("category_id")),
            "category_name": row.get("category_name") or None,
            "is_hidden": bool(row.get("is_hidden")),
        }
        for row in rows
    ]


async def replace_company_exclusions(
    company_id: int,
    excluded_product_ids: Iterable[int],
) -> None:
    """Replace all shop product exclusions for a company with the given set of
    product IDs.  Products not in *excluded_product_ids* will be made visible."""
    ids = sorted({int(pid) for pid in excluded_product_ids})
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await conn.begin()
            try:
                await cursor.execute(
                    "DELETE FROM shop_product_exclusions WHERE company_id = %s",
                    (company_id,),
                )
                if ids:
                    values = [(pid, company_id) for pid in ids]
                    await cursor.executemany(
                        "INSERT INTO shop_product_exclusions (product_id, company_id) VALUES (%s, %s)",
                        values,
                    )
            except Exception:
                await conn.rollback()
                raise
            else:
                await conn.commit()


async def replace_product_exclusions(
    product_id: int,
    excluded_company_ids: Iterable[int],
) -> None:
    ids = sorted({int(company_id) for company_id in excluded_company_ids})
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await conn.begin()
            try:
                await cursor.execute(
                    "DELETE FROM shop_product_exclusions WHERE product_id = %s",
                    (product_id,),
                )
                if ids:
                    values = [(product_id, company_id) for company_id in ids]
                    await cursor.executemany(
                        "INSERT INTO shop_product_exclusions (product_id, company_id) VALUES (%s, %s)",
                        values,
                    )
            except Exception:
                await conn.rollback()
                raise
            else:
                await conn.commit()


async def replace_product_featured_companies(
    product_id: int,
    featured_company_ids: Iterable[int],
) -> None:
    ids = sorted({int(company_id) for company_id in featured_company_ids})
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await conn.begin()
            try:
                await cursor.execute(
                    "DELETE FROM shop_product_featured_companies WHERE product_id = %s",
                    (product_id,),
                )
                if ids:
                    values = [(product_id, company_id) for company_id in ids]
                    await cursor.executemany(
                        "INSERT INTO shop_product_featured_companies (product_id, company_id) VALUES (%s, %s)",
                        values,
                    )
            except Exception:
                await conn.rollback()
                raise
            else:
                await conn.commit()


async def search_products_for_admin_lookup(
    term: str, *, limit: int = 10
) -> list[dict[str, Any]]:
    cleaned_term = term.strip()
    if not cleaned_term or limit <= 0:
        return []

    like = f"%{cleaned_term}%"
    rows = await db.fetch_all(
        """
        SELECT id, name, sku, archived
        FROM shop_products
        WHERE archived = 0
          AND (sku LIKE %s OR name LIKE %s OR vendor_sku LIKE %s)
        ORDER BY
            CASE
                WHEN sku = %s THEN 0
                WHEN sku LIKE %s THEN 1
                WHEN vendor_sku = %s THEN 2
                WHEN vendor_sku LIKE %s THEN 3
                ELSE 4
            END,
            name ASC
        LIMIT %s
        """,
        (
            like,
            like,
            like,
            cleaned_term,
            f"{cleaned_term}%",
            cleaned_term,
            f"{cleaned_term}%",
            int(limit),
        ),
    )
    return [
        {
            "id": _coerce_int(row.get("id"), default=0),
            "name": row.get("name") or "",
            "sku": row.get("sku") or "",
            "archived": bool(row.get("archived")),
        }
        for row in rows
        if _coerce_int(row.get("id"), default=0) > 0
    ]


async def search_products_for_company_lookup(
    term: str, *, company_id: int, limit: int = 10
) -> list[dict[str, Any]]:
    """Return a short list of non-archived products a company may use.

    Company visibility mirrors :func:`get_product_by_id`: products excluded for
    *company_id* via ``shop_product_exclusions`` are omitted, so the rack-image
    "import from shop" picker only offers products that import can actually
    resolve. This lets a tech type a product name (or SKU) instead of an ID.
    """
    cleaned_term = term.strip()
    if not cleaned_term or limit <= 0:
        return []

    like = f"%{cleaned_term}%"
    rows = await db.fetch_all(
        """
        SELECT p.id, p.name, p.sku
        FROM shop_products AS p
        LEFT JOIN shop_product_exclusions AS e
          ON e.product_id = p.id AND e.company_id = %s
        WHERE p.archived = 0
          AND e.product_id IS NULL
          AND p.image_url IS NOT NULL
          AND p.image_url <> ''
          AND (p.sku LIKE %s OR p.name LIKE %s OR p.vendor_sku LIKE %s)
        ORDER BY
            CASE
                WHEN p.sku = %s THEN 0
                WHEN p.sku LIKE %s THEN 1
                WHEN p.vendor_sku = %s THEN 2
                WHEN p.vendor_sku LIKE %s THEN 3
                ELSE 4
            END,
            p.name ASC
        LIMIT %s
        """,
        (
            company_id,
            like,
            like,
            like,
            cleaned_term,
            f"{cleaned_term}%",
            cleaned_term,
            f"{cleaned_term}%",
            int(limit),
        ),
    )
    return [
        {
            "id": _coerce_int(row.get("id"), default=0),
            "name": row.get("name") or "",
            "sku": row.get("sku") or "",
        }
        for row in rows
        if _coerce_int(row.get("id"), default=0) > 0
    ]


async def get_product_ids_by_skus(skus: Sequence[str]) -> list[int]:
    """Return the IDs of non-archived products whose SKU or vendor SKU matches any of *skus*.

    Both ``sku`` and ``vendor_sku`` are checked so that products created with a
    custom internal SKU but whose vendor SKU matches the stock-feed StockCode
    (as used in ``opt_accessori``) are still resolved correctly.
    """
    if not skus:
        return []
    placeholders = ", ".join(["%s"] * len(skus))
    sql = (
        "SELECT DISTINCT id FROM shop_products"  # nosec B608
        " WHERE (sku IN (" + placeholders + ") OR vendor_sku IN (" + placeholders + "))"
        " AND archived = 0"
    )
    rows = await db.fetch_all(sql, tuple(skus) * 2)
    return [_coerce_int(row["id"]) for row in rows if _coerce_int(row.get("id")) > 0]


async def mark_product_out_of_stock_by_sku(sku: str) -> None:
    """Set stock quantities to zero for products matching a feed SKU."""

    cleaned_sku = sku.strip()
    if not cleaned_sku:
        return

    await db.execute(
        """
        UPDATE shop_products
        SET stock = 0,
            stock_nsw = 0,
            stock_qld = 0,
            stock_vic = 0,
            stock_sa = 0,
            stock_wa = 0
        WHERE sku = %s OR vendor_sku = %s
        """,
        (cleaned_sku, cleaned_sku),
    )


async def upsert_product_from_feed(
    *,
    name: str,
    sku: str,
    vendor_sku: str,
    description: str | None,
    source_description_hash: str | None,
    image_url: str | None,
    price: Decimal,
    vip_price: Decimal,
    stock: int,
    category_id: int | None,
    stock_nsw: int,
    stock_qld: int,
    stock_vic: int,
    stock_sa: int,
    stock_wa: int,
    buy_price: Decimal | None,
    weight: Decimal | None,
    length: Decimal | None,
    width: Decimal | None,
    height: Decimal | None,
    stock_at: date | None,
    warranty_length: str | None,
    manufacturer: str | None,
    product_link: str | None = None,
) -> None:
    await db.execute(
        """
        INSERT INTO shop_products
            (name, sku, vendor_sku, description, source_description_hash, image_url, price, vip_price, stock,
             category_id, stock_nsw, stock_qld, stock_vic, stock_sa, stock_wa, buy_price,
             weight, length, width, height, stock_at, warranty_length, manufacturer, product_link)
        VALUES
            (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            name = VALUES(name),
            sku = VALUES(sku),
            description = VALUES(description),
            source_description_hash = VALUES(source_description_hash),
            image_url = IFNULL(VALUES(image_url), image_url),
            price = VALUES(price),
            vip_price = VALUES(vip_price),
            stock = VALUES(stock),
            category_id = VALUES(category_id),
            stock_nsw = VALUES(stock_nsw),
            stock_qld = VALUES(stock_qld),
            stock_vic = VALUES(stock_vic),
            stock_sa = VALUES(stock_sa),
            stock_wa = VALUES(stock_wa),
            buy_price = VALUES(buy_price),
            weight = VALUES(weight),
            length = VALUES(length),
            width = VALUES(width),
            height = VALUES(height),
            stock_at = VALUES(stock_at),
            warranty_length = VALUES(warranty_length),
            manufacturer = VALUES(manufacturer),
            product_link = CASE
                WHEN COALESCE(NULLIF(product_link, ''), '') = '' THEN VALUES(product_link)
                ELSE product_link
            END
        """,
        (
            name,
            sku,
            vendor_sku,
            description,
            source_description_hash,
            image_url,
            price,
            vip_price,
            stock,
            category_id,
            stock_nsw,
            stock_qld,
            stock_vic,
            stock_sa,
            stock_wa,
            buy_price,
            weight,
            length,
            width,
            height,
            stock_at,
            warranty_length,
            manufacturer,
            product_link,
        ),
    )


async def update_product_source_description_hash(
    product_id: int, source_description_hash: str
) -> None:
    """Mark a feed description processed only after reformatting succeeds."""
    await db.execute(
        "UPDATE shop_products SET source_description_hash = %s WHERE id = %s",
        (source_description_hash, product_id),
    )


async def _attach_features_to_products(
    products: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not products:
        return products

    identifiers = sorted(
        {
            int(product.get("id") or 0)
            for product in products
            if int(product.get("id") or 0) > 0
        }
    )
    features_map: dict[int, list[dict[str, Any]]] = {}
    if identifiers:
        features_map = await list_features_for_products(identifiers)

    for product in products:
        product_id = int(product.get("id") or 0)
        if product_id > 0:
            product["features"] = features_map.get(product_id, [])
        else:
            product["features"] = []
    return products


def _normalise_feature(row: dict[str, Any]) -> dict[str, Any]:
    record = dict(row)
    record["id"] = _coerce_int(row.get("id"))
    record["product_id"] = _coerce_int(row.get("product_id"))
    name_value = row.get("feature_name")
    value_value = row.get("feature_value")
    record["name"] = "" if name_value is None else str(name_value)
    record["value"] = "" if value_value is None else str(value_value)
    record["position"] = _coerce_int(row.get("position"), default=0)
    return record


def _normalise_product(row: dict[str, Any]) -> dict[str, Any]:
    normalised = dict(row)
    normalised["id"] = _coerce_int(row.get("id"))
    normalised["category_id"] = _coerce_optional_int(row.get("category_id"))
    normalised["subscription_category_id"] = _coerce_optional_int(
        row.get("subscription_category_id")
    )
    normalised["display_subscription_category_id"] = _coerce_optional_int(
        row.get("display_subscription_category_id")
    )
    normalised["commitment_type"] = row.get("commitment_type")
    normalised["payment_frequency"] = row.get("payment_frequency")
    normalised["voice_monitor_calls_per_day"] = _coerce_optional_int(
        row.get("voice_monitor_calls_per_day")
    )
    normalised["subscription_per_user"] = bool(
        _coerce_int(row.get("subscription_per_user"), default=0)
    )
    normalised["price"] = _coerce_decimal(row.get("price"), default=0.0)
    normalised["vip_price"] = _coerce_optional_decimal(row.get("vip_price"))
    normalised["price_monthly_commitment"] = _coerce_optional_decimal(
        row.get("price_monthly_commitment")
    )
    normalised["price_annual_monthly_payment"] = _coerce_optional_decimal(
        row.get("price_annual_monthly_payment")
    )
    normalised["price_annual_annual_payment"] = _coerce_optional_decimal(
        row.get("price_annual_annual_payment")
    )
    normalised["buy_price"] = _coerce_optional_decimal(row.get("buy_price"))
    normalised["weight"] = _coerce_optional_decimal(row.get("weight"))
    normalised["length"] = _coerce_optional_decimal(row.get("length"))
    normalised["width"] = _coerce_optional_decimal(row.get("width"))
    normalised["height"] = _coerce_optional_decimal(row.get("height"))
    item_size = str(row.get("item_size") or "").strip().lower()
    normalised["item_size"] = item_size or None
    normalised["stock"] = _coerce_int(row.get("stock"), default=0)
    normalised["stock_nsw"] = _coerce_int(row.get("stock_nsw"), default=0)
    normalised["stock_qld"] = _coerce_int(row.get("stock_qld"), default=0)
    normalised["stock_vic"] = _coerce_int(row.get("stock_vic"), default=0)
    normalised["stock_sa"] = _coerce_int(row.get("stock_sa"), default=0)
    normalised["stock_wa"] = _coerce_int(row.get("stock_wa"), default=0)
    normalised["archived"] = bool(_coerce_int(row.get("archived"), default=0))
    stock_at = row.get("stock_at")
    if isinstance(stock_at, (datetime, date)):
        normalised["stock_at"] = stock_at.isoformat()
    elif stock_at is not None:
        normalised["stock_at"] = str(stock_at)
    normalised.setdefault("cross_sell_products", [])
    normalised.setdefault("cross_sell_product_ids", [])
    normalised.setdefault("upsell_products", [])
    normalised.setdefault("upsell_product_ids", [])
    normalised.setdefault("linked_from_cross_sell_products", [])
    normalised.setdefault("linked_from_upsell_products", [])
    return normalised


def _normalise_product_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": _coerce_int(row.get("id")),
        "name": row.get("name") or "",
        "sku": row.get("sku") or "",
        "vendor_sku": row.get("vendor_sku") or "",
        "image_url": row.get("image_url") or None,
        "price": _coerce_optional_decimal(row.get("price")),
        "vip_price": _coerce_optional_decimal(row.get("vip_price")),
        "buy_price": _coerce_optional_decimal(row.get("buy_price")),
        "stock": _coerce_int(row.get("stock")),
        "archived": bool(row.get("archived")),
        "category_id": _coerce_optional_int(row.get("category_id")),
        "category_name": row.get("category_name") or None,
        "subscription_category_id": _coerce_optional_int(
            row.get("subscription_category_id")
        ),
        "display_subscription_category_id": _coerce_optional_int(
            row.get("display_subscription_category_id")
        ),
        "price_monthly_commitment": _coerce_optional_decimal(
            row.get("price_monthly_commitment")
        ),
        "price_annual_monthly_payment": _coerce_optional_decimal(
            row.get("price_annual_monthly_payment")
        ),
        "price_annual_annual_payment": _coerce_optional_decimal(
            row.get("price_annual_annual_payment")
        ),
        "subscription_per_user": bool(
            _coerce_int(row.get("subscription_per_user"), default=0)
        ),
        "duplicate_sku_import": bool(
            _coerce_int(row.get("duplicate_sku_import"), default=0)
        ),
        "duplicate_sku_count": _coerce_int(row.get("duplicate_sku_count"), default=0),
    }


def _normalise_package(row: dict[str, Any]) -> dict[str, Any]:
    record = dict(row)
    record["id"] = _coerce_int(row.get("id"))
    record["archived"] = bool(_coerce_int(row.get("archived"), default=0))
    record["product_count"] = _coerce_int(row.get("product_count"), default=0)
    record["created_at"] = _normalise_datetime(row.get("created_at"))
    record["updated_at"] = _normalise_datetime(row.get("updated_at"))
    return record


def _normalise_package_item(row: dict[str, Any]) -> dict[str, Any]:
    item = {
        "id": _coerce_int(row.get("item_id"), default=0),
        "package_id": _coerce_int(row.get("package_id")),
        "product_id": _coerce_int(row.get("product_id")),
        "quantity": max(_coerce_int(row.get("quantity"), default=1), 0),
        "product_name": row.get("product_name"),
        "product_sku": row.get("product_sku"),
        "product_vendor_sku": row.get("product_vendor_sku"),
        "product_archived": bool(_coerce_int(row.get("product_archived"), default=0)),
        "product_image_url": row.get("product_image_url"),
        "product_description": row.get("product_description"),
    }
    price = row.get("product_price")
    if isinstance(price, Decimal):
        item["product_price"] = price
    elif price is None:
        item["product_price"] = Decimal("0")
    else:
        item["product_price"] = Decimal(str(price))
    vip_price = row.get("product_vip_price")
    if isinstance(vip_price, Decimal):
        item["product_vip_price"] = vip_price
    elif vip_price is None:
        item["product_vip_price"] = None
    else:
        item["product_vip_price"] = Decimal(str(vip_price))
    stock = row.get("product_stock")
    if isinstance(stock, Decimal):
        item["product_stock"] = int(stock)
    elif stock is None:
        item["product_stock"] = 0
    else:
        item["product_stock"] = int(stock)
    item["alternates"] = []
    return item


def _normalise_package_item_alternate(row: dict[str, Any]) -> dict[str, Any]:
    alternate = {
        "id": _coerce_int(row.get("alternate_id"), default=0),
        "package_item_id": _coerce_int(row.get("package_item_id")),
        "product_id": _coerce_int(row.get("alternate_product_id")),
        "priority": _coerce_int(row.get("priority"), default=0),
        "product_name": row.get("product_name"),
        "product_sku": row.get("product_sku"),
        "product_vendor_sku": row.get("product_vendor_sku"),
        "product_archived": bool(_coerce_int(row.get("product_archived"), default=0)),
        "product_image_url": row.get("product_image_url"),
        "product_description": row.get("product_description"),
    }
    price = row.get("product_price")
    if isinstance(price, Decimal):
        alternate["product_price"] = price
    elif price is None:
        alternate["product_price"] = Decimal("0")
    else:
        alternate["product_price"] = Decimal(str(price))
    vip_price = row.get("product_vip_price")
    if isinstance(vip_price, Decimal):
        alternate["product_vip_price"] = vip_price
    elif vip_price is None:
        alternate["product_vip_price"] = None
    else:
        alternate["product_vip_price"] = Decimal(str(vip_price))
    stock = row.get("product_stock")
    if isinstance(stock, Decimal):
        alternate["product_stock"] = int(stock)
    elif stock is None:
        alternate["product_stock"] = 0
    else:
        alternate["product_stock"] = int(stock)
    return alternate


def _coerce_decimal(value: Any, *, default: float | None = None) -> float:
    if value is None:
        if default is None:
            raise ValueError("Decimal value is required")
        return default
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    return float(Decimal(str(value)))


def _coerce_optional_decimal(value: Any) -> float | None:
    if value is None:
        return None
    return _coerce_decimal(value)


def _coerce_int(value: Any, *, default: int | None = None) -> int:
    if value is None:
        if default is None:
            raise ValueError("Integer value is required")
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        return int(value)
    return int(float(value))


def _coerce_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    return _coerce_int(value)


def _normalise_datetime(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        base = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return base.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        combined = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
        return combined.isoformat()
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.isoformat()


def _ensure_naive_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).replace(tzinfo=None)
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    if isinstance(value, date):
        combined = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
        return combined.replace(tzinfo=None)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("Invalid datetime value for eta") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.replace(tzinfo=None)


def _normalise_order_summary(row: dict[str, Any]) -> dict[str, Any]:
    summary = dict(row)
    summary["user_id"] = _coerce_optional_int(row.get("user_id"))
    summary["order_number"] = str(row.get("order_number") or "").strip()
    summary["company_id"] = _coerce_optional_int(row.get("company_id"))
    summary["status"] = str(row.get("status") or "").strip()
    summary["shipping_status"] = str(row.get("shipping_status") or "").strip()
    summary["notes"] = row.get("notes")
    summary["po_number"] = row.get("po_number")
    summary["requested_by_staff_id"] = _coerce_optional_int(row.get("requested_by_staff_id"))
    summary["requested_by_name"] = row.get("requested_by_name")
    summary["requested_by_email"] = row.get("requested_by_email")
    summary["consignment_id"] = row.get("consignment_id")
    summary["order_date"] = _normalise_datetime(row.get("order_date"))
    summary["eta"] = _normalise_datetime(row.get("eta"))
    return summary


def _normalise_order_item(row: dict[str, Any]) -> dict[str, Any]:
    normalised = dict(row)
    normalised["id"] = _coerce_optional_int(row.get("id"))
    normalised["company_id"] = _coerce_optional_int(row.get("company_id"))
    normalised["user_id"] = _coerce_optional_int(row.get("user_id"))
    normalised["product_id"] = _coerce_optional_int(row.get("product_id"))
    normalised["quantity"] = _coerce_int(row.get("quantity"), default=0)
    price = row.get("price")
    if isinstance(price, Decimal):
        normalised["price"] = price
    elif price is None:
        normalised["price"] = Decimal("0")
    else:
        normalised["price"] = Decimal(str(price))
    normalised["product_name"] = row.get("product_name")
    normalised["sku"] = row.get("sku")
    normalised["description"] = row.get("description")
    normalised["image_url"] = row.get("image_url")
    normalised["status"] = str(row.get("status") or "").strip()
    normalised["shipping_status"] = str(row.get("shipping_status") or "").strip()
    normalised["notes"] = row.get("notes")
    normalised["po_number"] = row.get("po_number")
    normalised["consignment_id"] = row.get("consignment_id")
    normalised["order_number"] = str(row.get("order_number") or "").strip()
    normalised["order_date"] = _normalise_datetime(row.get("order_date"))
    normalised["eta"] = _normalise_datetime(row.get("eta"))
    normalised["stock"] = _coerce_optional_int(row.get("stock"))
    normalised["stock_nsw"] = _coerce_optional_int(row.get("stock_nsw"))
    normalised["stock_qld"] = _coerce_optional_int(row.get("stock_qld"))
    normalised["stock_vic"] = _coerce_optional_int(row.get("stock_vic"))
    normalised["stock_sa"] = _coerce_optional_int(row.get("stock_sa"))
    normalised["stock_wa"] = _coerce_optional_int(row.get("stock_wa"))
    return normalised


# Quote functions
async def create_quote(
    *,
    user_id: int,
    company_id: int,
    product_id: int,
    quantity: int,
    quote_number: str,
    status: str,
    po_number: str | None,
    expires_at: datetime,
    name: str | None = None,
    unit_price: Decimal | None = None,
) -> int:
    async with db.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(
                """
                INSERT INTO shop_quotes (
                    user_id,
                    company_id,
                    product_id,
                    quantity,
                    quote_number,
                    status,
                    notes,
                    po_number,
                    expires_at,
                    name,
                    unit_price
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    user_id,
                    company_id,
                    product_id,
                    quantity,
                    quote_number,
                    status,
                    None,
                    po_number,
                    expires_at,
                    name,
                    unit_price,
                ),
            )
            quote_id = int(cursor.lastrowid)
    return quote_id


async def list_quote_summaries(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            quote_number,
            company_id,
            MAX(user_id) AS user_id,
            MAX(created_at) AS created_at,
            MAX(expires_at) AS expires_at,
            MAX(status) AS status,
            MAX(notes) AS notes,
            MAX(po_number) AS po_number,
            MAX(name) AS name,
            MAX(assigned_user_id) AS assigned_user_id,
            MAX(magic_link_token) AS magic_link_token
        FROM shop_quotes
        WHERE company_id = %s
        GROUP BY quote_number, company_id
        ORDER BY created_at DESC
        """,
        (company_id,),
    )
    return [_normalise_quote_summary(row) for row in rows]


async def get_quote_summary(
    quote_number: str, company_id: int
) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT
            quote_number,
            company_id,
            MAX(user_id) AS user_id,
            MAX(created_at) AS created_at,
            MAX(expires_at) AS expires_at,
            MAX(status) AS status,
            MAX(notes) AS notes,
            MAX(po_number) AS po_number,
            MAX(name) AS name,
            MAX(assigned_user_id) AS assigned_user_id,
            MAX(magic_link_token) AS magic_link_token
        FROM shop_quotes
        WHERE quote_number = %s AND company_id = %s
        GROUP BY quote_number, company_id
        """,
        (quote_number, company_id),
    )
    if not row:
        return None
    return _normalise_quote_summary(row)


async def get_quote_summary_by_magic_link_token(token: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        """
        SELECT
            quote_number,
            company_id,
            MAX(user_id) AS user_id,
            MAX(created_at) AS created_at,
            MAX(expires_at) AS expires_at,
            MAX(status) AS status,
            MAX(notes) AS notes,
            MAX(po_number) AS po_number,
            MAX(name) AS name,
            MAX(assigned_user_id) AS assigned_user_id,
            MAX(magic_link_token) AS magic_link_token
        FROM shop_quotes
        WHERE magic_link_token = %s
        GROUP BY quote_number, company_id
        """,
        (token,),
    )
    if not row:
        return None
    return _normalise_quote_summary(row)


async def set_quote_magic_link_token(
    quote_number: str, company_id: int, token: str
) -> dict[str, Any] | None:
    existing = await get_quote_summary(quote_number, company_id)
    if not existing:
        return None

    await db.execute(
        "UPDATE shop_quotes SET magic_link_token = %s WHERE quote_number = %s AND company_id = %s",
        (token, quote_number, company_id),
    )
    return await get_quote_summary(quote_number, company_id)


async def update_quote(
    quote_number: str,
    company_id: int,
    **updates: Any,
) -> dict[str, Any] | None:
    existing = await get_quote_summary(quote_number, company_id)
    if not existing:
        return None

    if not updates:
        return existing

    allowed_fields = {
        "status",
        "notes",
        "po_number",
        "name",
        "assigned_user_id",
    }
    updates = {key: value for key, value in updates.items() if key in allowed_fields}
    if not updates:
        return existing

    set_clause = ", ".join(f"{column} = %s" for column in updates)
    params: list[Any] = list(updates.values())
    params.extend([quote_number, company_id])
    # `updates` is filtered against the fixed quote-field allowlist above; values remain bound.
    await db.execute(
        f"UPDATE shop_quotes SET {set_clause} WHERE quote_number = %s AND company_id = %s",  # nosec B608
        tuple(params),
    )

    return await get_quote_summary(quote_number, company_id)


async def assign_quote(
    quote_number: str,
    company_id: int,
    assigned_user_id: int | None,
) -> dict[str, Any] | None:
    """Assign or unassign a quote to a specific user.

    Args:
        quote_number: The quote number to assign
        company_id: The company ID that owns the quote
        assigned_user_id: The user ID to assign the quote to, or None to unassign

    Returns:
        Updated quote summary if successful, None if quote not found
    """
    existing = await get_quote_summary(quote_number, company_id)
    if not existing:
        return None

    await db.execute(
        "UPDATE shop_quotes SET assigned_user_id = %s WHERE quote_number = %s AND company_id = %s",
        (assigned_user_id, quote_number, company_id),
    )

    return await get_quote_summary(quote_number, company_id)


async def delete_quote(quote_number: str, company_id: int) -> None:
    from app.repositories import quote_responses

    await quote_responses.delete_for_quote(company_id, quote_number)
    await db.execute(
        "DELETE FROM shop_quotes WHERE quote_number = %s AND company_id = %s",
        (quote_number, company_id),
    )


async def list_quote_items(quote_number: str, company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            q.*, 
            p.name AS product_name,
            p.sku,
            p.description,
            p.image_url,
            p.product_link,
            p.subscription_category_id,
            p.stock,
            p.stock_nsw,
            p.stock_qld,
            p.stock_vic,
            p.stock_sa,
            p.stock_wa,
            p.weight,
            p.length,
            p.width,
            p.height,
            p.item_size,
            p.vendor_sku,
            COALESCE(
                q.unit_price,
                IF(c.is_vip = 1 AND p.vip_price IS NOT NULL, p.vip_price, p.price)
            ) AS price
        FROM shop_quotes AS q
        INNER JOIN shop_products AS p ON p.id = q.product_id
        INNER JOIN companies AS c ON c.id = q.company_id
        WHERE q.quote_number = %s AND q.company_id = %s
        ORDER BY q.id ASC
        """,
        (quote_number, company_id),
    )
    return [_normalise_quote_item(row) for row in rows]


def _normalise_quote_summary(row: dict[str, Any]) -> dict[str, Any]:
    summary = dict(row)
    summary["quote_number"] = str(row.get("quote_number") or "").strip()
    summary["company_id"] = _coerce_optional_int(row.get("company_id"))
    summary["user_id"] = _coerce_optional_int(row.get("user_id"))
    summary["status"] = str(row.get("status") or "").strip()
    summary["notes"] = row.get("notes")
    summary["po_number"] = row.get("po_number")
    summary["name"] = row.get("name")
    summary["assigned_user_id"] = _coerce_optional_int(row.get("assigned_user_id"))
    summary["magic_link_token"] = row.get("magic_link_token")
    summary["created_at"] = _normalise_datetime(row.get("created_at"))
    summary["expires_at"] = _normalise_datetime(row.get("expires_at"))
    return summary


def _normalise_quote_item(row: dict[str, Any]) -> dict[str, Any]:
    normalised = dict(row)
    normalised["id"] = _coerce_optional_int(row.get("id"))
    normalised["company_id"] = _coerce_optional_int(row.get("company_id"))
    normalised["user_id"] = _coerce_optional_int(row.get("user_id"))
    normalised["product_id"] = _coerce_optional_int(row.get("product_id"))
    normalised["quantity"] = _coerce_int(row.get("quantity"), default=0)
    price = row.get("price")
    if isinstance(price, Decimal):
        normalised["price"] = price
    elif price is None:
        normalised["price"] = Decimal("0")
    else:
        normalised["price"] = Decimal(str(price))
    normalised["product_name"] = row.get("product_name")
    normalised["sku"] = row.get("sku")
    normalised["description"] = row.get("description")
    normalised["image_url"] = row.get("image_url")
    normalised["subscription_category_id"] = _coerce_optional_int(
        row.get("subscription_category_id")
    )
    normalised["status"] = str(row.get("status") or "").strip()
    normalised["notes"] = row.get("notes")
    normalised["po_number"] = row.get("po_number")
    normalised["quote_number"] = str(row.get("quote_number") or "").strip()
    normalised["created_at"] = _normalise_datetime(row.get("created_at"))
    normalised["expires_at"] = _normalise_datetime(row.get("expires_at"))
    normalised["stock"] = _coerce_optional_int(row.get("stock"))
    normalised["stock_nsw"] = _coerce_optional_int(row.get("stock_nsw"))
    normalised["stock_qld"] = _coerce_optional_int(row.get("stock_qld"))
    normalised["stock_vic"] = _coerce_optional_int(row.get("stock_vic"))
    normalised["stock_sa"] = _coerce_optional_int(row.get("stock_sa"))
    normalised["stock_wa"] = _coerce_optional_int(row.get("stock_wa"))
    return normalised


async def get_product_ids_by_image_url(image_url: str) -> list[int]:
    """Return the ids of products whose ``image_url`` equals ``image_url``."""
    rows = await db.fetch_all(
        "SELECT id FROM shop_products WHERE image_url = %s",
        (image_url,),
    )
    return [int(row["id"]) for row in rows]


async def get_excluded_product_ids(
    company_id: int, product_ids: list[int]
) -> list[int]:
    """Return which of ``product_ids`` are excluded from ``company_id``'s shop."""
    if not product_ids:
        return []
    placeholders = ", ".join(["%s"] * len(product_ids))
    rows = await db.fetch_all(
        "SELECT product_id FROM shop_product_exclusions "
        f"WHERE company_id = %s AND product_id IN ({placeholders})",  # nosec B608 - parameterised placeholders only
        (company_id, *product_ids),
    )
    return [int(row["product_id"]) for row in rows]
