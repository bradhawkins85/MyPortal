"""The automation editor's filter builder never drops a condition it can't show."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "app" / "static" / "js" / "automation_filters.js"

A = {"match": {"ticket.status": "open"}}
B = {"contains": {"ticket.subject": "VPN"}}


def _opened(filters: object) -> dict | None:
    """The builder's rows for saved filters, and what saving them again writes."""

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    program = (
        "const vm=require('vm'),fs=require('fs');const w={};"
        f"vm.runInNewContext(fs.readFileSync({json.dumps(str(SCRIPT))},'utf8'),{{window:w}});"
        "const f=w.MyPortalAutomationFilters;const s=f.toBuilder(JSON.parse(process.argv[1]));"
        "console.log(JSON.stringify(s&&{match:s.match,rows:s.rows.length,saved:f.fromBuilder(s)}))"
    )
    result = subprocess.run([node, "-e", program, json.dumps(filters)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(("filters", "match", "rows"), [
    (A, "all", 1),
    ({"all": [A, B]}, "all", 2),
    ({"any": [A, B]}, "any", 2),
    ({"any": [A, {"not": B}]}, "any", 2),
    ({"all": [A, {"any": [B]}]}, "all", 2),
    ({"all": [{"match": {"ticket.has_attachments": True}}, {"greater_than": {"ticket.age_days": 3}}, {"match": {"ticket.category": None}}]}, "all", 3),
])
def test_the_builder_shows_and_saves_the_same_conditions(filters, match, rows):
    opened = _opened(filters)
    assert opened == {"match": match, "rows": rows, "saved": filters if rows > 1 else A}


@pytest.mark.parametrize(("filters", "saved"), [
    ({"any": [A]}, A),
    ({"equals": {"ticket.status": "open"}}, A),
    ({"gte": {"ticket.age_days": 3}}, {"greater_than_or_equal": {"ticket.age_days": 3}}),
    ({"in": {"ticket.status": ["Resolved", "Closed"]}}, {"in": {"ticket.status": "Resolved, Closed"}}),
])
def test_other_ways_of_writing_the_same_condition_still_open(filters, saved):
    assert _opened(filters)["saved"] == saved


@pytest.mark.parametrize("filters", [
    {"all": [A, {"any": [A, B]}]},
    {"any": [{"all": [A, B]}, B]},
    {"not": {"any": [A, B]}},
    {"match": {"ticket.status": "open", "ticket.priority": "high"}},
    {"match": {"ticket.status": ["open", "new"]}},
    {"in": {"ticket.category": ["Email, calendar", "Printing"]}},
    {"in": {"ticket.company_id": [1, 2]}},
    {"any": [A], "all": [B]},
    {"all": [A, {"ticket": {"status": "open"}}]},
    {"status": "open"},
    {},
    [],
])
def test_conditions_the_builder_cannot_show_are_left_as_json(filters):
    assert _opened(filters) is None


def test_the_pages_with_a_builder_load_its_script_first():
    for name in ("automations_create_event.html", "automations_create_scheduled.html"):
        page = (ROOT / "app/templates/admin" / name).read_text(encoding="utf-8")
        assert page.index("js/automation_filters.js") < page.index("js/automation.js")


def test_the_editor_keeps_every_condition_in_the_browser(tmp_path):
    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require('playwright')"], capture_output=True).returncode:
        pytest.skip("playwright is not available to node")
    macros = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True).get_template(
        "admin/_automation_form_macros.html"
    ).module
    nested = {"all": [A, {"any": [A, B]}]}
    saved = {"any": json.dumps({"any": [A, B]}), "nested": json.dumps(nested), "empty": ""}
    pages = {
        name: str(macros.filters_field({"triggerFiltersRaw": raw}, "Only for tickets where", "Help", "{}"))
        for name, raw in saved.items()
    }
    result = subprocess.run(
        [node, str(ROOT / "tests/js/automation_filter_builder_harness.js")],
        input=json.dumps({"pages": pages, "screenshots": os.environ.get("FILTER_SCREENSHOTS")}),
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)

    assert (seen["any"]["match"], seen["any"]["rows"]) == ("any", 2)
    assert json.loads(seen["any"]["saved"]) == {"any": [A, B]}
    assert json.loads(seen["switched"]["saved"]) == {"all": [A, B]}
    assert seen["asJson"]["json"] and not (seen["asJson"]["list"] or seen["asJson"]["add"] or seen["asJson"]["match"])
    assert (seen["fromJson"]["match"], seen["fromJson"]["rows"], seen["fromJson"]["json"]) == ("any", 3, False)

    assert seen["nested"]["json"] and seen["nested"]["note"] and not seen["nested"]["add"]
    assert seen["refused"]["error"] and seen["refused"]["json"]
    assert json.loads(seen["nested"]["saved"]) == json.loads(seen["nestedSaved"]["saved"]) == nested

    assert seen["empty"]["saved"] == "" and seen["empty"]["match"] is None and seen["empty"]["add"]
    assert seen["added"]["rows"] == 1
