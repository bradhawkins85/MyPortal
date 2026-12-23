"""Regression checks for display rules shared by every page."""

import re
from pathlib import Path

CSS = Path("app/static/css/app.css").read_text()


def _rules(selector: str) -> list[str]:
    return re.findall(rf"^\s*{re.escape(selector)} \{{([^}}]*)\}}", CSS, re.MULTILINE)


def test_dark_interface_does_not_offer_a_light_colour_scheme() -> None:
    # "light dark" makes light-mode browsers use dark blue default links.
    assert any("color-scheme: dark;" in rule for rule in _rules(":root"))
    assert "color-scheme: light" not in CSS


def test_admin_grid_cards_can_shrink_to_the_screen() -> None:
    # Without this, wide boards stretch the page past a phone screen.
    assert "min-width: 0;" in _rules(".admin-grid > *")[0]


def test_wide_tables_scroll_inside_their_card_at_every_width() -> None:
    rules = _rules(".table-wrapper")
    assert "overflow-x: auto;" in rules[0]
    assert not any("overflow-x: visible" in rule for rule in rules)
