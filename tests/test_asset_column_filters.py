"""Every Assets column heading filters all assets, by the values the list shows."""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader

from app.features.assets import column_filters, list_view
from app.features.assets import routes as assets_routes
from app.services import rmm_findings, rmm_scripts
from tests.test_asset_column_visibility import _request, anyio_backend, no_rmm_inventory  # noqa: F401
from tests.test_asset_list_paging import _company

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "app/templates"
COLUMNS = [
    {"key": "name", "label": "Name", "sort": "string"},
    {"key": "status", "label": "Status", "sort": "string"},
    {"key": "tags", "label": "Tags", "sort": "string"},
    {"key": "rmm_agent", "label": "RMM agent", "sort": "number"},
    {"key": "windows_activation", "label": "Windows activation", "sort": "number"},
    {"key": "ram_gb", "label": "RAM (GB)", "sort": "number"},
    {"key": "last_sync", "label": "Last sync", "sort": "date"},
    {"key": "warranty_end_date", "label": "Warranty end", "sort": "date"},
    {"key": "tray_agent_synced", "label": "TrayAgentID synced", "sort": "number", "field_type": "checkbox"},
    {"key": "cf_3", "label": "Encrypted", "sort": "number", "field_type": "checkbox"},
]
ASSETS = [
    {"id": 1, "name": "Alpha", "status": "Active", "tags": [{"name": "VIP"}, {"name": "Till"}], "rmm_agent": "connected",
     "windows_activation": {"label": "Windows activated"}, "ram_gb": "16", "ram_gb_sort": "16",
     "last_sync_sort": "2026-12-01T20:00:00+00:00", "warranty_end_sort": "2027-01-01",
     "tray_agent_synced": True, "cf_3": True},
    {"id": 2, "name": "Beta", "status": "active", "tags": [], "rmm_agent": "stale", "ram_gb": "8", "ram_gb_sort": "8",
     "last_sync_sort": "2026-12-02T20:00:00+00:00", "warranty_end_sort": "", "tray_agent_synced": False, "cf_3": False},
    {"id": 3, "name": "Gamma", "status": "Retired", "tags": [{"name": "Till"}], "rmm_agent": "offline",
     "windows_activation": {"label": "Windows not activated"}, "ram_gb_sort": "",
     "tray_agent_synced": False, "cf_3": None},
    {"id": 4, "name": "Delta", "status": None, "rmm_agent": "missing", "tray_agent_synced": True, "cf_3": None},
]


def _matching(submitted) -> list[int]:
    filters = column_filters.parse(json.dumps(submitted), COLUMNS)
    assert filters, "the filter was not understood"
    return [asset["id"] for asset in column_filters.apply(ASSETS, COLUMNS, filters)]


def test_columns_with_set_values_offer_them_by_name():
    described = column_filters.describe(ASSETS, COLUMNS)
    assert described["rmm_agent"] == {"type": "multi", "values": ["Online", "Stale", "Offline", "Not installed"]}
    assert described["cf_3"] == {"type": "multi", "values": ["Yes", "No", "Not set"]}
    assert described["tray_agent_synced"]["values"] == ["Yes", "No"]
    assert described["windows_activation"]["values"] == ["Windows activated", "Windows not activated"]
    assert described["tags"]["values"] == ["Till", "VIP"]
    assert [value.casefold() for value in described["status"]["values"]] == ["active", "retired"]
    assert [described[key]["type"] for key in ("name", "ram_gb", "last_sync", "warranty_end_date")] == [
        "text", "number", "date", "date"]


@pytest.mark.parametrize(("submitted", "ids"), [
    ({"rmm_agent": {"operator": "any_of", "values": ["Online", "Stale"]}}, [1, 2]),
    ({"rmm_agent": {"operator": "any_of", "values": ["Not installed"]}}, [4]),
    ({"cf_3": {"operator": "any_of", "values": ["Yes"]}}, [1]),
    ({"cf_3": {"operator": "any_of", "values": ["No"]}}, [2]),
    ({"cf_3": {"operator": "any_of", "values": ["Not set"]}}, [3, 4]),
    ({"cf_3": {"operator": "has_value"}}, [1, 2]),
    ({"tray_agent_synced": {"operator": "any_of", "values": ["No"]}}, [2, 3]),
    ({"status": {"operator": "any_of", "values": ["Active"]}}, [1, 2]),
    ({"status": {"operator": "no_value"}}, [4]),
    ({"tags": {"operator": "any_of", "values": ["Till"]}}, [1, 3]),
    ({"windows_activation": {"operator": "any_of", "values": ["Windows not activated"]}}, [3]),
    ({"name": {"operator": "contains", "value": "LPH"}}, [1]),
    ({"name": {"operator": "not_contains", "value": "a"}}, []),
    ({"ram_gb": {"operator": "greater_equal", "value": "16"}}, [1]),
    ({"ram_gb": {"operator": "not_equals", "value": "16"}}, [2]),
    ({"ram_gb": {"operator": "no_value"}}, [3, 4]),
    ({"warranty_end_date": {"operator": "after", "value": "2026-12-31"}}, [1]),
    ({"last_sync": {"operator": "on", "value": "2026-12-02"}}, [2]),
    # 20:00 UTC on the 1st is already the 2nd in Brisbane, which is what the viewer sees.
    ({"last_sync": {"operator": "on", "value": "2026-12-02", "tz": "Australia/Brisbane"}}, [1]),
    ({"rmm_agent": {"operator": "any_of", "values": ["Online", "Offline"]},
      "tags": {"operator": "any_of", "values": ["Till"]}, "name": {"operator": "starts_with", "value": "g"}}, [3]),
])
def test_filters_match_what_the_list_shows(submitted, ids):
    assert _matching(submitted) == ids


@pytest.mark.parametrize("raw", [
    "", "nonsense", "[]", "3", "[" * 100_000, '{"secret": {"operator": "has_value"}}',
    '{"name": "x"}', '{"name": {"operator": ["contains"], "value": "x"}}', '{"name": {"operator": "greater", "value": "1"}}',
    '{"name": {"operator": "contains", "value": " "}}', '{"ram_gb": {"operator": "equals", "value": "nan"}}',
    '{"ram_gb": {"operator": "equals", "value": "lots"}}', '{"last_sync": {"operator": "on", "value": "soon"}}',
    '{"rmm_agent": {"operator": "any_of", "values": []}}', '{"rmm_agent": {"operator": "any_of", "values": [1]}}',
])
def test_filters_that_make_no_sense_are_ignored(raw):
    assert column_filters.parse(raw, COLUMNS) == {}


def test_an_unknown_time_zone_falls_back_to_utc():
    raw = {"last_sync": {"operator": "on", "value": "2026-12-02", "tz": "../../etc/passwd"}}
    assert "tz" not in column_filters.parse(json.dumps(raw), COLUMNS)["last_sync"]
    assert _matching(raw) == [2]


def test_an_agent_silent_for_over_two_weeks_is_stale():
    now = datetime(2026, 12, 23)
    after = timedelta(days=rmm_findings.STALE_AGENT_DAYS)

    def state(**ago):
        return rmm_scripts.agent_list_state({"last_seen_utc": now - timedelta(**ago)}, stale_after=after, now=now)

    assert [state(seconds=5), state(days=13), state(days=15)] == ["connected", "offline", "stale"]
    assert rmm_scripts.agent_list_state({"last_seen_utc": None}, stale_after=after, now=now) == "offline"
    assert rmm_scripts.agent_list_state(None, stale_after=after, now=now) == "missing"
    assert f"over {rmm_findings.STALE_AGENT_DAYS} days" in list_view.RMM_AGENT_LABELS["stale"]


@pytest.mark.anyio
async def test_filters_cover_every_page_and_stay_in_the_links(monkeypatch):
    extra = _company(monkeypatch)
    filters = json.dumps({"status": {"operator": "any_of", "values": ["Active"]},
                          "name": {"operator": "ends_with", "value": "0"}})
    await assets_routes.assets_page(_request(), filters=filters)
    assert [asset["id"] for asset in extra["assets"]] == list(range(10, 101, 10))
    assert extra["asset_column_filters"]["status"]["values"] == ["Active", "Retired"]
    for url in (extra["asset_paging"]["base_url"], extra["asset_sort"]["urls"]["type"]):
        assert set(json.loads(parse_qs(urlsplit(url).query)["filters"][0])) == {"status", "name"}


@pytest.mark.anyio
async def test_hidden_columns_cannot_be_filtered(monkeypatch):
    extra = _company(monkeypatch, technician=False, hidden={"serial_number"})
    await assets_routes.assets_page(
        _request(), filters='{"serial_number": {"operator": "equals", "value": "SN999"}}')
    assert extra["asset_paging"]["total"] == 120 and "filters" not in extra["asset_filters"]
    assert "serial_number" not in extra["asset_column_filters"]


def _page(extra) -> str:
    source = (TEMPLATES / "assets/index.html").read_text()
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True)
    env.globals["static_url"] = lambda path: path
    macros = "".join(line for line in source.splitlines(True) if line.startswith(("{% from", "{% import")))
    blocks = [source.split("{% block " + name + " %}", 1)[1].split("{% endblock %}", 1)[0]
              for name in ("header_title", "content")]
    return env.from_string(macros + "".join(blocks)).render(**extra, csrf_token="t")


@pytest.mark.anyio
async def test_headings_carry_their_filter_and_its_choices(monkeypatch):
    extra = _company(monkeypatch)
    await assets_routes.assets_page(_request(), filters='{"status": {"operator": "no_value"}}')
    html = _page(extra)
    status = re.search(r'<th[^>]*data-column="status"[^>]*>', html).group()
    assert 'data-filter-options="multiple"' in status
    assert """data-filter-values='["Active", "Retired"]'""" in status
    assert re.search(r'data-filter-type="date"', re.search(r'<th[^>]*data-column="last_sync"[^>]*>', html).group())
    assert 'data-table-server-filters="asset-column-filters"' in html
    assert re.search(r'id="asset-column-filters" name="filters" value="\{&#34;status', html)


@pytest.fixture(scope="module")
def browser():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run browser checks")
    api = pytest.importorskip("playwright.sync_api")
    executable = shutil.which("chromium")
    if not executable:
        pytest.skip("Chromium is required")
    with api.sync_playwright() as playwright:
        instance = playwright.chromium.launch(executable_path=executable, args=["--no-sandbox"])
        yield instance
        instance.close()


def _listing(raw: str) -> str:
    """The page as the route would render it for the sample assets."""
    from app.core.list_page import ListPage

    filters = column_filters.parse(raw, COLUMNS)
    shown = column_filters.apply(ASSETS, COLUMNS, filters)
    listing = ListPage("/assets", filters={"filters": column_filters.serialise(filters)},
                       sorts=[column["key"] for column in COLUMNS], sort="name", order="asc", default_sort="name",
                       page=1, page_size=50, total=len(shown))
    return _page({
        "assets": shown, "columns": COLUMNS, "has_assets": True, "stats": {}, "asset_paging": listing.paging,
        "asset_sort": listing.sorting, "asset_filters": listing.filters, "asset_filter_options": {},
        "asset_column_filters": column_filters.describe(ASSETS, COLUMNS), "can_bulk_actions": True,
    }) + '<script src="/static/js/tables.js"></script>'


def test_picking_agent_states_in_the_heading_filters_the_list(browser):
    page = browser.new_page(viewport={"width": 1600, "height": 900})
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def respond(route):
        url = urlsplit(route.request.url)
        if url.path.startswith("/static/"):
            file = ROOT / "app" / url.path.lstrip("/")
            return route.fulfill(path=str(file)) if file.exists() else route.fulfill(status=404)
        return route.fulfill(
            content_type="text/html",
            body='<link rel="stylesheet" href="/static/css/app.css">' + _listing(parse_qs(url.query).get("filters", [""])[0]),
        )

    page.route("**/*", respond)
    page.goto("http://portal.test/assets")
    names = page.locator("tbody tr td[data-column=name]")
    assert names.count() == 4
    # The heading still sorts, and the menu offers names instead of numbers.
    assert page.locator("th[data-column=rmm_agent] a.table-sort-link").count() == 1
    page.get_by_role("button", name="Filter RMM agent").click()
    panel = page.locator("body > .table-column-filter__panel")
    options = panel.locator(".table-column-filter__option")
    assert options.all_inner_texts() == ["Online", "Stale", "Offline", "Not installed"]
    panel.get_by_label("Stale", exact=True).check()
    panel.get_by_label("Offline", exact=True).check()
    panel.get_by_role("button", name="Apply").click()
    page.wait_for_url("**filters=%7B*")
    assert [name.strip() for name in names.all_inner_texts()] == ["Beta", "Gamma"]
    chip = page.locator(".table-active-filters__text")
    assert chip.inner_text() == "RMM agent is any of Stale, Offline"

    # A second column narrows the first, and the menu remembers what was chosen.
    page.get_by_role("button", name="Filter Encrypted").click()
    panel.get_by_label("No", exact=True).check()
    panel.get_by_role("button", name="Apply").click()
    page.locator(".table-active-filters__chip").nth(1).wait_for()
    assert [name.strip() for name in names.all_inner_texts()] == ["Beta"]
    page.get_by_role("button", name="Filter RMM agent").click()
    assert panel.get_by_label("Stale", exact=True).is_checked()

    page.get_by_role("button", name="Clear all filters").click()
    page.wait_for_url(lambda url: "filters=&" in url or url.endswith("filters=") or "filters=%7B" not in url)
    page.locator("tbody tr").nth(3).wait_for()
    assert names.count() == 4
    assert errors == []
    page.close()
