"""Client-side table paging with the real Printers section, tables.js and CSS.

Run with RUN_BROWSER_TESTS=1 and system Chromium.
"""
import os
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
import pytest

ROOT = Path(__file__).resolve().parents[1]
TABLE = "#rmm-printers-table"
PAGER = '[data-pagination="rmm-printers-table"]'


@pytest.fixture(scope="module")
def browser():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run browser checks")
    api = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or shutil.which("chromium")
    if not executable:
        pytest.skip("Chromium is required")
    with api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, args=[
            "--no-sandbox", "--disable-crash-reporter", "--disable-breakpad",
        ])
        yield browser
        browser.close()


def _printer(number: int) -> dict:
    # Every third printer has a long name and a comment, so rows differ in height.
    tall = number % 3 == 0
    return {
        "id": number, "name": f"Printer {number:02d}" + (" on the shared colour print server" if tall else ""),
        "comment": "Next to reception, second floor" if tall else "",
        "status_label": "Ready", "status_variant": "success", "job_count": 0, "type_label": "Network",
        "driver_name": "Generic PCL6", "port_name": f"IP_10.0.0.{number}", "is_installed": True,
        "presence_label": "Installed", "first_seen_at": "2026-10-01T00:00:00Z",
        "last_seen_at": "2026-10-15T00:00:00Z", "can_rename": True, "can_remove": True,
    }


@pytest.fixture
def mount(browser):
    contexts = []
    errors = []

    def create(count=40, height=900, hidden=False, late_rows=False):
        env = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
        printers = [_printer(number) for number in range(1, count + 1)]
        section = env.get_template("rmm/_asset_printers.html").render(
            asset={"id": 10},
            rmm={"printers": {
                "scan": {"scanned_at": "2026-10-15T00:00:00Z", "errors": []}, "printers": printers,
                "counts": {"total": count}, "can_run": True, "print_history": "on",
                "status_options": ["Ready"], "type_options": ["Network"],
            }},
        )
        if late_rows:
            head, rest = section.split("<tbody>", 1)
            rows, tail = rest.split("</tbody>", 1)
            section = f'{head}<tbody></tbody>{tail}<template id="late-rows">{rows}</template>'
        style = ' style="display: none"' if hidden else ""
        html = (
            '<!doctype html><meta charset="utf-8">'
            '<link rel="stylesheet" href="/static/css/app.css"><link rel="stylesheet" href="/static/css/rmm.css">'
            # As on the asset page, there is content above and below the section,
            # so the table has usually been scrolled by the time a page is turned.
            '<body style="overflow: auto"><div style="height: 600px"></div>'
            f'<main id="host"{style}>{section}</main><div style="height: 1200px"></div>'
            '<script src="/static/js/local_time.js"></script><script src="/static/js/tables.js"></script></body>'
        )
        context = browser.new_context(viewport={"width": 1280, "height": height})
        contexts.append(context)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))

        def intercept(route):
            path = urlsplit(route.request.url).path
            asset = ROOT / "app" / path.lstrip("/")
            if path == "/fixture":
                route.fulfill(content_type="text/html", body=html)
            elif path.startswith("/static/") and asset.is_file():
                route.fulfill(path=asset)
            else:
                route.fulfill(status=404, body="")

        page.route("**/*", intercept)
        page.goto("http://tables.test/fixture")
        _settle(page)
        return page

    yield create
    for context in contexts:
        context.close()
    assert not errors


def _settle(page) -> None:
    """Let the resize observer and its animation frame run."""
    page.wait_for_timeout(250)


def _shown(page) -> tuple[int, int, int]:
    text = page.locator(f"{PAGER} [data-page-info]").text_content()
    match = re.fullmatch(r"Showing (\d+)–(\d+) of (\d+)", text)
    assert match, text
    first, last, total = (int(value) for value in match.groups())
    names = page.locator(f"{TABLE} tbody tr:visible td:first-child").all_inner_texts()
    assert [int(re.search(r"\d+", name).group()) for name in names] == list(range(first, last + 1))
    return first, last, total


@pytest.mark.parametrize("height", [600, 768, 900, 1200])
def test_every_page_can_be_reached_and_left(mount, height):
    page = mount(height=height)
    first, last, total = _shown(page)
    assert (first, total) == (1, 40) and last < total
    starts = [first]

    while last < total:
        page.locator(TABLE).scroll_into_view_if_needed()
        page.locator(f"{PAGER} [data-page-next]").click()
        _settle(page)
        first, new_last, _ = _shown(page)
        assert first == last + 1
        starts.append(first)
        last = new_last

    while len(starts) > 1:
        starts.pop()
        page.locator(f"{PAGER} [data-page-prev]").click()
        _settle(page)
        assert _shown(page)[0] == starts[-1]


def test_resizing_the_window_keeps_the_reader_on_their_page(mount):
    page = mount(height=1200)
    for _ in range(2):
        page.locator(f"{PAGER} [data-page-next]").click()
        _settle(page)
    first, last, _ = _shown(page)
    assert first > 1
    page.set_viewport_size({"width": 1280, "height": 700})
    _settle(page)
    new_first, new_last, _ = _shown(page)
    assert new_last - new_first != last - first
    assert new_first <= first <= new_last


def test_page_size_is_worked_out_when_a_hidden_section_is_opened(mount):
    page = mount(height=1200, hidden=True)
    visible = mount(height=1200)
    page.locator("#host").evaluate("(host) => { host.style.display = ''; }")
    _settle(page)
    assert _shown(page) == _shown(visible)


def test_page_size_is_worked_out_when_rows_arrive_after_loading(mount):
    page = mount(height=1200, late_rows=True)
    visible = mount(height=1200)
    page.evaluate("""() => {
      const table = document.querySelector('#rmm-printers-table');
      table.tBodies[0].append(document.querySelector('#late-rows').content);
      table.dispatchEvent(new CustomEvent('table:rows-updated'));
    }""")
    _settle(page)
    assert _shown(page) == _shown(visible)
