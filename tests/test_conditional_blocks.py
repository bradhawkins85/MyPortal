from __future__ import annotations

from app.services import conditional_expressions as ce

ON = {"holiday": "true"}
OFF = {"holiday": ""}


def test_block_if_else():
    text = "A{{if holiday}}closed{{else}}open{{endif}}B"
    assert ce.process_blocks(text, ON) == "AclosedB"
    assert ce.process_blocks(text, OFF) == "AopenB"


def test_block_without_else_hides_when_false():
    assert ce.process_blocks("Hi{{ if holiday }} - closed{{ endif }}", OFF) == "Hi"


def test_block_not():
    text = "{{if not holiday}}Call us on 1300{{endif}}"
    assert ce.process_blocks(text, ON) == ""
    assert ce.process_blocks(text, OFF) == "Call us on 1300"


def test_keywords_case_insensitive_and_end_if_variants():
    assert ce.process_blocks("{{IF holiday}}x{{ELSE}}y{{End If}}", ON) == "x"
    assert ce.process_blocks("{{if holiday}}x{{/if}}", ON) == "x"


def test_nested_blocks():
    text = "{{if holiday}}C{{if holiday.name == 'Christmas 2026'}}+X{{else}}+O{{endif}}{{else}}N{{endif}}"
    tokens = {"holiday": "true", "holiday.name": "Christmas 2026", "__holiday_names__": ["Christmas 2026"]}
    assert ce.process_blocks(text, tokens) == "C+X"
    assert ce.process_blocks(text, OFF) == "N"


def test_unclosed_block_left_verbatim():
    text = "Hello {{if holiday}} closed"
    assert ce.process_blocks(text, ON) == text


def test_stray_else_and_endif_left_verbatim():
    text = "a {{else}} b {{endif}} c"
    assert ce.process_blocks(text, ON) == text


def test_inline_conditional_untouched_by_blocks():
    text = '{{if x > 0 then "a" else "b"}}'
    assert ce.process_blocks(text, {"x": 1}) == text
    assert ce.process_conditionals(text, {"x": 1}) == "a"


def test_holiday_name_case_insensitive_any():
    tokens = {"holiday": "true", "holiday.name": "Christmas 2026", "__holiday_names__": ["Christmas 2026", "Staff Day"]}
    assert ce.process_blocks('{{if holiday.name == "staff day"}}yes{{endif}}', tokens) == "yes"
    assert ce.process_blocks('{{if holiday.name != "staff day"}}yes{{else}}no{{endif}}', tokens) == "no"
    assert ce.process_conditionals('{{if holiday.name == "STAFF DAY" then "yes"}}', tokens) == "yes"


def test_multiline_html_branch_preserved():
    branch = '\n<p class="x">Closed "now" — {{holiday.reopens}}</p>\n'
    text = "{{if holiday}}" + branch + "{{else}}<p>Open</p>{{endif}}"
    assert ce.process_blocks(text, ON) == branch


def test_text_without_blocks_unchanged():
    text = "Hello {{user.name}}, {{ if }} nothing {{endif without}}"
    assert ce.process_blocks(text, ON) == text
