from __future__ import annotations
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
import re
from typing import Annotated, Any
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BeforeValidator

from app.core.local_time import utc_iso
from app.repositories import companies
from app.repositories import dmarc as repo
from app.repositories import user_companies as memberships
from app.security.menu_permissions import menu_has_access
from app.services import audit, business_hours, dmarc, role_switching

router = APIRouter(tags=["DMARC"])

# The filter form submits every field, so one left blank arrives as "" and means "no filter".
_BLANK_AS_NONE = BeforeValidator(lambda value: None if value == "" else value)
DateFilter = Annotated[date | None, _BLANK_AS_NONE]
DomainFilter = Annotated[str | None, _BLANK_AS_NONE]


@lru_cache(maxsize=1)
def _main():
    from app import main

    return main


async def _context_with_access(
    request: Request, permission: str = "dmarc.view"
) -> tuple[dict, int, bool]:
    user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        raise HTTPException(401, "Authentication required")
    company_id = user.get("company_id")
    if company_id is None:
        raise HTTPException(400, "Select a company")
    membership = role_switching.effective_membership(
        request,
        await memberships.get_user_company(int(user["id"]), int(company_id)),
    )
    menu_permissions = (membership or {}).get("menu_permissions")
    requires_write = permission == "dmarc.manage"
    is_super_admin = bool(user.get("is_super_admin"))
    can_view = is_super_admin or menu_has_access(menu_permissions, "menu.dmarc")
    can_manage = is_super_admin or menu_has_access(
        menu_permissions, "menu.dmarc", write=True
    )
    if not can_view or (requires_write and not can_manage):
        raise HTTPException(403, "DMARC permission required")
    return user, int(company_id), can_manage


async def _context(request: Request, permission: str = "dmarc.view"):
    user, company_id, _ = await _context_with_access(request, permission)
    return user, company_id


def _range(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    now = datetime.now(timezone.utc)
    end = end or now
    start = start or end - timedelta(days=30)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if start >= end or end - start > timedelta(days=366):
        raise HTTPException(
            400, "Date range must be positive and no more than 366 days"
        )
    # Return naive UTC datetimes so the MySQL driver formats them as
    # 'YYYY-MM-DD HH:MM:SS' without a '+00:00' suffix that can break
    # comparisons against DATETIME columns.
    return (
        start.astimezone(timezone.utc).replace(tzinfo=None),
        end.astimezone(timezone.utc).replace(tzinfo=None),
    )


async def _report(
    company_id: int, start: date | None, end: date | None, policy_domain: str | None
) -> dict[str, Any]:
    """Load everything the DMARC page and its PDF export show."""
    now = datetime.now(timezone.utc)
    range_end = (
        datetime.combine(end + timedelta(days=1), time.min, timezone.utc)
        if end
        else now
    )
    range_start = (
        datetime.combine(start, time.min, timezone.utc)
        if start
        else range_end - timedelta(days=30)
    )
    range_start, range_end = _range(range_start, range_end)
    domains = await repo.policy_domains(company_id, range_start, range_end)
    tls_domains = await repo.tls_policy_domains(company_id, range_start, range_end)
    available_domains = {str(item["domain"]).lower() for item in [*domains, *tls_domains]}
    if policy_domain and policy_domain.lower() not in available_domains:
        raise HTTPException(400, "Unknown policy domain for the selected date range")
    metrics = await repo.overview(company_id, range_start, range_end, policy_domain)
    organizations = await repo.organization_summary(
        company_id, range_start, range_end, policy_domain
    )
    message_counts = await repo.message_counts_by_period(
        company_id, range_start, range_end, policy_domain
    )
    forensic_failures = await repo.list_forensic_reports(
        company_id,
        start=range_start,
        end=range_end,
        limit=25,
        reported_domain=policy_domain,
        rejected_or_quarantined_only=True,
    )
    forensic_failures = [_serialize_forensic_failure(item) for item in forensic_failures]
    tls_metrics = await repo.tls_overview(
        company_id, range_start, range_end, policy_domain
    )
    tls_organizations = await repo.tls_organization_summary(
        company_id, range_start, range_end, policy_domain
    )
    tls_failures = await repo.tls_failure_summary(
        company_id, range_start, range_end, policy_domain
    )
    return {
        "metrics": metrics,
        "organizations": organizations,
        "daily_messages": dmarc.daily_message_chart(
            message_counts, range_start, range_end
        ),
        "range_start": range_start,
        "range_end": range_end,
        "filter_start": start,
        "filter_end": end,
        "policy_domain": policy_domain,
        "policy_domains": domains,
        "forensic_failures": forensic_failures,
        "filter_domains": sorted(available_domains),
        "tls_metrics": tls_metrics,
        "tls_domains": [
            {
                **item,
                "policy_label": dmarc.tls_policy_label(
                    item["policy_type"], item["policy_mode"]
                ),
            }
            for item in tls_domains
            if not policy_domain or item["domain"].lower() == policy_domain.lower()
        ],
        "tls_organizations": tls_organizations,
        "tls_failures": [
            {**item, "reason": dmarc.tls_failure_reason(item["result_type"])}
            for item in tls_failures
        ],
    }


@router.get("/dmarc", response_class=HTMLResponse)
async def page(
    request: Request,
    start: DateFilter = None,
    end: DateFilter = None,
    policy_domain: DomainFilter = None,
):
    user, company_id, _ = await _context_with_access(request)
    report = await _report(company_id, start, end, policy_domain)
    return await _main()._render_template(
        "dmarc/index.html",
        request,
        user,
        extra={"title": "DMARC reporting", **report},
    )


def _portal_local(value: Any) -> date | None:
    text = utc_iso(value)
    if not text:
        return None
    if len(text) == 10:
        return date.fromisoformat(text)
    return datetime.fromisoformat(text).astimezone(business_hours.resolve_zone(None))


def _portal_day(value: Any) -> str:
    """A stored time as a date in the portal's time zone; a PDF can't adapt to its viewer."""
    local = _portal_local(value)
    return f"{local.day} {local:%B %Y}" if local else ""


def _portal_time(value: Any) -> str:
    local = _portal_local(value)
    return f"{_portal_day(value)} {local:%H:%M}" if isinstance(local, datetime) else _portal_day(value)


@router.get(
    "/dmarc/export.pdf",
    response_class=Response,
    summary="Download the DMARC report as a PDF",
    responses={200: {"content": {"application/pdf": {}}}},
)
async def export_pdf(
    request: Request,
    start: DateFilter = None,
    end: DateFilter = None,
    policy_domain: DomainFilter = None,
) -> Response:
    """Download what the DMARC page shows for the same dates and domain."""
    user, company_id, _ = await _context_with_access(request)
    try:
        from app.services.pdf_rendering import render_pdf
    except (ImportError, OSError) as exc:  # pragma: no cover - depends on native libraries
        raise HTTPException(503, "PDF export is temporarily unavailable") from exc

    report = await _report(company_id, start, end, policy_domain)
    if policy_domain:
        report["policy_domains"] = [
            item
            for item in report["policy_domains"]
            if item["domain"].lower() == policy_domain.lower()
        ]
    company = await companies.get_company_by_id(company_id) or {}
    company_name = str(company.get("name") or f"Company {company_id}")
    # Chosen dates are whole UTC days, so a start worked out from one is too.
    first_day = start or (
        report["range_start"].date() if end else _portal_local(report["range_start"])
    )
    last_day = end or _portal_local(report["range_end"])
    html = _main().templates.env.get_template("dmarc/report_pdf.html").render(
        **report,
        company_name=company_name,
        period=f"{_portal_day(first_day)} to {_portal_day(last_day)}",
        generated_at=datetime.now(timezone.utc),
        day=_portal_day,
        time=_portal_time,
    )
    content = await render_pdf(html)
    await audit.record(
        action="dmarc.report.export",
        request=request,
        user_id=int(user["id"]),
        entity_type="company",
        entity_id=company_id,
        metadata={
            "company_id": company_id,
            "format": "pdf",
            "start": f"{first_day:%Y-%m-%d}",
            "end": f"{last_day:%Y-%m-%d}",
            "policy_domain": policy_domain,
        },
    )
    safe_name = re.sub(r"[^A-Za-z0-9]+", "-", company_name)[:60].strip("-") or "company"
    filename = f"dmarc-{safe_name}-{first_day:%Y-%m-%d}-to-{last_day:%Y-%m-%d}.pdf"
    return Response(
        content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _reporting_destinations(addresses: list[str]) -> dict[str, object]:
    destinations = ",".join(f"mailto:{address}" for address in addresses)
    return {
        "rua": destinations,
        "ruf": destinations,
        "tls_rpt_record": f"v=TLSRPTv1; rua={destinations}",
        "addresses": addresses,
    }


def _serialize_forensic_failure(item: dict) -> dict:
    occurred_at = item.get("arrival_at") or item.get("created_at")
    return {
        **item,
        "occurred_at": occurred_at,
        "occurred_at_iso": (
            occurred_at.isoformat()
            if hasattr(occurred_at, "isoformat")
            else str(occurred_at) if occurred_at else None
        ),
    }


@router.get("/api/dmarc/overview")
async def overview(
    request: Request,
    start: datetime | None = None,
    end: datetime | None = None,
    policy_domain: DomainFilter = None,
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return await repo.overview(company_id, start, end, policy_domain)


@router.get("/api/dmarc/organizations")
async def organizations(
    request: Request,
    start: datetime | None = None,
    end: datetime | None = None,
    policy_domain: DomainFilter = None,
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return {
        "items": await repo.organization_summary(company_id, start, end, policy_domain)
    }


@router.get("/api/dmarc/policies")
async def policies(
    request: Request, start: datetime | None = None, end: datetime | None = None
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return {"items": await repo.policy_domains(company_id, start, end)}


@router.get("/api/dmarc/rua")
async def rua(request: Request):
    _, company_id = await _context(request, "dmarc.manage")
    addresses = await dmarc.company_reporting_addresses(company_id)
    if not addresses:
        raise HTTPException(
            409, "Configure an active Microsoft 365 DMARC reports mailbox first"
        )
    return _reporting_destinations(addresses)


@router.get("/api/dmarc/forensic-reports")
async def forensic_reports(
    request: Request,
    start: datetime | None = None,
    end: datetime | None = None,
    page: int = Query(1, ge=1, le=10000),
    per_page: int = Query(50, ge=1, le=250),
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return {
        "items": await repo.list_forensic_reports(
            company_id,
            start=start,
            end=end,
            limit=per_page,
            offset=(page - 1) * per_page,
        ),
        "page": page,
        "per_page": per_page,
    }


@router.get("/api/dmarc/tls-reports/overview", summary="Summarise SMTP TLS reports")
async def tls_overview(
    request: Request,
    start: datetime | None = None,
    end: datetime | None = None,
    policy_domain: DomainFilter = None,
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return await repo.tls_overview(company_id, start, end, policy_domain)


@router.get(
    "/api/dmarc/tls-reports/domains", summary="Summarise SMTP TLS reports by domain and policy"
)
async def tls_domains(
    request: Request, start: datetime | None = None, end: datetime | None = None
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return {"items": await repo.tls_policy_domains(company_id, start, end)}


@router.get(
    "/api/dmarc/tls-reports/organizations",
    summary="Summarise SMTP TLS reports by reporting organisation",
)
async def tls_organizations(
    request: Request,
    start: datetime | None = None,
    end: datetime | None = None,
    policy_domain: DomainFilter = None,
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return {
        "items": await repo.tls_organization_summary(
            company_id, start, end, policy_domain
        )
    }


@router.get(
    "/api/dmarc/tls-reports/failures", summary="List failed connections from SMTP TLS reports"
)
async def tls_failures(
    request: Request,
    start: datetime | None = None,
    end: datetime | None = None,
    page: int = Query(1, ge=1, le=10000),
    per_page: int = Query(50, ge=1, le=250),
    policy_domain: DomainFilter = None,
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return {
        "items": await repo.list_tls_failures(
            company_id,
            start=start,
            end=end,
            limit=per_page,
            offset=(page - 1) * per_page,
            policy_domain=policy_domain,
        ),
        "page": page,
        "per_page": per_page,
    }


@router.get("/api/dmarc/records")
async def records(
    request: Request,
    start: datetime | None = None,
    end: datetime | None = None,
    page: int = Query(1, ge=1, le=10000),
    per_page: int = Query(50, ge=1, le=250),
    domain: str | None = None,
    disposition: str | None = None,
):
    _, company_id = await _context(request)
    start, end = _range(start, end)
    return {
        "items": await repo.list_records(
            company_id,
            start=start,
            end=end,
            limit=per_page,
            offset=(page - 1) * per_page,
            domain=domain,
            disposition=disposition,
        ),
        "page": page,
        "per_page": per_page,
    }


@router.get("/api/dmarc/records/{record_id}")
async def record(request: Request, record_id: int):
    _, company_id = await _context(request)
    item = await repo.get_record(company_id, record_id)
    if not item:
        raise HTTPException(404, "Record not found")
    return item


@router.get("/admin/dmarc/quarantine")
async def quarantine(request: Request, page: int = Query(1, ge=1)):
    user, _ = await _context(request)
    if not user.get("is_super_admin"):
        raise HTTPException(403, "Super administrator required")
    return {"items": await repo.list_quarantine(limit=100, offset=(page - 1) * 100)}


@router.post("/admin/dmarc/companies/{company_id}/rotate-code")
async def rotate(request: Request, company_id: int):
    user, _ = await _context(request, "dmarc.manage")
    if not user.get("is_super_admin"):
        raise HTTPException(403, "Super administrator required")
    addresses = await dmarc.company_reporting_addresses(company_id)
    if not addresses:
        raise HTTPException(
            409, "Configure an active Microsoft 365 DMARC reports mailbox first"
        )
    await audit.record(
        action="dmarc.mailbox.read",
        request=request,
        user_id=int(user["id"]),
        entity_type="company",
        entity_id=company_id,
    )
    return _reporting_destinations(addresses)
