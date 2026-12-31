"""Reporting handlers for the ``reporting`` feature pack."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from starlette.datastructures import FormData

from app.core.logging import log_error
from app.security.flash import flash_redirect

_REPORTING_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# A number held as text. Leading zeros mark an identifier, such as a phone number.
_NUMERIC_TEXT_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")
UNCATEGORISED = "Uncategorised"
# Manage reports table columns: tables.js sorts on ``sort`` and offers a
# multi-select filter for ``filter_options: multiple`` columns.
REPORT_COLUMNS = (
    {"key": "name", "label": "Name", "sort": "string"},
    {"key": "category", "label": "Category", "sort": "string", "filter_options": "multiple"},
    {"key": "slug", "label": "Slug", "sort": "string", "default_visible": False},
    {"key": "description", "label": "Description", "sort": "string"},
    {"key": "system", "label": "System", "sort": "string", "filter_options": "multiple"},
    {"key": "company_scoped", "label": "Company scoped", "sort": "string", "filter_options": "multiple"},
    {"key": "updated", "label": "Updated", "sort": "date"},
)
# Keys are raw module status reasons; values are the client-safe labels we expose.
_APPROVED_AI_QUERY_MODULE_REASONS = {
    "Module disabled": "Module disabled",
    "Module not fully configured": "Module not fully configured",
    "pending_restart": "Module pending restart",
}
_REPORTING_QUERY_CLIENT_MESSAGES = {
    "required": "SQL query is required.",
    "multiple_statements": "Only a single SELECT statement is allowed (found multiple statements).",
    "select_only": "Only SELECT statements are allowed.",
    "forbidden_keyword": "Statement contains a forbidden SQL keyword.",
    "forbidden_phrase": "Statement contains a forbidden SQL phrase.",
    "unreadable": "Check the quotes and comments in this query.",
    "secret_column": "The query uses a column that holds secrets in a way that could reveal it.",
}
_AI_QUERY_CLIENT_MESSAGES = {
    "module_no_query": "The configured LLM module did not generate a query.",
    "response_no_query": "The configured LLM returned no SQL query.",
    "module_disabled": "Module disabled",
    "module_unconfigured": "Module not fully configured",
    "module_pending_restart": "Module pending restart",
}


_AI_QUERY_REJECTED_WARNING = (
    "The database rejected this query when it was test-run. Review and correct it before saving."
)
_AI_QUERY_UNVERIFIED_WARNING = (
    "The query could not be test-run against the database. Use Test query before saving."
)
_DRY_RUN_UNAVAILABLE = object()


class _ClientSafeAIQueryError(ValueError):
    """Identifies an approved, static message that may be returned to the UI."""

    def __init__(self, client_code: str) -> None:
        super().__init__(client_code)
        self.client_code = client_code


class _AIQueryModuleFailure(RuntimeError):
    """Raised when the backing AI module fails with non-public diagnostics."""


def _main():
    from app import main as main_module

    return main_module


def _reporting_message(value: str | None, *, max_length: int = 240) -> str | None:
    if not value:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    return cleaned[:max_length]


def _approved_ai_query_module_reason(value: Any) -> str | None:
    cleaned = _reporting_message(str(value) if value is not None else None)
    approved_reason = _APPROVED_AI_QUERY_MODULE_REASONS.get(cleaned)
    if approved_reason == "Module disabled":
        return "module_disabled"
    if approved_reason == "Module not fully configured":
        return "module_unconfigured"
    if approved_reason == "Module pending restart":
        return "module_pending_restart"
    return None


def _reporting_query_client_message(exc: Exception) -> str:
    """Map validation error codes to static text without exposing exception data."""
    client_code = getattr(exc, "client_code", None)
    message = _REPORTING_QUERY_CLIENT_MESSAGES.get(client_code)
    if message is None:
        log_error(
            "Reporting AI query validation failed with an unrecognized code",
            error_type=type(exc).__name__,
        )
        return "The generated SQL query did not pass validation."
    return message


def _ai_query_client_message(exc: _ClientSafeAIQueryError) -> str:
    """Resolve only locally issued AI error codes to approved static text."""
    message = _AI_QUERY_CLIENT_MESSAGES.get(exc.client_code)
    if message is None:
        log_error(
            "Reporting AI query failed with an unrecognized client-safe code",
            error_type=type(exc).__name__,
        )
        return "The AI query request could not be completed."
    return message


def _reporting_user_label(record: Any) -> str:
    first = (record.get("first_name") or "").strip()
    last = (record.get("last_name") or "").strip()
    name = (f"{first} {last}").strip()
    email = (record.get("email") or "").strip()
    if name and email:
        return f"{name} <{email}>"
    return name or email or f"User #{record.get('id')}"


async def _list_reporting_eligible_users(
    company_id: int | None,
) -> list[dict[str, Any]]:
    from app.repositories import users as user_repo

    if company_id is None:
        return []
    rows = await user_repo.list_users_for_company(int(company_id))
    eligible: list[dict[str, Any]] = []
    for record in rows or []:
        if record.get("is_super_admin"):
            continue
        try:
            user_id = int(record.get("id"))
        except (TypeError, ValueError):
            continue
        eligible.append({"id": user_id, "label": _reporting_user_label(record)})
    eligible.sort(key=lambda item: item["label"].lower())
    return eligible


async def _require_reporting_access(request: Request):

    user, redirect = await _main()._require_authenticated_user(request)
    if redirect:
        return None, False, redirect
    is_super_admin = bool(user.get("is_super_admin"))
    if not (
        is_super_admin
        or await _main()._is_helpdesk_technician(user, request)
        or await _main()._has_menu_page_access(request, user, "menu.reporting")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Reporting access requires the Reporting permission.",
        )
    return user, is_super_admin, None


async def _resolve_user_can_run_report(
    user: Any, is_super_admin: bool, query_id: int
) -> bool:
    from app.core.logging import log_error
    from app.repositories import reporting as reporting_repo

    if is_super_admin:
        return True
    user_id = user.get("id")
    if user_id is None:
        return False
    try:
        return await reporting_repo.user_has_permission(int(query_id), int(user_id))
    except Exception as exc:  # pragma: no cover - defensive
        log_error("Failed to check reporting permission", error=str(exc))
        return False


def _parse_reporting_form(form: FormData) -> dict[str, Any]:
    name = (form.get("name") or "").strip()
    slug = (form.get("slug") or "").strip().lower()
    description = (form.get("description") or "").strip() or None
    category = " ".join((form.get("category") or "").split()) or None
    sql_query = (form.get("sql_query") or "").strip()
    raw_user_ids = (
        form.getlist("permission_user_ids") if hasattr(form, "getlist") else []
    )
    user_ids: list[int] = []
    for raw in raw_user_ids or []:
        try:
            user_ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    return {
        "name": name,
        "slug": slug,
        "description": description,
        "category": category,
        "sql_query": sql_query,
        "user_ids": user_ids,
    }


def _reporting_slug(name: str) -> str:
    """Build the stable, URL-safe identifier used when a report is created."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:120]


def _validate_reporting_input(payload: dict[str, Any]) -> str | None:
    from app.services import reporting as reporting_service

    if not payload["name"]:
        return "Report name is required."
    if len(payload["name"]) > 255:
        return "Report name must be 255 characters or fewer."
    if not payload["slug"]:
        return "Slug is required."
    if len(payload["slug"]) > 120:
        return "Slug must be 120 characters or fewer."
    if not _REPORTING_SLUG_RE.match(payload["slug"]):
        return "Slug may only contain letters, digits, underscores, and hyphens."
    if not payload["sql_query"]:
        return "SQL query is required."
    if payload["description"] and len(payload["description"]) > 1000:
        return "Description must be 1000 characters or fewer."
    if payload.get("category") and len(payload["category"]) > 64:
        return "Category must be 64 characters or fewer."
    try:
        reporting_service.validate_select_query(payload["sql_query"])
    except reporting_service.ReportingQueryError as exc:
        return str(exc)
    return None


def _result_columns(
    columns: list[str], rows: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Describe how tables.js sorts and filters each column of a report result.

    A report can return any columns, so the kind comes from the values.
    """
    described = []
    for column in columns:
        values = [row[column] for row in rows if row.get(column) is not None]
        sort, filter_type = "string", "text"
        if values:
            if all(
                isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
                for value in values
            ):
                sort = filter_type = "number"
            elif all(isinstance(value, date) for value in values):
                sort = filter_type = "date"
            elif all(
                isinstance(value, str) and _NUMERIC_TEXT_RE.fullmatch(value)
                for value in values
            ):
                sort = "number"
        described.append(
            {"key": column, "label": column, "sort": sort, "filter_type": filter_type}
        )
    return described


async def reporting_page(
    request: Request,
    report: int | None = Query(default=None),
    error: str | None = Query(default=None),
):
    from app.repositories import reporting as reporting_repo
    from app.services import audit as audit_service
    from app.services import reporting as reporting_service

    user, is_super_admin, redirect = await _require_reporting_access(request)
    if redirect:
        return redirect

    user_id = int(user.get("id")) if user.get("id") is not None else 0
    if is_super_admin:
        available = await reporting_repo.list_queries()
    else:
        available = await reporting_repo.list_queries_for_user(user_id)
    available_reports = [
        {
            "id": entry["id"],
            "name": entry["name"],
            "slug": entry.get("slug"),
        }
        for entry in available
    ]

    selected_report = None
    result = None
    error_message = _reporting_message(error)
    generated_at_iso: str | None = None
    if report is not None:
        record = await reporting_repo.get_query(int(report))
        if not record:
            error_message = "The requested report no longer exists."
        else:
            allowed = await _resolve_user_can_run_report(
                user, is_super_admin, record["id"]
            )
            if not allowed:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You do not have permission to run this report.",
                )
            selected_report = record
            try:
                result = await reporting_service.run_query_with_context(
                    record["sql_query"],
                    company_id=getattr(request.state, "active_company_id", None),
                )
                generated_at_iso = datetime.now(timezone.utc).isoformat()
                await audit_service.record(
                    action="reporting.report.run",
                    request=request,
                    user_id=user.get("id"),
                    entity_type="reporting_query",
                    entity_id=int(record["id"]),
                    metadata={"slug": record.get("slug")},
                )
            except reporting_service.ReportingQueryError as exc:
                error_message = f"Report query is invalid: {exc}"
            except Exception as exc:  # pragma: no cover - defensive
                from app.core.logging import log_error

                log_error("Reporting query execution failed", error=str(exc))
                error_message = f"Report failed to execute: {exc}"

    result = result or {"columns": [], "rows": [], "row_count": 0, "truncated": False}
    extra = {
        "title": "Reporting",
        "available_reports": available_reports,
        "selected_report": selected_report,
        "result": result,
        "result_columns": _result_columns(result["columns"], result["rows"]),
        "generated_at_iso": generated_at_iso,
        "max_rows": reporting_service.MAX_RESULT_ROWS,
        "error_message": error_message,
        "can_admin_reporting": is_super_admin,
    }
    return await _main()._render_template(
        "reporting/index.html", request, user, extra=extra
    )


async def reporting_export(
    request: Request, report_id: int, format: str = Query(default="csv")
):
    from app.repositories import reporting as reporting_repo
    from app.services import audit as audit_service
    from app.services import reporting as reporting_service

    user, is_super_admin, redirect = await _require_reporting_access(request)
    if redirect:
        return redirect

    record = await reporting_repo.get_query(int(report_id))
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Report not found."
        )
    allowed = await _resolve_user_can_run_report(user, is_super_admin, record["id"])
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to run this report.",
        )

    fmt = (format or "csv").strip().lower()
    if fmt not in {"csv", "json", "xml", "pdf"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported export format.",
        )

    try:
        result = await reporting_service.run_query_with_context(
            record["sql_query"],
            company_id=getattr(request.state, "active_company_id", None),
        )
    except reporting_service.ReportingQueryError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    await audit_service.record(
        action="reporting.report.export",
        request=request,
        user_id=user.get("id"),
        entity_type="reporting_query",
        entity_id=int(record["id"]),
        metadata={
            "slug": record.get("slug"),
            "format": fmt,
            "row_count": result["row_count"],
        },
    )

    base_filename = record.get("slug") or f"report-{record['id']}"
    columns = result["columns"]
    rows = result["rows"]

    if fmt == "csv":
        body = reporting_service.export_csv(columns, rows)
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{base_filename}.csv"'
            },
        )
    if fmt == "json":
        body = reporting_service.export_json(columns, rows)
        return Response(
            content=body,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{base_filename}.json"'
            },
        )
    if fmt == "xml":
        body = reporting_service.export_xml(columns, rows)
        return Response(
            content=body,
            media_type="application/xml; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{base_filename}.xml"'
            },
        )
    # PDF
    try:
        from app.services.pdf_rendering import render_pdf
    except (
        ImportError,
        OSError,
    ) as exc:  # pragma: no cover - depends on system packages
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "PDF export requires WeasyPrint and its native dependencies. "
                "See https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#installation"
            ),
        ) from exc
    html = reporting_service.export_html_for_pdf(
        record.get("name") or "Report",
        record.get("description"),
        columns,
        rows,
        datetime.now(timezone.utc),
    )
    pdf_bytes = await render_pdf(html, base_url=str(request.base_url))
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{base_filename}.pdf"'},
    )


async def admin_reporting(
    request: Request,
):
    from app.repositories import reporting as reporting_repo
    from app.services import reporting as reporting_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    records = await reporting_repo.list_queries()
    reports_payload: list[dict[str, Any]] = []
    for record in records:
        prepared = dict(record)
        prepared["category"] = (record.get("category") or "").strip() or UNCATEGORISED
        prepared["updated_at_iso"] = _main()._to_iso(record.get("updated_at"))
        # Worked out from the SQL on every load, so edits are reflected at once.
        prepared["company_scoped"] = reporting_service.uses_company_context(
            str(record.get("sql_query") or "")
        )
        reports_payload.append(prepared)
    reports_payload.sort(
        key=lambda report: (
            report["category"] == UNCATEGORISED,
            report["category"].lower(),
            str(report.get("name") or "").lower(),
        )
    )
    extra = {
        "title": "Reporting · Manage reports",
        "reports": reports_payload,
        "report_columns": REPORT_COLUMNS,
    }
    return await _main()._render_template(
        "admin/reporting.html", request, user, extra=extra
    )


async def admin_reporting_new(request: Request):
    from app.repositories import reporting as reporting_repo
    from app.services import report_query_builder
    from app.services import reporting as reporting_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    eligible = await _list_reporting_eligible_users(
        getattr(request.state, "active_company_id", None)
    )
    extra = {
        "title": "New report",
        "form_heading": "New report",
        "submit_label": "Create report",
        "form_action": "/admin/reporting",
        "report": {},
        "eligible_users": eligible,
        "granted_user_ids": set(),
        "max_rows": reporting_service.MAX_RESULT_ROWS,
        "test_action": "/admin/reporting",
        "builder_schema": await report_query_builder.describe_schema(),
        "report_categories": await reporting_repo.list_categories(),
    }
    return await _main()._render_template(
        "admin/reporting_form.html", request, user, extra=extra
    )


async def admin_reporting_ai_query(request: Request):
    """Generate or refine a report query with the configured LLM module."""
    from app.services import modules as modules_service
    from app.services import report_query_builder, reporting as reporting_service

    _user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return JSONResponse({"error": "Authentication required."}, status_code=401)
    try:
        form = await request.form()
    except (AssertionError, RuntimeError, ValueError) as exc:
        if isinstance(exc, AssertionError) and "python-multipart" not in str(exc):
            raise
        return JSONResponse(
            {"error": "Unable to read the query request payload."}, status_code=400
        )
    instruction = str(form.get("instruction") or "").strip()
    current_sql = str(form.get("current_sql") or "").strip()
    if not instruction:
        return JSONResponse({"error": "Describe the report you want."}, status_code=400)
    try:
        schema = await report_query_builder.describe_schema()
        messages = report_query_builder.build_ai_messages(
            schema, instruction[:4000], current_sql[:16000]
        )
        # The newest query that passed the read-only safety checks, with the
        # problems that remained when it was returned.
        best: tuple[str, str, list[str]] | None = None
        pending_error: Exception | None = None
        for _attempt in range(report_query_builder.AI_MAX_ATTEMPTS):
            try:
                response = await _request_ai_query(
                    modules_service, report_query_builder, messages
                )
            except (_ClientSafeAIQueryError, _AIQueryModuleFailure):
                # A failed repair attempt should not discard a usable query.
                if best is not None:
                    break
                raise
            sql, summary = report_query_builder.extract_ai_sql(response)
            if not sql:
                pending_error = _ClientSafeAIQueryError("response_no_query")
                messages = report_query_builder.build_ai_retry_messages(
                    messages,
                    "",
                    ['The reply did not contain a SELECT query in the "sql" field.'],
                )
                continue
            try:
                sql = reporting_service.validate_select_query(sql)
            except reporting_service.ReportingQueryError as exc:
                pending_error = exc
                messages = report_query_builder.build_ai_retry_messages(
                    messages, sql, [str(exc)]
                )
                continue
            problems = report_query_builder.check_query_against_schema(sql, schema)
            warnings = list(problems)
            if not problems:
                database_error = await _dry_run_ai_query(report_query_builder, sql)
                if database_error is _DRY_RUN_UNAVAILABLE:
                    warnings = [_AI_QUERY_UNVERIFIED_WARNING]
                elif database_error:
                    problems = ["The database rejected it: " + database_error]
                    warnings = [_AI_QUERY_REJECTED_WARNING]
            best = (sql, summary, warnings)
            pending_error = None
            if not problems:
                break
            messages = report_query_builder.build_ai_retry_messages(
                messages, sql, problems
            )
        if best is None:
            raise pending_error or _ClientSafeAIQueryError("response_no_query")
    except reporting_service.ReportingQueryError as exc:
        return JSONResponse(
            {"error": _reporting_query_client_message(exc)}, status_code=400
        )
    except _ClientSafeAIQueryError as exc:
        return JSONResponse({"error": _ai_query_client_message(exc)}, status_code=400)
    except _AIQueryModuleFailure:
        return JSONResponse(
            {
                "error": "The AI query service is unavailable. Check that an LLM module is enabled and configured."
            },
            status_code=503,
        )
    except Exception as exc:
        log_error(
            "Reporting AI query generation failed",
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            {
                "error": "The AI query service is unavailable. Check that an LLM module is enabled and configured."
            },
            status_code=503,
        )
    sql, summary, warnings = best
    payload: dict[str, Any] = {"sql": sql, "summary": summary}
    if warnings:
        payload["warnings"] = warnings
    return JSONResponse(payload)


async def _request_ai_query(modules_service, report_query_builder, messages):
    """Send one query-generation conversation to the configured LLM module."""
    module_payload: dict[str, Any] = {
        # Completion-only providers (Ollama's generate endpoint) receive just
        # the prompt, so it must carry the system rules too.
        "prompt": report_query_builder.flatten_messages(messages),
        "messages": messages,
        "stage": "report_query_builder",
        "format": "json",
        "temperature": 0.1,
        "num_ctx": report_query_builder.configured_ai_context_tokens(),
    }
    model_override = report_query_builder.configured_ai_model()
    if model_override:
        module_payload["model"] = model_override
    response = await modules_service.trigger_module(
        "ollama",
        module_payload,
        background=False,
    )
    if not modules_service.module_result_succeeded(response):
        reason = response.get("last_error") or response.get("reason")
        if response.get("status") == "skipped" and reason is None:
            raise _ClientSafeAIQueryError("module_no_query")
        safe_reason = _approved_ai_query_module_reason(reason)
        if safe_reason:
            raise _ClientSafeAIQueryError(safe_reason)
        log_error(
            "Reporting AI query module failed",
            status=str(response.get("status") or ""),
            reason_type=type(reason).__name__,
            reason_length=len(str(reason)) if reason is not None else 0,
        )
        raise _AIQueryModuleFailure("module failure")
    return response


async def _dry_run_ai_query(report_query_builder, sql: str):
    """Return the database error for ``sql``, ``None``, or ``_DRY_RUN_UNAVAILABLE``."""
    try:
        return await report_query_builder.dry_run_query(sql)
    except Exception as exc:  # noqa: BLE001 - verification is best effort
        log_error(
            "Reporting AI query dry run unavailable",
            error_type=type(exc).__name__,
        )
        return _DRY_RUN_UNAVAILABLE


async def admin_reporting_edit(request: Request, report_id: int):
    from app.repositories import reporting as reporting_repo
    from app.services import report_query_builder
    from app.services import reporting as reporting_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    record = await reporting_repo.get_query(int(report_id))
    if not record:
        return flash_redirect("/admin/reporting", "Report not found", "error")
    eligible = await _list_reporting_eligible_users(
        getattr(request.state, "active_company_id", None)
    )
    granted_ids = set(await reporting_repo.list_permission_user_ids(int(report_id)))
    extra = {
        "title": f"Edit report · {record['name']}",
        "form_heading": f"Edit report · {record['name']}",
        "submit_label": "Save changes",
        "form_action": f"/admin/reporting/{int(report_id)}",
        "report": record,
        "eligible_users": eligible,
        "granted_user_ids": granted_ids,
        "max_rows": reporting_service.MAX_RESULT_ROWS,
        "test_action": f"/admin/reporting/{int(report_id)}",
        "builder_schema": await report_query_builder.describe_schema(),
        "report_categories": await reporting_repo.list_categories(),
    }
    return await _main()._render_template(
        "admin/reporting_form.html", request, user, extra=extra
    )


async def admin_reporting_clone(request: Request, report_id: int):
    from app.repositories import reporting as reporting_repo
    from app.services import report_query_builder
    from app.services import reporting as reporting_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    record = await reporting_repo.get_query(int(report_id))
    if not record:
        return flash_redirect("/admin/reporting", "Report not found", "error")

    eligible = await _list_reporting_eligible_users(
        getattr(request.state, "active_company_id", None)
    )
    granted_ids = set(await reporting_repo.list_permission_user_ids(int(report_id)))
    clone_name = f"{record['name']} (Copy)"
    cloned_report = {
        **record,
        "id": None,
        "name": clone_name,
        "slug": _reporting_slug(clone_name),
    }
    extra = {
        "title": f"Clone report · {record['name']}",
        "form_heading": f"Clone report · {record['name']}",
        "submit_label": "Create cloned report",
        "form_action": "/admin/reporting",
        "report": cloned_report,
        "eligible_users": eligible,
        "granted_user_ids": granted_ids,
        "max_rows": reporting_service.MAX_RESULT_ROWS,
        "test_action": "/admin/reporting",
        "builder_schema": await report_query_builder.describe_schema(),
        "report_categories": await reporting_repo.list_categories(),
    }
    return await _main()._render_template(
        "admin/reporting_form.html", request, user, extra=extra
    )


async def admin_reporting_create(request: Request):
    from app.repositories import reporting as reporting_repo
    from app.services import audit as audit_service
    from app.services import report_query_builder
    from app.services import reporting as reporting_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    payload = _parse_reporting_form(form)
    payload["slug"] = _reporting_slug(payload["name"])
    error = _validate_reporting_input(payload)
    if form.get("action") in {"preview", "test"}:
        preview_result = None
        preview_error = error
        if not preview_error:
            try:
                preview_result = await reporting_service.run_query_with_context(
                    payload["sql_query"],
                    company_id=getattr(request.state, "active_company_id", None),
                )
            except reporting_service.ReportingQueryError as exc:
                preview_error = f"Report query is invalid: {exc}"
            except Exception as exc:  # pragma: no cover - defensive
                from app.core.logging import log_error

                log_error("Reporting preview query execution failed", error=str(exc))
                preview_error = f"Report failed to execute: {exc}"

        extra = {
            "title": "New report",
            "form_heading": "New report",
            "submit_label": "Create report",
            "form_action": "/admin/reporting",
            "test_action": "/admin/reporting",
            "report": payload,
            "eligible_users": await _list_reporting_eligible_users(
                getattr(request.state, "active_company_id", None)
            ),
            "granted_user_ids": set(payload["user_ids"]),
            "max_rows": reporting_service.MAX_RESULT_ROWS,
            "builder_schema": await report_query_builder.describe_schema(),
            "report_categories": await reporting_repo.list_categories(),
            "test_result": preview_result,
            "test_error": preview_error,
        }
        return await _main()._render_template(
            "admin/reporting_form.html", request, user, extra=extra
        )
    if error:
        return flash_redirect("/admin/reporting/new", error, "error")
    existing = await reporting_repo.get_query_by_slug(payload["slug"])
    if existing:
        return flash_redirect(
            "/admin/reporting/new", "That slug is already in use.", "error"
        )
    new_id = await reporting_repo.create_query(
        slug=payload["slug"],
        name=payload["name"],
        description=payload["description"],
        sql_query=payload["sql_query"],
        created_by=user.get("id"),
        category=payload["category"],
    )
    await reporting_repo.replace_permissions(int(new_id), payload["user_ids"])
    await audit_service.record(
        action="reporting.report.create",
        request=request,
        user_id=user.get("id"),
        entity_type="reporting_query",
        entity_id=int(new_id),
        after={
            "slug": payload["slug"],
            "name": payload["name"],
            "description": payload["description"],
            "category": payload["category"],
            "permission_user_ids": payload["user_ids"],
        },
    )
    return flash_redirect("/admin/reporting", "Report created.", "success")


async def admin_reporting_update(request: Request, report_id: int):
    from app.repositories import reporting as reporting_repo
    from app.services import audit as audit_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    record = await reporting_repo.get_query(int(report_id))
    if not record:
        return flash_redirect("/admin/reporting", "Report not found", "error")
    form = await request.form()
    payload = _parse_reporting_form(form)
    # A report slug is a permanent identifier. Ignore any forged or stale form
    # value so existing integrations cannot be broken by an edit.
    payload["slug"] = record["slug"]
    error = _validate_reporting_input(payload)
    if form.get("action") in {"preview", "test"}:
        from app.services import report_query_builder
        from app.services import reporting as reporting_service

        test_result = None
        test_error = error
        if not test_error:
            try:
                test_result = await reporting_service.run_query_with_context(
                    payload["sql_query"],
                    company_id=getattr(request.state, "active_company_id", None),
                )
            except reporting_service.ReportingQueryError as exc:
                test_error = f"Report query is invalid: {exc}"
            except Exception as exc:  # pragma: no cover - defensive
                from app.core.logging import log_error

                log_error("Reporting test query execution failed", error=str(exc))
                test_error = f"Report failed to execute: {exc}"

        eligible = await _list_reporting_eligible_users(
            getattr(request.state, "active_company_id", None)
        )
        preview_report = {**record, **payload}
        extra = {
            "title": f"Edit report · {record['name']}",
            "form_heading": f"Edit report · {record['name']}",
            "submit_label": "Save changes",
            "form_action": f"/admin/reporting/{int(report_id)}",
            "test_action": f"/admin/reporting/{int(report_id)}",
            "report": preview_report,
            "eligible_users": eligible,
            "granted_user_ids": set(payload["user_ids"]),
            "max_rows": reporting_service.MAX_RESULT_ROWS,
            "builder_schema": await report_query_builder.describe_schema(),
            "report_categories": await reporting_repo.list_categories(),
            "test_result": test_result,
            "test_error": test_error,
        }
        return await _main()._render_template(
            "admin/reporting_form.html", request, user, extra=extra
        )
    if error:
        return flash_redirect(f"/admin/reporting/{int(report_id)}/edit", error, "error")
    before_snapshot = {
        "slug": record.get("slug"),
        "name": record.get("name"),
        "description": record.get("description"),
        "category": record.get("category"),
        "sql_query": record.get("sql_query"),
    }
    await reporting_repo.update_query(
        int(report_id),
        name=payload["name"],
        description=payload["description"],
        sql_query=payload["sql_query"],
        category=payload["category"],
    )
    await reporting_repo.replace_permissions(int(report_id), payload["user_ids"])
    await audit_service.record(
        action="reporting.report.update",
        request=request,
        user_id=user.get("id"),
        entity_type="reporting_query",
        entity_id=int(report_id),
        before=before_snapshot,
        after={
            "slug": payload["slug"],
            "name": payload["name"],
            "description": payload["description"],
            "category": payload["category"],
            "sql_query": payload["sql_query"],
            "permission_user_ids": payload["user_ids"],
        },
    )
    return flash_redirect("/admin/reporting", "Report updated.", "success")


async def admin_reporting_delete(request: Request, report_id: int):
    from app.repositories import reporting as reporting_repo
    from app.services import audit as audit_service

    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    record = await reporting_repo.get_query(int(report_id))
    if not record:
        return flash_redirect("/admin/reporting", "Report not found", "error")
    await reporting_repo.delete_query(int(report_id))
    await audit_service.record(
        action="reporting.report.delete",
        request=request,
        user_id=user.get("id"),
        entity_type="reporting_query",
        entity_id=int(report_id),
        before={
            "slug": record.get("slug"),
            "name": record.get("name"),
            "description": record.get("description"),
        },
    )
    return flash_redirect(
        "/admin/reporting",
        f"Deleted report '{record.get('name')}'.",
        "success",
    )


__all__ = [
    "reporting_page",
    "reporting_export",
    "admin_reporting",
    "admin_reporting_new",
    "admin_reporting_edit",
    "admin_reporting_clone",
    "admin_reporting_create",
    "admin_reporting_update",
    "admin_reporting_delete",
    "admin_reporting_ai_query",
]
