"""Call every function that reports what a write did, and note its answer.

``db.execute`` returns nothing. A new row's id comes from
``execute_returning_lastrowid`` and a row count from ``execute_rowcount``.

Run as ``python -m tests.cross_company.stored_results <report.json>`` against
an empty, migrated database.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Awaitable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .database import COMPANY_A, COMPANY_B, Database

ASSET, OTHER_ASSET, USER, TICKET = 1001, 1002, 1003, 1004


def _rows(database: Database) -> None:
    for company in (COMPANY_A, COMPANY_B):
        database.execute("INSERT INTO companies (id, name) VALUES (%s, %s)", (company, f"Company {company}"))
    database.execute(
        "INSERT INTO users (id, email, password_hash, company_id) VALUES (%s, 'user@example.com', 'x', %s)",
        (USER, COMPANY_A),
    )
    for asset in (ASSET, OTHER_ASSET):
        database.execute("INSERT INTO assets (id, company_id, name) VALUES (%s, %s, %s)", (asset, COMPANY_A, f"PC {asset}"))
    database.execute(
        "INSERT INTO tickets (id, company_id, subject, status, priority) VALUES (%s, %s, 'Printer', 'open', 'normal')",
        (TICKET, COMPANY_A),
    )


class Checks:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.answers: dict[str, Any] = {}

    def add(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        self.database.execute(sql, params)
        return int(self.database.execute("SELECT LAST_INSERT_ID() AS id")[0]["id"])

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        return next(iter(self.database.execute(sql, params)[0].values()))

    async def note(self, name: str, call: Awaitable[Any]) -> Any:
        try:
            result = await call
        except Exception as exc:  # noqa: BLE001 - reported to the test
            result = f"{type(exc).__name__}: {str(exc)[:200]}"
        self.answers[name] = result
        return result


async def _removals(checks: Checks) -> None:
    """Each is done twice: the second time there is nothing left to do."""
    from app.repositories import (
        approval_matrix, assets, notification_exclusions, scheduled_tasks, shop, ticket_clocks, websites,
    )

    approval = checks.add(
        "INSERT INTO approval_configurations (company_id, name, guid) VALUES (%s, 'Changes', UUID())", (COMPANY_A,)
    )
    relationship = checks.add(
        "INSERT INTO asset_relationships (company_id, source_asset_id, target_type, target_id, relationship_type) "
        "VALUES (%s, %s, 'asset', %s, 'depends_on')", (COMPANY_A, ASSET, OTHER_ASSET),
    )
    exclusion = checks.add(
        "INSERT INTO notification_exclusions (user_id, event_type, message_pattern) VALUES (%s, 'tickets.created', '')", (USER,)
    )
    website = checks.add(
        "INSERT INTO websites (company_id, name, url) VALUES (%s, 'Old', 'https://old.example.com')", (COMPANY_A,)
    )
    clock = await ticket_clocks.start_clock(TICKET, USER)
    checks.database.execute("UPDATE ticket_page_clocks SET last_seen_at = '2026-01-01 00:00:00' WHERE id = %s", (clock,))
    accessories = [
        checks.add("INSERT INTO shop_optional_accessories (sku, product_name) VALUES (%s, 'Cable')", (f"SKU-{number}",))
        for number in range(3)
    ]
    matches = {
        name: checks.add(
            "INSERT INTO asset_source_records (company_id, asset_id, source, external_id, status) "
            "VALUES (%s, %s, 'syncro', %s, 'possible_match')", (COMPANY_A, ASSET, name),
        )
        for name in ("approve", "reject")
    }
    checks.database.execute("UPDATE assets SET provenance = 'manual' WHERE id = %s", (ASSET,))
    tasks = [
        checks.add(
            "INSERT INTO scheduled_tasks (name, command, cron, active) VALUES (%s, 'probe_command', '0 0 * * *', 1)", (name,)
        )
        for name in ("One", "Two")
    ]
    await checks.note("clock_seen", ticket_clocks.touch_clock(clock, TICKET, USER))
    values = {
        "name": "New", "url": "https://new.example.com", "monitor_availability": 1, "monitor_tls": 0, "collect_dns": 0,
        "collect_domain_expiry": 0,
    }
    await checks.note("website_update", websites.update_website(COMPANY_A, website, values))
    await checks.note("website_update_other_company", websites.update_website(COMPANY_B, website, values))
    for turn in ("", "_again"):
        await checks.note(f"approval_delete{turn}", approval_matrix.delete_configuration(approval, COMPANY_A))
        await checks.note(f"relationship_delete{turn}", assets.delete_relationship(COMPANY_A, relationship))
        await checks.note(f"match_approve{turn}", assets.approve_reconciliation(COMPANY_A, ASSET, matches["approve"]))
        await checks.note(f"match_reject{turn}", assets.reject_reconciliation(COMPANY_A, matches["reject"]))
        await checks.note(f"exclusion_delete{turn}", notification_exclusions.delete_exclusion(USER, exclusion))
        await checks.note(f"website_delete{turn}", websites.delete_website(COMPANY_A, website))
        await checks.note(f"clock_stop{turn}", ticket_clocks.stop_clock(clock, TICKET, USER))
        await checks.note(f"accessory_dismiss{turn}", shop.dismiss_pending_optional_accessory(accessories[0]))
        await checks.note(f"accessories_dismiss{turn}", shop.bulk_dismiss_pending_optional_accessories(accessories[1:]))
        await checks.note(
            f"tasks_disable{turn}", scheduled_tasks.disable_tasks_for_commands(["probe_command"], module_slug="probe")
        )
    for turn in ("", "_again"):
        await checks.note(f"accessory_restore{turn}", shop.restore_dismissed_optional_accessory(accessories[0]))
        await checks.note(f"tasks_restore{turn}", scheduled_tasks.restore_tasks_disabled_by_module("probe"))
    await checks.note("tasks_delete", scheduled_tasks.delete_tasks([*tasks, 999999]))
    checks.answers["match_provenance"] = checks.one("SELECT provenance FROM assets WHERE id = %s", (ASSET,))


async def _new_rows(checks: Checks) -> None:
    from app.core.config import get_settings
    from app.repositories import asset_custom_fields, business_continuity_plans, essential8, vault
    from app.services import email_tracking, smtp2go

    await checks.note("field_create", asset_custom_fields.create_field_definition("Rack", "text"))
    checks.answers["field_id"] = checks.one("SELECT id FROM asset_custom_field_definitions WHERE name = 'Rack'")
    await checks.note("plan_create", business_continuity_plans.create_plan(
        title="Old style plan", plan_type="disaster_recovery", content="Text", version="1", status="draft", created_by=USER,
    ))
    plan_id = checks.one("SELECT MAX(id) FROM business_continuity_plans")
    await checks.note("plan_permission", business_continuity_plans.add_plan_permission(plan_id, user_id=USER))
    control, requirement = (
        checks.one(f"SELECT MIN(id) FROM {table}") for table in ("essential8_controls", "essential8_requirements")
    )
    await checks.note("essential8_control", essential8.create_company_compliance(COMPANY_A, control))
    await checks.note("essential8_requirement", essential8.create_company_requirement_compliance(COMPANY_A, requirement))
    await checks.note("essential8_audit", essential8.create_compliance_audit(
        checks.one("SELECT MAX(id) FROM company_essential8_compliance"), COMPANY_A, control, USER, "status_updated",
    ))
    settings = get_settings()
    settings.vault_keys, settings.vault_active_key_id = f"k1:{'A' * 43}=", "k1"
    credential = await checks.note("vault_create", vault.create_credential(
        company_id=COMPANY_A, name="Router", username="admin", credential_class="password", owner=None,
        intended_recipient=None, expires_on=None, review_on=None, plaintext="s3cret", created_by=USER,
        links=[("asset", ASSET)],
    ))
    if isinstance(credential, dict):
        await checks.note("vault_reveal", vault.reveal(COMPANY_A, credential["id"]))
    await checks.note("email_open", email_tracking.record_tracking_event("track-1", "click", "https://example.com"))
    event = {"event": "delivered", "email_id": "mail-1"}
    await checks.note("smtp2go_event", smtp2go.process_webhook_event("delivered", event))
    await checks.note("smtp2go_raw_event", smtp2go.record_raw_webhook_event("bounce", {"event": "bounce", "email_id": "mail-2"}))
    reply = checks.add(
        "INSERT INTO ticket_replies (ticket_id, author_id, body, email_tracking_id, smtp2go_message_id) "
        "VALUES (%s, %s, 'Hello', 'reply-track', 'mail-3')", (TICKET, USER),
    )
    for name in ("unsubscribe", "a_new_event_" + "x" * 60, ""):
        await smtp2go.process_webhook_event(name, {"event": name, "email_id": "mail-3", "rcpt": "user@example.com"})
    await smtp2go.record_raw_webhook_event("opened", {"event": "opened", "email_id": "mail-4"})
    checks.answers["reply_events"] = checks.database.execute(
        "SELECT tracking_id, event_type, smtp2go_data IS NOT NULL AS kept FROM email_tracking_events "
        "WHERE tracking_id IN ('reply-track', 'mail-4') ORDER BY id"
    )
    checks.answers["reply_recipients"] = checks.one(
        "SELECT COUNT(*) FROM ticket_reply_email_recipients WHERE ticket_reply_id = %s", (reply,)
    )


async def _opt_outs(checks: Checks) -> None:
    """Older tables use the server's default text sorting, which can differ from the newer ones."""
    from app.repositories import marketing_campaigns

    checks.database.execute("ALTER TABLE staff CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci")
    for company, email in ((COMPANY_A, "Ours@example.com"), (COMPANY_B, "theirs@example.com")):
        checks.database.execute(
            "INSERT INTO staff (company_id, first_name, last_name, email, enabled) VALUES (%s, 'A', 'Person', %s, 1)",
            (company, email),
        )
        checks.database.execute(
            "INSERT INTO marketing_email_opt_outs (email, category) VALUES (%s, 'news')", (email.lower(),)
        )
    await checks.note("opt_outs", marketing_campaigns.list_opt_outs(company_ids=[COMPANY_A]))


async def _website_checks(checks: Checks) -> None:
    """A new site, and two whose checks were abandoned while no check could run."""
    from app.repositories import websites as repo
    from app.services import website_monitoring
    from app.services.website_check_worker import WebsiteCheckWorker

    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    overdue = now - timedelta(days=30)
    sites = {}
    for name, due in (("new", None), ("never_checked", None), ("overdue", overdue), ("down", None)):
        sites[name] = checks.add(
            "INSERT INTO websites (company_id, name, url, monitor_availability, monitor_tls, collect_dns, "
            "collect_domain_expiry, next_check_at) VALUES (%s, %s, %s, 1, 1, 1, 1, %s)",
            (COMPANY_A, name, f"https://{name.replace('_', '-')}.example.com", due),
        )
    for name, due in (("never_checked", "initial"), ("overdue", overdue)):
        checks.add(
            "INSERT INTO website_check_jobs (website_id, check_type, status, attempt_count, last_error, idempotency_key) "
            "VALUES (%s, 'website', 'failed', 3, 'Website check timed out', %s)",
            (sites[name], f"website:{sites[name]}:{due}"),
        )

    async def address(url: str) -> tuple[str, int, list[str]]:
        host = url.removeprefix("https://")
        if host.startswith("down"):
            raise ValueError("Website hostname could not be resolved")
        return host, 443, ["203.0.113.10"]

    async def certificate(*_args: Any) -> dict[str, Any]:
        return {"status": "valid", "source": "tls-handshake", "expires_at": now + timedelta(days=60)}

    async def registration(_host: str) -> dict[str, Any]:
        return {"status": "available", "source": "rdap", "expires_at": now + timedelta(days=200)}

    async def records(host: str) -> dict[str, Any]:
        return {"source": "recursive-dns", "coverage": "public lookup",
                "records": [{"name": f"{host}.", "type": "A", "values": ["203.0.113.10"]}]}

    async def available(*_args: Any) -> int:
        return 200

    website_monitoring.validate_public_url = address
    website_monitoring.inspect_certificate = certificate
    website_monitoring.lookup_domain_expiry = registration
    website_monitoring.lookup_dns = records
    website_monitoring.fetch_availability = available

    await repo.enqueue_check(sites["new"])
    lease = {"now": now, "lease_seconds": 60, "limit": 10, "company_limit": 10}
    first = await checks.note("claimed_first", repo.claim_jobs(owner="one", **lease))
    second = await checks.note("claimed_second", repo.claim_jobs(owner="two", **lease))
    checks.answers["claimed_first"], checks.answers["claimed_second"] = len(first), len(second)
    checks.database.execute("DELETE FROM website_check_jobs WHERE website_id = %s", (sites["new"],))

    for _turn in range(5):
        await checks.note("worker", WebsiteCheckWorker().run_once())
        await asyncio.sleep(1)  # The times that tell one check from the next are whole seconds.
    checks.answers["sites"] = {
        name: checks.database.execute(
            "SELECT last_http_status, certificate_status, last_failure_message, "
            "next_check_at > %s AS next_check_planned, "
            "(SELECT COUNT(*) FROM website_check_jobs j WHERE j.website_id = w.id AND j.status = 'completed') AS checks "
            "FROM websites w WHERE id = %s", (now + timedelta(hours=23), site),
        )[0]
        for name, site in sites.items()
    }


async def _call_recording_time(checks: Checks) -> None:
    """Billable call time is totalled, invoiced once, and un-billed like time on a reply."""
    from app.repositories import tickets
    from app.services import invoice_generator, scheduled_task_preview, unbill_time_entries

    os.environ["XERO_BILLABLE_STATUSES"] = "probe-billable"
    labour = checks.add("INSERT INTO ticket_labour_types (code, name, rate) VALUES ('CALL', 'Phone support', 2)")
    add_ticket = (
        "INSERT INTO tickets (company_id, subject, status, priority, xero_invoice_number) "
        "VALUES (%s, 'Calls', 'probe-billable', 'normal', %s)"
    )
    ticket = checks.add(add_ticket, (COMPANY_A, None))
    invoiced_ticket = checks.add(add_ticket, (COMPANY_A, "OLD-1"))
    checks.add(
        "INSERT INTO ticket_replies (ticket_id, author_id, body, minutes_spent, is_billable, labour_type_id) "
        "VALUES (%s, %s, 'Work', 30, 1, %s)", (ticket, USER, labour),
    )
    calls = [
        checks.add(
            "INSERT INTO call_recordings (file_path, file_name, call_date, linked_ticket_id, minutes_spent, is_billable, "
            "labour_type_id) VALUES ('/calls', %s, '2026-01-01', %s, %s, %s, %s)",
            (f"{number}.wav", linked, minutes, billable, labour),
        )
        for number, (linked, minutes, billable) in enumerate([(ticket, 45, 1), (ticket, 10, 0), (invoiced_ticket, 20, 1)])
    ]
    totals = await checks.note("call_totals", tickets.get_time_totals_by_ticket_ids([ticket]))
    checks.answers["call_totals"] = totals[ticket]
    checks.answers["call_filter_minutes"] = (await tickets.get_automation_filter_context(ticket))["billable_minutes"]
    preview = await scheduled_task_preview._preview_generate_invoice(COMPANY_A, {})
    checks.answers["call_preview"] = [(item["id"] == ticket, item["minutes"]) for item in preview["items"]]
    invoice = await checks.note("call_invoice", invoice_generator.generate_invoice(COMPANY_A))
    checks.answers["call_invoice_quantity"] = checks.one(
        "SELECT SUM(quantity) FROM invoice_lines WHERE invoice_id = %s", (invoice["invoice_id"],)
    )
    checks.answers["call_billed"] = checks.database.execute(
        "SELECT minutes_billed, reply_id IS NOT NULL AS reply, call_recording_id = %s AS recording "
        "FROM ticket_billed_time_entries WHERE ticket_id = %s ORDER BY id", (calls[0], ticket),
    )
    checks.database.execute(
        "UPDATE tickets SET status = 'probe-billable', xero_invoice_number = NULL WHERE id = %s", (ticket,)
    )
    await checks.note("call_invoice_repeat", invoice_generator.generate_invoice(COMPANY_A))
    target = checks.add(add_ticket, (COMPANY_B, None))
    sources = [checks.add(add_ticket, (COMPANY_B, None)) for _number in range(2)]
    checks.add(
        "INSERT INTO ticket_replies (ticket_id, author_id, body, minutes_spent, is_billable) VALUES (%s, %s, 'Work', 5, 1)",
        (sources[0], USER),
    )
    for number, (linked, minutes) in enumerate([(target, 1), (sources[0], 10), (sources[1], 20), (sources[1], None)]):
        checks.add(
            "INSERT INTO call_recordings (file_path, file_name, call_date, linked_ticket_id, minutes_spent, is_billable) "
            "VALUES ('/calls', %s, '2026-01-02', %s, %s, 1)", (f"merge-{number}.wav", linked, minutes),
        )
    checks.answers["merge_time_entries"] = [await tickets.count_time_entries(source) for source in sources]
    await tickets.merge_tickets([target, *sources], target)
    totals = await tickets.get_time_totals_by_ticket_ids([target, *sources])
    checks.answers["merge_totals"] = {"target": totals.pop(target), "sources": totals}
    checks.answers["merge_calls"] = checks.one("SELECT COUNT(*) FROM call_recordings WHERE linked_ticket_id = %s", (target,))
    await checks.note("call_unbill", unbill_time_entries.unbill_time_entries(COMPANY_A))
    checks.answers["call_billable_left"] = [
        checks.one(
            "SELECT COUNT(*) FROM call_recordings cr JOIN tickets t ON t.id = cr.linked_ticket_id "
            "WHERE cr.is_billable = 1 AND t.company_id = %s", (company,),
        )
        for company in (COMPANY_A, COMPANY_B)
    ]


async def _backup_discovery(checks: Checks) -> None:
    """A server's hourly backup check, from asking for it to its jobs being listed, changed and replaced."""
    import base64
    import gzip

    from app.repositories import backup_jobs as jobs_repo, rmm as rmm_repo, rmm_backups as repo
    from app.services import backup_jobs, rmm_backups as service

    # Tables made before the server's default changed keep another collation than newer ones.
    for table in ("assets", "backup_jobs", "companies"):
        checks.database.execute(f"ALTER TABLE {table} CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci")
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    agent_id = checks.add(
        "INSERT INTO rmm_agents (agent_uid, company_id, asset_id, hostname, os, os_version, status, auth_token_hash, "
        "auth_token_prefix, last_seen_utc) VALUES ('backup-agent', %s, %s, 'SERVER01', 'windows', 'Windows Server 2022', "
        "'active', 'backup-agent', 'backup', %s)", (COMPANY_A, ASSET, now),
    )
    agent = await rmm_repo.get_agent(agent_id)

    async def report(names: list[str], result: str) -> None:
        run_id = await service.queue_scan(await rmm_repo.get_agent(agent_id), user_id=USER)
        payload = {"products": [{"key": "veeam", "lists_all": True}], "jobs": [
            {"product": "veeam", "id": name, "name": name, "run": {"ended": now.isoformat() + "Z", "result": result}} for name in names]}
        line = service.MARKER + base64.b64encode(gzip.compress(json.dumps(payload).encode())).decode()
        checks.answers.setdefault("backup_notes", []).append(
            await service.capture(agent, {"id": run_id, "run_source": service.RUN_SOURCE}, line))
        checks.database.execute("UPDATE rmm_script_runs SET status = 'completed', completed_at = %s WHERE id = %s", (now, run_id))

    old = await backup_jobs.create_job(company_id=COMPANY_A, name="Script job")
    await service.tick()
    checks.answers["backup_queued"] = checks.one("SELECT COUNT(*) FROM rmm_script_runs WHERE run_source = 'backup_scan'")
    checks.database.execute("UPDATE rmm_script_runs SET status = 'completed' WHERE run_source = 'backup_scan'")
    await report(["Nightly", "Weekly"], "failed")
    await report(["Nightly"], "success")
    found = {job["name"]: job for job in await jobs_repo.list_jobs(company_id=COMPANY_A) if job["source"]}
    checks.answers["backup_jobs"] = {
        name: [job["source"]["last_result"], bool(job["source"]["missing_since"]), job["alert_no_success_days"]]
        for name, job in found.items()
    }
    nightly = found["SERVER01: Nightly"]["id"]
    for active in (False, True):
        await backup_jobs.update_job(nightly, is_active=active)
    replaced = await checks.note("backup_replace", service.replace_existing(nightly, old["id"]))
    checks.answers["backup_replace"] = [replaced["name"], bool(replaced["source"])] if isinstance(replaced, dict) else replaced
    checks.answers["backup_event"] = checks.one("SELECT status FROM backup_job_events WHERE backup_job_id = %s", (old["id"],))
    weekly = found["SERVER01: Weekly"]["id"]
    archived = [await backup_jobs.archive_job(weekly), await backup_jobs.restore_job(weekly)]
    checks.answers["backup_archive"] = [[bool(job["archived_at"]), job["is_active"]] for job in archived]
    await backup_jobs.archive_job(weekly)
    checks.answers["backup_archived_hidden"] = weekly not in [job["id"] for job in await jobs_repo.list_jobs(company_id=COMPANY_A)]
    await backup_jobs.delete_job(weekly)
    await report(["Nightly", "Weekly"], "success")
    await service.save_settings(enabled=True, alert_no_success_days=5, user_id=USER)
    await service.save_settings(enabled=False, alert_no_success_days=None, user_id=USER)
    checks.answers["backup_settings"] = await service.get_settings()
    section = await service.for_device(await rmm_repo.get_agent(agent_id))
    checks.answers["backup_section"] = [len(section["jobs"]), section["problems"]]
    checks.answers["backup_runs_kept"] = checks.one("SELECT COUNT(*) FROM rmm_script_runs WHERE run_source = 'backup_scan'")
    await repo.release_other_companies(agent_id, COMPANY_B, now)
    checks.answers["backup_released"] = checks.one("SELECT COUNT(*) FROM backup_job_sources WHERE agent_id IS NULL")


async def _proxmox_backups(checks: Checks) -> None:
    """Which Linux devices are Proxmox VE hosts, and a guest moving from one node to the other."""
    import base64
    import gzip

    from app.repositories import backup_jobs as jobs_repo, rmm as rmm_repo, rmm_backups as repo
    from app.services import rmm_backups as service

    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    nodes = []
    for asset, name, details in ((ASSET, "PVE01", {"proxmox": {"version": "8.4"}}), (OTHER_ASSET, "PVE02", {"proxmox": {"version": "8.4"}}),
                                 (None, "LINUX01", {"disks": ["proxmox"]})):
        agent_id = checks.add(
            "INSERT INTO rmm_agents (agent_uid, company_id, asset_id, hostname, os, status, auth_token_hash, auth_token_prefix, "
            "last_seen_utc) VALUES (%s, %s, %s, %s, 'linux', 'active', %s, 'pve', %s)", (name, COMPANY_B, asset, name, name, now))
        checks.database.execute("INSERT INTO rmm_device_inventory (agent_id, os_name, collected_at, updated_at, details_json) "
                                "VALUES (%s, 'Debian GNU/Linux', %s, %s, %s)", (agent_id, now, now, json.dumps(details)))
        nodes.append(await rmm_repo.get_agent(agent_id))
    checks.answers["proxmox_hosts"] = [row["hostname"] for row in await repo.list_devices(company_id=COMPANY_B)]
    for node in nodes[:2]:
        payload = {"products": [{"key": "proxmox", "lists_all": True}], "jobs": [
            {"product": "proxmox", "id": "cluster/100", "name": "DC01", "run": {"ended": now.isoformat() + "Z", "result": "success"}}]}
        line = service.MARKER + base64.b64encode(gzip.compress(json.dumps(payload).encode())).decode()
        await service.capture(node, {"run_source": service.RUN_SOURCE}, line)
    checks.answers["proxmox_jobs"] = [[job["name"], job["source"]["last_result"]] for job in await jobs_repo.list_jobs(company_id=COMPANY_B)]

    # The third is a backup server that holds the guest's backup and another one.
    server = nodes[2]
    checks.database.execute("INSERT INTO rmm_device_software (agent_id, name) VALUES (%s, 'proxmox-backup-server')", (server["id"],))
    checks.answers["backup_servers"] = [row["hostname"] for row in await repo.list_devices(company_id=COMPANY_B, agent_id=int(server["id"]))]
    ended = (now - timedelta(hours=3)).isoformat() + "Z"
    for agent, product, jobs in (
            (nodes[1], "proxmox", [{"id": "cluster/100", "name": "DC01", "snapshots": ["main||vm/100/a"]}]),
            (server, "pbs_backup", [{"id": f"main//vm/{vmid}", "name": f"VM {vmid}", "place": "main", "since": ended,
                                     "snapshots": [f"main||vm/{vmid}/a"]} for vmid in (100, 101)])):
        payload = {"products": [{"key": product}], "jobs": [
            {**job, "product": product, "run": {"ended": ended, "result": "success"}} for job in jobs]}
        line = service.MARKER + base64.b64encode(gzip.compress(json.dumps(payload).encode())).decode()
        await service.capture(agent, {"run_source": service.RUN_SOURCE}, line)
    checks.answers["stored_backups"] = [[job["name"], job["source"]["stored_on"]] for job in await jobs_repo.list_jobs(company_id=COMPANY_B)]


async def _main(report: Path) -> None:
    from app.core.database import db

    database = Database(
        host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT") or 3306), user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"], database=os.environ["DB_NAME"], charset="utf8mb4",
    )
    _rows(database)
    await db.connect()
    checks = Checks(database)
    await _removals(checks)
    await _new_rows(checks)
    await _opt_outs(checks)
    await _website_checks(checks)
    await _call_recording_time(checks)
    await _backup_discovery(checks)
    await _proxmox_backups(checks)
    report.write_text(json.dumps(checks.answers, default=str))


if __name__ == "__main__":
    asyncio.run(_main(Path(sys.argv[1])))
    os._exit(0)
