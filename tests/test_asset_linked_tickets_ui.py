"""Linked tickets on the asset edit page render as readable themed rows.

The list used to be bare ``<a>`` links in the browser's default blue/purple,
which was hard to read on the dark theme. These tests lock in the themed
``.ce-ticket-list`` rows with a status pill and localised timestamp.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from jinja2 import Environment

ROOT = Path(__file__).resolve().parent.parent
DETAIL_TEMPLATE = ROOT / "app" / "templates" / "assets" / "detail.html"
APP_CSS = ROOT / "app" / "static" / "css" / "app.css"


def _render_tickets_section(**context) -> str:
    template = DETAIL_TEMPLATE.read_text()
    start = template.index('{% if not customer_safe %}<section class="card card--panel ce-section" id="asset-tickets"')
    end = template.index("</section>{% endif %}", start) + len("</section>{% endif %}")
    return Environment(autoescape=True).from_string(template[start:end]).render(**context)


def test_linked_tickets_render_as_themed_rows():
    html = _render_tickets_section(
        customer_safe=False,
        tickets=[
            {"id": 42, "subject": "Printer <offline>", "status": "in_progress", "updated_at": datetime(2026, 11, 30, 4, 5)},
            {"id": 7, "subject": None, "status": "closed", "updated_at": None},
        ],
    )
    assert 'class="ce-ticket-list"' in html
    assert '<a class="ce-ticket-list__link" href="/admin/tickets/42">' in html
    assert "Printer &lt;offline&gt;" in html
    assert '<span class="status status--info">In progress</span>' in html
    assert '<span class="status status--neutral">Closed</span>' in html
    assert '<time data-utc="2026-11-30T04:05:00">' in html
    assert "Untitled ticket" in html


def test_linked_tickets_empty_state():
    html = _render_tickets_section(customer_safe=False, tickets=[])
    assert "ce-ticket-list__item" not in html
    assert "No tickets link to this asset yet." in html


def test_linked_ticket_links_use_theme_text_colours():
    css = APP_CSS.read_text()
    start = css.index(".ce-ticket-list__link {")
    rule = css[start:css.index("}", start)]
    assert "color: var(--hf-copy);" in rule
    assert "text-decoration: none;" in rule
