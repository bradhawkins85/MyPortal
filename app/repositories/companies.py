from __future__ import annotations

import html
import re
import unicodedata
from collections import defaultdict
from typing import Any, Iterable, List, Optional, Sequence

from app.core.database import db
from app.core.request_cache import cached_per_request
from app.core.logging import log_info
from app.services.company_domains import normalise_email_domains


_ALLOWED_COMPANY_COLUMNS = frozenset({
    "name", "address", "phone", "is_vip", "syncro_company_id", "xero_id",
    "tacticalrmm_client_id", "hudu_id", "huntress_organization_id",
    "huntress_sat_account_id", "invoice_due_days", "payment_method", "require_po",
    "xero_auto_send_subscription_invoices", "xero_auto_send_product_invoices",
    "offboarding_email_forwarding_enabled", "default_ticket_replies_billable",
    "onedrive_export_site_id", "onedrive_export_site_name", "onedrive_export_drive_id",
    "trello_board_id", "trello_api_key", "trello_token", "csp_tenant_id", "archived",
    "is_demo", "customer_chat_enabled", "tray_chat_enabled", "tray_notifications_enabled",
    "network_device_ticket_alerts_enabled", "tray_setup_tickets_enabled", "defender_enabled",
    "defender_scheduled_scan_type", "defender_scheduled_scan_day",
    "defender_scheduled_scan_time", "defender_auto_ticket_min_severity",
    "defender_auto_ticket_antivirus_off", "defender_auto_ticket_realtime_off",
    "defender_auto_ticket_tamper_off", "defender_auto_ticket_threat_detected",
    "classic_outlook_signatures_enabled", "pending_approval", "rmm_agent_auto_deploy",
    "rustdesk_unattended_access",
    "signature_delivery_mode", "outlook_addin_id", "sso_mode",
})
_ALLOWED_COMPANY_INPUTS = _ALLOWED_COMPANY_COLUMNS | frozenset({"email_domains"})


_HTML_TAG_RE = re.compile(r"<[^>]*>")
_WHITESPACE_RE = re.compile(r"\s+")


def plain_text_company_name(value: Any) -> str:
    """Return a company name reduced to plain, single-line text.

    Names pasted from emails or web pages can carry markup, styled Unicode
    letters (e.g. mathematical bold) or invisible formatting characters.
    Those look right on screen but break searching and ticket matching.
    """
    if value is None:
        return ""
    text = html.unescape(_HTML_TAG_RE.sub(" ", str(value)))
    text = unicodedata.normalize("NFKC", text)
    text = "".join(
        " " if unicodedata.category(char) in {"Zs", "Zl", "Zp", "Cc"} else char
        for char in text
        if unicodedata.category(char) not in {"Cf", "Co", "Cs", "Cn"}
    )
    return _WHITESPACE_RE.sub(" ", text).strip()


def _validate_company_fields(data: dict[str, Any]) -> None:
    unknown = set(data) - _ALLOWED_COMPANY_INPUTS
    if unknown:
        raise ValueError(f"Unsupported company fields: {', '.join(sorted(unknown))}")
    if "name" in data and data["name"] is not None:
        name = plain_text_company_name(data["name"])
        if not name:
            raise ValueError("Company name cannot be empty")
        data["name"] = name


def _normalise_company(row: dict[str, Any]) -> dict[str, Any]:
    normalised = dict(row)
    if "is_vip" in normalised and normalised["is_vip"] is not None:
        normalised["is_vip"] = int(normalised["is_vip"])
    if "id" in normalised and normalised["id"] is not None:
        normalised["id"] = int(normalised["id"])
    if "archived" in normalised and normalised["archived"] is not None:
        normalised["archived"] = int(normalised["archived"])
    if "pending_approval" in normalised and normalised["pending_approval"] is not None:
        normalised["pending_approval"] = int(normalised["pending_approval"])
    if "invoice_due_days" in normalised and normalised["invoice_due_days"] is not None:
        normalised["invoice_due_days"] = int(normalised["invoice_due_days"])
    for field in (
        "xero_auto_send_subscription_invoices",
        "xero_auto_send_product_invoices",
    ):
        if field in normalised and normalised[field] is not None:
            normalised[field] = int(normalised[field])
    if (
        "default_ticket_replies_billable" in normalised
        and normalised["default_ticket_replies_billable"] is not None
    ):
        normalised["default_ticket_replies_billable"] = int(
            normalised["default_ticket_replies_billable"]
        )
    return normalised


async def list_sso_company_ids_for_tenant(tenant_id: str) -> list[int]:
    """Companies with SSO enabled whose effective tenant is *tenant_id*.

    The effective tenant is the company's CSP customer tenant when one is
    mapped, otherwise the tenant the M365 credentials were provisioned in.
    """
    rows = await db.fetch_all(
        """
        SELECT co.id AS company_id
        FROM companies AS co
        LEFT JOIN company_m365_credentials AS cred ON cred.company_id = co.id
        WHERE LOWER(COALESCE(NULLIF(TRIM(co.csp_tenant_id), ''), TRIM(cred.tenant_id))) = LOWER(%s)
          AND co.sso_mode <> 'off'
        ORDER BY co.id
        """,
        (tenant_id.lower(),),
    )
    return [int(row["company_id"]) for row in rows]


async def count_companies() -> int:
    row = await db.fetch_one("SELECT COUNT(*) AS count FROM companies")
    return int(row["count"]) if row else 0


@cached_per_request
async def get_company_by_id(company_id: int) -> Optional[dict[str, Any]]:
    row = await db.fetch_one("SELECT * FROM companies WHERE id = %s", (company_id,))
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def get_company_by_outlook_addin_id(addin_id: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, name FROM companies WHERE outlook_addin_id = %s",
        (addin_id,),
    )
    return dict(row) if row else None


async def list_outlook_addin_ids() -> list[str]:
    """Add-in ids of companies that deliver signatures through the Outlook add-in."""
    rows = await db.fetch_all(
        "SELECT outlook_addin_id FROM companies "
        "WHERE signature_delivery_mode = %s AND outlook_addin_id IS NOT NULL "
        "ORDER BY id",
        ("addin",),
    )
    return [str(row["outlook_addin_id"]) for row in rows if row.get("outlook_addin_id")]


async def get_company_csp_tenant_id(company_id: int) -> str | None:
    row = await db.fetch_one(
        "SELECT csp_tenant_id FROM companies WHERE id = %s",
        (company_id,),
    )
    if not row:
        return None
    value = row.get("csp_tenant_id")
    if not value:
        return None
    tenant_id = str(value).strip()
    return tenant_id or None


async def get_company_by_syncro_id(syncro_company_id: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        "SELECT * FROM companies WHERE syncro_company_id = %s",
        (syncro_company_id,),
    )
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def get_company_by_tactical_id(tactical_client_id: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        "SELECT * FROM companies WHERE tacticalrmm_client_id = %s",
        (tactical_client_id,),
    )
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def get_company_by_hudu_id(hudu_id: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        "SELECT * FROM companies WHERE hudu_id = %s",
        (hudu_id,),
    )
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def get_company_by_huntress_id(huntress_organization_id: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        "SELECT * FROM companies WHERE huntress_organization_id = %s",
        (huntress_organization_id,),
    )
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def get_company_by_trello_board_id(trello_board_id: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        "SELECT * FROM companies WHERE trello_board_id = %s",
        (trello_board_id,),
    )
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def set_trello_oauth_tokens(
    company_id: int,
    *,
    access_token: str | None,
    refresh_token: str | None,
    expires_at: Any,
    member: str | None = None,
) -> None:
    """Store (already encrypted) Trello OAuth 2.0 tokens for a company.

    Passing ``None`` for every value disconnects the company.
    """
    await db.execute(
        "UPDATE companies SET trello_oauth_access_token = %s, "
        "trello_oauth_refresh_token = %s, trello_oauth_expires_at = %s, "
        "trello_oauth_member = %s WHERE id = %s",
        (access_token, refresh_token, expires_at, member, company_id),
    )


async def set_trello_webhook_id(company_id: int, webhook_id: str | None) -> None:
    """Remember (or forget, with ``None``) the company's Trello webhook id."""
    await db.execute(
        "UPDATE companies SET trello_webhook_id = %s WHERE id = %s",
        (webhook_id, company_id),
    )


async def get_company_by_name(name: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        "SELECT * FROM companies WHERE LOWER(name) = LOWER(%s) LIMIT 1",
        (name,),
    )
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def get_company_by_email_domain(domain: str) -> Optional[dict[str, Any]]:
    row = await db.fetch_one(
        """
        SELECT c.*
        FROM company_email_domains AS d
        INNER JOIN companies AS c ON c.id = d.company_id
        WHERE d.domain = %s
        LIMIT 1
        """,
        (domain,),
    )
    if not row:
        return None
    company = _normalise_company(row)
    company["email_domains"] = await get_email_domains_for_company(company["id"])
    return company


async def get_email_domains_for_company(company_id: int) -> list[str]:
    rows = await db.fetch_all(
        "SELECT domain FROM company_email_domains WHERE company_id = %s ORDER BY domain",
        (company_id,),
    )
    return [str(row["domain"]).strip().lower() for row in rows if row.get("domain")]


async def list_email_domains_for_companies(company_ids: Iterable[int]) -> set[str]:
    """Return the lower-cased email domains registered for any of the companies."""
    ids = sorted({int(company_id) for company_id in company_ids})
    if not ids:
        return set()
    placeholders = ", ".join(["%s"] * len(ids))
    rows = await db.fetch_all(
        "SELECT domain FROM company_email_domains"  # nosec B608
        " WHERE company_id IN (" + placeholders + ")",
        tuple(ids),
    )
    return {str(row["domain"]).strip().lower() for row in rows if row.get("domain")}


async def _bulk_email_domains(company_ids: Sequence[int]) -> dict[int, list[str]]:
    if not company_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(company_ids))
    rows = await db.fetch_all(
        f"""
        SELECT company_id, domain
        FROM company_email_domains
        WHERE company_id IN ({placeholders})
        ORDER BY company_id, domain
        """,  # nosec B608
        tuple(company_ids),
    )
    grouped: dict[int, list[str]] = defaultdict(list)
    for row in rows:
        raw_company_id = row.get("company_id")
        domain = row.get("domain")
        if raw_company_id is None or not domain:
            continue
        try:
            company_id = int(raw_company_id)
        except (TypeError, ValueError):
            continue
        grouped[company_id].append(str(domain).strip().lower())
    return grouped


async def list_company_labels_by_ids(company_ids: Iterable[int]) -> List[dict[str, Any]]:
    """Fetch ticket company labels in one query, including archived companies."""
    identifiers = sorted(set(company_ids))
    if not identifiers:
        return []
    placeholders = ", ".join(["%s"] * len(identifiers))
    return list(await db.fetch_all(
        "SELECT id, name FROM companies WHERE id IN (" + placeholders + ")",  # nosec B608
        tuple(identifiers),
    ))


async def list_company_names() -> List[dict[str, Any]]:
    """Return what the company switcher needs for each active company.

    Every page asks for this, so it leaves out settings, tokens and domains.
    """
    return list(await db.fetch_all(
        "SELECT id, name, syncro_company_id FROM companies "
        "WHERE archived = 0 OR archived IS NULL ORDER BY name"
    ))


async def list_companies(include_archived: bool = False) -> List[dict[str, Any]]:
    if include_archived:
        rows = await db.fetch_all("SELECT * FROM companies ORDER BY name")
    else:
        rows = await db.fetch_all("SELECT * FROM companies WHERE archived = 0 OR archived IS NULL ORDER BY name")
    companies = [_normalise_company(row) for row in rows]
    company_ids = [company["id"] for company in companies if company.get("id") is not None]
    domain_lookup = await _bulk_email_domains(company_ids)
    for company in companies:
        company_id = company.get("id")
        if company_id is None:
            company["email_domains"] = []
        else:
            company["email_domains"] = domain_lookup.get(int(company_id), [])
    return companies


async def create_company(**data: Any) -> dict[str, Any]:
    _validate_company_fields(data)
    # Apply to every creation path (including imports), while allowing an
    # explicit opt-out. Updates must keep the admin's saved preference.
    data.setdefault("rmm_agent_auto_deploy", 1)
    log_info("Creating company", name=data.get("name"))
    email_domains = data.pop("email_domains", None) or []
    email_domains = normalise_email_domains(email_domains)
    columns = ", ".join(data.keys())
    placeholders = ", ".join(["%s"] * len(data))
    company_id = await db.execute_returning_lastrowid(
        f"INSERT INTO companies ({columns}) VALUES ({placeholders})",  # nosec B608
        tuple(data.values()),
    )
    if not company_id:
        raise RuntimeError("Failed to create company")
    row = await db.fetch_one(
        "SELECT * FROM companies WHERE id = %s", (company_id,)
    )
    if not row:
        raise RuntimeError("Failed to retrieve created company")
    company = _normalise_company(row)
    log_info("Company created successfully", company_id=company["id"], name=company.get("name"))
    if email_domains:
        await replace_company_email_domains(company["id"], email_domains)
        company["email_domains"] = email_domains
    else:
        company["email_domains"] = []
    return company


async def update_company(company_id: int, **updates: Any) -> dict[str, Any]:
    _validate_company_fields(updates)
    log_info("Updating company", company_id=company_id, fields=list(updates.keys()))
    email_domains: Iterable[str] | None = updates.pop("email_domains", None)
    if not updates:
        company = await get_company_by_id(company_id)
        if not company:
            raise ValueError("Company not found")
        if email_domains is not None:
            normalised = normalise_email_domains(email_domains)
            await replace_company_email_domains(company_id, normalised)
            company["email_domains"] = normalised
        return company

    columns = ", ".join(f"{column} = %s" for column in updates.keys())
    params = list(updates.values()) + [company_id]
    # Columns are produced by the explicit company update allowlist above; values remain bound.
    await db.execute(  # nosec B608
        f"UPDATE companies SET {columns} WHERE id = %s",  # nosec B608
        tuple(params),
    )
    updated = await get_company_by_id(company_id)
    if not updated:
        raise ValueError("Company not found after update")
    if email_domains is not None:
        normalised = normalise_email_domains(email_domains)
        await replace_company_email_domains(company_id, normalised)
        updated["email_domains"] = normalised
    log_info("Company updated successfully", company_id=company_id)
    return updated


async def delete_company(company_id: int) -> None:
    log_info("Deleting company", company_id=company_id)
    # Stop future originates before destructive work begins. Private media and
    # transcripts are erased; immutable attempt/usage rows remain only where
    # financial/audit foreign keys require them.
    await db.execute("UPDATE voice_monitor_endpoints SET enabled=0, consent_granted=0, consent_revoked_at=UTC_TIMESTAMP(6) WHERE company_id=%s", (company_id,))
    await db.execute("UPDATE voice_monitor_attempts SET outcome_status='cancelled', completed_at=COALESCE(completed_at,UTC_TIMESTAMP(6)) WHERE company_id=%s AND completed_at IS NULL", (company_id,))
    await db.execute("DELETE FROM voice_monitor_contents WHERE company_id=%s", (company_id,))
    # Nullify FK references that use SET NULL semantics so existing rows are preserved.
    await db.execute(
        "UPDATE user_sessions SET active_company_id = NULL WHERE active_company_id = %s",
        (company_id,),
    )
    await db.execute(
        "UPDATE users SET company_id = NULL WHERE company_id = %s",
        (company_id,),
    )
    # Delete child records that reference this company and do not have ON DELETE CASCADE.
    # Assets must be removed before staff because ticket_asset rows cascade from assets.
    await db.execute("DELETE FROM assets WHERE company_id = %s", (company_id,))
    # Deleting staff cascades to staff_licenses (via 203_staff_licenses_cascade),
    # staff_verification_codes, staff_custom_fields, and other staff-linked tables.
    await db.execute("DELETE FROM staff WHERE company_id = %s", (company_id,))
    # Remove licenses after staff (and therefore staff_licenses) are gone.
    await db.execute("DELETE FROM licenses WHERE company_id = %s", (company_id,))
    # invoice_lines and related rows cascade when invoices are deleted.
    await db.execute("DELETE FROM invoices WHERE company_id = %s", (company_id,))
    await db.execute(
        "DELETE FROM external_api_settings WHERE company_id = %s", (company_id,)
    )
    await db.execute(
        "DELETE FROM company_app_prices WHERE company_id = %s", (company_id,)
    )
    # office_group_members and group_licenses cascade from office_groups.
    await db.execute("DELETE FROM office_groups WHERE company_id = %s", (company_id,))
    await db.execute(
        "DELETE FROM user_companies WHERE company_id = %s", (company_id,)
    )
    await db.execute(
        "DELETE FROM staff_requests WHERE company_id = %s", (company_id,)
    )
    await db.execute("DELETE FROM companies WHERE id = %s", (company_id,))
    log_info("Company deleted successfully", company_id=company_id)


async def archive_company(company_id: int) -> dict[str, Any]:
    """Archive a company by setting archived = 1."""
    await db.execute("UPDATE companies SET archived = 1 WHERE id = %s", (company_id,))
    updated = await get_company_by_id(company_id)
    if not updated:
        raise ValueError("Company not found after archiving")
    return updated


async def unarchive_company(company_id: int) -> dict[str, Any]:
    """Unarchive a company by setting archived = 0."""
    await db.execute("UPDATE companies SET archived = 0 WHERE id = %s", (company_id,))
    updated = await get_company_by_id(company_id)
    if not updated:
        raise ValueError("Company not found after unarchiving")
    return updated


async def replace_company_email_domains(company_id: int, domains: Iterable[str]) -> None:
    normalised = normalise_email_domains(domains)
    await db.execute(
        "DELETE FROM company_email_domains WHERE company_id = %s",
        (company_id,),
    )
    if not normalised:
        return
    await db.execute_many(
        "INSERT INTO company_email_domains (company_id, domain) VALUES (%s, %s)",
        [(company_id, domain) for domain in normalised],
    )
