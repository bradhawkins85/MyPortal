"""The report results table on /reporting can be searched, filtered and sorted.

The browser checks need RUN_BROWSER_TESTS=1 and system Chromium.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader
import pytest

from app.features.reporting.handlers import _result_columns

ROOT = Path(__file__).resolve().parents[1]
BASE = """<!doctype html><meta charset="utf-8">
<link rel="stylesheet" href="/static/css/app.css"><body style="overflow:auto">
<header>{% block header_title %}{% endblock %}{% block header_actions %}{% endblock %}</header>
{% block content %}{% endblock %}
<script src="/static/js/local_time.js" defer></script>
{% block scripts %}{% endblock %}</body>"""


def _kinds(*values: object) -> tuple[str, str]:
    column = _result_columns(["Value"], [{"Value": value} for value in values])[0]
    assert (column["key"], column["label"]) == ("Value", "Value")
    return column["sort"], column["filter_type"]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ((3, None, Decimal("2.5"), 1.25), ("number", "number")),
        ((datetime(2026, 12, 1, 10), None, date(2026, 12, 2)), ("date", "date")),
        (("beta", None, "Alpha"), ("string", "text")),
        # Ticket numbers held as text sort as numbers but still match on part.
        (("10", "9", "101"), ("number", "text")),
        # Leading zeros mean an identifier, such as a phone number.
        (("0412", "0398"), ("string", "text")),
        ((True, False), ("string", "text")),
        ((1, "n/a"), ("string", "text")),
        ((None, None), ("string", "text")),
    ],
)
def test_result_columns_follow_the_values(values, expected):
    assert _kinds(*values) == expected


def _render(rows: list[dict]) -> str:
    env = Environment(
        loader=ChoiceLoader([
            DictLoader({"base.html": BASE}),
            FileSystemLoader(ROOT / "app/templates"),
        ]),
        autoescape=True,
    )
    env.globals["static_url"] = lambda path: path
    columns = list(rows[0]) if rows else []
    return env.get_template("reporting/index.html").render(
        available_reports=[{"id": 7, "name": "Tickets"}],
        selected_report={"id": 7, "name": "Tickets", "description": ""},
        result={"columns": columns, "rows": rows, "row_count": len(rows), "truncated": False},
        result_columns=_result_columns(columns, rows),
        generated_at_iso=None,
        max_rows=5000,
        error_message=None,
        can_admin_reporting=True,
    )


def _rows(count: int = 60) -> list[dict]:
    return [
        {
            "Ticket": str(number),
            "Company <name>": "Acme" if number % 2 else "Globex",
            "Hours": None if number == 5 else Decimal(number) / 2,
            "Opened": datetime(2026, 12, 1 + number % 3, 22, number % 60),
        }
        for number in range(1, count + 1)
    ]


def test_results_table_is_wired_for_filtering_sorting_and_paging():
    html = _render(_rows())
    table = re.search(r"<table[^>]*>", html).group()

    assert re.search(r"\bdata-table\b(?!-)", table)
    # Saved filters and columns belong to one report, not to every report.
    assert 'id="reporting-results-7"' in table
    assert 'data-table-id="reporting-results-7"' in table
    assert 'data-table-filter="reporting-results-7"' in html
    assert 'data-table-columns="reporting-results-7"' in html
    assert 'data-pagination="reporting-results-7"' in html
    assert html.count("<th scope") == html.count(' data-sort="') == 4
    assert 'data-column-key="Company &lt;name&gt;"' in html
    assert 'data-value="2026-12-02T22:01:00Z"' in html
    assert "/static/js/tables.js" in html


def test_dates_with_a_timezone_keep_it():
    html = _render([{"At": datetime(2026, 12, 1, tzinfo=timezone.utc)}, {"At": date(2026, 12, 2)}])

    assert 'data-value="2026-12-01T00:00:00+00:00"' in html
    assert 'data-value="2026-12-02"' in html


def test_a_report_without_rows_offers_no_filters():
    html = _render([])

    assert "No rows returned." in html
    assert "data-table-filter" not in html
    assert "data-table-columns" not in html


@pytest.fixture(scope="module")
def browser():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run browser checks")
    api = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or shutil.which("chromium")
    if not executable:
        pytest.skip("Chromium is required")
    with api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, args=["--no-sandbox"])
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    # A timezone ahead of UTC shows up day filters that use the viewer's clock.
    context = browser.new_context(
        viewport={"width": 1280, "height": 900}, timezone_id="Australia/Brisbane"
    )
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    html = _render(_rows())

    def intercept(route):
        path = urlsplit(route.request.url).path
        asset = ROOT / "app" / path.lstrip("/")
        if path == "/reporting":
            route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/static/") and asset.is_file():
            route.fulfill(path=asset)
        else:
            route.fulfill(status=404, body="")

    page.route("**/*", intercept)
    page.goto("http://reporting.test/reporting")
    yield page
    context.close()
    assert not errors


def _column(page, number: int) -> list[str]:
    return page.locator(f"tbody tr:visible td:nth-child({number})").all_inner_texts()


def _filter(page, label: str, operator: str, value: str) -> None:
    page.get_by_role("button", name=f"Filter {label}", exact=True).click()
    page.get_by_label(f"Filter operation for {label}").select_option(operator)
    page.get_by_label(f"Filter value for {label}").fill(value)
    page.locator("[data-table-column-filter-apply]:visible").click()


def test_headings_sort_every_page_of_the_results(page):
    assert len(_column(page, 1)) == 50
    ticket = page.locator("th .table-column-filter__label").nth(0)
    ticket.click()
    assert _column(page, 1)[:3] == ["1", "2", "3"]
    ticket.click()
    assert _column(page, 1)[:3] == ["60", "59", "58"]
    page.locator("th .table-column-filter__label").nth(2).click()
    assert _column(page, 3)[:2] == ["—", "0.5"]


def test_column_filters_and_search_narrow_the_results(page):
    info = page.locator("[data-table-info]")
    assert info.text_content() == "60 rows"
    _filter(page, "Hours", "less_equal", "2")
    assert _column(page, 1) == ["1", "2", "3", "4"]
    _filter(page, "Company <name>", "equals", "acme")
    assert _column(page, 1) == ["1", "3"]
    assert info.text_content() == "Showing 2 of 60 rows"
    page.get_by_role("button", name="Clear all filters").click()
    page.get_by_label("Search results").fill("globex")
    assert set(_column(page, 2)) == {"Globex"}
    assert info.text_content() == "Showing 30 of 60 rows"


def test_day_filter_matches_the_day_on_show(page):
    _filter(page, "Opened", "on", "2026-12-02")
    shown = _column(page, 4)
    assert len(shown) == 20 and all(text.startswith("2026-12-02") for text in shown)
