"""Huntress API client + daily snapshot refresh service.

The Huntress integration has no UI settings — credentials are read from the
environment (``HUNTRESS_API_KEY`` / ``HUNTRESS_API_SECRET`` /
``HUNTRESS_BASE_URL`` plus ``CURRICULA_API_KEY`` /
``CURRICULA_API_SECRET`` / ``CURRICULA_BASE_URL`` for Managed SAT)
and the module is gated by the standard ``integration_modules``
enable/disable toggle.

The service exposes thin wrappers per Huntress endpoint family and a
``refresh_company`` orchestrator that pulls every product (EDR, ITDR, SAT,
SIEM, SOC), normalises the values, and writes a snapshot to the
``huntress_*`` tables. Report rendering reads exclusively from those snapshots
so it never makes live API calls.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import quote

import httpx

from app.services.monitored_http import monitored_client

from app.core.config import get_settings
from app.core.logging import log_error, log_info
from app.repositories import companies as company_repo
from app.repositories import huntress as huntress_repo
from app.services import modules as modules_service


class HuntressConfigurationError(RuntimeError):
    """Raised when Huntress credentials are missing or the module is disabled."""


REQUEST_TIMEOUT = 30.0
# Huntress publishes a 60 req/min limit; keep a small buffer between calls.
_REQUEST_INTERVAL_SECONDS = 1.1
_request_lock = asyncio.Lock()

CURRICULA_READ_SCOPES = (
    "account:read",
    "assignments:read",
    "assignments:learner-activity",
    "learners:read",
)


# ---------------------------------------------------------------------------
# Configuration / client helpers
# ---------------------------------------------------------------------------


def _redact_url(url: str) -> str:
    """Return ``url`` without query string for safe logging."""
    if not url:
        return ""
    return url.split("?", 1)[0]


def _get_credentials() -> dict[str, str] | None:
    settings = get_settings()
    api_key = (settings.huntress_api_key or "").strip()
    api_secret = (settings.huntress_api_secret or "").strip()
    base_url = (settings.huntress_base_url or "").strip().rstrip("/")
    if not api_key or not api_secret or not base_url:
        return None
    return {"api_key": api_key, "api_secret": api_secret, "base_url": base_url}


def _get_curricula_credentials() -> dict[str, str] | None:
    settings = get_settings()
    api_key = (settings.curricula_api_key or "").strip()
    api_secret = (settings.curricula_api_secret or "").strip()
    base_url = (settings.curricula_base_url or "").strip().rstrip("/")
    if not api_key or not api_secret or not base_url:
        return None
    oauth_base_url = base_url.removesuffix("/api/v1")
    return {
        "api_key": api_key,
        "api_secret": api_secret,
        "base_url": base_url,
        "auth_url": f"{oauth_base_url}/oauth/authorize",
        "token_url": f"{oauth_base_url}/oauth/token",
    }


def credentials_status() -> dict[str, bool]:
    """Lightweight, non-secret status used by the modules admin page."""
    settings = get_settings()
    return {
        "api_key_present": bool((settings.huntress_api_key or "").strip()),
        "api_secret_present": bool((settings.huntress_api_secret or "").strip()),
        "base_url_present": bool((settings.huntress_base_url or "").strip()),
        "curricula_api_key_present": bool((settings.curricula_api_key or "").strip()),
        "curricula_api_secret_present": bool(
            (settings.curricula_api_secret or "").strip()
        ),
        "curricula_base_url_present": bool((settings.curricula_base_url or "").strip()),
    }


async def is_module_enabled() -> bool:
    try:
        module = await modules_service.get_module("huntress", redact=True)
    except Exception:  # pragma: no cover - defensive
        return False
    return bool(module and module.get("enabled"))


def _client(credentials: Mapping[str, str]) -> httpx.AsyncClient:
    return monitored_client(httpx.AsyncClient,
        base_url=credentials["base_url"],
        auth=(credentials["api_key"], credentials["api_secret"]),
        timeout=REQUEST_TIMEOUT,
        headers={"Accept": "application/json"},
    )


def _oauth_token_client() -> httpx.AsyncClient:
    return monitored_client(httpx.AsyncClient, timeout=REQUEST_TIMEOUT)


def _bearer_client(
    credentials: Mapping[str, str], access_token: str
) -> httpx.AsyncClient:
    return monitored_client(httpx.AsyncClient,
        base_url=credentials["base_url"],
        timeout=REQUEST_TIMEOUT,
        headers={
            # Curricula is a JSON:API service and expects its media type.
            "Accept": "application/vnd.api+json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def _curricula_oauth_client(
    credentials: Mapping[str, str],
) -> httpx.AsyncClient:
    """Exchange the Managed SAT client credentials and return a bearer client."""
    async with _oauth_token_client() as token_client:
        response = await token_client.post(
            credentials["token_url"],
            data={
                "grant_type": "client_credentials",
                "scope": " ".join(CURRICULA_READ_SCOPES),
            },
            auth=(credentials["api_key"], credentials["api_secret"]),
            headers={"Accept": "application/json"},
        )
    if response.status_code >= 400:
        log_error(
            "Huntress Managed SAT OAuth token request failed",
            status_code=response.status_code,
            url=_redact_url(str(response.request.url)),
        )
        response.raise_for_status()
    try:
        token_payload = response.json()
    except ValueError as exc:
        raise HuntressConfigurationError(
            "Huntress Managed SAT OAuth token response was not valid JSON."
        ) from exc
    access_token = str(token_payload.get("access_token") or "").strip()
    if not access_token:
        raise HuntressConfigurationError(
            "Huntress Managed SAT OAuth token response did not contain an access_token."
        )
    return _bearer_client(credentials, access_token)


async def _get_json(
    client: httpx.AsyncClient,
    path: str,
    params: Mapping[str, Any] | None = None,
    *,
    allow_not_found: bool = False,
) -> Any:
    """GET ``path`` and return decoded JSON, applying a small per-call rate-limit.

    When *allow_not_found* is ``True`` a 404 response is treated as "feature
    not available for this account" and ``None`` is returned instead of
    raising an exception.
    """

    async with _request_lock:
        try:
            response = await client.get(path, params=dict(params or {}))
        except httpx.HTTPError as exc:  # pragma: no cover - network failure
            log_error(
                "Huntress request failed",
                url=_redact_url(path),
                error=str(exc),
            )
            raise
        await asyncio.sleep(_REQUEST_INTERVAL_SECONDS)

    if response.status_code == 404 and allow_not_found:
        log_info(
            "Huntress feature not available for this account",
            url=_redact_url(str(response.request.url)),
        )
        return None
    if response.status_code >= 400:
        log_error(
            "Huntress API returned error",
            status_code=response.status_code,
            url=_redact_url(str(response.request.url)),
        )
        response.raise_for_status()
    try:
        return response.json()
    except ValueError as exc:
        log_error(
            "Huntress response was not valid JSON",
            url=_redact_url(str(response.request.url)),
            error=str(exc),
        )
        raise


# ---------------------------------------------------------------------------
# Endpoint wrappers
# ---------------------------------------------------------------------------


async def list_organizations() -> list[dict[str, Any]]:
    """Return Huntress organisations available to the configured account."""
    credentials = _get_credentials()
    if not credentials:
        raise HuntressConfigurationError(
            "Huntress credentials are not configured (set HUNTRESS_API_KEY and HUNTRESS_API_SECRET)."
        )

    organisations: list[dict[str, Any]] = []
    async with _client(credentials) as client:
        page_token: str | None = None
        # Cap pagination so we never loop indefinitely on misconfigured tenants.
        for _ in range(50):
            params: dict[str, Any] = {"limit": 100}
            if page_token:
                params["page_token"] = page_token
            payload = await _get_json(client, "/organizations", params)
            chunk = _extract_list(payload, key="organizations")
            if not chunk:
                break
            organisations.extend(chunk)
            page_token = _extract_next_page_token(payload)
            if not page_token:
                break
    return organisations


async def list_sat_accounts() -> list[dict[str, Any]]:
    """Return Managed SAT accounts available to the Curricula API client."""
    credentials = _get_curricula_credentials()
    if not credentials:
        raise HuntressConfigurationError(
            "Curricula credentials are not configured (set CURRICULA_API_KEY and "
            "CURRICULA_API_SECRET)."
        )

    accounts: list[dict[str, Any]] = []
    async with await _curricula_oauth_client(credentials) as client:
        page = 1
        for _ in range(50):
            payload = await _get_json(
                client, "/accounts", {"page[number]": page, "page[size]": 100}
            )
            chunk = _extract_list(payload, key="accounts")
            if not chunk:
                break
            accounts.extend(
                _jsonapi_attrs(row) for row in chunk if isinstance(row, Mapping)
            )
            if len(chunk) < 100:
                break
            page += 1
    return accounts


async def get_latest_summary_report(
    org_id: str, report_type: str = "monthly_summary"
) -> dict[str, Any] | None:
    """Return the most recent summary report for an organisation."""
    credentials = _get_credentials()
    if not credentials:
        raise HuntressConfigurationError("Huntress credentials are not configured.")

    async with _client(credentials) as client:
        payload = await _get_json(
            client,
            "/reports",
            {"organization_id": org_id, "type": report_type, "limit": 1},
            allow_not_found=True,
        )
    reports = _extract_list(payload, key="reports")
    for report in reports:
        if isinstance(report, Mapping):
            return dict(report)
    if isinstance(payload, Mapping):
        data = payload.get("data")
        if isinstance(data, Mapping):
            return dict(data)
    return None


async def get_edr_summary(org_id: str) -> dict[str, int]:
    """Return EDR counters from the incident, signal, and summary endpoints.

    EDR data is not part of every monthly summary response.  Querying the
    product endpoints directly also means a company sync works before its
    first monthly report has been generated. Huntress's incident-report API
    accepts ``sent`` for active reports, but does not accept ``resolved`` as a
    status filter. Resolved incidents are therefore read from the supported
    monthly-summary counter instead of sending an invalid filtered request.
    """
    credentials = _get_credentials()
    if not credentials:
        raise HuntressConfigurationError("Huntress credentials are not configured.")

    async with _client(credentials) as client:
        active, signals = await asyncio.gather(
            _get_json(
                client,
                "/incident_reports",
                {"organization_id": org_id, "status": "sent", "limit": 1},
                allow_not_found=True,
            ),
            _get_json(
                client,
                "/signals",
                {"organization_id": org_id, "limit": 1},
                allow_not_found=True,
            ),
        )
    report = await get_latest_summary_report(org_id)
    report_payload = report if isinstance(report, Mapping) else {}
    return {
        "active_incidents": _extract_total(active, "incident_reports"),
        "resolved_incidents": _coerce_int(report_payload.get("incidents_resolved")),
        "signals_investigated": _extract_total(signals, "signals"),
    }


async def get_itdr_summary(org_id: str) -> dict[str, int]:
    """Return ITDR investigations completed from the latest summary report."""
    report = await get_latest_summary_report(org_id)
    payload = report if isinstance(report, Mapping) else {}
    return {
        "signals_investigated": _coerce_int(
            payload.get("itdr_investigations_completed")
        )
    }


_CURRICULA_PAGE_SIZE = 100
_CURRICULA_MAX_PAGES = 50
_SAT_LEARNER_SUMMARY_ASSIGNMENT = "learner-summary"
# Draft and cancelled assignments never enrol learners, so skip their activity.
_SAT_SKIPPED_ASSIGNMENT_STATUSES = frozenset({"draft", "canceled"})


async def _get_curricula_pages(
    client: httpx.AsyncClient,
    path: str,
    params: Mapping[str, Any] | None = None,
    *,
    allow_not_found: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Return every ``data`` row and ``included`` resource of a JSON:API list.

    Curricula paginates with ``page[number]`` / ``page[size]``. ``None`` is
    returned when *allow_not_found* is set and the first page is a 404.
    """
    rows: list[dict[str, Any]] = []
    included: list[dict[str, Any]] = []
    for page in range(1, _CURRICULA_MAX_PAGES + 1):
        query = dict(params or {})
        query["page[number]"] = page
        query["page[size]"] = _CURRICULA_PAGE_SIZE
        payload = await _get_json(
            client, path, query, allow_not_found=allow_not_found and page == 1
        )
        if payload is None:
            return None
        chunk = [row for row in _extract_list(payload, key="data") if isinstance(row, Mapping)]
        rows.extend(dict(row) for row in chunk)
        if isinstance(payload, Mapping) and isinstance(payload.get("included"), list):
            included.extend(
                dict(item) for item in payload["included"] if isinstance(item, Mapping)
            )
        if len(chunk) < _CURRICULA_PAGE_SIZE:
            break
    return rows, included


async def resolve_sat_account_id(
    sat_account_id: str | None, huntress_organization_id: str | None
) -> str | None:
    """Return the Curricula account ID to use for a company's Managed SAT data.

    Curricula account IDs are hashed strings (for example ``yJ4v65rAVnxW``),
    not the numeric IDs shown in the Huntress portal. A partner-level API
    client can see every managed account, so the configured ID is checked
    first and, when it is not a Curricula account ID, the account linked to
    the company's Huntress organisation (``ioOrgId``) is used instead.
    Returns ``None`` when neither identifies an account visible to the client.
    """
    credentials = _get_curricula_credentials()
    if not credentials:
        raise HuntressConfigurationError(
            "Curricula credentials are not configured (set CURRICULA_API_KEY and "
            "CURRICULA_API_SECRET)."
        )
    async with await _curricula_oauth_client(credentials) as client:
        if sat_account_id:
            payload = await _get_json(
                client, "/accounts", {"filter[id][]": str(sat_account_id)}
            )
            for row in _extract_list(payload, key="data"):
                if isinstance(row, Mapping) and str(row.get("id")) == str(sat_account_id):
                    return str(sat_account_id)
        if huntress_organization_id:
            payload = await _get_json(
                client,
                "/accounts",
                {"filter[ioOrgId][]": str(huntress_organization_id)},
            )
            for row in _extract_list(payload, key="data"):
                if not isinstance(row, Mapping) or row.get("id") is None:
                    continue
                attrs = _jsonapi_attrs(row)
                if str(attrs.get("ioOrgId") or "") == str(huntress_organization_id):
                    return str(row.get("id"))
    return None


def summarise_sat_rows(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Return SAT dashboard rollups from :func:`get_sat_learner_breakdown` rows.

    Learners are counted once each; completion and score are averaged over
    real assignment activity, not the placeholder rows for learners who have
    not been enrolled in an assignment yet.
    """
    learner_ids = {
        str(row.get("learner_external_id") or row.get("learner_email") or "").strip()
        for row in rows
        if row.get("learner_external_id") or row.get("learner_email")
    }
    activity = [
        row
        for row in rows
        if row.get("assignment_id") != _SAT_LEARNER_SUMMARY_ASSIGNMENT
    ]
    completions = [float(row.get("completion_percent") or 0) for row in activity]
    scores = [
        float(row.get("score") or 0) for row in activity if row.get("score") is not None
    ]
    return {
        "enrolled_learners": len(learner_ids) or len(rows),
        "avg_completion_rate": (
            (sum(completions) / len(completions)) if completions else 0
        ),
        "avg_score": (sum(scores) / len(scores)) if scores else 0,
        "phishing_clicks": sum(
            1 for row in rows if float(row.get("click_rate") or 0) > 0
        ),
        "phishing_compromises": sum(
            1 for row in rows if float(row.get("compromise_rate") or 0) > 0
        ),
        "phishing_reports": sum(
            1 for row in rows if float(row.get("report_rate") or 0) > 0
        ),
    }


async def get_sat_summary(account_id: str) -> dict[str, Any] | None:
    """Return Huntress Managed SAT learner and progress rollups for an account.

    *account_id* is a Curricula account ID (see :func:`resolve_sat_account_id`).
    Returns ``None`` when the account is not visible to the API client.
    """
    rows = await get_sat_learner_breakdown(account_id)
    if rows is None:
        return None
    return summarise_sat_rows(rows)


def _sat_learner_details(resource: Mapping[str, Any]) -> dict[str, Any]:
    attrs = _jsonapi_attrs(resource)
    name = " ".join(
        part
        for part in (
            str(attrs.get("firstName") or "").strip(),
            str(attrs.get("lastName") or "").strip(),
        )
        if part
    )
    return {
        "learner_email": attrs.get("email"),
        "learner_name": name or attrs.get("name"),
        "status": attrs.get("status"),
    }


def _sat_activity_status(attrs: Mapping[str, Any], progress: float) -> str:
    if attrs.get("completedAt") or progress >= 100:
        return "completed"
    if progress > 0:
        return "in-progress"
    return "not-started"


async def get_sat_learner_breakdown(account_id: str) -> list[dict[str, Any]] | None:
    """Return per-learner, per-assignment SAT progress rows for an account.

    Uses the documented Curricula JSON:API endpoints: the account's learners
    (``/accounts/{id}/learners``), its assignments
    (``/accounts/{id}/assignments``) and each assignment's learner activity
    (``/assignments/{id}/learner-activity``), which holds ``progress``,
    ``score`` and ``completedAt``. Inactive learners are left out; active
    learners with no assignment activity get one ``learner-summary`` row so
    they are still counted. Returns ``None`` when the account is not visible
    to the API client.
    """
    credentials = _get_curricula_credentials()
    if not credentials:
        raise HuntressConfigurationError(
            "Curricula credentials are not configured (set CURRICULA_API_KEY and "
            "CURRICULA_API_SECRET)."
        )

    account_path = f"/accounts/{quote(str(account_id), safe='')}"
    async with await _curricula_oauth_client(credentials) as client:
        learner_pages = await _get_curricula_pages(
            client, f"{account_path}/learners", allow_not_found=True
        )
        if learner_pages is None:
            return None
        learners: dict[str, dict[str, Any]] = {}
        for resource in learner_pages[0]:
            if resource.get("id") is None:
                continue
            details = _sat_learner_details(resource)
            if str(details.get("status") or "").lower() == "inactive":
                continue
            learners[str(resource["id"])] = details

        assignment_pages = await _get_curricula_pages(
            client, f"{account_path}/assignments"
        )
        rows: list[dict[str, Any]] = []
        learners_with_activity: set[str] = set()
        for assignment in (assignment_pages or ([], []))[0]:
            assignment_id = assignment.get("id")
            if assignment_id is None:
                continue
            assignment_attrs = _jsonapi_attrs(assignment)
            status = str(assignment_attrs.get("status") or "").lower()
            if status in _SAT_SKIPPED_ASSIGNMENT_STATUSES:
                continue
            activity_pages = await _get_curricula_pages(
                client,
                f"/assignments/{quote(str(assignment_id), safe='')}/learner-activity",
                {"include": "learner"},
            )
            if activity_pages is None:
                continue
            activities, included = activity_pages
            included_learners = {
                str(item.get("id")): _sat_learner_details(item)
                for item in included
                if item.get("type") == "learners" and item.get("id") is not None
            }
            for activity in activities:
                attrs = _jsonapi_attrs(activity)
                relationship = (activity.get("relationships") or {}).get("learner") or {}
                rel_data = relationship.get("data") if isinstance(relationship, Mapping) else None
                learner_id = (
                    rel_data.get("id") if isinstance(rel_data, Mapping) else None
                ) or attrs.get("learnerId")
                if not learner_id:
                    continue
                learner_id = str(learner_id)
                details = learners.get(learner_id) or included_learners.get(learner_id)
                if details is None or str(details.get("status") or "").lower() == "inactive":
                    continue
                progress = _coerce_float(attrs.get("progress"))
                learners_with_activity.add(learner_id)
                rows.append(
                    {
                        "learner_external_id": learner_id,
                        "learner_email": details.get("learner_email"),
                        "learner_name": details.get("learner_name"),
                        "assignment_id": str(assignment_id),
                        "assignment_name": assignment_attrs.get("name"),
                        "status": _sat_activity_status(attrs, progress),
                        "completion_percent": progress,
                        "score": _coerce_float(attrs.get("score")),
                        "click_rate": 0.0,
                        "compromise_rate": 0.0,
                        "report_rate": 0.0,
                    }
                )

    for learner_id, details in learners.items():
        if learner_id in learners_with_activity:
            continue
        rows.append(
            {
                "learner_external_id": learner_id,
                "learner_email": details.get("learner_email"),
                "learner_name": details.get("learner_name"),
                "assignment_id": _SAT_LEARNER_SUMMARY_ASSIGNMENT,
                "assignment_name": None,
                "status": details.get("status"),
                "completion_percent": 0.0,
                "score": 0.0,
                "click_rate": 0.0,
                "compromise_rate": 0.0,
                "report_rate": 0.0,
            }
        )
    return rows


async def get_siem_data_volume(org_id: str, days: int = 30) -> dict[str, Any] | None:
    """Return SIEM log-volume counters from the product usage endpoint."""
    credentials = _get_credentials()
    if not credentials:
        raise HuntressConfigurationError("Huntress credentials are not configured.")
    async with _client(credentials) as client:
        payload = await _get_json(
            client,
            "/siem/usage",
            {"organization_id": org_id, "days": days},
            allow_not_found=True,
        )
    if payload is None:
        return None
    data = payload if isinstance(payload, Mapping) else {}
    total_bytes = _coerce_int(
        data.get("total_bytes")
        or data.get("data_collected_bytes")
        or data.get("bytes_ingested")
    )
    if total_bytes <= 0:
        return None
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    return {
        "data_collected_bytes_30d": total_bytes,
        "window_start": start.replace(tzinfo=None),
        "window_end": end.replace(tzinfo=None),
    }


async def get_soc_event_count(org_id: str) -> dict[str, int] | None:
    """Return SOC event-analysis counters from the latest summary report."""
    report = await get_latest_summary_report(org_id)
    payload = report if isinstance(report, Mapping) else {}
    total = _coerce_int(payload.get("events_analyzed"))
    if total <= 0:
        return None
    return {"total_events_analysed": total}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _resolve_company_sat_account(
    company_id: int,
    sat_id: str | None,
    org_id: str,
    summary: dict[str, Any],
    safe: Any,
) -> str | None:
    """Return the Curricula account ID to sync for a company, or ``None``.

    The stored ``huntress_sat_account_id`` is replaced with the Curricula
    account ID when it was a non-API ID (such as the numeric ID shown in the
    Huntress portal) or was blank and the account is found by the company's
    Huntress organisation ID.
    """
    if not _get_curricula_credentials():
        if sat_id:
            await safe("sat", resolve_sat_account_id(sat_id, org_id))
        return None
    resolved = await safe("sat", resolve_sat_account_id(sat_id, org_id))
    if "sat" in summary["errors"]:
        return None
    if not resolved:
        if sat_id:
            summary["errors"]["sat"] = (
                f"Managed SAT account {sat_id} was not found with the configured "
                "Curricula API credentials, and no Managed SAT account is linked to "
                f"Huntress organisation {org_id}. Curricula account IDs are hashed "
                "strings (for example yJ4v65rAVnxW); use Lookup on the company to "
                "find the right one."
            )
        return None
    if resolved != (str(sat_id) if sat_id else None):
        log_info(
            "Huntress SAT account ID resolved from Curricula",
            company_id=company_id,
            previous=sat_id,
            resolved=resolved,
        )
        try:
            await company_repo.update_company(
                company_id, huntress_sat_account_id=resolved
            )
        except Exception as exc:  # noqa: BLE001 - syncing must still proceed
            log_error(
                "Failed to store resolved Huntress SAT account ID",
                company_id=company_id,
                error=str(exc),
            )
        summary["huntress_sat_account_id"] = resolved
        if sat_id:
            summary["huntress_sat_account_id_previous"] = str(sat_id)
    return resolved


async def refresh_company(company: Mapping[str, Any]) -> dict[str, Any]:
    """Refresh every Huntress product snapshot for one company.

    Each product is pulled inside its own ``try/except`` so a single failing
    endpoint does not blank the rest of the dashboard.
    """

    company_id_raw = company.get("id")
    org_id = (
        (company.get("huntress_organization_id") or "").strip()
        if isinstance(company.get("huntress_organization_id"), str)
        else company.get("huntress_organization_id")
    )
    if company_id_raw is None or not org_id:
        return {
            "company_id": company_id_raw,
            "status": "skipped",
            "reason": "Missing company id or Huntress organisation id",
        }
    company_id = int(company_id_raw)
    org_id = str(org_id)
    sat_id_raw = company.get("huntress_sat_account_id")
    sat_id = (
        sat_id_raw.strip() if isinstance(sat_id_raw, str) else sat_id_raw
    ) or None
    snapshot_at = datetime.utcnow()
    summary: dict[str, Any] = {
        "company_id": company_id,
        "huntress_organization_id": org_id,
        "huntress_sat_account_id": str(sat_id) if sat_id else None,
        "errors": {},
    }

    async def _safe(name: str, coro):
        try:
            return await coro
        except HuntressConfigurationError as exc:
            # Huntress and Managed SAT use separate credentials.  Missing SAT
            # credentials must not abort an otherwise valid EDR sync (and vice
            # versa); expose the product-level failure in the task details.
            log_info(
                "Huntress sync step skipped because it is not configured",
                company_id=company_id,
                step=name,
            )
            summary["errors"][name] = str(exc)
            return None
        except Exception as exc:  # noqa: BLE001 - log and continue
            log_error(
                "Huntress sync step failed",
                company_id=company_id,
                step=name,
                error=str(exc),
            )
            summary["errors"][name] = str(exc)
            return None

    edr = await _safe("edr", get_edr_summary(org_id))
    if edr is not None:
        await huntress_repo.upsert_edr_stats(
            company_id,
            active_incidents=edr["active_incidents"],
            resolved_incidents=edr["resolved_incidents"],
            signals_investigated=edr["signals_investigated"],
            snapshot_at=snapshot_at,
        )
        summary["edr"] = edr

    itdr = await _safe("itdr", get_itdr_summary(org_id))
    if itdr is not None:
        await huntress_repo.upsert_itdr_stats(
            company_id,
            signals_investigated=itdr["signals_investigated"],
            snapshot_at=snapshot_at,
        )
        summary["itdr"] = itdr

    sat_account_id = await _resolve_company_sat_account(
        company_id, sat_id, org_id, summary, _safe
    )
    sat_rows = (
        await _safe("sat_learners", get_sat_learner_breakdown(sat_account_id))
        if sat_account_id
        else None
    )
    if sat_rows is not None:
        sat = summarise_sat_rows(sat_rows)
        await huntress_repo.upsert_sat_stats(
            company_id,
            enrolled_learners=sat.get("enrolled_learners", 0),
            avg_completion_rate=sat["avg_completion_rate"],
            avg_score=sat["avg_score"],
            phishing_clicks=sat["phishing_clicks"],
            phishing_compromises=sat["phishing_compromises"],
            phishing_reports=sat["phishing_reports"],
            snapshot_at=snapshot_at,
        )
        summary["sat"] = sat
        await huntress_repo.replace_sat_learner_progress(
            company_id, sat_rows, snapshot_at=snapshot_at
        )
        summary["sat_learner_rows"] = len(sat_rows)
    elif sat_account_id and "sat_learners" not in summary["errors"]:
        summary["errors"]["sat_learners"] = (
            f"Managed SAT account {sat_account_id} was not accessible with the "
            "configured Curricula API credentials (the learners endpoint returned "
            "404)."
        )

    siem = await _safe("siem", get_siem_data_volume(org_id, days=30))
    if siem is not None:
        await huntress_repo.upsert_siem_stats(
            company_id,
            data_collected_bytes_30d=siem["data_collected_bytes_30d"],
            window_start=siem["window_start"],
            window_end=siem["window_end"],
            snapshot_at=snapshot_at,
        )
        summary["siem"] = {
            "data_collected_bytes_30d": siem["data_collected_bytes_30d"],
        }

    soc = await _safe("soc", get_soc_event_count(org_id))
    if soc is not None:
        await huntress_repo.upsert_soc_stats(
            company_id,
            total_events_analysed=soc["total_events_analysed"],
            snapshot_at=snapshot_at,
        )
        summary["soc"] = soc

    summary["status"] = "ok" if not summary["errors"] else "partial"
    return summary


async def refresh_all_companies() -> dict[str, Any]:
    """Refresh Huntress snapshots for every linked company."""

    if not _get_credentials():
        log_info("Huntress credentials missing; skipping refresh")
        return {"status": "skipped", "reason": "credentials_missing", "companies": []}
    if not await is_module_enabled():
        log_info("Huntress module disabled; skipping refresh")
        return {"status": "skipped", "reason": "module_disabled", "companies": []}

    companies = await company_repo.list_companies()
    results: list[dict[str, Any]] = []
    refreshed = 0
    skipped = 0
    failed = 0
    for company in companies:
        if not company.get("huntress_organization_id"):
            skipped += 1
            continue
        try:
            result = await refresh_company(company)
            results.append(result)
            if result.get("status") == "ok":
                refreshed += 1
            elif result.get("status") == "partial":
                refreshed += 1
            else:
                skipped += 1
        except HuntressConfigurationError as exc:
            log_error("Huntress credentials missing during refresh", error=str(exc))
            return {
                "status": "skipped",
                "reason": "credentials_missing",
                "companies": results,
            }
        except Exception as exc:  # noqa: BLE001
            log_error(
                "Huntress refresh raised an unexpected error",
                company_id=company.get("id"),
                error=str(exc),
            )
            failed += 1
            results.append(
                {
                    "company_id": company.get("id"),
                    "status": "failed",
                    "error": str(exc),
                }
            )

    summary = {
        "status": "ok",
        "refreshed": refreshed,
        "skipped": skipped,
        "failed": failed,
        "companies": results,
    }
    log_info(
        "Huntress refresh completed",
        refreshed=refreshed,
        skipped=skipped,
        failed=failed,
    )
    return summary


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _extract_list(payload: Any, *, key: str) -> list[Any]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, (dict, list))]
    if isinstance(payload, Mapping):
        for candidate_key in (key, "data", "results", "items"):
            value = payload.get(candidate_key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, (dict, list))]
    return []


def _jsonapi_attrs(row: Mapping[str, Any]) -> dict[str, Any]:
    attrs = row.get("attributes")
    if isinstance(attrs, Mapping):
        merged = dict(attrs)
        if row.get("id") is not None:
            merged.setdefault("id", row.get("id"))
        return merged
    return dict(row)


def _extract_next_page_token(payload: Any) -> str | None:
    """Return the ``next_page_token`` from a Huntress paginated response, or ``None``."""
    if not isinstance(payload, Mapping):
        return None
    pagination = payload.get("pagination")
    if isinstance(pagination, Mapping):
        token = pagination.get("next_page_token")
        if token:
            return str(token)
    return None


def _extract_total(payload: Any, list_key: str) -> int:
    if isinstance(payload, Mapping):
        for key in ("total", "total_count", "count"):
            value = payload.get(key)
            if value is not None:
                return _coerce_int(value)
        nested = _extract_list(payload, key=list_key)
        return len(nested)
    if isinstance(payload, list):
        return len(payload)
    return 0


def _coerce_int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0


def _coerce_float(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "HuntressConfigurationError",
    "credentials_status",
    "get_latest_summary_report",
    "get_edr_summary",
    "get_itdr_summary",
    "get_sat_summary",
    "get_sat_learner_breakdown",
    "get_siem_data_volume",
    "get_soc_event_count",
    "is_module_enabled",
    "list_organizations",
    "list_sat_accounts",
    "refresh_all_companies",
    "refresh_company",
    "resolve_sat_account_id",
    "summarise_sat_rows",
]
