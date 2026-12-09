from __future__ import annotations

import base64
import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.services.m365_best_practices as bp_service
from app.core.database import db
from app.main import app, scheduler_service


def _decode_flash_cookie(response) -> dict[str, str]:
    cookie_header = response.headers.get("set-cookie", "")
    assert "_flash=" in cookie_header
    raw_cookie = cookie_header.split("_flash=", 1)[1].split(";", 1)[0]
    signed = base64.b64decode(raw_cookie.encode("utf-8")).decode("utf-8")
    payload = signed.rsplit("|", 1)[0]
    return json.loads(payload)


@pytest.fixture(autouse=True)
def mock_startup(monkeypatch):
    async def noop():
        return None

    monkeypatch.setattr(db, "connect", noop)
    monkeypatch.setattr(db, "disconnect", noop)
    monkeypatch.setattr(db, "run_migrations", noop)
    monkeypatch.setattr(scheduler_service, "start", noop)
    monkeypatch.setattr(scheduler_service, "stop", noop)
    monkeypatch.setattr(main_module.settings, "enable_csrf", False)


@pytest.mark.asyncio
async def test_reset_enabled_results_to_unknown_only_targets_enabled_non_excluded(monkeypatch):
    monkeypatch.setattr(
        bp_service,
        "_BEST_PRACTICES",
        [
            {"id": "bp_one", "name": "Check one"},
            {"id": "bp_two", "name": "Check two"},
        ],
    )
    monkeypatch.setattr(
        bp_service,
        "get_enabled_check_ids",
        AsyncMock(return_value={"bp_one", "bp_two"}),
    )
    monkeypatch.setattr(
        bp_service.bp_repo,
        "get_company_exclusions",
        AsyncMock(return_value={"bp_two"}),
    )
    upsert_mock = AsyncMock()
    monkeypatch.setattr(bp_service.bp_repo, "upsert_result", upsert_mock)

    reset_count = await bp_service.reset_enabled_results_to_unknown(42)

    assert reset_count == 1
    upsert_mock.assert_awaited_once()
    call_kwargs = upsert_mock.await_args.kwargs
    assert call_kwargs["company_id"] == 42
    assert call_kwargs["check_id"] == "bp_one"
    assert call_kwargs["check_name"] == "Check one"
    assert call_kwargs["status"] == bp_service.STATUS_UNKNOWN
    assert call_kwargs["details"] == "Evaluation in progress."
    assert isinstance(call_kwargs["run_at"], datetime)


def test_run_best_practices_resets_to_unknown_before_queueing(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": True}, None, None, 99, None

    events: list[str] = []

    async def fake_last_results(company_id: int) -> list[dict[str, str]]:
        assert company_id == 99
        events.append("load")
        return [{"check_id": "bp_test", "status": "pass"}]

    async def fake_reset(company_id: int) -> int:
        assert company_id == 99
        events.append("reset")
        return 3

    def fake_queue_background_task(func, description, on_complete=None, on_error=None):
        events.append("queue")
        assert description == "m365-best-practices-run"

    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_create_ticket_on_fail_check_ids",
        AsyncMock(return_value={"bp_test"}),
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_last_results",
        fake_last_results,
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "reset_enabled_results_to_unknown",
        fake_reset,
    )
    monkeypatch.setattr(
        main_module.background_tasks, "queue_background_task", fake_queue_background_task
    )

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/run")

    assert response.status_code == 303
    assert "success=" not in response.headers["location"]
    assert _decode_flash_cookie(response) == {
        "message": "Best practice evaluation started in the background",
        "variant": "success",
    }
    assert events == ["load", "reset", "queue"]


def test_score_history_page_loads_current_company_history(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False}, {}, {"id": 99}, 99, None

    history = [{"snapshot_date": "2026-09-15"}]
    get_history = AsyncMock(return_value=history)
    render_template = AsyncMock(return_value="history-page")
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_daily_history",
        get_history,
    )
    monkeypatch.setattr(main_module, "_render_template", render_template)

    with TestClient(app) as client:
        response = client.get("/m365/best-practices/history")

    assert response.status_code == 200
    assert response.text == "history-page"
    get_history.assert_awaited_once_with(99)
    assert render_template.await_args.args[0] == "m365/best_practices_history.html"
    assert render_template.await_args.kwargs["extra"]["history"] == history


def test_batch_remediation_route_calls_service(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": True}, {}, {"id": 99}, 99, None

    remediate_batch = AsyncMock(
        return_value={
            "success": True,
            "message": "Batch remediation finished for Microsoft 365: 1 succeeded, 0 failed.",
            "total": 1,
            "succeeded": 1,
            "failed": 0,
        }
    )
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "remediate_failed_checks_batch",
        remediate_batch,
    )

    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/m365/best-practices/remediate-batch",
            data={"scope": "m365"},
        )

    assert response.status_code == 303
    remediate_batch.assert_awaited_once_with(company_id=99, scope="m365")
    assert _decode_flash_cookie(response) == {
        "message": "Batch remediation finished for Microsoft 365: 1 succeeded, 0 failed.",
        "variant": "success",
    }


def test_best_practices_page_enables_note_editing_for_technician(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False}, {"role_name": "Technician"}, {"id": 99}, 99, None

    render_template = AsyncMock(return_value="bp-page")
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_service,
        "get_credentials",
        AsyncMock(return_value={"tenant_id": "x"}),
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service, "get_last_results", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service, "get_secure_score_summary", lambda results: None
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_enabled_check_ids",
        AsyncMock(return_value={"bp_test"}),
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_company_exclusions",
        AsyncMock(return_value={"bp_test"}),
    )
    monkeypatch.setattr(main_module, "_render_template", render_template)

    with TestClient(app) as client:
        response = client.get("/m365/best-practices")

    assert response.status_code == 200
    assert render_template.await_args.kwargs["extra"]["can_edit_notes"] is True
    assert render_template.await_args.kwargs["extra"]["results"] == [
        {
            "check_id": "bp_test",
            "check_name": "Test check",
            "description": "",
            "status": "excluded",
            "details": "Excluded for this company.",
            "run_at": None,
            "is_cis_benchmark": False,
            "cis_group": "",
            "risk_score": 0,
            "risk_severity": "medium",
        }
    ]


def test_best_practices_page_sets_account_exclusion_permission_for_company_admins(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False, "company_id": 99}, {"is_admin": True}, {"id": 99}, 99, None

    render_template = AsyncMock(return_value="best-practices-page")
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_service,
        "get_credentials",
        AsyncMock(return_value={"tenant_id": "t"}),
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service, "get_last_results", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service, "get_secure_score_summary", lambda _results: None
    )
    monkeypatch.setattr(main_module.m365_best_practices_service, "list_best_practices", lambda: [])
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_enabled_check_ids",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_company_exclusions",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(main_module, "_render_template", render_template)

    with TestClient(app) as client:
        response = client.get("/m365/best-practices")

    assert response.status_code == 200
    assert response.text == "best-practices-page"
    assert render_template.await_args.kwargs["extra"]["can_manage_account_exclusions"] is True


def test_save_best_practice_settings_includes_create_ticket_on_fail(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": True}, {}, {"id": 99}, 99, None

    set_enabled = AsyncMock()
    save_exclusions = AsyncMock()
    save_profiles = AsyncMock()

    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "set_enabled_checks",
        set_enabled,
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "save_company_exclusions",
        save_exclusions,
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "save_company_policy_profiles",
        save_profiles,
    )

    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/m365/best-practices/settings",
            data={
                "enabled": ["bp_test"],
                "auto_remediate": ["bp_test"],
                "create_ticket_on_fail": ["bp_test"],
                "excluded": ["bp_other"],
                "policy_profile__entra_user_consent": "verified_publishers_low_impact",
                "policy_profile__teams_global_lobby": "",
            },
        )

    assert response.status_code == 303
    set_enabled.assert_awaited_once_with({"bp_test"}, {"bp_test"}, {"bp_test"})
    save_exclusions.assert_awaited_once_with(99, {"bp_other"})
    save_profiles.assert_awaited_once_with(
        99, {"entra_user_consent": "verified_publishers_low_impact"}
    )


def test_save_best_practice_settings_returns_validation_error(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": True}, {}, {"id": 99}, 99, None

    set_enabled = AsyncMock(
        side_effect=bp_service.PolicySelectionError(
            "Conflicting policy controls: select one policy profile."
        )
    )
    save_exclusions = AsyncMock()
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service, "set_enabled_checks", set_enabled
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service, "save_company_exclusions", save_exclusions
    )

    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/m365/best-practices/settings",
            data={
                "enabled": [
                    "bp_only_org_can_bypass_lobby",
                    "bp_invited_users_auto_admitted",
                ]
            },
        )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/m365/best-practices/settings")
    assert "flash_type=error" in response.headers["location"]
    save_exclusions.assert_not_awaited()


def test_exclude_check_action_preserves_existing_company_exclusions(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        assert super_admin_only is True
        return {"id": 7, "is_super_admin": True}, {}, {"id": 99}, 99, None

    get_exclusions = AsyncMock(return_value={"bp_existing"})
    save_exclusions = AsyncMock()
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_company_exclusions",
        get_exclusions,
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "save_company_exclusions",
        save_exclusions,
    )

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/exclude/bp_test")

    assert response.status_code == 303
    get_exclusions.assert_awaited_once_with(99)
    save_exclusions.assert_awaited_once_with(99, {"bp_existing", "bp_test"})
    assert _decode_flash_cookie(response) == {
        "message": "Best practice excluded for this company",
        "variant": "success",
    }


def test_can_manage_m365_account_exclusions_helper_covers_all_permission_branches():
    assert main_module._can_manage_m365_account_exclusions(
        {"is_super_admin": True}, {"is_admin": False}
    ) is True
    assert main_module._can_manage_m365_account_exclusions(
        {"is_super_admin": False}, {"is_admin": True}
    ) is True
    assert main_module._can_manage_m365_account_exclusions(
        {"is_super_admin": False}, {"is_admin": False}
    ) is False


def test_account_exclusion_endpoint_does_not_require_super_admin(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        assert super_admin_only is False
        return {"id": 7, "is_super_admin": False, "company_id": 99}, {"is_admin": True}, {"id": 99}, 99, None

    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Account check"}],
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_last_results",
        AsyncMock(
            return_value=[
                {
                    "check_id": "bp_test",
                    "affected_accounts": [{"id": "one", "name": "one@example.com"}],
                }
            ]
        ),
    )
    set_exclusion = AsyncMock()
    run_single = AsyncMock()
    monkeypatch.setattr(
        main_module.m365_best_practices_service, "set_account_exclusion", set_exclusion
    )
    monkeypatch.setattr(main_module.m365_best_practices_service, "run_single_check", run_single)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/m365/best-practices/account-exclusion/bp_test",
            data={"account_id": "one", "excluded": "1"},
        )

    assert response.status_code == 303
    set_exclusion.assert_awaited_once_with(
        company_id=99,
        check_id="bp_test",
        account_id="one",
        account_name="one@example.com",
        excluded=True,
    )
    run_single.assert_awaited_once_with(
        company_id=99, check_id="bp_test", allow_auto_remediation=False
    )


def test_account_exclusion_endpoint_forbids_users_without_permission(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False, "company_id": 99}, {"is_admin": False}, {"id": 99}, 99, None

    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/m365/best-practices/account-exclusion/bp_test",
            data={"account_id": "one", "excluded": "1"},
        )

    assert response.status_code == 403


def test_save_note_route_allows_non_super_admins(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False}, {"role_name": "Technician"}, {"id": 99}, 99, None

    set_notes = AsyncMock(return_value=True)
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    monkeypatch.setattr(main_module.m365_best_practices_service, "set_result_notes", set_notes)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/note/bp_test", data={"notes": "Customer exception"})

    assert response.status_code == 303
    set_notes.assert_awaited_once_with(
        company_id=99,
        check_id="bp_test",
        notes="Customer exception",
    )


def test_submit_failed_best_practice_ticket_creates_support_ticket(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return (
            {
                "id": 7,
                "is_super_admin": False,
                "email": "user@example.com",
                "display_name": "User One",
            },
            {"role_name": "Technician"},
            {"id": 99, "name": "Acme"},
            99,
            None,
        )

    create_ticket = AsyncMock(return_value={"id": 321})
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_last_results",
        AsyncMock(
            return_value=[
                {
                    "check_id": "bp_test",
                    "check_name": "Test check",
                    "status": "fail",
                    "details": "MFA is disabled",
                    "run_at": datetime(2026, 9, 15, 12, 0, 0),
                }
            ]
        ),
    )
    monkeypatch.setattr(
        main_module.tickets_repo,
        "find_open_ticket_by_external_reference",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        main_module.tickets_service,
        "resolve_status_or_default",
        AsyncMock(return_value="open"),
    )
    monkeypatch.setattr(main_module.tickets_service, "create_ticket", create_ticket)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/ticket/bp_test")

    assert response.status_code == 303
    assert response.headers["location"] == "/m365/best-practices"
    assert _decode_flash_cookie(response) == {
        "message": "Support ticket #321 submitted. A technician will review this failed M365 best-practice check.",
        "variant": "success",
    }
    create_ticket.assert_awaited_once()
    ticket = create_ticket.await_args.kwargs
    assert ticket["requester_id"] == 7
    assert ticket["company_id"] == 99
    assert ticket["category"] == "Microsoft 365"
    assert ticket["module_slug"] == "m365_admin"
    assert ticket["external_reference"] == "m365-best-practice:99:bp_test"
    assert "Test check" in ticket["subject"]
    assert "User One" in ticket["description"]
    assert "MFA is disabled" in ticket["description"]


def test_submit_failed_best_practice_ticket_reuses_existing_open_ticket(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False}, {}, {"id": 99, "name": "Acme"}, 99, None

    create_ticket = AsyncMock()
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_last_results",
        AsyncMock(
            return_value=[
                {
                    "check_id": "bp_test",
                    "check_name": "Test check",
                    "status": "fail",
                    "details": "MFA is disabled",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        main_module.tickets_repo,
        "find_open_ticket_by_external_reference",
        AsyncMock(return_value={"id": 88}),
    )
    monkeypatch.setattr(main_module.tickets_service, "create_ticket", create_ticket)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/ticket/bp_test")

    assert response.status_code == 303
    assert response.headers["location"] == "/m365/best-practices"
    assert _decode_flash_cookie(response) == {
        "message": "An open support ticket already exists for this failed check (ticket #88).",
        "variant": "info",
    }
    create_ticket.assert_not_awaited()


def test_submit_failed_best_practice_ticket_without_created_id_uses_fallback_message(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False}, {}, {"id": 99, "name": "Acme"}, 99, None

    create_ticket = AsyncMock(return_value={})
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "get_last_results",
        AsyncMock(
            return_value=[
                {
                    "check_id": "bp_test",
                    "check_name": "Test check",
                    "status": "fail",
                    "details": "MFA is disabled",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        main_module.tickets_repo,
        "find_open_ticket_by_external_reference",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        main_module.tickets_service,
        "resolve_status_or_default",
        AsyncMock(return_value="open"),
    )
    monkeypatch.setattr(main_module.tickets_service, "create_ticket", create_ticket)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/ticket/bp_test")

    assert response.status_code == 303
    assert response.headers["location"] == "/m365/best-practices"
    assert _decode_flash_cookie(response) == {
        "message": "Support ticket submitted. A technician will review this failed M365 best-practice check.",
        "variant": "success",
    }


def test_save_note_route_rejects_overlong_notes(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False}, {"role_name": "Technician"}, {"id": 99}, 99, None

    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    set_notes = AsyncMock()
    monkeypatch.setattr(main_module.m365_best_practices_service, "set_result_notes", set_notes)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/note/bp_test", data={"notes": "x" * 4001})

    assert response.status_code == 303
    assert response.headers["location"] == "/m365/best-practices"
    assert _decode_flash_cookie(response) == {
        "message": "Check note must be 4000 characters or fewer",
        "variant": "error",
    }
    set_notes.assert_not_awaited()


def test_save_note_route_rejects_member_role(monkeypatch):
    async def fake_context(request, super_admin_only=False):
        return {"id": 7, "is_super_admin": False}, {"role_name": "Member"}, {"id": 99}, 99, None

    set_notes = AsyncMock(return_value=True)
    monkeypatch.setattr(main_module, "_load_m365_best_practices_context", fake_context)
    monkeypatch.setattr(
        main_module.m365_best_practices_service,
        "list_best_practices",
        lambda: [{"id": "bp_test", "name": "Test check"}],
    )
    monkeypatch.setattr(main_module.m365_best_practices_service, "set_result_notes", set_notes)

    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/m365/best-practices/note/bp_test", data={"notes": "Customer exception"})

    assert response.status_code == 303
    assert _decode_flash_cookie(response) == {
        "message": "You do not have permission to edit check notes",
        "variant": "error",
    }
    set_notes.assert_not_awaited()
