"""Plan content is saved in two formats, and sections work the same in both."""

from __future__ import annotations

from app.services.bc_services import content_by_section, list_sections, update_section

SCHEMA = {"sections": [
    {"section_id": "roles", "title": "Roles", "order": 2, "fields": []},
    {"section_id": "scope", "title": "Scope and purpose", "order": 1, "fields": []},
]}


def test_template_plan_sections_use_the_templates_titles_and_order():
    content = {"scope": {"summary": "All sites"}, "extra_notes": {"text": "Call first"}}

    assert list_sections(content, SCHEMA) == [
        {"key": "scope", "title": "Scope and purpose", "order_index": 1, "content": {"summary": "All sites"}},
        {"key": "roles", "title": "Roles", "order_index": 2, "content": {}},
        {"key": "extra_notes", "title": "Extra Notes", "order_index": 3, "content": {"text": "Call first"}},
    ]


def test_updating_a_template_plan_keeps_its_format():
    content = {"scope": {"summary": "All sites", "owner": "Sam"}}

    updated = update_section(content, "scope", {"summary": "Two sites"}, SCHEMA)

    assert updated["content"] == {"summary": "Two sites", "owner": "Sam"}
    assert content == {"scope": {"summary": "Two sites", "owner": "Sam"}}
    assert update_section(content, "roles", {"lead": "Alex"}, SCHEMA)["title"] == "Roles"
    assert content["roles"] == {"lead": "Alex"}


def test_a_section_list_without_positions_is_listed_in_the_order_it_was_saved():
    content = {"sections": [{"key": "overview", "title": "Overview", "content": {"scope": "All"}}, {"key": "roles"}]}

    assert list_sections(content, SCHEMA) == [
        {"key": "overview", "title": "Overview", "order_index": 1, "content": {"scope": "All"}},
        {"key": "roles", "title": "roles", "order_index": 2, "content": None},
    ]
    assert update_section(content, "roles", {"lead": "Alex"})["content"] == {"lead": "Alex"}
    assert content["sections"][1] == {"key": "roles", "content": {"lead": "Alex"}}
    assert content_by_section(content) == {"overview": {"scope": "All"}, "roles": {"lead": "Alex"}}


def test_an_unknown_section_is_not_added():
    content = {"scope": {}}

    assert update_section(content, "other", {"text": "x"}, SCHEMA) is None
    assert content == {"scope": {}}
