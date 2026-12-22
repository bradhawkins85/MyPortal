from __future__ import annotations

from datetime import date

import pytest

from app.services import holidays, message_templates, value_templates


@pytest.fixture
def christmas(monkeypatch):
    monkeypatch.setattr(holidays, "today", lambda: date(2026, 12, 25))
    holidays.set_cache([
        {"id": 1, "name": "Christmas 2026", "starts_on": date(2026, 12, 18), "ends_on": date(2027, 1, 11)}
    ])
    yield
    holidays.set_cache([])


@pytest.fixture
def no_holiday(monkeypatch):
    monkeypatch.setattr(holidays, "today", lambda: date(2026, 12, 1))
    holidays.set_cache([
        {"id": 1, "name": "Christmas 2026", "starts_on": date(2026, 12, 18), "ends_on": date(2027, 1, 11)}
    ])
    yield
    holidays.set_cache([])


def test_render_string_holiday_block(christmas):
    out = value_templates.render_string(
        "{{if holiday}}Closed until {{holiday.reopens}}{{else}}Open{{endif}}", {}, include_templates=False
    )
    assert out == "Closed until Tuesday 12 January 2027"


def test_render_string_named_holiday(christmas):
    out = value_templates.render_string(
        'Hi.{{if holiday.name == "christmas 2026"}} Merry Christmas!{{endif}}', {}, include_templates=False
    )
    assert out == "Hi. Merry Christmas!"


def test_render_string_not_holiday(no_holiday):
    out = value_templates.render_string(
        "{{if holiday}}Closed{{else}}Open{{endif}}", {}, include_templates=False
    )
    assert out == "Open"


def test_render_content_blocks_and_tokens(christmas):
    out = message_templates.render_content(
        "Hi {{user.name}}.{{if holiday}} We reopen {{holiday.reopens}}.{{endif}}{{if not holiday}} Call us.{{endif}}",
        {"user": {"name": "Sam & Co"}},
        escape_html=True,
    )
    assert out == "Hi Sam &amp; Co. We reopen Tuesday 12 January 2027."


def test_render_content_condition_uses_context(no_holiday):
    out = message_templates.render_content(
        "{{if user.vip}}VIP{{else}}Standard{{endif}}", {"user": {"vip": "yes"}}
    )
    assert out == "VIP"


def test_render_content_without_holiday_syntax_unchanged(no_holiday):
    text = "Hello {{user.name}}, thanks."
    assert message_templates.render_content(text, {"user": {"name": "Sam"}}) == "Hello Sam, thanks."


def test_render_content_blank_field_takes_else(no_holiday):
    text = "{{if user.first_name}}Hi {{user.first_name}}{{else}}Hi there{{endif}}"
    assert message_templates.render_content(text, {"user": {"first_name": ""}}) == "Hi there"
    assert message_templates.render_content(text, {}) == "Hi there"
    assert message_templates.render_content(text, {"user": {"first_name": "Sam"}}) == "Hi Sam"


@pytest.mark.parametrize("tag", ["{{If Holiday}}", "{{if HOLIDAY}}", "{{if holidays}}"])
def test_capitalised_or_unknown_holiday_check_false_when_open(no_holiday, tag):
    text = tag + "Closed{{else}}Open{{End If}}"
    assert message_templates.render_content(text, {}) == "Open"
    assert value_templates.render_string(text, {}, include_templates=False) == "Open"


def test_capitalised_holiday_check_true_when_closed(christmas):
    text = '{{If Holiday}}Closed{{endif}}{{if Holiday.Name == "christmas 2026"}}!{{endif}}'
    assert message_templates.render_content(text, {}) == "Closed!"


def test_reopens_is_readable(christmas):
    out = message_templates.render_content("Back {{holiday.reopens}}", {})
    assert out == "Back Tuesday 12 January 2027"
