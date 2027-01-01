"""Features that worked against mocked rows but failed on a real MariaDB server.

Needs a server like ``tests/test_cross_company_access.py`` does, and is skipped
without one. ``tests/cross_company/pages.py`` sends requests, and
``tests/cross_company/stored_results.py`` calls the functions that report what
a write did.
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


def _report(module: str, folder: Path) -> dict[str, Any]:
    with new_database(folder) as run:
        run("-m", f"tests.cross_company.{module}", str(folder / "report.json"))
    return json.loads((folder / "report.json").read_text())


@pytest.fixture(scope="module")
def answers(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return _report("pages", tmp_path_factory.mktemp("pages"))


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return _report("stored_results", tmp_path_factory.mktemp("results"))


def test_nothing_fails(answers: dict[str, Any]) -> None:
    refused = {"bc_notify_other_company": 400, "search_delete_again": 404, "bc_first_section_missing": 404,
               "vault_unknown_action": 404}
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


def test_changes_are_reported_once(results: dict[str, Any]) -> None:
    done = {name for name in results if f"{name}_again" in results}

    assert {name: results[name] for name in done} == {
        **dict.fromkeys(done, True), "accessories_dismiss": 2, "tasks_disable": 2, "tasks_restore": 2,
    }
    assert not any(results[f"{name}_again"] for name in done)
    assert results["tasks_delete"] == 2
    assert results["clock_seen"] is True
    assert results["website_update"] is True
    assert results["website_update_other_company"] is False
    assert results["match_provenance"] == "integration"


def test_new_rows_are_returned_with_their_id(results: dict[str, Any]) -> None:
    assert results["field_create"] == results["field_id"]
    assert results["essential8_audit"] > 0
    for name in (
        "plan_create", "plan_permission", "essential8_control", "essential8_requirement", "vault_create",
        "email_open", "smtp2go_event", "smtp2go_raw_event",
    ):
        assert isinstance(results[name], dict) and results[name]["id"] > 0, (name, results[name])


def test_a_saved_credential_can_be_revealed(results: dict[str, Any]) -> None:
    assert results["vault_reveal"] == [1, "s3cret"]


def test_websites_are_checked_once_and_again_after_an_abandoned_check(results: dict[str, Any]) -> None:
    assert (results["claimed_first"], results["claimed_second"]) == (1, 0)
    for name in ("new", "never_checked", "overdue"):
        assert results["sites"][name] == {
            "last_http_status": 200, "certificate_status": "valid", "last_failure_message": None,
            "next_check_planned": 1, "checks": 1,
        }, name
    assert results["sites"]["down"]["last_failure_message"] == "Website hostname could not be resolved"
    assert results["sites"]["down"]["checks"] == 0


def test_smtp2go_events_with_other_names_are_kept_with_their_email(results: dict[str, Any]) -> None:
    long_name = ("a_new_event_" + "x" * 60)[:50]
    assert results["reply_events"] == [
        {"tracking_id": "reply-track", "event_type": "unsubscribe", "kept": 1},
        {"tracking_id": "reply-track", "event_type": long_name, "kept": 1},
        {"tracking_id": "reply-track", "event_type": "unknown", "kept": 1},
        {"tracking_id": "mail-4", "event_type": "open", "kept": 1},
    ]
    assert results["reply_recipients"] == 0


def test_a_plan_made_from_a_template_has_sections_that_can_be_edited(answers: dict[str, Any]) -> None:
    assert answers["bc_first_sections"]["body"] == [
        {"key": "scope", "title": "Scope", "order_index": 1, "content": {"summary": None}},
    ]
    assert answers["bc_first_section_update"]["body"]["content"] == {"summary": "One site"}
    assert answers["bc_first_versions"]["status"] == 200


def test_fixed_addresses_are_not_caught_by_a_general_one(answers: dict[str, Any]) -> None:
    assert isinstance(answers["labour_types"]["body"]["labour_types"], list)
    assert [item["email"] for item in answers["blocklist"]["body"]["items"]] == ["blocked@example.com"]
    grant, standing = answers["vault_grant"]["body"], answers["vault_standing_grant"]["body"]
    assert grant["recipient_user_id"] == 820001
    assert [item["id"] for item in answers["vault_standing_grants"]["body"]] == [standing["id"]]
    assert answers["vault_shared_secret"]["body"] == "s3cret"


def test_opt_outs_of_chosen_companies_are_listed(results: dict[str, Any]) -> None:
    assert [item["email"] for item in results["opt_outs"]] == ["ours@example.com"]


def test_billable_call_time_is_totalled_and_invoiced_once(results: dict[str, Any]) -> None:
    assert results["call_totals"] == {"billable_minutes": 75, "non_billable_minutes": 10}
    assert results["call_filter_minutes"] == 75
    # The call on the ticket that is already invoiced is left alone.
    assert results["call_preview"] == [[True, 75]]
    assert results["call_invoice"]["status"] == "succeeded"
    assert float(results["call_invoice_quantity"]) == 75
    assert results["call_billed"] == [
        {"minutes_billed": 30, "reply": 1, "recording": None},
        {"minutes_billed": 45, "reply": 0, "recording": 1},
    ]
    assert results["call_invoice_repeat"]["status"] == "skipped"


def test_unbilling_time_entries_includes_calls(results: dict[str, Any]) -> None:
    assert results["call_unbill"]["unbilledTimeEntries"] == 3
    assert results["call_unbill"]["removedBilledTimeMarkers"] == 2
    # The other company's calls stay billable.
    assert results["call_billable_left"] == [0, 4]


def test_merging_tickets_moves_their_calls(results: dict[str, Any]) -> None:
    assert results["merge_time_entries"] == [2, 1]
    assert results["merge_totals"] == {
        "target": {"billable_minutes": 36, "non_billable_minutes": 0}, "sources": {},
    }
    assert results["merge_calls"] == 4


def test_backup_jobs_found_on_a_server(results: dict[str, Any]) -> None:
    assert results["backup_queued"] == 1
    assert results["backup_notes"] == ["MyPortal updated 2 backup jobs (2 new).\n", "MyPortal updated 1 backup job (0 new).\n",
                                       "MyPortal updated 2 backup jobs (1 new).\n"]
    assert results["backup_archive"] == [[True, False], [False, True]] and results["backup_archived_hidden"]
    assert results["backup_jobs"] == {"SERVER01: Nightly": ["pass", False, 3], "SERVER01: Weekly": ["fail", True, 3]}
    assert results["backup_replace"] == ["Script job", True] and results["backup_event"] == "pass"
    assert results["backup_settings"] == {"enabled": False, "alert_no_success_days": None}
    assert results["backup_section"] == [2, []]
    # The first successful checks are tidied away by the next one.
    assert results["backup_runs_kept"] == 1
    assert results["backup_released"] == 2


def test_proxmox_guests_follow_their_node(results: dict[str, Any]) -> None:
    assert results["proxmox_hosts"] == ["PVE01", "PVE02"]
    assert results["proxmox_jobs"] == [["PVE02: DC01", "pass"]]


def test_backups_on_a_proxmox_backup_server(results: dict[str, Any]) -> None:
    assert results["backup_servers"] == ["LINUX01"]
    assert results["stored_backups"] == [["LINUX01: VM 101", None], ["PVE02: DC01", "LINUX01, datastore main"]]
