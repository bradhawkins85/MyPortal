"""Features that worked against mocked rows but failed on a real MariaDB server.

Needs a server like ``tests/test_cross_company_access.py`` does, and is skipped
without one. ``tests/cross_company/pages.py`` sends the requests.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tests.cross_company.server import HOST, new_database

pytestmark = [
    pytest.mark.skipif(not HOST, reason="needs a MariaDB server, see CROSS_COMPANY_DB_HOST"),
    pytest.mark.timeout(300),
]


@pytest.fixture(scope="module")
def answers(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    folder = tmp_path_factory.mktemp("pages")
    with new_database(folder) as run:
        run("-m", "tests.cross_company.pages", str(folder / "report.json"))
    return json.loads((folder / "report.json").read_text())


def test_nothing_fails(answers: dict[str, Any]) -> None:
    refused = {"bc_notify_other_company": 400, "search_delete_again": 404}
    wrong = {
        name: f"{answer['status']} {answer['crash'] or str(answer['body'])[:200]}"
        for name, answer in answers.items()
        if (answer["status"] != refused[name] if name in refused else answer["status"] >= 400)
    }

    assert wrong == {}


def test_continuity_plan_details_come_back_as_they_were_saved(answers: dict[str, Any]) -> None:
    body = {name: answer["body"] for name, answer in answers.items()}

    assert body["bc_template"]["schema_json"]["sections"][0]["section_id"] == "scope"
    assert body["bc_plan"]["template"]["schema_json"] == body["bc_template"]["schema_json"]
    assert body["bc_version"]["content_json"]["sections"][0]["content"] == {"summary": "All sites"}
    assert body["bc_sections"][0]["content"] == {"summary": "Two sites"}
    assert body["bc_processes"][0]["dependencies_json"] == {"systems": ["DNS", "Internet"]}
    details = {entry["action"]: entry["details_json"] for entry in body["bc_audit"]}
    assert details["acknowledged"] == {"ack_version_number": 2}
    assert details["acknowledgment_required"]["pending_user_count"] == 2


def test_only_people_who_can_read_the_companys_plans_are_asked_to_acknowledge(answers: dict[str, Any]) -> None:
    assert answers["bc_pending"]["body"] == [
        {"id": 820001, "email": "reader@example.com", "name": "Reader Person"},
    ]
    assert answers["bc_summary"]["body"] == {
        "total_users": 2, "acknowledged_users": 1, "pending_users": 1, "version_number": 2,
    }


def test_compliance_evidence_and_history_show_their_dates(answers: dict[str, Any]) -> None:
    evidence = answers["cc_evidence"]["body"][0]
    changed = next(entry for entry in answers["cc_audit"]["body"] if entry["new_last_checked_at"])

    assert evidence["title"] == "Restore log"
    assert datetime.fromisoformat(evidence["uploaded_at"])
    assert datetime.fromisoformat(changed["created_at"])
    assert changed["new_last_checked_at"].startswith("2026-05-01T09:00")
    assert "Restore log" in answers["cc_page"]["body"]


def test_tray_lists_show_their_dates(answers: dict[str, Any]) -> None:
    for name in ("tray_configs", "tray_tokens", "tray_questions"):
        assert any(datetime.fromisoformat(row["created_at"]) for row in answers[name]["body"]), name
    device = next(row for row in answers["tray_devices"]["body"] if row["device_uid"] == "probe-device")
    assert device["last_seen_utc"].startswith("2026-05-01T09:00")


def test_a_saved_search_is_kept_and_can_be_deleted_once(answers: dict[str, Any]) -> None:
    saved = answers["search_save"]["body"]

    assert saved["id"] > 0
    assert [row["name"] for row in answers["search_list"]["body"]] == ["Printers"]
    assert answers["search_delete"]["body"] == {"deleted": True}
