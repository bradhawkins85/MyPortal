"""The Assets list is searched, filtered, sorted and paged by the values it shows."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from jinja2 import Environment, FileSystemLoader

from app.features.assets import list_view
from app.features.assets import routes as assets_routes
from tests.test_asset_column_visibility import _request, _wire_assets_page, anyio_backend, no_rmm_inventory  # noqa: F401

TEMPLATES = Path(__file__).resolve().parents[1] / "app/templates"
COLUMNS = [
    {"key": "name", "label": "Name", "sort": "string"},
    {"key": "tags", "label": "Tags", "sort": "string"},
    {"key": "ram_gb", "label": "RAM (GB)", "sort": "number"},
    {"key": "last_sync", "label": "Last sync", "sort": "date"},
    {"key": "rmm_agent", "label": "RMM agent", "sort": "number"},
    {"key": "warranty_end_date", "label": "Warranty end", "sort": "date"},
]


def _names(assets):
    return [asset["name"] for asset in assets]


def test_search_needs_every_word_but_not_in_one_column():
    assets = [
        {"id": 1, "name": "Front desk", "tags": [{"name": "Reception"}]},
        {"id": 2, "name": "Front door", "tags": []},
        {"id": 3, "name": "Till", "rmm_agent": "offline", "serial_number": "front"},
    ]
    assert _names(list_view.search(assets, COLUMNS, "FRONT recep")) == ["Front desk"]
    assert _names(list_view.search(assets, COLUMNS, "not connected")) == ["Till"]
    # The serial number column is not offered to this viewer, so it is not searched.
    assert _names(list_view.search(assets, COLUMNS, "front")) == ["Front desk", "Front door"]


@pytest.mark.parametrize(("key", "ascending"), [
    ("ram_gb", ["gamma", "alpha 2", "Beta", "blank"]),
    ("last_sync", ["Beta", "gamma", "alpha 2", "blank"]),
    ("warranty_end_date", ["alpha 2", "Beta", "gamma", "blank"]),
    ("tags", ["gamma", "Beta", "alpha 2", "blank"]),
])
def test_sorting_follows_the_shown_value_and_leaves_blanks_last(key, ascending):
    assets = [
        {"id": 1, "name": "blank", "ram_gb_sort": "", "last_sync_sort": ""},
        {"id": 2, "name": "gamma", "ram_gb_sort": "8", "last_sync_sort": "2026-02-01T00:00:00+00:00",
         "warranty_end_sort": "2027-01-01", "tags": [{"name": "a"}]},
        {"id": 3, "name": "Beta", "ram_gb_sort": "128", "last_sync_sort": "2026-01-01T00:00:00+00:00",
         "warranty_end_sort": "2026-06-01", "tags": [{"name": "B"}]},
        {"id": 4, "name": "alpha 2", "ram_gb_sort": "16", "last_sync_sort": "2026-03-01T00:00:00+00:00",
         "warranty_end_sort": "2026-01-01", "tags": [{"name": "c"}]},
    ]
    column = next(item for item in COLUMNS if item["key"] == key)
    assert _names(list_view.sort(assets, column, descending=False)) == ascending
    assert _names(list_view.sort(assets, column, descending=True)) == ascending[:-1][::-1] + ["blank"]


def test_names_sort_without_regard_to_case():
    assets = [{"id": n, "name": name} for n, name in enumerate(["b", "C", "A"])]
    assert _names(list_view.sort(assets, COLUMNS[0], descending=False)) == ["A", "b", "C"]
    assert _names(list_view.sort(assets, COLUMNS[0], descending=True)) == ["C", "b", "A"]


def _company(monkeypatch, count=120, **options):
    captured, _ = _wire_assets_page(monkeypatch, technician=options.get("technician", True), hidden=options.get("hidden", set()))
    rows = [
        {"id": n, "company_id": 11, "name": f"PC-{n:03}", "serial_number": f"SN{1000 - n}", "type": "Laptop" if n % 2 else "Server",
         "status": "Retired" if n > 100 else "Active", "provenance": "manual"}
        for n in range(1, count + 1)
    ]
    monkeypatch.setattr(assets_routes.asset_repo, "list_company_assets", AsyncMock(return_value=rows))
    return captured


@pytest.mark.anyio
async def test_only_the_requested_page_is_shown_with_totals_for_everything(monkeypatch):
    extra = _company(monkeypatch)
    await assets_routes.assets_page(_request(), page=2, page_size=50)
    assert [asset["id"] for asset in extra["assets"]] == list(range(51, 101))
    assert extra["stats"]["total"] == 120
    assert (extra["asset_paging"]["first"], extra["asset_paging"]["last"], extra["asset_paging"]["total"]) == (51, 100, 120)


@pytest.mark.anyio
async def test_filters_and_sorting_cover_every_page(monkeypatch):
    extra = _company(monkeypatch)
    await assets_routes.assets_page(_request(), asset_status="Retired", asset_type="Laptop", sort="serial_number", order="asc")
    assert [asset["id"] for asset in extra["assets"]] == list(range(119, 100, -2))
    assert extra["stats"]["total"] == 120
    assert extra["asset_filter_options"]["status"] == ["Active", "Retired"]
    assert "asset_status=Retired" in extra["asset_paging"]["base_url"]


@pytest.mark.anyio
async def test_a_search_with_no_results_keeps_the_list_and_its_controls(monkeypatch):
    extra = _company(monkeypatch)
    await assets_routes.assets_page(_request(), q="nothing like this")
    assert extra["assets"] == [] and extra["has_assets"] is True and extra["can_bulk_actions"] is True


@pytest.mark.anyio
async def test_hidden_columns_cannot_be_searched_filtered_or_sorted(monkeypatch):
    extra = _company(monkeypatch, technician=False, hidden={"serial_number", "status"})
    await assets_routes.assets_page(_request(), q="SN999")
    assert extra["assets"] == []
    await assets_routes.assets_page(_request(), sort="serial_number", asset_status="Retired")
    assert extra["assets"][0]["id"] == 1 and extra["asset_paging"]["total"] == 120
    assert extra["asset_sort"]["key"] == "name" and "serial_number" not in extra["asset_sort"]["urls"]
    assert extra["asset_filter_options"]["status"] == []


@pytest.mark.anyio
async def test_page_links_and_select_all_cover_the_page_shown(monkeypatch):
    extra = _company(monkeypatch)
    await assets_routes.assets_page(_request(), q="pc")
    source = (TEMPLATES / "assets/index.html").read_text()
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True)
    env.globals["static_url"] = lambda path: path
    macros = "".join(line for line in source.splitlines(True) if line.startswith(("{% from", "{% import")))
    body = source.split("{% block content %}", 1)[1].split("{% endblock %}", 1)[0]
    html = env.from_string(macros + body).render(**extra, csrf_token="t")
    assert "Showing 1–50 of 120 assets matching “pc”" in html
    assert len(re.findall(r"data-asset-select ", html)) == 50
    assert "data-table-server-side" in html and "data-sort=" not in html
    assert 'href="/assets?q=pc&amp;sort=name&amp;order=asc&amp;page=2&page_size=50"' in html
    assert 'aria-sort="ascending"' in html
