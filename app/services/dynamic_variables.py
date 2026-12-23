from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.logging import log_warning
from app.repositories import assets as assets_repo
from app.repositories import asset_custom_fields as asset_custom_fields_repo
from app.repositories import issues as issues_repo
from app.repositories import huntress as huntress_repo
from app.repositories import reporting as reporting_repo
from app.services import reporting as reporting_service


# Lower-cased names of the tray deployment URL variable and its aliases.
TRAY_DEPLOYMENT_URL_VARIABLES = frozenset(
    {"tray.deploymenturl", "tray.deployment_url", "tray_deployment_url"}
)
TICKET_BOOKING_URL_VARIABLES = frozenset({"ticket.booking_url", "ticket_booking_url"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_int(value: Any) -> int | None:
    try:
        candidate = int(value)
    except (TypeError, ValueError):
        return None
    if candidate < 0:
        return None
    return candidate


def _extract_company_id(
    context: Mapping[str, Any] | None,
    base_tokens: Mapping[str, Any] | None,
) -> int | None:
    if isinstance(context, Mapping):
        direct = _coerce_int(context.get("company_id"))
        if direct is not None:
            return direct
        company = context.get("company")
        if isinstance(company, Mapping):
            company_id = _coerce_int(company.get("id") or company.get("company_id"))
            if company_id is not None:
                return company_id
        ticket = context.get("ticket")
        if isinstance(ticket, Mapping):
            ticket_company = _coerce_int(
                ticket.get("company_id") or ticket.get("companyId")
            )
            if ticket_company is not None:
                return ticket_company
            ticket_company_entry = ticket.get("company")
            if isinstance(ticket_company_entry, Mapping):
                ticket_company_id = _coerce_int(
                    ticket_company_entry.get("id")
                    or ticket_company_entry.get("company_id")
                )
                if ticket_company_id is not None:
                    return ticket_company_id
    if isinstance(base_tokens, Mapping):
        for key in ("TICKET_COMPANY_ID", "COMPANY_ID"):
            value = base_tokens.get(key)
            company_id = _coerce_int(value)
            if company_id is not None:
                return company_id
    return None


def _extract_active_asset_requests(tokens: Iterable[str]) -> dict[str, int | None]:
    requests: dict[str, int | None] = {}
    for token in tokens:
        if not token:
            continue
        upper = token.upper()
        if upper == "ACTIVE_ASSETS":
            requests[token] = None
            continue
        if not upper.startswith("ACTIVE_ASSETS:"):
            continue
        parts = token.split(":", 1)
        if len(parts) != 2:
            continue
        suffix = parts[1].strip()
        try:
            days = int(suffix)
        except (TypeError, ValueError):
            continue
        if days < 0:
            continue
        requests[token] = days
    return requests


def _extract_asset_custom_field_count_requests(tokens: Iterable[str]) -> dict[str, str]:
    """Extract count:asset:field-name tokens.

    Returns a dict mapping the full token to the field name.
    For example: {"count:asset:bitdefender": "bitdefender"}
    """
    requests: dict[str, str] = {}
    for token in tokens:
        if not token:
            continue
        # Support both lowercase and uppercase variants
        lower = token.lower()
        if not lower.startswith("count:asset:"):
            continue
        parts = token.split(":", 2)
        if len(parts) != 3:
            continue
        field_name = parts[2].strip()
        if field_name:
            requests[token] = field_name
    return requests


def _extract_asset_custom_field_list_requests(tokens: Iterable[str]) -> dict[str, str]:
    """Extract list:asset:field-name tokens.

    Returns a dict mapping the full token to the field name.
    For example: {"list:asset:bitdefender": "bitdefender"}
    """
    requests: dict[str, str] = {}
    for token in tokens:
        if not token:
            continue
        # Support both lowercase and uppercase variants
        lower = token.lower()
        if not lower.startswith("list:asset:"):
            continue
        parts = token.split(":", 2)
        if len(parts) != 3:
            continue
        field_name = parts[2].strip()
        if field_name:
            requests[token] = field_name
    return requests


def _extract_issue_count_requests(tokens: Iterable[str]) -> dict[str, str]:
    """Extract count:issue:slug tokens.

    Returns a dict mapping the full token to the issue slug.
    For example: {"count:issue:network-outage": "network-outage"}
    """
    requests: dict[str, str] = {}
    for token in tokens:
        if not token:
            continue
        # Support both lowercase and uppercase variants
        lower = token.lower()
        if not lower.startswith("count:issue:"):
            continue
        parts = token.split(":", 2)
        if len(parts) != 3:
            continue
        issue_slug = parts[2].strip()
        if issue_slug:
            requests[token] = issue_slug
    return requests


def _extract_issue_list_requests(tokens: Iterable[str]) -> dict[str, str]:
    """Extract list:issue:slug tokens.

    Returns a dict mapping the full token to the issue slug.
    For example: {"list:issue:network-outage": "network-outage"}
    """
    requests: dict[str, str] = {}
    for token in tokens:
        if not token:
            continue
        # Support both lowercase and uppercase variants
        lower = token.lower()
        if not lower.startswith("list:issue:"):
            continue
        parts = token.split(":", 2)
        if len(parts) != 3:
            continue
        issue_slug = parts[2].strip()
        if issue_slug:
            requests[token] = issue_slug
    return requests


def _extract_report_requests(tokens: Iterable[str]) -> dict[str, tuple[str, str]]:
    """Extract saved-report count/list tokens.

    Supports both the explicit ``report.slug.count`` form and the legacy
    ``slug.count`` shorthand used by recurring invoice item quantities.
    """
    requests: dict[str, tuple[str, str]] = {}
    for token in tokens:
        if not token:
            continue
        parts = token.split(".")
        if len(parts) < 2:
            continue
        action = parts[-1].lower()
        if action not in {"count", "list"}:
            continue
        if len(parts) >= 3 and parts[0].lower() == "report":
            slug = ".".join(parts[1:-1]).strip()
        else:
            slug = ".".join(parts[:-1]).strip()
        if slug:
            requests[token] = (slug, action)
    return requests


async def build_dynamic_token_map(
    tokens: Iterable[str],
    context: Mapping[str, Any] | None,
    *,
    base_tokens: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    active_asset_requests = _extract_active_asset_requests(tokens)
    custom_field_requests = _extract_asset_custom_field_count_requests(tokens)
    custom_field_list_requests = _extract_asset_custom_field_list_requests(tokens)
    issue_count_requests = _extract_issue_count_requests(tokens)
    issue_list_requests = _extract_issue_list_requests(tokens)
    report_requests = _extract_report_requests(tokens)
    huntress_sat_variable_names = {
        "huntress.sat.learners.enrolled",
        "huntress_sat_enrolled_learners",
        "huntress_sat_learner_count",
    }
    huntress_sat_count_requests = {
        token for token in tokens if token.lower() in huntress_sat_variable_names
    }
    tray_deployment_url_requests = {
        token for token in tokens if token.lower() in TRAY_DEPLOYMENT_URL_VARIABLES
    }
    booking_url_requests = {
        token for token in tokens if token.lower() in TICKET_BOOKING_URL_VARIABLES
    }

    all_requests = [
        active_asset_requests,
        custom_field_requests,
        custom_field_list_requests,
        issue_count_requests,
        issue_list_requests,
        report_requests,
        huntress_sat_count_requests,
        tray_deployment_url_requests,
        booking_url_requests,
    ]
    if not any(all_requests):
        return {}

    company_id = _extract_company_id(context, base_tokens)
    result: dict[str, str] = {}

    # Handle active asset counts
    if active_asset_requests:
        now = _utcnow()
        unique_durations: list[int | None] = []
        for duration in active_asset_requests.values():
            if duration not in unique_durations:
                unique_durations.append(duration)

        counts: dict[int | None, str] = {}
        for duration in unique_durations:
            if duration is None:
                since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            else:
                since = now - timedelta(days=duration)
            count = await assets_repo.count_active_assets(
                company_id=company_id, since=since
            )
            counts[duration] = str(count)

        result.update(
            {
                token: counts[duration]
                for token, duration in active_asset_requests.items()
            }
        )

    # Handle custom field asset counts
    if custom_field_requests:
        for token, field_name in custom_field_requests.items():
            count = await asset_custom_fields_repo.count_assets_by_custom_field(
                company_id=company_id,
                field_name=field_name,
                field_value=True,
            )
            result[token] = str(count)

    # Handle custom field asset lists
    if custom_field_list_requests:
        for token, field_name in custom_field_list_requests.items():
            assets = await asset_custom_fields_repo.list_assets_by_custom_field(
                company_id=company_id,
                field_name=field_name,
                field_value=True,
            )
            result[token] = ", ".join(assets)

    # Handle issue asset counts
    if issue_count_requests:
        for token, issue_slug in issue_count_requests.items():
            count = await issues_repo.count_assets_by_issue_slug(
                issue_slug=issue_slug,
                company_id=company_id,
            )
            result[token] = str(count)

    # Handle issue asset lists
    if issue_list_requests:
        for token, issue_slug in issue_list_requests.items():
            assets = await issues_repo.list_assets_by_issue_slug(
                issue_slug=issue_slug,
                company_id=company_id,
            )
            result[token] = ", ".join(assets)

    # Handle Huntress SAT active learner count variables
    if huntress_sat_count_requests:
        stats = (
            await huntress_repo.get_sat_stats(company_id)
            if company_id is not None
            else None
        )
        enrolled = int((stats or {}).get("enrolled_learners") or 0)
        for token in huntress_sat_count_requests:
            result[token] = str(enrolled)

    # Handle the company's tray deployment URL
    if tray_deployment_url_requests:
        from app.services import tray_deployment

        url = await tray_deployment.company_deployment_url(company_id)
        for token in tray_deployment_url_requests:
            result[token] = url

    if booking_url_requests:
        ticket = context.get("ticket") if isinstance(context, Mapping) else None
        url = ""
        if isinstance(ticket, Mapping) and ticket.get("id") is not None:
            from app.services import tickets as tickets_service

            url = await tickets_service.booking_url(ticket)
        for token in booking_url_requests:
            result[token] = url

    # Handle saved reporting query variables
    if report_requests:
        report_cache: dict[str, dict[str, Any] | None] = {}
        run_cache: dict[str, dict[str, Any]] = {}
        count_cache: dict[str, int] = {}
        for token, (slug, action) in report_requests.items():
            if slug not in report_cache:
                report_cache[slug] = await reporting_repo.get_query_by_slug(slug)
            report = report_cache[slug]
            if not report:
                result[token] = "0" if action == "count" else ""
                continue
            sql_query = str(report.get("sql_query") or "")
            try:
                reporting_service.validate_select_query(
                    reporting_service.substitute_query_context(sql_query, company_id=company_id)
                )
            except reporting_service.ReportingQueryError as exc:
                # One report that can no longer run must not stop the automation.
                log_warning("Report variable skipped", report_slug=slug, reason=exc.client_code)
                result[token] = "0" if action == "count" else ""
                continue
            if action == "count":
                if slug not in count_cache:
                    count_cache[slug] = await reporting_service.count_query_rows(
                        sql_query,
                        company_id=company_id,
                    )
                result[token] = str(count_cache[slug])
            else:
                if slug not in run_cache:
                    run_cache[slug] = await reporting_service.run_query_with_context(
                        sql_query,
                        company_id=company_id,
                    )
                report_result = run_cache[slug]
                result[token] = reporting_service.export_csv(
                    report_result.get("columns", []),
                    report_result.get("rows", []),
                ).strip()

    return result
