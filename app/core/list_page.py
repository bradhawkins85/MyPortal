"""Paging and sort links for tables whose rows the server filters and sorts."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode

PAGE_SIZES = (25, 50, 100, 200)
DEFAULT_PAGE_SIZE = 50


class ListPage:
    """One page of a list, with choices the page does not offer replaced by defaults.

    ``paging`` and ``sorting`` feed the ``pagination`` and ``sort_header``
    macros in ``templates/macros/tables.html``.
    """

    def __init__(
        self,
        path: str,
        *,
        filters: Mapping[str, str | None],
        sorts: Collection[str],
        sort: str,
        order: str,
        default_sort: str,
        default_order: str = "asc",
        page: int,
        page_size: int,
        total: int,
    ) -> None:
        self.path = path
        self.filters = {key: value for key, value in filters.items() if value}
        self.sorts = sorts
        self.sort = sort if sort in sorts else default_sort
        self.order = order if order in ("asc", "desc") else default_order
        self.page_size = page_size if page_size in PAGE_SIZES else DEFAULT_PAGE_SIZE
        self.total = total
        self.total_pages = max(1, -(-total // self.page_size))
        # Removing rows can leave a link pointing past the last page.
        self.page = min(max(page, 1), self.total_pages)

    @property
    def window(self) -> dict[str, Any]:
        """The arguments a repository needs to load this page."""
        return {
            "limit": self.page_size,
            "offset": (self.page - 1) * self.page_size,
            "sort": self.sort,
            "descending": self.order == "desc",
        }

    @property
    def query(self) -> str:
        """The query string that reopens exactly this page."""
        return urlencode({
            **self.filters, "sort": self.sort, "order": self.order,
            "page": self.page, "page_size": self.page_size,
        })

    @property
    def paging(self) -> dict[str, Any]:
        base = urlencode({**self.filters, "sort": self.sort, "order": self.order})
        return {
            "page": self.page, "page_size": self.page_size, "page_sizes": PAGE_SIZES,
            "total": self.total, "total_pages": self.total_pages,
            # Positions of the first and last rows shown.
            "first": (self.page - 1) * self.page_size + 1,
            "last": min(self.page * self.page_size, self.total),
            "base_url": f"{self.path}?{base}",
        }

    @property
    def sorting(self) -> dict[str, Any]:
        urls = {}
        for key in self.sorts:
            # Choosing the sorted column again reverses it.
            order = "desc" if key == self.sort and self.order == "asc" else "asc"
            urls[key] = self.path + "?" + urlencode(
                {**self.filters, "sort": key, "order": order, "page_size": self.page_size}
            )
        return {"key": self.sort, "order": self.order, "urls": urls}


def submitted_query(value: Any, allowed: Collection[str]) -> str:
    """Rebuild a ``ListPage.query`` a row action sent back, keeping known fields only."""
    return urlencode([pair for pair in parse_qsl(str(value or "")) if pair[0] in allowed])


__all__ = ["DEFAULT_PAGE_SIZE", "PAGE_SIZES", "ListPage", "submitted_query"]
