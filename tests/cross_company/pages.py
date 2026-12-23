"""Use features that only fail on a real MariaDB server, and report the answers.

SQLite and mocked rows hide these faults: MariaDB returns dates as objects and
JSON columns as text, refuses a query on a missing table or column, and gives
a new row's id only when asked for it.

Run as ``python -m tests.cross_company.pages <report.json>`` against an empty,
migrated database.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import personas
from .database import COMPANY_A, COMPANY_B, Database
from .probe import Probe, _load_app, _no_side_effects

READER, ACKNOWLEDGED, NO_ACCESS, OTHER_COMPANY, SUSPENDED = range(820001, 820006)


def _people(database: Database) -> None:
    for company in (COMPANY_A, COMPANY_B):
        database.execute("INSERT INTO companies (id, name) VALUES (%s, %s)", (company, f"Company {company}"))
    for user_id, name, company, permission, status in (
        (READER, "Reader", COMPANY_A, "bc.viewer", "active"),
        (ACKNOWLEDGED, "Acknowledged", COMPANY_A, "bc.editor", "active"),
        (NO_ACCESS, "Outsider", COMPANY_A, None, "active"),
        (OTHER_COMPANY, "Other", COMPANY_B, "bc.viewer", "active"),
        (SUSPENDED, "Suspended", COMPANY_A, "bc.viewer", "suspended"),
    ):
        database.execute(
            "INSERT INTO users (id, email, password_hash, first_name, last_name, company_id, is_active) "
            "VALUES (%s, %s, 'x', %s, 'Person', %s, 1)",
            (user_id, f"{name.lower()}@example.com", name, company),
        )
        database.execute(
            "INSERT INTO company_memberships (company_id, user_id, role_id, status) VALUES (%s, %s, 3, %s)",
            (company, user_id, status),
        )
        if permission:
            database.execute(
                "INSERT INTO user_permissions (user_id, company_id, permission) VALUES (%s, %s, %s)",
                (user_id, company, permission),
            )


async def _use(app: Any, probe: Probe) -> dict[str, Any]:
    import httpx

    answers: dict[str, Any] = {}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("127.0.0.1", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver", cookies=probe.cookies) as client:

        async def ask(name: str, method: str, path: str, **request: Any) -> Any:
            headers = {**probe.headers, "accept": request.pop("accept", "application/json")}
            response = await client.request(method, path, headers=headers, **request)
            body: Any = response.text
            if response.content and "json" in response.headers.get("content-type", ""):
                body = response.json()
            answers[name] = {"status": response.status_code, "body": body, "crash": probe.crash}
            probe.crash = ""
            return body if response.status_code < 400 and isinstance(body, dict) else {}

        await _continuity(ask, probe.database)
        await _compliance(ask)
        await _tray(ask, probe.database)
        await _fixed_addresses(ask, answers, probe.database)
        search = {"name": "Printers", "query": "printer offline", "source_filters": ["tickets"]}
        saved = await ask("search_save", "POST", "/api/agent/saved-searches", json=search)
        await ask("search_list", "GET", "/api/agent/saved-searches")
        await ask("search_delete", "DELETE", f"/api/agent/saved-searches/{saved.get('id', 0)}")
        await ask("search_delete_again", "DELETE", f"/api/agent/saved-searches/{saved.get('id', 0)}")
    return answers


async def _continuity(ask: Any, database: Database) -> None:
    bc = "/api/bc"
    schema = {"sections": [{"section_id": "scope", "title": "Scope", "order": 1, "fields": [
        {"field_id": "summary", "label": "Summary", "field_type": "text"},
    ]}]}
    template = await ask("bc_template_create", "POST", f"{bc}/templates", json={"name": "T", "version": "1", "schema_json": schema})
    await ask("bc_template", "GET", f"{bc}/templates/{template.get('id', 0)}")
    created = await ask("bc_plan_create", "POST", f"{bc}/plans", json={"title": "Plan", "template_id": template.get("id")})
    plan_id = created.get("id", 0)
    plan = f"{bc}/plans/{plan_id}"
    await ask("bc_plan", "GET", plan)
    await ask("bc_first_sections", "GET", f"{plan}/sections")
    await ask("bc_first_section_update", "PATCH", f"{plan}/sections/scope", json={"content_json": {"summary": "One site"}})
    await ask("bc_first_section_missing", "PATCH", f"{plan}/sections/other", json={"content_json": {"summary": "No"}})
    await ask("bc_first_versions", "GET", f"{plan}/versions")
    version = await ask(
        "bc_version_create", "POST", f"{plan}/versions",
        json={"summary_change_note": "Second", "content_json": {"sections": [
            {"key": "scope", "title": "Scope", "order_index": 1, "content": {"summary": "All sites"}},
        ]}},
    )
    await ask("bc_version_activate", "POST", f"{plan}/versions/{version.get('id', 0)}/activate")
    await ask("bc_versions", "GET", f"{plan}/versions")
    await ask("bc_version", "GET", f"{plan}/versions/{version.get('id', 0)}")
    await ask("bc_section_update", "PATCH", f"{plan}/sections/scope", json={"content_json": {"summary": "Two sites"}})
    await ask("bc_sections", "GET", f"{plan}/sections")
    process = await ask(
        "bc_process_create", "POST", f"{plan}/processes",
        json={"plan_id": plan_id, "name": "Email", "rto_minutes": 60, "dependencies_json": {"systems": ["DNS"]}},
    )
    await ask(
        "bc_process_update", "PUT", f"{plan}/processes/{process.get('id', 0)}",
        json={"dependencies_json": {"systems": ["DNS", "Internet"]}},
    )
    await ask("bc_processes", "GET", f"{plan}/processes")
    await ask("bc_review_create", "POST", f"{plan}/submit-for-review", json={"reviewer_user_ids": [READER]})
    await ask("bc_contact_create", "POST", f"{plan}/contacts", json={"plan_id": plan_id, "name": "Sam"})
    await ask("bc_vendor_create", "POST", f"{plan}/vendors", json={"plan_id": plan_id, "name": "ISP"})
    await ask("bc_attachment_create", "POST", f"{plan}/attachments", files={"file": ("plan.txt", b"plan", "text/plain")})
    if plan_id:
        database.execute(
            "INSERT INTO bc_ack (plan_id, user_id, ack_version_number) VALUES (%s, %s, 2)", (plan_id, ACKNOWLEDGED)
        )
    # The super admin's own acknowledgement never counts towards the totals.
    await ask("bc_acknowledge", "POST", f"{plan}/acknowledge", json={"ack_version_number": 2})
    await ask("bc_pending", "GET", f"{plan}/acknowledgments/pending")
    await ask("bc_summary", "GET", f"{plan}/acknowledgments/summary")
    await ask("bc_notify", "POST", f"{plan}/acknowledgments/notify", json={"user_ids": [READER]})
    await ask("bc_notify_other_company", "POST", f"{plan}/acknowledgments/notify", json={"user_ids": [OTHER_COMPANY]})
    await ask("bc_audit", "GET", f"{plan}/audit")


async def _fixed_addresses(ask: Any, answers: dict[str, Any], database: Database) -> None:
    """Addresses that a more general one, such as ``/api/tickets/{ticket_id}``, could catch."""
    from app.core.config import get_settings
    from app.repositories import standing_credential_grants

    await ask("labour_types", "GET", "/api/tickets/labour-types")
    blocked = await ask("blocklist_add", "POST", "/api/tickets/email-blocklist", json={"email": "blocked@example.com"})
    await ask("blocklist", "GET", "/api/tickets/email-blocklist")
    await ask("blocklist_remove", "DELETE", f"/api/tickets/email-blocklist/{blocked.get('id', 0)}")

    settings = get_settings()
    settings.vault_keys, settings.vault_active_key_id = f"k1:{'A' * 43}=", "k1"
    database.execute("UPDATE users SET email_verified_at = '2026-01-01 00:00:00' WHERE id = %s", (READER,))
    database.execute("INSERT INTO user_companies (user_id, company_id) VALUES (%s, %s)", (READER, COMPANY_A))
    database.execute(
        "INSERT INTO staff (company_id, first_name, last_name, email, enabled, portal_user_id) "
        "VALUES (%s, 'Reader', 'Person', 'reader@example.com', 1, %s)", (COMPANY_A, READER),
    )
    staff = database.execute("SELECT id FROM staff WHERE portal_user_id = %s", (READER,))[0]["id"]
    vault = "/api/vault"
    await ask("vault_enable", "PUT", f"{vault}/admin/companies/{COMPANY_A}/status", json={"enabled": True, "confirmed": True})
    credential = await ask("vault_credential", "POST", f"{vault}/credentials", json={
        "company_id": COMPANY_A, "name": "Starter", "credential_class": "onboarding", "secret": "s3cret",
        "links": [["staff", staff]],
    })
    root = f"{vault}/companies/{COMPANY_A}/credentials/{credential.get('id', 0)}"
    later = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    await ask("vault_grant", "POST", f"{root}/grants", json={
        "recipient_user_id": READER, "staff_id": staff, "reason": "First day", "expires_at": later,
    })
    await ask("vault_standing_grant", "POST", f"{root}/standing-grants", json={
        "selector_type": "staff", "staff_id": staff, "capabilities": ["enumerate", "reveal"], "purpose": "First day",
        "review_due_at": later,
    })
    await ask("vault_standing_grants", "GET", f"{root}/standing-grants")
    shared = await standing_credential_grants.reveal(READER, COMPANY_A, credential.get("id", 0))
    answers["vault_shared_secret"] = {"status": 200, "body": shared and shared[1], "crash": ""}
    await ask("vault_archive", "POST", f"{root}/archive")
    await ask("vault_unknown_action", "POST", f"{root}/publish")


async def _compliance(ask: Any) -> None:
    root = "/api/compliance-checks"
    category = await ask("cc_category_create", "POST", f"{root}/categories", json={"code": "probe", "name": "Probe"})
    check = await ask(
        "cc_check_create", "POST", f"{root}/checks",
        json={"category_id": category.get("id", 0), "code": "probe-1", "title": "Backups tested"},
    )
    assignments = f"{root}/companies/{COMPANY_A}/assignments"
    assigned = await ask("cc_assign", "POST", assignments, json={"check_id": check.get("id", 0)})
    assignment = f"{assignments}/{assigned.get('id', 0)}"
    await ask("cc_update", "PATCH", assignment, json={"status": "compliant", "last_checked_at": "2026-05-01T09:00:00Z"})
    await ask("cc_evidence_create", "POST", f"{assignment}/evidence", json={"title": "Restore log", "content": "ok"})
    await ask("cc_evidence", "GET", f"{assignment}/evidence")
    await ask("cc_audit", "GET", f"{assignment}/audit")
    await ask("cc_page", "GET", f"/compliance-checks/{assigned.get('id', 0)}", accept="text/html")


async def _tray(ask: Any, database: Database) -> None:
    root = "/api/tray/admin"
    config = await ask("tray_config_create", "POST", f"{root}/configs", json={"name": "Menu", "payload": []})
    await ask("tray_config_update", "PUT", f"{root}/configs/{config.get('id', 0)}", json={"name": "Menu 2"})
    await ask("tray_configs", "GET", f"{root}/configs")
    await ask("tray_token_create", "POST", f"{root}/install-tokens", json={"label": "Office", "expires_at": "2030-01-01T00:00:00Z"})
    await ask("tray_tokens", "GET", f"{root}/install-tokens")
    condition = {"field_type": "text", "label": "Which room?", "options": []}
    question = await ask("tray_question_create", "POST", f"{root}/ticket-questions", json=condition)
    await ask("tray_question_update", "PUT", f"{root}/ticket-questions/{question.get('id', 0)}", json={"label": "Which desk?"})
    await ask("tray_questions", "GET", f"{root}/ticket-questions")
    database.execute(
        "INSERT INTO tray_devices (device_uid, company_id, hostname, auth_token_hash, auth_token_prefix, last_seen_utc) "
        "VALUES ('probe-device', %s, 'PC-1', 'x', 'x', '2026-05-01 09:00:00')",
        (COMPANY_A,),
    )
    await ask("tray_devices", "GET", f"{root}/devices")


async def _main(report: Path) -> None:
    from loguru import logger

    logger.remove()
    database = Database(
        host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT") or 3306), user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"], database=os.environ["DB_NAME"], charset="utf8mb4",
    )
    _people(database)
    _no_side_effects()
    app = await _load_app()
    database.execute("UPDATE integration_modules SET enabled = 1")
    logger.remove()
    probe = Probe(personas.SUPER_ADMIN, database)
    logger.add(probe.note_crash, level="ERROR", format="{message}")
    await probe.sign_in()
    report.write_text(json.dumps(await _use(app, probe)))


if __name__ == "__main__":
    asyncio.run(_main(Path(sys.argv[1])))
    os._exit(0)  # Tasks the app started must not keep the run open.
