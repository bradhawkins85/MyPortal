"""Read-only lookups for AI reports (:mod:`app.services.ai_insights`).

Every function returns a bounded number of rows and only the columns a report
needs. Passwords, tokens and network credentials are never read.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Sequence

from app.core.database import db

_OPEN = "t.closed_at IS NULL AND LOWER(COALESCE(t.status, '')) NOT IN ('closed', 'resolved') "
_TICKET = (
    "SELECT t.id, t.ticket_number, t.subject, t.description, t.status, t.priority, t.category, t.company_id, "
    "t.requester_id, t.assigned_user_id, t.created_at, t.updated_at, t.closed_at, t.ai_summary, t.resolution_steps, "
    "t.billed_at, t.xero_invoice_number, c.name AS company_name, u.first_name AS technician_first_name, "
    "u.last_name AS technician_last_name "
    "FROM tickets t LEFT JOIN companies c ON c.id = t.company_id LEFT JOIN users u ON u.id = t.assigned_user_id "
    "WHERE t.merged_into_ticket_id IS NULL "
)


async def _all(sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in await db.fetch_all(sql, tuple(params)) or []]


def _marks(values: Sequence[Any]) -> str:
    return ", ".join(["%s"] * len(values))


# --- tickets ---------------------------------------------------------------

async def open_tickets(*, company_id: int | None = None, technician_id: int | None = None, limit: int = 60) -> list[dict[str, Any]]:
    sql, params = _TICKET + "AND " + _OPEN, []
    if company_id is not None:
        sql += "AND t.company_id = %s "
        params.append(company_id)
    if technician_id is not None:
        sql += "AND t.assigned_user_id = %s "
        params.append(technician_id)
    sql += (
        "ORDER BY CASE LOWER(COALESCE(t.priority, '')) WHEN 'urgent' THEN 0 WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
        "WHEN 'normal' THEN 2 ELSE 3 END, t.updated_at DESC LIMIT %s"
    )
    return await _all(sql, [*params, limit])


async def tickets_created_since(since: datetime, *, company_id: int | None = None, limit: int = 80) -> list[dict[str, Any]]:
    sql, params = _TICKET + "AND t.created_at >= %s ", [since]
    if company_id is not None:
        sql += "AND t.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY t.created_at DESC LIMIT %s", [*params, limit])


async def tickets_closed_since(since: datetime, *, company_id: int | None = None, limit: int = 80) -> list[dict[str, Any]]:
    sql, params = _TICKET + "AND t.closed_at >= %s ", [since]
    if company_id is not None:
        sql += "AND t.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY t.closed_at DESC LIMIT %s", [*params, limit])


async def tickets_updated_since(since: datetime, *, limit: int = 60) -> list[dict[str, Any]]:
    return await _all(_TICKET + "AND t.updated_at >= %s ORDER BY t.updated_at DESC LIMIT %s", (since, limit))


async def last_replies(ticket_ids: Sequence[int], *, public_only: bool) -> dict[int, dict[str, Any]]:
    """The newest reply on each ticket."""

    if not ticket_ids:
        return {}
    rows = await _all(
        "SELECT r.ticket_id, r.author_id, r.body, r.is_internal, r.created_at FROM ticket_replies r WHERE r.id IN ("
        "SELECT MAX(id) FROM ticket_replies WHERE (%s = 0 OR is_internal = 0) AND ticket_id IN ("
        + _marks(ticket_ids) + ") GROUP BY ticket_id)",  # nosec B608 - only placeholders are added
        [int(public_only), *ticket_ids],
    )
    return {int(row["ticket_id"]): row for row in rows}


async def ticket_counts(company_id: int, since: datetime) -> dict[str, Any]:
    rows = await _all(
        "SELECT COUNT(*) AS created_count, "
        "SUM(CASE WHEN LOWER(COALESCE(priority, '')) IN ('urgent', 'critical', 'high') THEN 1 ELSE 0 END) AS high_count "
        "FROM tickets WHERE company_id = %s AND merged_into_ticket_id IS NULL AND created_at >= %s",
        (company_id, since),
    )
    closed = await _all(
        "SELECT COUNT(*) AS closed_count FROM tickets WHERE company_id = %s AND merged_into_ticket_id IS NULL "
        "AND closed_at >= %s", (company_id, since),
    )
    still_open = await _all(
        "SELECT COUNT(*) AS open_count FROM tickets t WHERE t.company_id = %s AND t.merged_into_ticket_id IS NULL "
        "AND t.closed_at IS NULL AND LOWER(COALESCE(t.status, '')) NOT IN ('closed', 'resolved')", (company_id,),
    )
    return {**(rows[0] if rows else {}), **(closed[0] if closed else {}), **(still_open[0] if still_open else {})}


async def ticket_volume_by_company(since: datetime, before: datetime | None = None) -> dict[int, int]:
    sql, params = (
        "SELECT company_id, COUNT(*) AS total FROM tickets WHERE company_id IS NOT NULL AND merged_into_ticket_id IS NULL "
        "AND created_at >= %s ", [since],
    )
    if before is not None:
        sql += "AND created_at < %s "
        params.append(before)
    return {int(row["company_id"]): int(row["total"]) for row in await _all(sql + "GROUP BY company_id", params)}


async def open_by_company() -> dict[int, int]:
    rows = await _all(
        "SELECT t.company_id, COUNT(*) AS total FROM tickets t WHERE t.company_id IS NOT NULL "
        "AND t.merged_into_ticket_id IS NULL AND t.closed_at IS NULL "
        "AND LOWER(COALESCE(t.status, '')) NOT IN ('closed', 'resolved') GROUP BY t.company_id"
    )
    return {int(row["company_id"]): int(row["total"]) for row in rows}


async def tasks(ticket_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT task_name, is_completed FROM ticket_tasks WHERE ticket_id = %s ORDER BY sort_order, id LIMIT 50", (ticket_id,)
    )


async def time_on_tickets(ticket_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    if not ticket_ids:
        return {}
    rows = await _all(
        "SELECT ticket_id, SUM(COALESCE(minutes_spent, 0)) AS minutes, "
        "SUM(CASE WHEN is_billable = 1 THEN COALESCE(minutes_spent, 0) ELSE 0 END) AS billable_minutes, "
        "COUNT(*) AS reply_count FROM ticket_replies WHERE ticket_id IN (" + _marks(ticket_ids) + ") GROUP BY ticket_id",  # nosec B608 - only placeholders are added
        ticket_ids,
    )
    return {int(row["ticket_id"]): row for row in rows}


async def large_time_entries(since: datetime, minutes: int, *, limit: int = 30) -> list[dict[str, Any]]:
    return await _all(
        "SELECT r.id, r.ticket_id, r.minutes_spent, r.is_billable, r.created_at, r.body, t.subject, t.ticket_number, "
        "t.company_id, t.requester_id, c.name AS company_name FROM ticket_replies r JOIN tickets t ON t.id = r.ticket_id "
        "LEFT JOIN companies c ON c.id = t.company_id WHERE r.created_at >= %s AND r.minutes_spent >= %s "
        "ORDER BY r.minutes_spent DESC LIMIT %s",
        (since, minutes, limit),
    )


async def closed_unbilled(since: datetime, before: datetime, *, limit: int = 60) -> list[dict[str, Any]]:
    """Closed tickets with billable time that was never invoiced."""

    return await _all(
        "SELECT t.id, t.ticket_number, t.subject, t.company_id, t.requester_id, t.closed_at, c.name AS company_name, "
        "SUM(COALESCE(r.minutes_spent, 0)) AS minutes FROM tickets t JOIN ticket_replies r ON r.ticket_id = t.id "
        "LEFT JOIN companies c ON c.id = t.company_id WHERE t.closed_at >= %s AND t.closed_at < %s AND t.billed_at IS NULL "
        "AND t.xero_invoice_number IS NULL AND t.merged_into_ticket_id IS NULL AND r.is_billable = 1 AND r.minutes_spent > 0 "
        "GROUP BY t.id, t.ticket_number, t.subject, t.company_id, t.requester_id, t.closed_at, c.name "
        "ORDER BY minutes DESC LIMIT %s",
        (since, before, limit),
    )


async def attachments(ticket_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT original_filename, mime_type, file_size FROM ticket_attachments WHERE ticket_id = %s ORDER BY id LIMIT 30",
        (ticket_id,),
    )


async def appointments_between(start: datetime, end: datetime, *, technician_id: int | None = None) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT a.id, a.ticket_id, a.company_id, a.kind, a.starts_at, a.ends_at, a.location, t.subject, t.requester_id, "
        "c.name AS company_name, u.first_name AS technician_first_name, u.last_name AS technician_last_name "
        "FROM appointments a LEFT JOIN tickets t ON t.id = a.ticket_id LEFT JOIN companies c ON c.id = a.company_id "
        "LEFT JOIN users u ON u.id = a.technician_user_id WHERE a.starts_at >= %s AND a.starts_at < %s "
        "AND LOWER(COALESCE(a.status, '')) <> 'cancelled' ", [start, end],
    )
    if technician_id is not None:
        sql += "AND a.technician_user_id = %s "
        params.append(technician_id)
    return await _all(sql + "ORDER BY a.starts_at LIMIT 40", params)


async def csat(since: datetime, *, company_id: int | None = None, limit: int = 80) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT s.id, s.ticket_id, s.company_id, s.rating, s.comment, s.responded_at, s.follow_up_status, t.subject, "
        "t.category, t.requester_id, c.name AS company_name FROM ticket_csat_surveys s JOIN tickets t ON t.id = s.ticket_id "
        "LEFT JOIN companies c ON c.id = s.company_id WHERE s.status = 'responded' AND s.responded_at >= %s ", [since],
    )
    if company_id is not None:
        sql += "AND s.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY s.rating, s.responded_at DESC LIMIT %s", [*params, limit])


# --- knowledge ---------------------------------------------------------------

async def articles(*, limit: int = 400) -> list[dict[str, Any]]:
    return await _all(
        "SELECT id, slug, title, summary, updated_at, review_due_at, lifecycle_status FROM knowledge_base_articles "
        "WHERE is_published = 1 ORDER BY updated_at LIMIT %s", (limit,),
    )


async def article_texts(article_ids: Sequence[int]) -> dict[int, str]:
    if not article_ids:
        return {}
    rows = await _all(
        "SELECT id, content FROM knowledge_base_articles WHERE id IN (" + _marks(article_ids) + ")", article_ids  # nosec B608 - only placeholders are added
    )
    return {int(row["id"]): str(row["content"] or "") for row in rows}


async def low_rated_answers(since: datetime, *, limit: int = 40) -> list[dict[str, Any]]:
    """Agent questions whose answers people rated as not helpful (emails already redacted)."""

    return await _all(
        "SELECT o.id, o.query_redacted AS question, f.reason, f.comment, f.created_at FROM ai_outputs o "
        "JOIN ai_output_feedback f ON f.response_id = o.id WHERE o.feature = 'agent' AND f.rating = 'down' "
        "AND o.query_redacted IS NOT NULL AND f.created_at >= %s ORDER BY f.created_at DESC LIMIT %s",
        (since, limit),
    )


# --- monitoring ---------------------------------------------------------------

async def failing_checks(*, company_id: int | None = None, limit: int = 80) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT s.check_id, s.agent_id, s.status, s.value_text, s.problem_since, s.ticket_id, k.name AS check_name, "
        "k.check_type, g.hostname, g.asset_id, g.company_id, c.name AS company_name FROM rmm_check_states s "
        "JOIN rmm_checks k ON k.id = s.check_id JOIN rmm_agents g ON g.id = s.agent_id "
        "LEFT JOIN companies c ON c.id = g.company_id WHERE s.problem_since IS NOT NULL AND g.status = 'active' ", [],
    )
    if company_id is not None:
        sql += "AND g.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY s.problem_since DESC LIMIT %s", [*params, limit])


async def uptime_alerts(since: datetime, *, limit: int = 40) -> list[dict[str, Any]]:
    return await _all(
        "SELECT id, monitor_name, monitor_type, status, reason, message, duration_seconds, occurred_at, acknowledged_at "
        "FROM uptimekuma_alerts WHERE occurred_at >= %s ORDER BY occurred_at DESC LIMIT %s", (since, limit),
    )


async def threats(since: datetime, *, company_id: int | None = None, limit: int = 40) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT d.id, d.company_id, d.threat_name, d.severity, d.status, d.detected_at, d.ticket_id, d.resolved_at, "
        "v.hostname, v.asset_id, c.name AS company_name FROM defender_detections d JOIN tray_devices v ON v.id = d.tray_device_id "
        "LEFT JOIN companies c ON c.id = d.company_id WHERE d.detected_at >= %s ", [since],
    )
    if company_id is not None:
        sql += "AND d.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY d.detected_at DESC LIMIT %s", [*params, limit])


async def findings(*, limit: int = 60) -> list[dict[str, Any]]:
    return await _all(
        "SELECT id, category, severity, title, summary, recommendation, company_ids_json, occurrences, first_seen_at, "
        "last_seen_at FROM rmm_findings WHERE is_active = 1 AND status = 'open' ORDER BY CASE severity WHEN 'critical' THEN 0 "
        "WHEN 'high' THEN 1 WHEN 'warning' THEN 2 WHEN 'medium' THEN 2 ELSE 3 END, last_seen_at DESC LIMIT %s", (limit,),
    )


async def missing_updates(*, company_id: int | None = None, limit: int = 80) -> list[dict[str, Any]]:
    """Missing Windows updates, grouped so one update on many computers is one row."""

    sql, params = (
        "SELECT w.kb, MIN(w.title) AS title, MIN(w.severity) AS severity, MIN(w.classification) AS classification, "
        "MIN(w.released_on) AS released_on, COUNT(DISTINCT w.agent_id) AS device_count, "
        "COUNT(DISTINCT g.company_id) AS company_count FROM rmm_windows_updates w JOIN rmm_agents g ON g.id = w.agent_id "
        "WHERE g.status = 'active' AND COALESCE(w.is_hidden, 0) = 0 AND COALESCE(w.is_optional, 0) = 0 ", [],
    )
    if company_id is not None:
        sql += "AND g.company_id = %s "
        params.append(company_id)
    return await _all(sql + "GROUP BY w.kb, w.update_id ORDER BY device_count DESC LIMIT %s", [*params, limit])


async def vulnerabilities(*, company_id: int | None = None, limit: int = 60) -> list[dict[str, Any]]:
    """Open vulnerabilities by software, worst first; known-exploited ones come before the rest."""

    sql, params = (
        "SELECT f.vendor, f.product, COUNT(DISTINCT f.agent_id) AS device_count, COUNT(DISTINCT f.cve_id) AS cve_count, "
        "COUNT(DISTINCT f.company_id) AS company_count, MAX(v.cvss_score) AS worst_score, "
        "COUNT(DISTINCT k.cve_id) AS exploited_count, MAX(CASE WHEN k.known_ransomware = 1 THEN 1 ELSE 0 END) AS ransomware, "
        "MIN(k.due_date) AS fix_by, MIN(f.first_seen_at) AS first_seen_at FROM vuln_findings f "
        "JOIN vuln_cves v ON v.cve_id = f.cve_id LEFT JOIN vuln_kev k ON k.cve_id = f.cve_id WHERE f.status = 'open' ", [],
    )
    if company_id is not None:
        sql += "AND f.company_id = %s "
        params.append(company_id)
    return await _all(
        sql + "GROUP BY f.vendor, f.product ORDER BY exploited_count DESC, worst_score DESC, device_count DESC LIMIT %s",
        [*params, limit],
    )


async def device_health(*, company_id: int | None = None, limit: int = 400) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT i.agent_id, i.asset_id, i.company_id, i.hostname, i.manufacturer, i.model, i.os_name, i.os_version, "
        "i.disk_total_bytes, i.system_disk_free_bytes, i.ram_bytes, i.last_boot_at, i.received_at, "
        "a.warranty_end_date, a.first_seen_at, a.approx_age, a.cpu_release_date, c.name AS company_name "
        "FROM rmm_device_inventory i JOIN rmm_agents g ON g.id = i.agent_id LEFT JOIN assets a ON a.id = i.asset_id "
        "LEFT JOIN companies c ON c.id = i.company_id WHERE g.status = 'active' ", [],
    )
    if company_id is not None:
        sql += "AND i.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY i.system_disk_free_bytes LIMIT %s", [*params, limit])


async def tickets_per_asset(since: datetime) -> dict[int, int]:
    rows = await _all(
        "SELECT l.asset_id, COUNT(DISTINCT t.id) AS total FROM ticket_assets l JOIN tickets t ON t.id = l.ticket_id "
        "WHERE t.created_at >= %s GROUP BY l.asset_id", (since,),
    )
    return {int(row["asset_id"]): int(row["total"]) for row in rows}


async def backup_events(since: date, *, company_id: int | None = None) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT e.backup_job_id, e.event_date, e.status, e.status_message, j.name AS job_name, j.description, j.company_id, "
        "c.name AS company_name FROM backup_job_events e JOIN backup_jobs j ON j.id = e.backup_job_id "
        "LEFT JOIN companies c ON c.id = j.company_id WHERE j.is_active = 1 AND j.archived_at IS NULL AND e.event_date >= %s ", [since],
    )
    if company_id is not None:
        sql += "AND j.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY e.event_date DESC LIMIT 3000", params)


# --- security and changes -------------------------------------------------------

async def failed_best_practices(company_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT check_id, check_name, details, run_at, remediation_status, affected_accounts, notes "
        "FROM m365_best_practice_results WHERE company_id = %s AND status = 'fail' ORDER BY check_name LIMIT 80", (company_id,),
    )


async def failed_cis(company_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT benchmark_category, check_id, check_name, details, run_at FROM cis_benchmark_results "
        "WHERE company_id = %s AND status = 'fail' ORDER BY check_id LIMIT 80", (company_id,),
    )


async def upcoming_changes(since: datetime, *, limit: int = 40) -> list[dict[str, Any]]:
    return await _all(
        "SELECT r.id, r.company_id, r.title, r.description, r.change_type, r.risk, r.impact, r.rollback_plan, r.planned_start, "
        "r.planned_end, r.asset_ids_json, r.status, c.name AS company_name FROM change_requests r "
        "LEFT JOIN companies c ON c.id = r.company_id WHERE r.completed_at IS NULL "
        "AND LOWER(COALESCE(r.status, '')) NOT IN ('completed', 'cancelled', 'rejected') "
        "AND (r.planned_end IS NULL OR r.planned_end >= %s) ORDER BY r.planned_start LIMIT %s", (since, limit),
    )


async def finished_changes(since: datetime, *, limit: int = 40) -> list[dict[str, Any]]:
    return await _all(
        "SELECT id, company_id, title, change_type, risk, status, outcome, completed_at FROM change_requests "
        "WHERE completed_at >= %s ORDER BY completed_at DESC LIMIT %s", (since, limit),
    )


async def continuity_plans(company_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT p.id, p.title, p.plan_type, p.status, p.last_reviewed_at, p.content FROM business_continuity_plans p "
        "WHERE EXISTS (SELECT 1 FROM business_continuity_plan_permissions x WHERE x.plan_id = p.id AND x.company_id = %s) "
        "ORDER BY p.id LIMIT 10", (company_id,),
    )


# --- customers and business -------------------------------------------------------

async def companies() -> list[dict[str, Any]]:
    return await _all(
        "SELECT id, name, is_vip FROM companies WHERE COALESCE(archived, 0) = 0 AND COALESCE(is_demo, 0) = 0 ORDER BY name"
    )


async def assets(company_id: int, *, limit: int = 300) -> list[dict[str, Any]]:
    return await _all(
        "SELECT id, name, type, asset_type, os_name, serial_number, location, criticality, warranty_end_date, cpu_name, ram_gb, "
        "owner, last_sync FROM assets WHERE company_id = %s AND archived_at IS NULL "
        "ORDER BY CASE LOWER(COALESCE(criticality, '')) WHEN 'critical' THEN 0 WHEN 'high' THEN 1 ELSE 2 END, name LIMIT %s",
        (company_id, limit),
    )


async def expiring_warranties(until: date, *, company_id: int | None = None, limit: int = 80) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT a.id, a.name, a.asset_type, a.os_name, a.warranty_end_date, a.approx_age, a.cpu_release_date, a.company_id, "
        "c.name AS company_name FROM assets a LEFT JOIN companies c ON c.id = a.company_id WHERE a.archived_at IS NULL "
        "AND a.warranty_end_date IS NOT NULL AND a.warranty_end_date <= %s ", [until],
    )
    if company_id is not None:
        sql += "AND a.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY a.warranty_end_date DESC LIMIT %s", [*params, limit])


async def network_devices(company_id: int, *, limit: int = 100) -> list[dict[str, Any]]:
    return await _all(
        "SELECT d.id, d.hostname, d.vendor, d.ip_address, d.open_ports, d.description, d.last_seen_at, d.state, y.name AS device_type "
        "FROM network_devices d LEFT JOIN network_device_types y ON y.id = d.device_type_id WHERE d.company_id = %s "
        "ORDER BY d.last_seen_at DESC LIMIT %s", (company_id, limit),
    )


async def ip_networks(company_id: int) -> list[dict[str, Any]]:
    return await _all("SELECT id, name, cidr, description FROM ip_networks WHERE company_id = %s ORDER BY name LIMIT 40", (company_id,))


async def racks(company_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT r.id, r.name, r.location, r.unit_count, r.description, COUNT(e.id) AS item_count FROM racks r "
        "LEFT JOIN rack_equipment e ON e.rack_id = r.id WHERE r.company_id = %s "
        "GROUP BY r.id, r.name, r.location, r.unit_count, r.description ORDER BY r.name LIMIT 20", (company_id,),
    )


async def websites(company_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT id, name, url, notes, certificate_expires_at, domain_expires_at, last_failure_message FROM websites "
        "WHERE company_id = %s ORDER BY name LIMIT 40", (company_id,),
    )


async def backup_jobs(company_id: int) -> list[dict[str, Any]]:
    return await _all(
        "SELECT r.id, r.name, r.frequency, r.source, r.destinations, r.notes FROM backup_register r "
        "LEFT JOIN backup_jobs j ON j.id = r.backup_job_id WHERE r.company_id = %s AND j.archived_at IS NULL "
        "ORDER BY r.name LIMIT 40", (company_id,),
    )


async def licenses(*, company_id: int | None = None) -> list[dict[str, Any]]:
    """Licences with how many staff they are assigned to."""

    sql, params = (
        "SELECT l.id, l.company_id, l.name, l.platform, l.count, l.expiry_date, l.auto_renew, c.name AS company_name, "
        "(SELECT COUNT(*) FROM staff_licenses s WHERE s.license_id = l.id) AS assigned FROM licenses l "
        "LEFT JOIN companies c ON c.id = l.company_id ", [],
    )
    if company_id is not None:
        sql += "WHERE l.company_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY l.expiry_date LIMIT 500", params)


async def subscriptions_ending(until: date, *, company_id: int | None = None) -> list[dict[str, Any]]:
    sql, params = (
        "SELECT s.id, s.customer_id AS company_id, COALESCE(p.name, s.external_name) AS name, s.quantity, s.unit_price, "
        "s.end_date, s.auto_renew, s.status, c.name AS company_name FROM subscriptions s "
        "LEFT JOIN shop_products p ON p.id = s.product_id LEFT JOIN companies c ON c.id = s.customer_id "
        "WHERE s.status IN ('active', 'pending_renewal') AND s.end_date <= %s ", [until],
    )
    if company_id is not None:
        sql += "AND s.customer_id = %s "
        params.append(company_id)
    return await _all(sql + "ORDER BY s.end_date LIMIT 80", params)


async def quotes(company_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
    return await _all(
        "SELECT q.quote_number, MIN(q.name) AS name, MIN(q.status) AS status, MIN(q.created_at) AS created_at, "
        "MIN(q.notes) AS notes, COUNT(*) AS line_count FROM shop_quotes q WHERE q.company_id = %s "
        "GROUP BY q.quote_number ORDER BY created_at DESC LIMIT %s", (company_id, limit),
    )


async def similar_work(company_id: int | None, words: Sequence[str], *, limit: int = 12) -> list[dict[str, Any]]:
    """Closed tickets whose subject holds one of ``words``, this company's first."""

    if not words:
        return []
    clause = " OR ".join(["LOWER(t.subject) LIKE %s"] * len(words))
    return await _all(
        _TICKET + "AND t.closed_at IS NOT NULL AND (" + clause + ") ORDER BY CASE WHEN t.company_id = %s THEN 0 ELSE 1 END, "
        "t.closed_at DESC LIMIT %s",
        [*("%" + word.lower().replace("%", "").replace("_", "") + "%" for word in words), company_id, limit],
    )


async def staff_summary(company_id: int) -> dict[str, Any]:
    rows = await _all(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN enabled = 1 AND COALESCE(is_ex_staff, 0) = 0 THEN 1 ELSE 0 END) AS active "
        "FROM staff WHERE company_id = %s", (company_id,),
    )
    departments = await _all(
        "SELECT department, COUNT(*) AS total FROM staff WHERE company_id = %s AND enabled = 1 "
        "AND COALESCE(is_ex_staff, 0) = 0 AND department IS NOT NULL AND department <> '' GROUP BY department "
        "ORDER BY total DESC LIMIT 15", (company_id,),
    )
    return {**(rows[0] if rows else {}), "departments": departments}


async def processes(company_id: int | None) -> list[dict[str, Any]]:
    return await _all(
        "SELECT p.id, p.name, p.description, p.company_id FROM process_templates p WHERE p.is_active = 1 "
        "AND (p.company_id IS NULL OR p.company_id = %s) ORDER BY p.name LIMIT 40", (company_id,),
    )


async def process_steps(template_ids: Sequence[int]) -> list[dict[str, Any]]:
    if not template_ids:
        return []
    return await _all(
        # Only placeholders are added to this text.
        "SELECT s.template_id, s.title, s.instructions FROM process_template_steps s JOIN process_templates p "
        "ON p.id = s.template_id AND p.current_version = s.version_number WHERE s.template_id IN (" + _marks(template_ids)  # nosec B608
        + ") ORDER BY s.template_id, s.step_order LIMIT 300",
        template_ids,
    )
