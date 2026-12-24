from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Awaitable, Callable, Mapping, MutableMapping, Sequence
from urllib.parse import quote as _url_quote

import httpx
from loguru import logger

from app.core.logging import log_warning
from app.repositories import assets as assets_repo
from app.repositories import asset_custom_fields as asset_custom_fields_repo
from app.repositories import companies as company_repo
from app.repositories import company_recurring_invoice_items as recurring_items_repo
from app.repositories import invoice_lines as invoice_lines_repo
from app.repositories import huntress as huntress_repo
from app.repositories import staff as staff_repo
from app.repositories import invoices as invoice_repo
from app.repositories import ticket_billed_time_entries as billed_time_repo
from app.repositories import ticket_statuses as ticket_status_repo
from app.repositories import tickets as tickets_repo
from app.repositories import users as users_repo
from app.services.billing_time import format_billable_minutes
from app.services import modules as modules_service
from app.services import value_templates, webhook_monitor

TicketFetcher = Callable[[int], Awaitable[Mapping[str, Any] | None]]
RepliesFetcher = Callable[[int], Awaitable[Sequence[Mapping[str, Any]] | None]]
CompanyFetcher = Callable[[int], Awaitable[Mapping[str, Any] | None]]
OrderSummaryFetcher = Callable[[str, int], Awaitable[Mapping[str, Any] | None]]
OrderItemsFetcher = Callable[[str, int], Awaitable[Sequence[Mapping[str, Any]] | None]]
QuoteSummaryFetcher = Callable[[str, int], Awaitable[Mapping[str, Any] | None]]
QuoteItemsFetcher = Callable[[str, int], Awaitable[Sequence[Mapping[str, Any]] | None]]
XERO_ITEM_NAME_MAX_LENGTH = 50
_XERO_ERROR_DETAIL_MAX_LENGTH = 500
_XERO_INVOICE_NUMBER_SUFFIX_RE = re.compile(r"^(.*)(\d+)$")
_INVOICED_TICKET_STATUS_ENV = "TICKET_INVOICED_STATUS"
_DEFAULT_INVOICED_TICKET_STATUS = "closed"
_DEFAULT_INVOICE_DUE_DAYS = 14
_MAX_INVOICE_DUE_DAYS = 3650


def resolve_invoice_due_days(company: Mapping[str, Any] | None = None) -> int:
    """Resolve invoice terms, preferring a company's explicit override."""

    company_value = company.get("invoice_due_days") if company else None
    if company_value is not None and str(company_value).strip() != "":
        try:
            due_days = int(company_value)
        except (TypeError, ValueError):
            due_days = -1
        if 0 <= due_days <= _MAX_INVOICE_DUE_DAYS:
            return due_days

    env_value = str(os.getenv("XERO_INVOICE_DUE_DAYS", _DEFAULT_INVOICE_DUE_DAYS)).strip()
    try:
        due_days = int(env_value)
    except (TypeError, ValueError):
        due_days = _DEFAULT_INVOICE_DUE_DAYS
    if not 0 <= due_days <= _MAX_INVOICE_DUE_DAYS:
        due_days = _DEFAULT_INVOICE_DUE_DAYS
    return due_days


def resolve_invoiced_ticket_status() -> str:
    """Return the ticket status applied after successful invoice creation."""

    configured = os.getenv(_INVOICED_TICKET_STATUS_ENV, _DEFAULT_INVOICED_TICKET_STATUS)
    status = ticket_status_repo.slugify_status_label(configured)
    return status or _DEFAULT_INVOICED_TICKET_STATUS


async def ticket_status_before_invoicing(ticket_id: int, invoiced_status: str) -> str | None:
    """The status to compare with after billing. Never raises, so billing always goes on."""

    try:
        return (await tickets_repo.get_ticket(ticket_id) or {}).get("status")
    except Exception as exc:  # noqa: BLE001 - only the "Ticket closed" automations are missed
        logger.error("Failed to read ticket status before invoicing", ticket_id=ticket_id, error=str(exc))
        return invoiced_status


class _TemplateValues(dict[str, Any]):
    def __missing__(self, key: str) -> str:
        return ""


def _requester_display_name(record: Mapping[str, Any] | None) -> str:
    if not isinstance(record, Mapping):
        return ""
    first = str(record.get("first_name") or "").strip()
    last = str(record.get("last_name") or "").strip()
    full_name = " ".join(part for part in (first, last) if part)
    return (
        full_name
        or str(record.get("display_name") or "").strip()
        or str(record.get("name") or "").strip()
        or str(record.get("email") or "").strip()
    )


def _ticket_requester_name(ticket: Mapping[str, Any]) -> str:
    for key in ("requester_name", "requester_display_name", "requester_label", "contact_name", "name"):
        value = str(ticket.get(key) or "").strip()
        if value:
            return value
    requester = ticket.get("requester")
    if isinstance(requester, Mapping):
        return _requester_display_name(requester)
    return ""


def _ticket_requester_email(ticket: Mapping[str, Any]) -> str:
    for key in ("requester_email", "email", "contact_email"):
        value = str(ticket.get(key) or "").strip()
        if value:
            return value
    requester = ticket.get("requester")
    if isinstance(requester, Mapping):
        return str(requester.get("email") or "").strip()
    return ""


async def resolve_ticket_requester(
    ticket: Mapping[str, Any],
    *,
    requester_cache: MutableMapping[int, Mapping[str, Any]] | None = None,
    staff_requester_cache: MutableMapping[int, Mapping[str, Any]] | None = None,
) -> tuple[str, str]:
    """Resolve requester display fields for invoice template substitutions."""

    requester_name = _ticket_requester_name(ticket)
    requester_email = _ticket_requester_email(ticket)

    if not requester_name or not requester_email:
        requester_id = ticket.get("requester_id")
        try:
            requester_id_int = int(requester_id) if requester_id is not None else 0
        except (TypeError, ValueError):
            requester_id_int = 0
        if requester_id_int > 0:
            requester: Mapping[str, Any] | None
            if requester_cache is not None and requester_id_int in requester_cache:
                requester = requester_cache[requester_id_int]
            else:
                requester = await users_repo.get_user_by_id(requester_id_int) or {}
                if requester_cache is not None:
                    requester_cache[requester_id_int] = requester
            if not requester_name:
                requester_name = _requester_display_name(requester)
            if not requester_email:
                requester_email = str((requester or {}).get("email") or "").strip()

    if not requester_name or not requester_email:
        requester_staff_id = ticket.get("requester_staff_id")
        try:
            requester_staff_id_int = int(requester_staff_id) if requester_staff_id is not None else 0
        except (TypeError, ValueError):
            requester_staff_id_int = 0
        if requester_staff_id_int > 0:
            staff_requester: Mapping[str, Any] | None
            if staff_requester_cache is not None and requester_staff_id_int in staff_requester_cache:
                staff_requester = staff_requester_cache[requester_staff_id_int]
            else:
                staff_requester = await staff_repo.get_staff_by_id(requester_staff_id_int) or {}
                if staff_requester_cache is not None:
                    staff_requester_cache[requester_staff_id_int] = staff_requester
            if not requester_name:
                requester_name = _requester_display_name(staff_requester)
            if not requester_email:
                requester_email = str((staff_requester or {}).get("email") or "").strip()

    return requester_name, requester_email


def _normalise_status_filter(
    statuses: Sequence[Any] | str | None,
) -> set[str] | None:
    if statuses in (None, ""):
        return None

    candidates: list[Any]
    if isinstance(statuses, str):
        text = statuses.strip()
        if not text:
            return None
        parsed: Any
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            segments = [segment.strip() for segment in re.split(r"[,;\n]+", text) if segment.strip()]
            candidates = segments if segments else [text]
        else:
            if isinstance(parsed, Sequence) and not isinstance(parsed, (str, bytes, bytearray)):
                candidates = list(parsed)
            else:
                candidates = [parsed]
    elif isinstance(statuses, Sequence):
        candidates = list(statuses)
    else:
        candidates = [statuses]

    filtered: set[str] = set()
    for status in candidates:
        text = str(status or "").strip().lower()
        if text:
            filtered.add(text)
    return filtered or None


def _collect_ticket_numbers(tickets: Sequence[Mapping[str, Any]]) -> list[str]:
    numbers: list[str] = []
    for ticket in tickets:
        identifier = ticket.get("id")
        if identifier is None:
            continue
        candidate = str(identifier)
        if candidate not in numbers:
            numbers.append(candidate)
    return numbers


def _build_reference(reference_prefix: str, ticket_numbers: Sequence[str]) -> str:
    reference_parts: list[str] = []
    prefix = reference_prefix.strip()
    if prefix:
        reference_parts.append(prefix)
    tickets_text = ", ".join(number for number in ticket_numbers if number)
    if tickets_text:
        reference_parts.append(f"Tickets {tickets_text}")
    return " — ".join(reference_parts)


def _format_line_description(
    template: str,
    ticket: Mapping[str, Any],
    labour: Mapping[str, Any] | None,
    minutes: int,
    *,
    requester_name: str = "",
    requester_email: str = "",
    ticket_created_date: str = "",
    ticket_resolved_date: str = "",
    billable_minutes: int = 0,
    non_billable_minutes: int = 0,
    duration_days: int | str = "",
) -> str:
    safe_template = template.strip() or "Ticket {ticket_id}: {ticket_subject} {labour_suffix}"
    subject = str(ticket.get("subject") or "").strip()
    labour_name = str((labour or {}).get("name") or "").strip()
    labour_code = str((labour or {}).get("code") or "").strip()
    labour_minutes = max(0, int(minutes))
    labour_hours_decimal = _minutes_to_hours(labour_minutes) if labour_minutes else Decimal("0")
    labour_duration = format_billable_minutes(labour_minutes)
    values = _TemplateValues(
        ticket_id=ticket.get("id"),
        ticket_subject=subject,
        ticket_status=str(ticket.get("status") or "").strip(),
        labour_name=labour_name,
        labour_code=labour_code,
        labour_minutes=labour_minutes,
        labour_hours=float(_quantize(labour_hours_decimal)) if labour_minutes else 0.0,
        labour_duration=labour_duration,
        labour_suffix=labour_name,
        requester_name=requester_name or _ticket_requester_name(ticket),
        requester_email=requester_email or _ticket_requester_email(ticket),
        ticket_created_date=ticket_created_date,
        ticket_resolved_date=ticket_resolved_date,
        billable_minutes=billable_minutes,
        non_billable_minutes=non_billable_minutes,
        duration_days=duration_days,
    )
    try:
        description = safe_template.format_map(values).strip()
    except Exception:  # pragma: no cover - defensive guardrail
        description = ""
    if not description:
        description = f"Ticket {ticket.get('id')}: {subject}".strip()
        if labour_name:
            description = f"{description} {labour_name}" if description else labour_name
    return description


def _to_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _quantize(value: Decimal, places: str = "0.01") -> Decimal:
    quantiser = Decimal(places)
    return value.quantize(quantiser, rounding=ROUND_HALF_UP)


def _minutes_to_hours(minutes: int) -> Decimal:
    return _quantize(Decimal(minutes) / Decimal(60))


def _coerce_minutes(value: Any) -> int:
    if value in (None, ""):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    try:
        return max(0, int(str(value)))
    except (TypeError, ValueError):
        return 0


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        parsed = text.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(parsed)
        except ValueError:
            return None
    return None


def _format_date_value(value: Any) -> str:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    dt = _coerce_datetime(value)
    if dt is None:
        return ""
    return dt.date().isoformat()


def _duration_days(created_at: Any, resolved_at: Any) -> int | str:
    opened_dt = _coerce_datetime(created_at)
    resolved_dt = _coerce_datetime(resolved_at)
    if opened_dt is None or resolved_dt is None:
        return ""
    if resolved_dt < opened_dt:
        return ""
    return (resolved_dt.date() - opened_dt.date()).days


def _build_xero_contact_payload(company: Mapping[str, Any], company_id: int) -> dict[str, Any]:
    xero_id = str(company.get("xero_id") or "").strip()
    company_name = str(company.get("name") or f"Company #{company_id}").strip()
    payload: dict[str, Any] = {"Name": company_name}
    if xero_id:
        payload["ContactID"] = xero_id
    return payload


async def _lookup_xero_contact_id(
    name: str,
    *,
    client: httpx.AsyncClient,
    tenant_id: str,
    access_token: str,
) -> str | None:
    """Look up an existing Xero contact by exact name and return its ContactID.

    Returns ``None`` if no matching contact is found or if the lookup fails.
    """
    contacts_url = "https://api.xero.com/api.xro/2.0/Contacts"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Accept": "application/json",
    }
    # Escape any double quotes in the name to avoid malforming the OData where clause.
    escaped_name = name.replace('"', '\\"')
    params: dict[str, str] = {
        "where": f'Name=="{escaped_name}"',
        "summaryOnly": "true",
    }
    try:
        response = await client.get(contacts_url, headers=headers, params=params)
    except httpx.HTTPError as exc:
        log_warning("Failed to look up Xero contact by name", name=name, error=str(exc))
        return None
    if response.status_code != 200:
        log_warning(
            "Unexpected response while looking up Xero contact",
            name=name,
            status_code=response.status_code,
        )
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    contacts = payload.get("Contacts") if isinstance(payload, dict) else None
    if not isinstance(contacts, list) or not contacts:
        return None
    contact_id = str(contacts[0].get("ContactID") or "").strip()
    return contact_id or None


async def _resolve_xero_contact_payload(
    contact_payload: dict[str, Any],
    *,
    client: httpx.AsyncClient,
    tenant_id: str,
    access_token: str,
) -> dict[str, Any]:
    """Return a contact payload with ``ContactID`` populated from Xero if not already set.

    When the contact already has a ``ContactID`` the payload is returned unchanged.
    Otherwise the Xero Contacts API is queried by name.  If a matching contact is
    found its ``ContactID`` is added so that the invoice is created under the existing
    contact rather than triggering a new-contact creation attempt (which would fail
    with "Contact Name already exists" for contacts that already exist in Xero).
    """
    if contact_payload.get("ContactID"):
        return contact_payload
    name = str(contact_payload.get("Name") or "").strip()
    if not name:
        return contact_payload
    contact_id = await _lookup_xero_contact_id(
        name,
        client=client,
        tenant_id=tenant_id,
        access_token=access_token,
    )
    if contact_id:
        return {**contact_payload, "ContactID": contact_id}
    return contact_payload


async def _resolve_company_contact_payload(
    company: Mapping[str, Any],
    company_id: int,
    *,
    tenant_id: str,
    access_token: str | None,
    persist_lookup: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    contact_payload = _build_xero_contact_payload(company, company_id)
    lookup_status = "cached" if contact_payload.get("ContactID") else "unresolved"
    if not contact_payload.get("ContactID") and tenant_id and access_token:
        async with httpx.AsyncClient(timeout=30.0) as resolve_client:
            contact_payload = await _resolve_xero_contact_payload(
                contact_payload,
                client=resolve_client,
                tenant_id=tenant_id,
                access_token=access_token,
            )
        if contact_payload.get("ContactID"):
            lookup_status = "resolved"
            if persist_lookup:
                await company_repo.update_company(company_id, xero_id=contact_payload["ContactID"])
                logger.info(
                    "Resolved and stored Xero contact ID for company",
                    company_id=company_id,
                    xero_contact_id=contact_payload["ContactID"],
                )

    lookup = {
        "company_id": company_id,
        "status": lookup_status,
        "contact_id": str(contact_payload.get("ContactID") or "").strip() or None,
        "contact_name": str(contact_payload.get("Name") or "").strip() or None,
    }
    return contact_payload, lookup


def _line_amount_from_local_invoice_line(stored_line: Mapping[str, Any]) -> Decimal:
    explicit_amount = _to_decimal(stored_line.get("amount"))
    if explicit_amount is not None:
        return _quantize(explicit_amount)
    quantity = _to_decimal(stored_line.get("quantity")) or Decimal("1")
    unit_amount = _to_decimal(stored_line.get("unit_amount")) or Decimal("0")
    return _quantize(quantity * unit_amount)


def _build_invoice_adjustment_line(
    invoice: Mapping[str, Any],
    *,
    account_code: str,
    tax_type: str | None,
) -> dict[str, Any] | None:
    adjustment_amount = _to_decimal(invoice.get("billing_adjustment_amount"))
    if adjustment_amount is None or adjustment_amount == Decimal("0"):
        return None
    adjustment_amount = _quantize(adjustment_amount)
    adjustment_type = str(invoice.get("billing_adjustment_type") or "").strip().lower()
    reason = str(invoice.get("billing_adjustment_reason") or "").strip()
    adjustment_label = {
        "discount": "Discount",
        "credit": "Credit",
        "override": "Override",
    }.get(adjustment_type, "Adjustment")
    description = (
        f"{adjustment_label}: {reason}" if reason else f"MyPortal {adjustment_label}"
    )
    line_item: dict[str, Any] = {
        "Description": description,
        "Quantity": 1.0,
        "UnitAmount": float(adjustment_amount),
        "AccountCode": account_code,
    }
    if tax_type:
        line_item["TaxType"] = tax_type
    return line_item


def _build_invoice_payload_from_local_invoice(
    invoice: Mapping[str, Any],
    invoice_lines: Sequence[Mapping[str, Any]],
    *,
    company: Mapping[str, Any],
    account_code: str,
    tax_type: str | None,
    line_amount_type: str,
    auto_send: bool,
    contact_payload: Mapping[str, Any],
) -> tuple[dict[str, Any], Decimal, Decimal]:
    xero_line_items = _build_xero_line_items_from_local_invoice(
        invoice_lines,
        account_code=account_code,
        tax_type=tax_type,
    )
    base_amount = sum(
        (_line_amount_from_local_invoice_line(line) for line in invoice_lines),
        Decimal("0.00"),
    )
    adjustment_line = _build_invoice_adjustment_line(
        invoice,
        account_code=account_code,
        tax_type=tax_type,
    )
    adjustment_amount = Decimal("0.00")
    if adjustment_line:
        xero_line_items.append(adjustment_line)
        adjustment_amount = _to_decimal(invoice.get("billing_adjustment_amount")) or Decimal("0.00")
    due_date = date.today() + timedelta(days=resolve_invoice_due_days(company))
    created_at = invoice.get("created_at")
    invoice_date = date.today()
    if isinstance(created_at, datetime):
        invoice_date = created_at.date()
    payload: dict[str, Any] = {
        "Type": "ACCREC",
        "Contact": dict(contact_payload),
        "LineItems": xero_line_items,
        "LineAmountTypes": line_amount_type,
        "Date": invoice_date.isoformat(),
        "DueDate": due_date.isoformat(),
        "Status": "AUTHORISED" if auto_send else "DRAFT",
    }
    return payload, _quantize(base_amount), _quantize(base_amount + adjustment_amount)


async def _apply_xero_invoice_totals_to_local_invoice(
    invoice_id: int,
    invoice_lines: Sequence[Mapping[str, Any]],
    synced_invoice: Mapping[str, Any],
) -> Decimal | None:
    """Update local invoice line totals from Xero's calculated invoice response."""

    xero_line_items = synced_invoice.get("LineItems") or []
    total_amount = _to_decimal(synced_invoice.get("Total"))

    if isinstance(xero_line_items, list) and len(xero_line_items) == len(invoice_lines):
        recalculated_total = Decimal("0.00")
        for stored_line, xero_line in zip(invoice_lines, xero_line_items):
            if not isinstance(xero_line, Mapping):
                continue
            line_id = stored_line.get("id")
            if line_id is None:
                continue
            quantity = _to_decimal(xero_line.get("Quantity")) or _to_decimal(stored_line.get("quantity")) or Decimal("1")
            unit_amount = _to_decimal(xero_line.get("UnitAmount"))
            if unit_amount is None:
                unit_amount = _to_decimal(stored_line.get("unit_amount")) or Decimal("0")
            line_amount = _to_decimal(xero_line.get("LineAmount"))
            if line_amount is None:
                line_amount = (quantity * unit_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            else:
                line_amount = _quantize(line_amount)

            recalculated_total += line_amount
            await invoice_lines_repo.update_invoice_line_amounts(
                int(line_id),
                quantity=_quantize(quantity, "0.0001"),
                unit_amount=_quantize(unit_amount),
                amount=line_amount,
            )

        if total_amount is None:
            total_amount = _quantize(recalculated_total)

    return _quantize(total_amount) if total_amount is not None else None


def _build_xero_line_items_from_local_invoice(
    invoice_lines: Sequence[Mapping[str, Any]],
    *,
    account_code: str,
    tax_type: str | None,
) -> list[dict[str, Any]]:
    line_items: list[dict[str, Any]] = []
    for stored_line in invoice_lines:
        quantity = _to_decimal(stored_line.get("quantity")) or Decimal("1")
        raw_unit_amount = _to_decimal(stored_line.get("unit_amount"))
        unit_amount = raw_unit_amount if raw_unit_amount is not None else Decimal("0")
        description = str(stored_line.get("description") or "").strip() or "MyPortal invoice line"
        product_code = str(stored_line.get("product_code") or "").strip()
        line_item: dict[str, Any] = {
            "Description": description,
            "Quantity": float(_quantize(quantity, "0.0001")),
            "AccountCode": account_code,
        }
        if product_code:
            line_item["ItemCode"] = product_code
        # For item-coded lines, a stored zero can mean the recurring item had
        # no price override. Do not send UnitAmount in that case so Xero can
        # apply the product's configured sales price instead of a zero override.
        if raw_unit_amount is not None and (unit_amount != Decimal("0") or not product_code):
            line_item["UnitAmount"] = float(_quantize(unit_amount))
        if tax_type:
            line_item["TaxType"] = tax_type
        line_items.append(line_item)
    return line_items


def _collect_item_code_line_items(
    line_items: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    item_code_map: dict[str, Mapping[str, Any]] = {}
    for line_item in line_items:
        item_code = str(line_item.get("ItemCode") or "").strip()
        if not item_code:
            continue
        if item_code not in item_code_map:
            item_code_map[item_code] = line_item
    return item_code_map


def _build_xero_item_payload(
    *,
    item_code: str,
    source_line_item: Mapping[str, Any],
    account_code: str,
    tax_type: str | None,
) -> dict[str, Any]:
    description = str(source_line_item.get("Description") or "").strip() or item_code
    name = description[:XERO_ITEM_NAME_MAX_LENGTH] if description else item_code
    item_payload: dict[str, Any] = {
        "Code": item_code,
        "Name": name,
        "Description": description,
        "SalesDetails": {
            "UnitPrice": float(_quantize(_to_decimal(source_line_item.get("UnitAmount")) or Decimal("0"))),
            "AccountCode": str(account_code or "").strip() or "400",
        },
    }
    cleaned_tax_type = str(tax_type or "").strip()
    if cleaned_tax_type:
        item_payload["SalesDetails"]["TaxType"] = cleaned_tax_type
    return item_payload


def _extract_xero_error_detail(response_body: str | None) -> str | None:
    """Extract a human-readable error detail string from a Xero API error response body.

    Xero validation errors are nested inside ``Elements[].ValidationErrors[]``.
    This helper collects all validation messages and the top-level Message into a
    single string so callers can surface them without having to re-parse JSON.

    Returns ``None`` when the body is empty or cannot be parsed.
    """
    if not response_body:
        return None
    try:
        payload = json.loads(response_body)
    except (ValueError, TypeError):
        text = (response_body or "").strip()
        return text[:_XERO_ERROR_DETAIL_MAX_LENGTH] if text else None

    messages: list[str] = []
    top_message = payload.get("Message")
    if top_message:
        messages.append(str(top_message))
    for element in payload.get("Elements") or []:
        for validation_error in (element.get("ValidationErrors") or []):
            msg = validation_error.get("Message")
            if msg:
                messages.append(str(msg))
    if messages:
        return "; ".join(messages)
    # Fall back to the raw body (truncated) if no structured messages were found
    text = (response_body or "").strip()
    return text[:_XERO_ERROR_DETAIL_MAX_LENGTH] if text else None


async def preview_invoice_sync(invoice_id: int, auto_send: bool = False) -> dict[str, Any]:
    invoice = await invoice_repo.get_invoice_by_id(invoice_id)
    if not invoice:
        return {
            "status": "skipped",
            "reason": "Invoice not found",
            "invoice_id": invoice_id,
        }

    company_id = int(invoice["company_id"])
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        return {
            "status": "skipped",
            "reason": "Company not found",
            "invoice_id": invoice_id,
            "company_id": company_id,
        }

    module = await modules_service.get_module("xero", redact=False)
    settings = dict((module or {}).get("settings") or {})
    credentials = await modules_service.get_xero_credentials() or {}
    tenant_id = str(credentials.get("tenant_id") or settings.get("tenant_id") or "").strip()
    access_token: str | None = None
    if tenant_id:
        try:
            access_token = await modules_service.acquire_xero_access_token()
        except Exception as exc:
            logger.warning(
                "Unable to acquire Xero access token for invoice preview",
                invoice_id=invoice_id,
                error=str(exc),
            )

    invoice_lines = await invoice_lines_repo.list_invoice_lines(invoice_id)
    account_code = str(settings.get("account_code", "")).strip() or "400"
    tax_type = str(settings.get("tax_type", "")).strip() or None
    line_amount_type = str(settings.get("line_amount_type", "")).strip() or "Exclusive"
    contact_payload, contact_lookup = await _resolve_company_contact_payload(
        company,
        company_id,
        tenant_id=tenant_id,
        access_token=access_token,
        persist_lookup=False,
    )
    payload, base_amount, total_amount = _build_invoice_payload_from_local_invoice(
        invoice,
        invoice_lines,
        company=company,
        account_code=account_code,
        tax_type=tax_type,
        line_amount_type=line_amount_type,
        auto_send=auto_send,
        contact_payload=contact_payload,
    )
    return {
        "status": "ready",
        "invoice_id": invoice_id,
        "invoice_number": invoice.get("invoice_number"),
        "company_id": company_id,
        "approval_required": bool(invoice.get("approval_required")),
        "approved_at": invoice.get("approved_at"),
        "approved_by": invoice.get("approved_by"),
        "contact_lookup": contact_lookup,
        "base_amount": str(base_amount),
        "total_amount": str(total_amount),
        "payload": payload,
    }


def _calculate_next_invoice_number(current_invoice_number: str | None) -> str | None:
    text = str(current_invoice_number or "").strip()
    if not text:
        return None
    match = _XERO_INVOICE_NUMBER_SUFFIX_RE.match(text)
    if not match:
        return None
    prefix, numeric_suffix = match.groups()
    try:
        next_value = int(numeric_suffix) + 1
    except (TypeError, ValueError):
        return None
    padded_suffix = str(next_value).zfill(len(numeric_suffix))
    return f"{prefix}{padded_suffix}"


async def _fetch_next_xero_invoice_number(
    *,
    client: httpx.AsyncClient,
    api_url: str,
    request_headers: Mapping[str, str],
) -> str | None:
    """Fetch and increment the latest ACCREC invoice number from Xero."""
    params = {
        "where": 'Type=="ACCREC"',
        "order": "InvoiceNumber DESC",
        "page": 1,
    }
    try:
        response = await client.get(api_url, headers=dict(request_headers), params=params)
    except httpx.HTTPError as exc:
        log_warning("Failed to fetch latest Xero invoice number", error=str(exc))
        return None
    status_code_raw = getattr(response, "status_code", None)
    try:
        status_code = int(status_code_raw)
    except (TypeError, ValueError):
        status_code = 0
    if status_code != 200:
        log_warning(
            "Unexpected status while fetching latest Xero invoice number",
            status_code=status_code_raw,
        )
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    invoices = payload.get("Invoices") if isinstance(payload, dict) else None
    if not isinstance(invoices, list) or not invoices:
        return None

    latest_number: str | None = None
    for item in invoices:
        if not isinstance(item, Mapping):
            continue
        invoice_number = str(item.get("InvoiceNumber") or "").strip()
        if not invoice_number:
            continue
        latest_number = invoice_number
        break

    return _calculate_next_invoice_number(latest_number)


def _is_duplicate_xero_item_error(response: httpx.Response) -> bool:
    try:
        payload = response.json()
    except ValueError:
        return "already exists" in (response.text or "").lower()

    error_number = payload.get("ErrorNumber")
    messages: list[str] = []
    top_message = payload.get("Message")
    if top_message:
        messages.append(str(top_message))
    for element in payload.get("Elements") or []:
        for validation_error in element.get("ValidationErrors") or []:
            message = validation_error.get("Message")
            if message:
                messages.append(str(message))
    if any("already exists" in message.lower() for message in messages):
        return True
    return str(error_number).strip() == "10" and "already exists" in json.dumps(payload).lower()


async def _ensure_xero_items_exist(
    *,
    client: httpx.AsyncClient,
    tenant_id: str,
    access_token: str,
    line_items: Sequence[Mapping[str, Any]],
    account_code: str,
    tax_type: str | None,
) -> dict[str, Any]:
    item_code_map = _collect_item_code_line_items(line_items)
    if not item_code_map:
        return {"checked": 0, "existing": 0, "created": 0, "failed_codes": []}

    api_url = "https://api.xero.com/api.xro/2.0/Items"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    existing = 0
    created = 0
    failed_codes: list[str] = []

    for item_code, source_line_item in item_code_map.items():
        # Look up the Xero item directly by Code (which we set to the MyPortal
        # product SKU). Using the canonical /Items/{IdentifierOrCode} endpoint
        # avoids `where=Code=="..."` quoting/escaping issues that can yield
        # unexpected non-200/non-404 responses for codes containing special
        # characters.
        encoded_code = _url_quote(item_code, safe="")
        lookup_url = f"{api_url}/{encoded_code}"
        try:
            lookup_response = await client.get(lookup_url, headers=headers)
        except httpx.HTTPError as exc:
            log_warning(
                "Failed to lookup Xero item",
                item_code=item_code,
                error=str(exc),
            )
            failed_codes.append(item_code)
            continue

        if lookup_response.status_code == 200:
            # Xero's /Items/{IdentifierOrCode} returns 200 only when an item
            # with the given Code (or ID) exists, so a successful response is
            # itself sufficient evidence of existence regardless of body
            # shape.
            existing += 1
            continue
        elif lookup_response.status_code != 404:
            log_warning(
                "Unexpected response while looking up Xero item",
                item_code=item_code,
                status_code=lookup_response.status_code,
                response_text=lookup_response.text[:500],
            )
            failed_codes.append(item_code)
            continue

        payload = {
            "Items": [
                _build_xero_item_payload(
                    item_code=item_code,
                    source_line_item=source_line_item,
                    account_code=account_code,
                    tax_type=tax_type,
                )
            ]
        }
        try:
            create_response = await client.post(api_url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            log_warning("Failed to create Xero item", item_code=item_code, error=str(exc))
            failed_codes.append(item_code)
            continue

        if 200 <= create_response.status_code < 300:
            created += 1
            continue

        if _is_duplicate_xero_item_error(create_response):
            existing += 1
            continue

        log_warning(
            "Failed to create Xero item",
            item_code=item_code,
            status_code=create_response.status_code,
            response_text=create_response.text[:500],
        )
        failed_codes.append(item_code)

    return {
        "checked": len(item_code_map),
        "existing": existing,
        "created": created,
        "failed_codes": failed_codes,
    }


def _build_payload_without_failed_item_codes(
    payload: Mapping[str, Any],
    failed_codes: Sequence[str],
    *,
    payload_key: str = "Invoices",
) -> dict[str, Any] | None:
    failed_code_set: set[str] = set()
    for code in failed_codes:
        cleaned_code = str(code).strip()
        if cleaned_code:
            failed_code_set.add(cleaned_code)
    if not failed_code_set:
        return None

    documents = payload.get(payload_key)
    if not isinstance(documents, list):
        return None

    updated = False
    new_documents: list[Any] = []
    for document in documents:
        if not isinstance(document, dict):
            new_documents.append(document)
            continue

        line_items = document.get("LineItems")
        if not isinstance(line_items, list):
            new_documents.append(dict(document))
            continue

        new_line_items: list[Any] = []
        for line_item in line_items:
            if not isinstance(line_item, dict):
                new_line_items.append(line_item)
                continue
            raw_item_code = line_item.get("ItemCode")
            item_code = str(raw_item_code).strip() if raw_item_code is not None else ""
            if item_code and item_code in failed_code_set:
                line_item_without_code = dict(line_item)
                line_item_without_code.pop("ItemCode", None)
                new_line_items.append(line_item_without_code)
                updated = True
            else:
                new_line_items.append(dict(line_item))

        new_document = dict(document)
        new_document["LineItems"] = new_line_items
        new_documents.append(new_document)

    if not updated:
        return None

    new_payload = dict(payload)
    new_payload[payload_key] = new_documents
    return new_payload


async def _post_xero_invoice_with_product_retry(
    *,
    client: httpx.AsyncClient,
    api_url: str,
    payload: dict[str, Any],
    request_headers: dict[str, str],
    tenant_id: str,
    access_token: str,
    account_code: str,
    tax_type: str | None,
    auto_create_products: bool,
    payload_key: str = "Invoices",
) -> tuple[httpx.Response, dict[str, Any] | None]:
    first_response = await client.post(api_url, json=payload, headers=request_headers)
    if (
        not auto_create_products
        or first_response.status_code < 400
        or first_response.status_code >= 500
    ):
        return first_response, None

    line_items = (payload.get(payload_key) or [{}])[0].get("LineItems") or []
    ensure_result = await _ensure_xero_items_exist(
        client=client,
        tenant_id=tenant_id,
        access_token=access_token,
        line_items=line_items,
        account_code=account_code,
        tax_type=tax_type,
    )
    created_or_existing = int(ensure_result.get("created") or 0) + int(ensure_result.get("existing") or 0)
    if created_or_existing <= 0:
        fallback_payload = _build_payload_without_failed_item_codes(
            payload,
            ensure_result.get("failed_codes") or [],
            payload_key=payload_key,
        )
        if fallback_payload is None:
            return first_response, ensure_result
        fallback_response = await client.post(api_url, json=fallback_payload, headers=request_headers)
        return fallback_response, ensure_result

    retry_response = await client.post(api_url, json=payload, headers=request_headers)
    return retry_response, ensure_result


async def _email_xero_invoice(
    *,
    xero_invoice_id: str | None,
    request_headers: Mapping[str, str],
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Ask Xero to email an approved invoice to its contact.

    Setting ``SentToContact`` on the invoice only flags it as sent; Xero does not
    deliver anything until the Email endpoint is called. Returns ``None`` when
    Xero accepted the request, otherwise a description of the failure.
    """

    if not xero_invoice_id:
        return "Xero did not return an InvoiceID to email"
    email_url = f"https://api.xero.com/api.xro/2.0/Invoices/{xero_invoice_id}/Email"
    try:
        if client is None:
            async with httpx.AsyncClient(timeout=30.0) as email_client:
                response = await email_client.post(email_url, json={}, headers=dict(request_headers))
        else:
            response = await client.post(email_url, json={}, headers=dict(request_headers))
    except httpx.HTTPError as exc:
        logger.error("Failed to email Xero invoice", xero_invoice_id=xero_invoice_id, error=str(exc))
        return str(exc)
    if 200 <= response.status_code < 300:
        logger.info("Emailed Xero invoice to contact", xero_invoice_id=xero_invoice_id)
        return None
    detail = _extract_xero_error_detail(response.text) or f"HTTP {response.status_code}"
    logger.error(
        "Xero rejected invoice email request",
        xero_invoice_id=xero_invoice_id,
        response_status=response.status_code,
        error=detail,
    )
    return detail


async def _rename_local_invoice_references(
    company_id: int,
    original_invoice_number: str,
    synced_invoice_number: str,
) -> None:
    if not original_invoice_number or not synced_invoice_number:
        return
    if original_invoice_number == synced_invoice_number:
        return
    await billed_time_repo.rename_invoice_number(
        company_id,
        original_invoice_number,
        synced_invoice_number,
    )
    await tickets_repo.rename_xero_invoice_number(
        company_id,
        original_invoice_number,
        synced_invoice_number,
    )


async def fetch_xero_item_rates(
    item_codes: Sequence[str],
    *,
    tenant_id: str,
    access_token: str,
) -> dict[str, Decimal]:
    """Fetch unit prices for Xero items by their item codes.
    
    Args:
        item_codes: List of item codes to fetch rates for
        tenant_id: Xero tenant ID
        access_token: Xero API access token
    
    Returns:
        Dictionary mapping item codes to their unit prices (from SalesDetails.UnitPrice)
        Only includes items that have a valid sales unit price configured
    """
    logger.debug(
        "fetch_xero_item_rates called",
        item_codes=list(item_codes) if item_codes else [],
        tenant_id_present=bool(tenant_id),
        access_token_present=bool(access_token),
    )
    
    if not item_codes:
        logger.debug("No item codes provided, returning empty dict")
        return {}
    
    rates: dict[str, Decimal] = {}
    
    headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Accept": "application/json",
    }

    api_url = "https://api.xero.com/api.xro/2.0/Items"
    
    logger.info(
        "Starting Xero Items API requests",
        item_codes_count=len(item_codes),
        api_url=api_url,
    )

    # Xero's Items endpoint expects a filter query when looking up by code.
    # We request each item individually to avoid large where clauses and so we
    # can gracefully handle per-item failures without aborting the full batch.
    async with httpx.AsyncClient(timeout=30.0) as client:
        for item_code in item_codes:
            if not item_code or not str(item_code).strip():
                logger.debug("Skipping empty item code")
                continue

            code_text = str(item_code).strip()
            filter_code = code_text.replace('"', '\"')
            params = {"where": f'Code=="{filter_code}"'}
            
            logger.debug(
                "Making Xero Items API request",
                item_code=code_text,
                where_clause=params["where"],
            )

            try:
                response = await client.get(api_url, headers=headers, params=params)
                
                logger.debug(
                    "Received Xero Items API response",
                    item_code=code_text,
                    status_code=response.status_code,
                )

                if response.status_code == 200:
                    data = response.json()
                    items = data.get("Items", [])
                    if items:
                        item = items[0]
                        sales_details = item.get("SalesDetails", {})
                        unit_price = sales_details.get("UnitPrice")

                        if unit_price is not None:
                            try:
                                price_decimal = Decimal(str(unit_price))
                                if price_decimal > 0:
                                    rates[code_text] = price_decimal
                                    logger.debug(
                                        "Fetched Xero item rate",
                                        item_code=code_text,
                                        rate=float(price_decimal),
                                    )
                            except (InvalidOperation, ValueError) as e:
                                logger.warning(
                                    "Invalid unit price for Xero item",
                                    item_code=code_text,
                                    unit_price=unit_price,
                                    error=str(e),
                                )
                    else:
                        logger.debug(
                            "Xero item not found",
                            item_code=code_text,
                        )
                elif response.status_code == 404:
                    logger.debug(
                        "Xero item not found",
                        item_code=code_text,
                    )
                else:
                    logger.warning(
                        "Failed to fetch Xero item",
                        item_code=code_text,
                        status_code=response.status_code,
                        response_text=response.text[:500],
                    )
            except httpx.HTTPError as e:
                logger.warning(
                    "HTTP error fetching Xero item",
                    item_code=code_text,
                    error=str(e),
                )
            except Exception as e:
                logger.error(
                    "Unexpected error fetching Xero item",
                    item_code=code_text,
                    error=str(e),
                )
    
    logger.info(
        "Completed Xero Items API requests",
        total_codes_requested=len(item_codes),
        rates_fetched=len(rates),
        item_codes_with_rates=list(rates.keys()),
    )

    return rates


async def build_ticket_invoices(
    ticket_ids: Sequence[Any],
    *,
    hourly_rate: Decimal,
    account_code: str,
    tax_type: str | None,
    line_amount_type: str,
    reference_prefix: str,
    allowed_statuses: Sequence[str] | None = None,
    description_template: str | None = None,
    invoice_date: date | None = None,
    existing_invoice_map: MutableMapping[tuple[int, date], dict[str, Any]] | None = None,
    xero_item_rates: Mapping[str, Decimal] | None = None,
    fetch_ticket: TicketFetcher,
    fetch_replies: RepliesFetcher,
    fetch_company: CompanyFetcher,
) -> list[dict[str, Any]]:
    """Construct invoice payloads for the provided ticket identifiers.
    
    Args:
        xero_item_rates: Deprecated parameter, no longer used. Rates are now taken
                        from the labour type configuration in the app, falling back
                        to hourly_rate if not set.
    """

    status_filter = _normalise_status_filter(allowed_statuses)
    line_item_template = (description_template or "").strip()
    invoice_day = invoice_date or date.today()
    invoice_lookup: MutableMapping[tuple[int, date], dict[str, Any]]
    if existing_invoice_map is None:
        invoice_lookup = {}
    else:
        invoice_lookup = existing_invoice_map

    unique_ticket_ids: list[int] = []
    for raw_identifier in ticket_ids:
        try:
            ticket_id = int(raw_identifier)
        except (TypeError, ValueError):
            continue
        if ticket_id <= 0 or ticket_id in unique_ticket_ids:
            continue
        unique_ticket_ids.append(ticket_id)

    if not unique_ticket_ids:
        return []

    tickets_by_company: dict[int, list[dict[str, Any]]] = {}
    requester_cache: dict[int, Mapping[str, Any]] = {}
    staff_requester_cache: dict[int, Mapping[str, Any]] = {}
    for ticket_id in unique_ticket_ids:
        ticket = await fetch_ticket(ticket_id)
        if not ticket:
            continue
        raw_company_id = ticket.get("company_id")
        try:
            company_id = int(raw_company_id)
        except (TypeError, ValueError):
            continue
        ticket_status = str(ticket.get("status") or "").strip().lower()
        if status_filter is not None and ticket_status not in status_filter:
            continue

        replies = await fetch_replies(ticket_id) or []
        labour_map: dict[tuple[str | None, str | None], dict[str, Any]] = {}
        billable_minutes = 0
        non_billable_minutes = 0
        for reply in replies:
            minutes = _coerce_minutes(reply.get("minutes_spent"))
            if minutes <= 0:
                continue
            is_billable = reply.get("is_billable")
            if not is_billable:
                non_billable_minutes += minutes
                continue
            billable_minutes += minutes
            labour_code = str(reply.get("labour_type_code") or "").strip() or None
            labour_name = str(reply.get("labour_type_name") or "").strip() or None
            labour_rate = reply.get("labour_type_rate")
            key = (labour_code, labour_name)
            bucket = labour_map.get(key)
            if not bucket:
                bucket = {"minutes": 0, "code": labour_code, "name": labour_name, "rate": labour_rate}
                labour_map[key] = bucket
            bucket["minutes"] += minutes
        if billable_minutes <= 0:
            continue

        entry = {
            "ticket": ticket,
            "billable_minutes": billable_minutes,
            "non_billable_minutes": non_billable_minutes,
            "labour_groups": list(labour_map.values()) if labour_map else [],
        }
        tickets_by_company.setdefault(company_id, []).append(entry)

    invoices: list[dict[str, Any]] = []
    appended_invoices: set[int] = set()
    if not tickets_by_company:
        return invoices

    rate_decimal = _to_decimal(hourly_rate) or Decimal("0")
    if rate_decimal <= 0:
        logger.warning("Ticket invoice builder received a non-positive hourly rate")

    for company_id, entries in tickets_by_company.items():
        company_record = await fetch_company(company_id) or {}
        line_items: list[dict[str, Any]] = []
        context_tickets: list[dict[str, Any]] = []
        total_minutes = 0
        for item in entries:
            ticket = item.get("ticket") or {}
            ticket_minutes = int(item.get("billable_minutes") or 0)
            non_billable_minutes = int(item.get("non_billable_minutes") or 0)
            total_minutes += ticket_minutes
            labour_groups = item.get("labour_groups") or []
            requester_name, requester_email = await resolve_ticket_requester(
                ticket,
                requester_cache=requester_cache,
                staff_requester_cache=staff_requester_cache,
            )

            ticket_created_date = _format_date_value(ticket.get("created_at"))
            ticket_resolved_date = _format_date_value(ticket.get("closed_at"))
            duration_days = _duration_days(ticket.get("created_at"), ticket.get("closed_at"))
            if labour_groups:
                for group in labour_groups:
                    group_minutes = int(group.get("minutes") or 0)
                    if group_minutes <= 0:
                        continue
                    description = _format_line_description(
                        line_item_template,
                        ticket,
                        group,
                        group_minutes,
                        requester_name=requester_name,
                        requester_email=requester_email,
                        ticket_created_date=ticket_created_date,
                        ticket_resolved_date=ticket_resolved_date,
                        billable_minutes=ticket_minutes,
                        non_billable_minutes=non_billable_minutes,
                        duration_days=duration_days,
                    )

                    # Labour type rates are configured per minute. The legacy
                    # module-wide fallback remains hourly, so convert it before
                    # pairing it with a minute quantity.
                    labour_code = str(group.get("code") or "").strip()
                    local_rate = group.get("rate")
                    
                    # Use local rate if set, otherwise use default
                    if local_rate is not None:
                        try:
                            rate_to_use = _to_decimal(local_rate) or (rate_decimal / Decimal("60"))
                        except (ValueError, TypeError, InvalidOperation):
                            rate_to_use = rate_decimal / Decimal("60")
                    else:
                        rate_to_use = rate_decimal / Decimal("60")
                    
                    line_item: dict[str, Any] = {
                        "Description": description,
                        "Quantity": group_minutes,
                        "UnitAmount": float(_quantize(rate_to_use, "0.0001")),
                        "AccountCode": str(account_code or "").strip(),
                    }
                    if labour_code:
                        line_item["ItemCode"] = labour_code
                    if tax_type:
                        line_item["TaxType"] = str(tax_type).strip()
                    line_items.append(line_item)
            else:
                description = _format_line_description(
                    line_item_template,
                    ticket,
                    None,
                    ticket_minutes,
                    requester_name=requester_name,
                    requester_email=requester_email,
                    ticket_created_date=ticket_created_date,
                    ticket_resolved_date=ticket_resolved_date,
                    billable_minutes=ticket_minutes,
                    non_billable_minutes=non_billable_minutes,
                    duration_days=duration_days,
                )
                line_item = {
                    "Description": description,
                    "Quantity": ticket_minutes,
                    "UnitAmount": float(_quantize(rate_decimal / Decimal("60"), "0.0001")),
                    "AccountCode": str(account_code or "").strip(),
                }
                if tax_type:
                    line_item["TaxType"] = str(tax_type).strip()
                line_items.append(line_item)
            context_tickets.append(
                {
                    "id": ticket.get("id"),
                    "subject": ticket.get("subject"),
                    "status": ticket.get("status"),
                    "billable_minutes": ticket_minutes,
                    "non_billable_minutes": non_billable_minutes,
                    "requester_name": requester_name,
                    "requester_email": requester_email,
                    "created_date": ticket_created_date,
                    "resolved_date": ticket_resolved_date,
                    "duration_days": duration_days,
                    "labour_groups": labour_groups,
                }
            )

        if not line_items:
            continue

        name = (company_record.get("name") or f"Company #{company_id}").strip()
        xero_id = str(company_record.get("xero_id") or "").strip()
        contact_payload: dict[str, Any] = {"Name": name}
        if xero_id:
            contact_payload["ContactID"] = xero_id

        invoice_key = (company_id, invoice_day)
        ticket_numbers = _collect_ticket_numbers(context_tickets)
        existing_invoice = invoice_lookup.get(invoice_key)
        if existing_invoice:
            target_invoice = existing_invoice
            target_invoice.setdefault("line_items", []).extend(line_items)
            context = target_invoice.setdefault("context", {})
            existing_tickets = context.setdefault("tickets", [])
            existing_tickets.extend(context_tickets)
            current_minutes = int(context.get("total_billable_minutes") or 0)
            context["total_billable_minutes"] = current_minutes + total_minutes
            context.setdefault(
                "company",
                {
                    "id": company_record.get("id", company_id),
                    "name": name,
                    "xero_id": company_record.get("xero_id"),
                },
            )
            context["invoice_date"] = invoice_day.isoformat()
            merged_ticket_numbers = _collect_ticket_numbers(existing_tickets)
            target_invoice["reference"] = _build_reference(reference_prefix, merged_ticket_numbers)
            if id(target_invoice) not in appended_invoices:
                invoices.append(target_invoice)
                appended_invoices.add(id(target_invoice))
            continue

        invoice = {
            "type": "ACCREC",
            "contact": contact_payload,
            "line_items": line_items,
            "line_amount_type": line_amount_type or "Exclusive",
            "reference": _build_reference(reference_prefix, ticket_numbers),
            "context": {
                "company": {
                    "id": company_record.get("id", company_id),
                    "name": name,
                    "xero_id": company_record.get("xero_id"),
                },
                "tickets": context_tickets,
                "total_billable_minutes": total_minutes,
                "invoice_date": invoice_day.isoformat(),
            },
        }
        invoice_lookup[invoice_key] = invoice
        invoices.append(invoice)
        appended_invoices.add(id(invoice))

    return invoices


async def build_order_invoice(
    order_number: str,
    company_id: int,
    *,
    account_code: str,
    tax_type: str | None,
    line_amount_type: str,
    fetch_summary: OrderSummaryFetcher,
    fetch_items: OrderItemsFetcher,
    fetch_company: CompanyFetcher,
    user_name: str | None = None,
    freight_amount: Decimal | None = None,
) -> dict[str, Any] | None:
    """Prepare a Xero invoice payload for a shop order.
    
    Args:
        order_number: The order number
        company_id: The company ID
        account_code: Xero account code
        tax_type: Optional tax type
        line_amount_type: Line amount type (Exclusive/Inclusive)
        fetch_summary: Function to fetch order summary
        fetch_items: Function to fetch order items
        fetch_company: Function to fetch company details
        user_name: Optional name of the user who placed the order
        
    Returns:
        Invoice payload dictionary or None if order not found
    """

    summary = await fetch_summary(order_number, company_id)
    items = await fetch_items(order_number, company_id) or []
    if not summary or not items:
        return None

    company_record = await fetch_company(company_id) or {}
    name = (company_record.get("name") or f"Company #{company_id}").strip()
    xero_id = str(company_record.get("xero_id") or "").strip()
    contact_payload: dict[str, Any] = {"Name": name}
    if xero_id:
        contact_payload["ContactID"] = xero_id

    line_items: list[dict[str, Any]] = []
    context_items: list[dict[str, Any]] = []
    from app.services import shop as shop_service

    for item in items:
        quantity_decimal = _to_decimal(item.get("quantity")) or Decimal("0")
        quantity = float(_quantize(quantity_decimal, "0.01"))
        is_subscription = item.get("subscription_category_id") is not None
        if is_subscription:
            # Commitment-specific subscription pricing is authoritative. A
            # missing/zero configured price is omitted so Xero can apply the
            # sales price belonging to ItemCode.
            configured_price = shop_service.get_product_price(
                item, is_vip=bool(int(item.get("is_vip") or 0))
            )
            price_decimal = configured_price if configured_price > 0 else None
        else:
            price_decimal = _to_decimal(item.get("price"))
        unit_amount = float(_quantize(price_decimal, "0.01")) if price_decimal is not None else None
        sku = item.get("sku")
        line_item: dict[str, Any] = {
            "Description": str(item.get("product_name") or "Item").strip(),
            "Quantity": quantity,
            "AccountCode": str(account_code or "").strip(),
        }
        if unit_amount is not None:
            line_item["UnitAmount"] = unit_amount
        elif not sku:
            # Without an item code, Xero has no product default to apply.
            line_item["UnitAmount"] = 0.0
        if sku:
            line_item["ItemCode"] = str(sku)
        if tax_type:
            line_item["TaxType"] = str(tax_type).strip()
        line_items.append(line_item)
        context_items.append(
            {
                "quantity": quantity,
                "price": unit_amount,
                "product_name": item.get("product_name"),
                "sku": sku,
                "is_subscription": is_subscription,
            }
        )

    freight_decimal = _to_decimal(freight_amount)
    if freight_decimal is not None and freight_decimal > 0:
        freight_line: dict[str, Any] = {
            "Description": "Freight",
            "Quantity": 1,
            "UnitAmount": float(_quantize(freight_decimal)),
            "AccountCode": str(account_code or "").strip(),
        }
        if tax_type:
            freight_line["TaxType"] = str(tax_type).strip()
        line_items.append(freight_line)

    # Add line item with user information and order number
    if user_name:
        user_info_line = {
            "Description": f"Order {order_number} placed by {user_name}",
            "Quantity": 0,
            "UnitAmount": 0,
            "AccountCode": str(account_code or "").strip(),
        }
        if tax_type:
            user_info_line["TaxType"] = str(tax_type).strip()
        line_items.append(user_info_line)

    shipping_address = ", ".join(
        str(summary.get(field) or "").strip()
        for field in (
            "shipping_street",
            "shipping_city",
            "shipping_state",
            "shipping_postcode",
            "shipping_country",
        )
        if str(summary.get(field) or "").strip()
    )
    if shipping_address:
        shipping_line = {
            "Description": f"Shipping address: {shipping_address}",
            "Quantity": 0,
            "UnitAmount": 0,
            "AccountCode": str(account_code or "").strip(),
        }
        if tax_type:
            shipping_line["TaxType"] = str(tax_type).strip()
        line_items.append(shipping_line)

    # Use PO number as reference if available, otherwise use order number
    po_number = summary.get("po_number")
    reference = str(po_number).strip() if po_number else order_number

    invoice = {
        "type": "ACCREC",
        "contact": contact_payload,
        "line_items": line_items,
        "line_amount_type": line_amount_type or "Exclusive",
        "reference": reference,
        "context": {
            "order": summary,
            "items": context_items,
            "company": {
                "id": company_record.get("id", company_id),
                "name": name,
                "xero_id": company_record.get("xero_id"),
            },
            "user_name": user_name,
        },
    }
    return invoice


async def build_quote_invoice(
    quote_number: str,
    company_id: int,
    *,
    account_code: str,
    tax_type: str | None,
    line_amount_type: str,
    fetch_summary: QuoteSummaryFetcher,
    fetch_items: QuoteItemsFetcher,
    fetch_company: CompanyFetcher,
    user_name: str | None = None,
) -> dict[str, Any] | None:
    """Prepare a Xero invoice payload for a quote."""
    summary = await fetch_summary(quote_number, company_id)
    items = await fetch_items(quote_number, company_id) or []
    if not summary or not items:
        return None

    company_record = await fetch_company(company_id) or {}
    name = (company_record.get("name") or f"Company #{company_id}").strip()
    xero_id = str(company_record.get("xero_id") or "").strip()
    contact_payload: dict[str, Any] = {"Name": name}
    if xero_id:
        contact_payload["ContactID"] = xero_id

    line_items: list[dict[str, Any]] = []
    context_items: list[dict[str, Any]] = []
    for item in items:
        quantity_decimal = _to_decimal(item.get("quantity")) or Decimal("0")
        quantity = float(_quantize(quantity_decimal, "0.01"))
        price_decimal = _to_decimal(item.get("price"))
        unit_amount = float(_quantize(price_decimal, "0.01")) if price_decimal is not None else None
        sku = item.get("sku")
        line_item: dict[str, Any] = {
            "Description": str(item.get("product_name") or "Item").strip(),
            "Quantity": quantity,
            "AccountCode": str(account_code or "").strip(),
        }
        if unit_amount is not None:
            line_item["UnitAmount"] = unit_amount
        elif not sku:
            # Without an item code, Xero has no product default to apply.
            line_item["UnitAmount"] = 0.0
        if sku:
            line_item["ItemCode"] = str(sku)
        if tax_type:
            line_item["TaxType"] = str(tax_type).strip()
        line_items.append(line_item)
        context_items.append(
            {
                "quantity": quantity,
                "price": unit_amount,
                "product_name": item.get("product_name"),
                "sku": sku,
            }
        )

    if user_name:
        user_info_line = {
            "Description": f"Quote {quote_number} prepared for {user_name}",
            "Quantity": 0,
            "UnitAmount": 0,
            "AccountCode": str(account_code or "").strip(),
        }
        if tax_type:
            user_info_line["TaxType"] = str(tax_type).strip()
        line_items.append(user_info_line)

    po_number = summary.get("po_number")
    reference = str(po_number).strip() if po_number else quote_number

    return {
        "type": "ACCREC",
        "contact": contact_payload,
        "line_items": line_items,
        "line_amount_type": line_amount_type or "Exclusive",
        "reference": reference,
        "context": {
            "quote": summary,
            "items": context_items,
            "company": {
                "id": company_record.get("id", company_id),
                "name": name,
                "xero_id": company_record.get("xero_id"),
            },
            "user_name": user_name,
        },
    }


def _evaluate_qty_expression(expression: str, context: dict[str, Any]) -> float:
    """Evaluate a quantity expression, supporting static numbers and legacy variables."""
    if not expression:
        return 1.0

    try:
        return float(expression)
    except ValueError:
        try:
            if not isinstance(expression, str):
                raise ValueError("quantity expression must be a string")
            evaluated = expression.format_map(_TemplateValues(context))
            return float(evaluated)
        except (ValueError, KeyError):
            logger.warning(
                "Failed to evaluate quantity expression, defaulting to 1",
                expression=expression,
                context_keys=list(context.keys()),
            )
            return 1.0


async def _render_recurring_template_value(
    template: str,
    context: dict[str, Any],
) -> Any:
    """Render dynamic ``{{ token }}`` variables and legacy ``{token}`` placeholders."""
    rendered = await value_templates.render_string_async(template, context)
    if not isinstance(rendered, str):
        return rendered
    try:
        return rendered.format_map(_TemplateValues(context))
    except Exception:
        return rendered


async def _evaluate_recurring_qty_expression(
    expression: str,
    context: dict[str, Any],
) -> float:
    """Evaluate recurring item quantity after resolving all supported variables."""
    if not expression:
        return 1.0
    rendered = await _render_recurring_template_value(expression, context)
    try:
        return float(rendered)
    except (TypeError, ValueError):
        return _evaluate_qty_expression(expression, context)


async def build_invoice_context(company_id: int) -> dict[str, Any]:
    """Build context variables for invoice template substitution.
    
    Args:
        company_id: The company ID to build context for
    
    Returns:
        Dictionary of available variables including device counts and custom field counts.
        Custom field checkbox counts are available as:
          {cf_total_FIELDNAME}  - total assets with the field set to true
          {cf_active_FIELDNAME} - assets synced within the last 30 days with the field set to true
        where FIELDNAME is the field name with hyphens replaced by underscores.
    """
    # Calculate date for "last month" - assets synced in the last 30 days
    since_date = datetime.now(timezone.utc) - timedelta(days=30)
    
    # Count total active assets
    total_assets = await assets_repo.count_active_assets(
        company_id=company_id,
        since=since_date,
    )
    
    # Count assets by device type
    workstation_count = await assets_repo.count_active_assets_by_type(
        company_id=company_id,
        since=since_date,
        device_type="Workstation",
    )
    
    server_count = await assets_repo.count_active_assets_by_type(
        company_id=company_id,
        since=since_date,
        device_type="Server",
    )
    
    user_count = await assets_repo.count_active_assets_by_type(
        company_id=company_id,
        since=since_date,
        device_type="User",
    )
    
    # Get company details
    company = await company_repo.get_company_by_id(company_id)
    company_name = company.get("name") if company else f"Company {company_id}"
    
    context: dict[str, Any] = {
        "company_id": company_id,
        "company_name": company_name,
        "active_agents": total_assets,
        "active_workstations": workstation_count,
        "active_servers": server_count,
        "active_users": user_count,
        "total_assets": total_assets,
    }

    huntress_sat_stats = await huntress_repo.get_sat_stats(company_id)
    enrolled_learners = int((huntress_sat_stats or {}).get("enrolled_learners") or 0)
    context.update({
        "huntress_sat_enrolled_learners": enrolled_learners,
        "huntress_sat_learner_count": enrolled_learners,
    })

    # Add custom field checkbox counts for all defined checkbox fields.
    # Variables are exposed as {cf_total_FIELDNAME} and {cf_active_FIELDNAME}
    # where spaces, hyphens and any other non-alphanumeric characters in the
    # field name are replaced with underscores.
    field_definitions = await asset_custom_fields_repo.list_field_definitions()
    for field_def in field_definitions:
        if field_def.get("field_type") != "checkbox":
            continue
        raw_name: str = str(field_def.get("name") or "")
        if not raw_name:
            continue
        safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", raw_name).strip("_")
        total_count = await asset_custom_fields_repo.count_assets_by_custom_field(
            company_id=company_id,
            field_name=raw_name,
            field_value=True,
        )
        active_count = await asset_custom_fields_repo.count_assets_by_custom_field(
            company_id=company_id,
            field_name=raw_name,
            field_value=True,
            since=since_date,
        )
        context[f"cf_total_{safe_name}"] = total_count
        context[f"cf_active_{safe_name}"] = active_count

    return context



def _coerce_utc_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                return None
    return None


def _coerce_utc_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _recurring_item_minimum_days(item: Mapping[str, Any]) -> int | None:
    frequency = str(item.get("billing_frequency") or "every_run").strip().lower()
    if frequency == "weekly":
        return 7
    if frequency == "monthly":
        return 28
    if frequency == "quarterly":
        return 91
    if frequency == "yearly":
        return 365
    if frequency == "times_per_year":
        try:
            times = int(item.get("billing_interval") or 0)
        except (TypeError, ValueError):
            return None
        if times <= 0:
            return None
        return max(1, 365 // times)
    return None


def recurring_invoice_item_is_due(item: Mapping[str, Any], *, today: date | None = None) -> bool:
    """Return whether a recurring item should be included in an automatic invoice run."""
    if not item.get("active"):
        return False
    current_date = today or datetime.now(timezone.utc).date()
    start_date = _coerce_utc_date(item.get("start_date"))
    end_date = _coerce_utc_date(item.get("end_date"))
    if start_date and current_date < start_date:
        return False
    if end_date and current_date > end_date:
        return False

    frequency = str(item.get("billing_frequency") or "every_run").strip().lower()
    if frequency == "every_run":
        return True

    last_billed_at = _coerce_utc_datetime(item.get("last_billed_at"))
    if last_billed_at is None:
        return True
    if frequency == "once":
        return False

    minimum_days = _recurring_item_minimum_days(item)
    if minimum_days is None:
        return False
    return (current_date - last_billed_at.date()).days >= minimum_days

async def build_recurring_invoice_items(
    company_id: int,
    *,
    tax_type: str | None,
    context: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    access_token: str | None = None,
    include_metadata: bool = False,
) -> list[dict[str, Any]]:
    """Build line items for recurring invoice items configured for a company.
    
    Args:
        company_id: The company ID to fetch recurring items for
        tax_type: Tax type to apply to line items
        context: Dictionary of variables available for template substitution
        tenant_id: Optional Xero tenant ID for fetching item rates
        access_token: Optional Xero API access token for fetching item rates
    
    Returns:
        List of Xero line item dictionaries
    """
    recurring_items = await recurring_items_repo.list_company_recurring_invoice_items(company_id)
    if not recurring_items:
        return []
    
    raw_context = dict(context or {})
    raw_context.setdefault("company_id", company_id)
    
    # Collect item codes that need rates from Xero (those without price_override)
    item_codes_to_fetch: set[str] = set()
    for item in recurring_items:
        if not recurring_invoice_item_is_due(item):
            continue
        product_code = str(item.get("product_code") or "").strip()
        price_override = item.get("price_override")
        # Only fetch rate if no price_override is set and we have credentials
        if product_code and price_override is None and tenant_id and access_token:
            item_codes_to_fetch.add(product_code)
    
    # Fetch item rates from Xero
    xero_item_rates: dict[str, Decimal] = {}
    if item_codes_to_fetch and tenant_id and access_token:
        logger.info(
            "Fetching Xero item rates for recurring invoice items",
            company_id=company_id,
            item_codes=list(item_codes_to_fetch),
        )
        xero_item_rates = await fetch_xero_item_rates(
            list(item_codes_to_fetch),
            tenant_id=tenant_id,
            access_token=access_token,
        )
        if xero_item_rates:
            logger.info(
                "Fetched Xero item rates for recurring items",
                company_id=company_id,
                rates_found=len(xero_item_rates),
                item_codes=list(xero_item_rates.keys()),
            )
    
    line_items: list[dict[str, Any]] = []
    
    for item in recurring_items:
        # Skip inactive items
        if not recurring_invoice_item_is_due(item):
            continue
        
        # Format description using dynamic variables and legacy template placeholders.
        description_template = str(item.get("description_template") or "")
        try:
            description = str(
                await _render_recurring_template_value(
                    description_template,
                    raw_context,
                )
            ).strip()
        except Exception:
            description = description_template.strip()
        
        if not description:
            description = str(item.get("product_code") or "Item")
        
        # Evaluate quantity expression
        qty_expression = str(item.get("qty_expression") or "1")
        quantity = await _evaluate_recurring_qty_expression(qty_expression, raw_context)
        
        product_code = str(item.get("product_code") or "")
        
        # Build the line item
        line_item: dict[str, Any] = {
            "Description": description,
            "Quantity": quantity,
            "ItemCode": product_code,
        }
        
        # Add price: use override if specified, otherwise use Xero item rate if available
        price_override = item.get("price_override")
        if price_override is not None:
            try:
                unit_amount = float(price_override)
                line_item["UnitAmount"] = unit_amount
            except (TypeError, ValueError):
                line_item.pop("UnitAmount", None)
        elif product_code in xero_item_rates:
            # Use rate fetched from Xero
            unit_amount = float(_quantize(xero_item_rates[product_code]))
            line_item["UnitAmount"] = unit_amount
        # If no override and no Xero rate, let Xero use the item's default price
        
        # Add tax type if specified
        if tax_type:
            line_item["TaxType"] = str(tax_type).strip()
        if include_metadata:
            line_item["MyPortalRecurringItemId"] = item.get("id")
        
        line_items.append(line_item)
    
    return line_items


async def sync_billable_tickets(
    company_id: int,
    *,
    billable_statuses: Sequence[str] | str | None = None,
    hourly_rate: Decimal,
    account_code: str,
    tax_type: str | None,
    line_amount_type: str,
    reference_prefix: str,
    description_template: str | None = None,
    tenant_id: str,
    access_token: str,
    auto_send: bool = False,
    auto_create_products: bool = True,
) -> dict[str, Any]:
    """Sync billable tickets for a company to Xero.
    
    This function:
    1. Finds tickets matching billable statuses that have unbilled time entries
    2. Groups billable time by ticket and labour type
    3. Creates invoice line items
    4. Submits invoice to Xero
    5. Records billed time entries to prevent duplicate billing
    6. Moves billed tickets to "Closed" status
    7. Records invoice number on tickets
    
    Args:
        company_id: The company to sync tickets for
        billable_statuses: List of ticket statuses that are billable
        hourly_rate: Hourly rate for billing
        account_code: Xero account code
        tax_type: Xero tax type
        line_amount_type: Xero line amount type (Exclusive/Inclusive)
        reference_prefix: Prefix for invoice reference
        description_template: Template for line item descriptions
        tenant_id: Xero tenant ID
        access_token: Xero API access token
        auto_send: If True, invoice will be set to AUTHORISED status and sent to contact
        
    Returns:
        Dictionary with sync status and details
    """
    
    # Normalize billable statuses
    status_filter = _normalise_status_filter(billable_statuses)
    if not status_filter:
        return {
            "status": "skipped",
            "reason": "No billable statuses configured",
            "company_id": company_id,
        }
    
    # Find tickets for this company matching billable statuses
    tickets = await tickets_repo.list_tickets(
        company_id=company_id,
        limit=1000,
    )
    
    # Filter to only billable status tickets with unbilled time
    billable_tickets: list[dict[str, Any]] = []
    for ticket in tickets:
        ticket_status = str(ticket.get("status") or "").strip().lower()
        if ticket_status not in status_filter:
            continue
        
        # Check if ticket has any unbilled time entries
        ticket_id = ticket.get("id")
        if not ticket_id:
            continue
            
        unbilled_reply_ids = await billed_time_repo.get_unbilled_reply_ids(ticket_id)
        if unbilled_reply_ids or await billed_time_repo.list_unbilled_call_recordings(ticket_id):
            billable_tickets.append(ticket)
    
    # Time on fixed-fee project tasks is billed by milestone, never as ticket time.
    from app.services import project_billing

    fixed_fee_ticket_ids = await project_billing.fixed_fee_ticket_ids(t.get("id") for t in billable_tickets)
    if fixed_fee_ticket_ids:
        billable_tickets = [t for t in billable_tickets if t.get("id") not in fixed_fee_ticket_ids]

    if not billable_tickets:
        return {
            "status": "skipped",
            "reason": "No billable tickets with unbilled time",
            "company_id": company_id,
            "billable_statuses": list(status_filter),
        }
    
    # Build invoice data using existing build_ticket_invoices function
    async def fetch_ticket(ticket_id: int):
        for t in billable_tickets:
            if t.get("id") == ticket_id:
                return t
        return await tickets_repo.get_ticket(ticket_id)
    
    # The recordings on the invoice, so a call added meanwhile is not marked billed.
    invoiced_recordings: dict[int, list[dict[str, Any]]] = {}

    async def fetch_replies(ticket_id: int):
        # Only return unbilled time, from replies and call recordings
        unbilled_ids = await billed_time_repo.get_unbilled_reply_ids(ticket_id)
        all_replies = await tickets_repo.list_replies(ticket_id, include_internal=True)
        recordings = await billed_time_repo.list_unbilled_call_recordings(ticket_id)
        invoiced_recordings[ticket_id] = recordings
        return [r for r in all_replies if r.get("id") in unbilled_ids] + recordings
    
    async def fetch_company(cid: int):
        return await company_repo.get_company_by_id(cid)
    
    # No longer fetching Xero item rates - using local labour type rates only
    
    ticket_ids = [t["id"] for t in billable_tickets]
    invoices = await build_ticket_invoices(
        ticket_ids,
        hourly_rate=hourly_rate,
        account_code=account_code,
        tax_type=tax_type,
        line_amount_type=line_amount_type,
        reference_prefix=reference_prefix,
        description_template=description_template,
        invoice_date=date.today(),
        xero_item_rates=None,  # No longer using Xero item rates
        fetch_ticket=fetch_ticket,
        fetch_replies=fetch_replies,
        fetch_company=fetch_company,
    )
    
    if not invoices:
        return {
            "status": "skipped",
            "reason": "No invoice line items generated",
            "company_id": company_id,
            "tickets_checked": len(billable_tickets),
        }
    
    # We should only have one invoice per company
    if len(invoices) > 1:
        logger.warning(
            "Multiple invoices generated for single company",
            company_id=company_id,
            invoice_count=len(invoices),
        )
    
    # Take the first (and should be only) invoice
    invoice_data = invoices[0]
    context = invoice_data.get("context", {})
    tickets_context = context.get("tickets", [])
    
    # Build Xero invoice payload
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        return {
            "status": "error",
            "reason": "Company not found",
            "company_id": company_id,
        }
    
    company_name = str(company.get("name") or f"Company #{company_id}").strip()
    xero_id = str(company.get("xero_id") or "").strip()
    contact_payload: dict[str, Any] = {"Name": company_name}
    if xero_id:
        contact_payload["ContactID"] = xero_id

    # Make API call to Xero
    api_url = "https://api.xero.com/api.xro/2.0/Invoices"
    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    if not contact_payload.get("ContactID"):
        async with httpx.AsyncClient(timeout=30.0) as resolve_client:
            contact_payload = await _resolve_xero_contact_payload(
                contact_payload,
                client=resolve_client,
                tenant_id=tenant_id,
                access_token=access_token,
            )

    invoice_payload = {
        "Type": "ACCREC",
        "Contact": contact_payload,
        "LineItems": invoice_data["line_items"],
        "LineAmountTypes": line_amount_type,
        "Reference": invoice_data["reference"],
        "Date": date.today().isoformat(),
        "Status": "AUTHORISED" if auto_send else "DRAFT",
    }

    # Create webhook monitor event with the exact request payload so manual retries
    # resend the same body that was submitted to Xero.
    webhook_payload = {"Invoices": [invoice_payload]}

    try:
        event = await webhook_monitor.create_manual_event(
            name="xero.sync.billable_tickets",
            target_url=api_url,
            payload=webhook_payload,
            headers=request_headers,
            max_attempts=1,
            backoff_seconds=0,
        )
    except Exception as exc:
        logger.error("Failed to create webhook monitor event", error=str(exc))
        event = None
    
    event_id: int | None = None
    if event and event.get("id") is not None:
        try:
            event_id = int(event["id"])
        except (TypeError, ValueError):
            event_id = None
    
    # Make HTTP request to Xero
    response_status: int | None = None
    response_body: str | None = None
    response_headers: dict[str, Any] | None = None
    xero_invoice_number: str | None = None
    xero_invoice_id: str | None = None
    email_error: str | None = None
    
    xero_request_payload = {"Invoices": [invoice_payload]}

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response, _item_ensure_result = await _post_xero_invoice_with_product_retry(
                client=client,
                api_url=api_url,
                payload=xero_request_payload,
                request_headers=request_headers,
                tenant_id=tenant_id,
                access_token=access_token,
                account_code=account_code,
                tax_type=tax_type,
                auto_create_products=auto_create_products,
            )
            response_status = response.status_code
            response_body = response.text
            response_headers = dict(response.headers)
        
        success = 200 <= response_status < 300
        
        # Parse invoice number from response
        if success and response_body:
            try:
                response_data = json.loads(response_body)
                invoices_list = response_data.get("Invoices", [])
                if invoices_list:
                    xero_invoice_number = invoices_list[0].get("InvoiceNumber")
                    xero_invoice_id = invoices_list[0].get("InvoiceID")
            except Exception as parse_exc:
                logger.warning(
                    "Failed to parse Xero invoice number from response",
                    error=str(parse_exc),
                )
        
        if success and auto_send:
            email_error = await _email_xero_invoice(
                xero_invoice_id=xero_invoice_id,
                request_headers=request_headers,
            )

        if event_id is not None:
            if success:
                try:
                    await webhook_monitor.record_manual_success(
                        event_id,
                        attempt_number=1,
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook success",
                        event_id=event_id,
                        error=str(record_exc),
                    )
            else:
                try:
                    xero_error_detail = _extract_xero_error_detail(response_body)
                    await webhook_monitor.record_manual_failure(
                        event_id,
                        attempt_number=1,
                        status="failed",
                        error_message=xero_error_detail or f"HTTP {response_status}",
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook failure",
                        event_id=event_id,
                        error=str(record_exc),
                    )
        
        if success and xero_invoice_number:
            # Record billed time entries
            billed_count = 0
            now = datetime.now(timezone.utc)
            
            for ticket_ctx in tickets_context:
                ticket_id = ticket_ctx.get("id")
                if not ticket_id:
                    continue
                
                # Get all replies for this ticket that were in the invoice
                unbilled_ids = await billed_time_repo.get_unbilled_reply_ids(ticket_id)
                replies = await tickets_repo.list_replies(ticket_id, include_internal=True)
                
                for reply in replies:
                    reply_id = reply.get("id")
                    if reply_id not in unbilled_ids:
                        continue
                    
                    # Ensure entry is billable
                    is_billable = reply.get("is_billable")
                    if not is_billable:
                        continue
                    
                    minutes = reply.get("minutes_spent")
                    if not minutes or minutes <= 0:
                        continue
                    
                    labour_type_id = reply.get("labour_type_id")
                    
                    try:
                        await billed_time_repo.create_billed_time_entry(
                            ticket_id=ticket_id,
                            reply_id=reply_id,
                            xero_invoice_number=xero_invoice_number,
                            minutes_billed=minutes,
                            labour_type_id=labour_type_id,
                        )
                        billed_count += 1
                    except Exception as entry_exc:
                        logger.error(
                            "Failed to record billed time entry",
                            ticket_id=ticket_id,
                            reply_id=reply_id,
                            error=str(entry_exc),
                        )
                
                for recording in invoiced_recordings.get(ticket_id, []):
                    try:
                        await billed_time_repo.create_billed_time_entry(
                            ticket_id=ticket_id,
                            call_recording_id=recording["id"],
                            xero_invoice_number=xero_invoice_number,
                            minutes_billed=recording["minutes_spent"],
                            labour_type_id=recording.get("labour_type_id"),
                        )
                        billed_count += 1
                    except Exception as entry_exc:
                        logger.error(
                            "Failed to record billed time entry",
                            ticket_id=ticket_id,
                            call_recording_id=recording["id"],
                            error=str(entry_exc),
                        )

                # Update ticket: mark as billed and move to the configured invoiced status.
                invoiced_status = resolve_invoiced_ticket_status()
                previous_status = await ticket_status_before_invoicing(ticket_id, invoiced_status)
                try:
                    await tickets_repo.update_ticket(
                        ticket_id,
                        xero_invoice_number=xero_invoice_number,
                        billed_at=now,
                        status=invoiced_status,
                        closed_at=now,
                    )
                except Exception as update_exc:
                    logger.error(
                        "Failed to update ticket billing status",
                        ticket_id=ticket_id,
                        error=str(update_exc),
                    )
                else:
                    from app.services import tickets as tickets_service

                    await tickets_service.emit_ticket_closed_event(
                        ticket_id, before=previous_status, after=invoiced_status, actor_type="system"
                    )
            
            logger.info(
                "Successfully synced billable tickets to Xero",
                company_id=company_id,
                invoice_number=xero_invoice_number,
                tickets_billed=len(tickets_context),
                time_entries_recorded=billed_count,
                response_status=response_status,
                event_id=event_id,
            )
            
            return {
                "status": "succeeded",
                "company_id": company_id,
                "invoice_number": xero_invoice_number,
                "email_error": email_error,
                "tickets_billed": len(tickets_context),
                "time_entries_recorded": billed_count,
                "response_status": response_status,
                "event_id": event_id,
            }
        else:
            xero_error_detail = _extract_xero_error_detail(response_body)
            logger.error(
                "Xero API returned error status for tickets",
                company_id=company_id,
                response_status=response_status,
                xero_error=xero_error_detail,
                response_body=response_body,
            )
            return {
                "status": "failed",
                "company_id": company_id,
                "response_status": response_status,
                "error": xero_error_detail or f"HTTP {response_status}",
                "event_id": event_id,
            }
    
    except httpx.HTTPError as exc:
        logger.error("Xero API request failed for tickets", company_id=company_id, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=response_status,
                    response_body=response_body,
                    request_headers=request_headers,
                    request_body=invoice_payload,
                    response_headers=response_headers,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "company_id": company_id,
            "error": str(exc),
            "event_id": event_id,
        }
    except Exception as exc:
        logger.error("Unexpected error during Xero tickets sync", company_id=company_id, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=None,
                    response_body=None,
                    request_headers=request_headers,
                    request_body=invoice_payload,
                    response_headers=None,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "company_id": company_id,
            "error": str(exc),
            "event_id": event_id,
        }


async def sync_company(
    company_id: int,
    auto_send: bool = False,
    invoice_ids: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Upload unsynchronised MyPortal invoices for the given company to Xero.

    When ``invoice_ids`` is provided, only those unsynchronised invoices are
    pushed. This supports manual retry from the invoices UI without sending
    every pending invoice for the company.
    """

    module = await modules_service.get_module("xero", redact=False)
    if not module or not module.get("enabled"):
        return {
            "status": "skipped",
            "reason": "Module disabled",
            "company_id": company_id,
        }

    settings = dict(module.get("settings") or {})
    credentials = await modules_service.get_xero_credentials() or {}
    tenant_id = str(credentials.get("tenant_id") or settings.get("tenant_id") or "").strip()
    missing = [
        field
        for field in ("client_id", "client_secret", "tenant_id")
        if not str(credentials.get(field) or settings.get(field) or "").strip()
    ]
    # A refresh token is required for durable OAuth operation because Xero
    # access tokens expire quickly and refresh tokens are rotated. However, do
    # not block a sync that still has a cached access token; acquire_xero_access_token()
    # will reuse that token while it remains valid and will raise a clearer
    # error if it has expired without a refresh token.
    if not str(credentials.get("refresh_token") or "").strip() and not str(
        credentials.get("access_token") or ""
    ).strip():
        missing.append("refresh_token")
    if missing:
        return {
            "status": "skipped",
            "reason": "Module not fully configured",
            "missing": missing,
            "company_id": company_id,
        }

    company = await company_repo.get_company_by_id(company_id)
    if not company:
        return {
            "status": "skipped",
            "reason": "Company not found",
            "company_id": company_id,
        }

    unsynced_invoices = await invoice_repo.list_unsynced_company_invoices(company_id)
    requested_invoice_ids = {int(invoice_id) for invoice_id in invoice_ids or []}
    if requested_invoice_ids:
        unsynced_invoices = [
            invoice for invoice in unsynced_invoices if int(invoice.get("id") or 0) in requested_invoice_ids
        ]
    if not unsynced_invoices:
        return {
            "status": "skipped",
            "reason": "No matching unsynchronised MyPortal invoices" if requested_invoice_ids else "No unsynchronised MyPortal invoices",
            "company_id": company_id,
            "invoice_count": 0,
        }

    try:
        access_token = await modules_service.acquire_xero_access_token()
    except Exception as exc:
        logger.error("Failed to acquire Xero access token", error=str(exc))
        return {
            "status": "error",
            "reason": "Failed to acquire access token",
            "error": str(exc),
            "company_id": company_id,
        }

    account_code = str(settings.get("account_code", "")).strip() or "400"
    tax_type = str(settings.get("tax_type", "")).strip() or None
    line_amount_type = str(settings.get("line_amount_type", "")).strip() or "Exclusive"
    auto_create_products_raw = settings.get("auto_create_products", True)
    if isinstance(auto_create_products_raw, str):
        auto_create_products = auto_create_products_raw.strip().lower() in {"1", "true", "yes", "on"}
    else:
        auto_create_products = bool(auto_create_products_raw)
    api_url = "https://api.xero.com/api.xro/2.0/Invoices"
    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    contact_payload, contact_lookup = await _resolve_company_contact_payload(
        company,
        company_id,
        tenant_id=tenant_id,
        access_token=access_token,
        persist_lookup=True,
    )

    synced_results: list[dict[str, Any]] = []
    failed_results: list[dict[str, Any]] = []
    skipped_results: list[dict[str, Any]] = []

    for invoice in unsynced_invoices:
        invoice_id = int(invoice["id"])
        original_invoice_number = str(invoice.get("invoice_number") or "").strip()
        working_invoice_number = original_invoice_number
        attempted_at = datetime.now(timezone.utc)
        if bool(invoice.get("approval_required")) and not invoice.get("approved_at"):
            reason = "Invoice requires approval before Xero sync"
            await invoice_repo.patch_invoice(
                invoice_id,
                xero_sync_attempted_at=attempted_at,
                xero_sync_error=reason,
            )
            skipped_results.append(
                {
                    "invoice_id": invoice_id,
                    "invoice_number": working_invoice_number,
                    "skip_code": "approval_required",
                    "reason": reason,
                }
            )
            continue
        invoice_lines = await invoice_lines_repo.list_invoice_lines(invoice_id)
        if not invoice_lines:
            await invoice_repo.patch_invoice(
                invoice_id,
                xero_sync_attempted_at=attempted_at,
                xero_sync_error="Invoice has no line items",
            )
            skipped_results.append(
                {
                    "invoice_id": invoice_id,
                    "invoice_number": working_invoice_number,
                    "reason": "Invoice has no line items",
                }
            )
            continue

        invoice_payload, _base_amount, _total_amount = _build_invoice_payload_from_local_invoice(
            invoice,
            invoice_lines,
            company=company,
            account_code=account_code,
            tax_type=tax_type,
            line_amount_type=line_amount_type,
            auto_send=auto_send,
            contact_payload=contact_payload,
        )

        webhook_payload = {"Invoices": [invoice_payload]}
        event_id: int | None = None
        response_status: int | None = None
        response_body: str | None = None
        response_headers: dict[str, Any] | None = None

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                webhook_payload = {"Invoices": [invoice_payload]}
                try:
                    event = await webhook_monitor.create_manual_event(
                        name="xero.sync.company",
                        target_url=api_url,
                        payload=webhook_payload,
                        headers=request_headers,
                        max_attempts=1,
                        backoff_seconds=0,
                    )
                except Exception as exc:
                    logger.error(
                        "Failed to create webhook monitor event",
                        company_id=company_id,
                        invoice_id=invoice_id,
                        error=str(exc),
                    )
                    event = None
                if event and event.get("id") is not None:
                    try:
                        event_id = int(event["id"])
                    except (TypeError, ValueError):
                        event_id = None

                response, _item_ensure_result = await _post_xero_invoice_with_product_retry(
                    client=client,
                    api_url=api_url,
                    payload=webhook_payload,
                    request_headers=request_headers,
                    tenant_id=tenant_id,
                    access_token=access_token,
                    account_code=account_code,
                    tax_type=tax_type,
                    auto_create_products=auto_create_products,
                )
            response_status = response.status_code
            response_body = response.text
            response_headers = dict(response.headers)
            success = 200 <= response_status < 300

            if event_id is not None:
                if success:
                    await webhook_monitor.record_manual_success(
                        event_id,
                        attempt_number=1,
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=webhook_payload,
                        response_headers=response_headers,
                    )
                else:
                    xero_error_detail = _extract_xero_error_detail(response_body)
                    await webhook_monitor.record_manual_failure(
                        event_id,
                        attempt_number=1,
                        status="failed",
                        error_message=xero_error_detail or f"HTTP {response_status}",
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=webhook_payload,
                        response_headers=response_headers,
                    )

            if not success:
                xero_error_detail = _extract_xero_error_detail(response_body)
                await invoice_repo.patch_invoice(
                    invoice_id,
                    xero_sync_attempted_at=attempted_at,
                    xero_sync_error=xero_error_detail or f"HTTP {response_status}",
                )
                failed_results.append(
                    {
                        "invoice_id": invoice_id,
                        "invoice_number": working_invoice_number,
                        "response_status": response_status,
                        "error": xero_error_detail or f"HTTP {response_status}",
                        "event_id": event_id,
                    }
                )
                continue

            response_data = json.loads(response_body or "{}")
            synced_invoice = (response_data.get("Invoices") or [{}])[0]
            xero_invoice_id = str(synced_invoice.get("InvoiceID") or "").strip() or None
            xero_invoice_number = str(synced_invoice.get("InvoiceNumber") or "").strip() or working_invoice_number
            xero_status = str(synced_invoice.get("Status") or "").strip() or ("AUTHORISED" if auto_send else "DRAFT")
            xero_total_amount = await _apply_xero_invoice_totals_to_local_invoice(
                invoice_id,
                invoice_lines,
                synced_invoice,
            )

            email_error: str | None = None
            if auto_send:
                email_error = await _email_xero_invoice(
                    xero_invoice_id=xero_invoice_id,
                    request_headers=request_headers,
                )

            invoice_updates: dict[str, Any] = {
                "invoice_number": xero_invoice_number,
                "status": xero_status.lower(),
                "xero_invoice_id": xero_invoice_id,
                "synced_to_xero_at": datetime.now(timezone.utc),
                "xero_sync_error": (
                    f"Invoice created in Xero but email to contact failed: {email_error}"
                    if email_error
                    else None
                ),
                "xero_sync_attempted_at": attempted_at,
            }
            if xero_total_amount is not None:
                invoice_updates["amount"] = xero_total_amount

            await invoice_repo.patch_invoice(invoice_id, **invoice_updates)
            await _rename_local_invoice_references(company_id, working_invoice_number, xero_invoice_number)

            synced_results.append(
                {
                    "invoice_id": invoice_id,
                    "previous_invoice_number": original_invoice_number,
                    "invoice_number": xero_invoice_number,
                    "xero_invoice_id": xero_invoice_id,
                    "response_status": response_status,
                    "event_id": event_id,
                    "email_error": email_error,
                }
            )
        except httpx.HTTPError as exc:
            logger.error(
                "Xero API request failed",
                company_id=company_id,
                invoice_id=invoice_id,
                error=str(exc),
            )
            if event_id is not None:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=response_status,
                    response_body=response_body,
                    request_headers=request_headers,
                    request_body=webhook_payload,
                    response_headers=response_headers,
                )
            await invoice_repo.patch_invoice(
                invoice_id,
                xero_sync_attempted_at=attempted_at,
                xero_sync_error=str(exc)[:500],
            )
            failed_results.append(
                {
                    "invoice_id": invoice_id,
                    "invoice_number": working_invoice_number,
                    "error": str(exc),
                    "event_id": event_id,
                }
            )
        except Exception as exc:
            logger.error(
                "Unexpected error during Xero sync",
                company_id=company_id,
                invoice_id=invoice_id,
                error=str(exc),
            )
            if event_id is not None:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=response_status,
                    response_body=response_body,
                    request_headers=request_headers,
                    request_body=webhook_payload,
                    response_headers=response_headers,
                )
            await invoice_repo.patch_invoice(
                invoice_id,
                xero_sync_attempted_at=attempted_at,
                xero_sync_error=str(exc)[:500],
            )
            failed_results.append(
                {
                    "invoice_id": invoice_id,
                    "invoice_number": working_invoice_number,
                    "error": str(exc),
                    "event_id": event_id,
                }
            )

    if synced_results and not failed_results:
        status = "succeeded"
    elif synced_results:
        status = "partial"
    elif failed_results:
        status = "failed"
    else:
        status = "skipped"

    return {
        "status": status,
        "company_id": company_id,
        "tenant_id": tenant_id,
        "invoice_count": len(unsynced_invoices),
        "synced_count": len(synced_results),
        "failed_count": len(failed_results),
        "skipped_count": len(skipped_results),
        "synced_invoices": synced_results,
        "failed_invoices": failed_results,
        "skipped_invoices": skipped_results,
        "auto_send": auto_send,
        "contact_lookup": contact_lookup,
    }


async def sync_invoice(invoice_id: int, auto_send: bool = False) -> dict[str, Any]:
    """Upload one unsynchronised MyPortal invoice to Xero."""

    invoice = await invoice_repo.get_invoice_by_id(invoice_id)
    if not invoice:
        return {
            "status": "skipped",
            "reason": "Invoice not found",
            "invoice_id": invoice_id,
        }
    xero_invoice_id = str(invoice.get("xero_invoice_id") or "").strip()
    if xero_invoice_id:
        return {
            "status": "skipped",
            "reason": "Invoice is already linked to Xero",
            "invoice_id": invoice_id,
            "xero_invoice_id": xero_invoice_id,
        }
    company_id = int(invoice["company_id"])
    result = await sync_company(company_id, auto_send=auto_send, invoice_ids=[invoice_id])
    result["invoice_id"] = invoice_id
    return result


async def send_order_to_xero(
    order_number: str,
    company_id: int,
    user_name: str | None = None,
    freight_amount: Decimal | None = None,
) -> dict[str, Any]:
    """Send a shop order to Xero for invoicing.
    
    Args:
        order_number: The order number to invoice
        company_id: The company ID
        user_name: Optional name of the user who placed the order
        
    Returns:
        Dictionary with status and details of the operation
    """
    
    # Check if Xero module is enabled and configured
    module = await modules_service.get_module("xero", redact=False)
    if not module or not module.get("enabled"):
        return {
            "status": "skipped",
            "reason": "Xero module is disabled",
            "order_number": order_number,
            "company_id": company_id,
        }
    
    settings = dict(module.get("settings") or {})
    required_fields = ["client_id", "client_secret", "refresh_token", "tenant_id"]
    missing = [field for field in required_fields if not str(settings.get(field) or "").strip()]
    if missing:
        return {
            "status": "skipped",
            "reason": "Xero module not fully configured",
            "missing": missing,
            "order_number": order_number,
            "company_id": company_id,
        }
    
    # Get settings for invoice
    account_code = str(settings.get("account_code", "")).strip() or "200"
    tax_type = str(settings.get("tax_type", "")).strip() or None
    line_amount_type = str(settings.get("line_amount_type", "")).strip() or "Exclusive"
    tenant_id = str(settings.get("tenant_id", "")).strip()
    auto_create_products_raw = settings.get("auto_create_products", True)
    if isinstance(auto_create_products_raw, str):
        auto_create_products = auto_create_products_raw.strip().lower() in {"1", "true", "yes", "on"}
    else:
        auto_create_products = bool(auto_create_products_raw)
    
    # Get access token
    try:
        access_token = await modules_service.acquire_xero_access_token()
    except Exception as exc:
        logger.error("Failed to acquire Xero access token for order", error=str(exc))
        return {
            "status": "error",
            "reason": "Failed to acquire access token",
            "error": str(exc),
            "order_number": order_number,
            "company_id": company_id,
        }
    
    # Build invoice payload
    from app.repositories import shop as shop_repo
    
    invoice_data = await build_order_invoice(
        order_number=order_number,
        company_id=company_id,
        account_code=account_code,
        tax_type=tax_type,
        line_amount_type=line_amount_type,
        fetch_summary=shop_repo.get_order_summary,
        fetch_items=shop_repo.list_order_items,
        fetch_company=company_repo.get_company_by_id,
        user_name=user_name,
        freight_amount=freight_amount,
    )
    
    if not invoice_data:
        return {
            "status": "skipped",
            "reason": "Order not found or has no items",
            "order_number": order_number,
            "company_id": company_id,
        }
    
    # Prepare Xero API payload
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        return {
            "status": "error",
            "reason": "Company not found",
            "order_number": order_number,
            "company_id": company_id,
        }
    
    if not invoice_data["contact"].get("ContactID"):
        async with httpx.AsyncClient(timeout=30.0) as resolve_client:
            invoice_data["contact"] = await _resolve_xero_contact_payload(
                invoice_data["contact"],
                client=resolve_client,
                tenant_id=tenant_id,
                access_token=access_token,
            )

    # Subscription purchases are first recorded by MyPortal's invoice generator.
    # This legacy order path must therefore contain physical/product lines only.
    item_context = invoice_data["context"].get("items", [])
    order_lines = invoice_data["line_items"][:len(item_context)]
    product_lines = (
        [
            line
            for line, context_item in zip(order_lines, item_context)
            if not context_item.get("is_subscription")
        ]
        if item_context
        else list(invoice_data["line_items"])
    )
    if not product_lines:
        return {
            "status": "skipped",
            "reason": "Subscription items are invoiced through MyPortal",
            "order_number": order_number,
            "company_id": company_id,
        }
    informational_lines = (
        invoice_data["line_items"][len(item_context):] if item_context else []
    )
    invoice_data["line_items"] = product_lines + informational_lines
    product_auto_send = bool(company.get("xero_auto_send_product_invoices", 1))
    auto_send = product_auto_send

    due_date = date.today() + timedelta(days=resolve_invoice_due_days(company))
    xero_payload = {
        "Type": "ACCREC",
        "Contact": invoice_data["contact"],
        "LineItems": invoice_data["line_items"],
        "LineAmountTypes": invoice_data["line_amount_type"],
        "Reference": invoice_data["reference"],
        "Date": date.today().isoformat(),
        "DueDate": due_date.isoformat(),
        "Status": "AUTHORISED" if auto_send else "DRAFT",
    }
    xero_payloads = [xero_payload]

    # Make API call to Xero
    api_url = "https://api.xero.com/api.xro/2.0/Invoices"
    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    # Persist the exact request payload for webhook retries
    webhook_payload = {"Invoices": xero_payloads}

    try:
        event = await webhook_monitor.create_manual_event(
            name="xero.order.created",
            target_url=api_url,
            payload=webhook_payload,
            headers=request_headers,
            max_attempts=1,
            backoff_seconds=0,
        )
    except Exception as exc:
        logger.error("Failed to create webhook monitor event for order", error=str(exc))
        event = None
    
    event_id: int | None = None
    if event and event.get("id") is not None:
        try:
            event_id = int(event["id"])
        except (TypeError, ValueError):
            event_id = None
    
    # Make HTTP request to Xero
    response_status: int | None = None
    response_body: str | None = None
    response_headers: dict[str, Any] | None = None
    xero_invoice_number: str | None = None
    xero_invoice_id: str | None = None
    email_error: str | None = None
    
    xero_request_payload = {"Invoices": xero_payloads}

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response, _item_ensure_result = await _post_xero_invoice_with_product_retry(
                client=client,
                api_url=api_url,
                payload=xero_request_payload,
                request_headers=request_headers,
                tenant_id=tenant_id,
                access_token=access_token,
                account_code=account_code,
                tax_type=tax_type,
                auto_create_products=auto_create_products,
            )
            response_status = response.status_code
            response_body = response.text
            response_headers = dict(response.headers)
        
        success = 200 <= response_status < 300
        
        # Parse invoice number from response
        if success and response_body:
            try:
                response_data = json.loads(response_body)
                invoices_list = response_data.get("Invoices", [])
                if invoices_list:
                    xero_invoice_number = invoices_list[0].get("InvoiceNumber")
                    xero_invoice_id = invoices_list[0].get("InvoiceID")
            except Exception as parse_exc:
                logger.warning(
                    "Failed to parse Xero invoice number from order response",
                    error=str(parse_exc),
                )
        
        if success and auto_send:
            email_error = await _email_xero_invoice(
                xero_invoice_id=xero_invoice_id,
                request_headers=request_headers,
            )

        if event_id is not None:
            if success:
                try:
                    await webhook_monitor.record_manual_success(
                        event_id,
                        attempt_number=1,
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook success for order",
                        event_id=event_id,
                        error=str(record_exc),
                    )
            else:
                try:
                    await webhook_monitor.record_manual_failure(
                        event_id,
                        attempt_number=1,
                        status="failed",
                        error_message=f"HTTP {response_status}",
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook failure for order",
                        event_id=event_id,
                        error=str(record_exc),
                    )
        
        if success:
            logger.info(
                "Successfully sent order to Xero",
                order_number=order_number,
                company_id=company_id,
                invoice_number=xero_invoice_number,
                response_status=response_status,
                event_id=event_id,
            )
            return {
                "status": "succeeded",
                "order_number": order_number,
                "company_id": company_id,
                "invoice_number": xero_invoice_number,
                "email_error": email_error,
                "response_status": response_status,
                "event_id": event_id,
            }
        else:
            logger.error(
                "Xero API returned error status for order",
                order_number=order_number,
                company_id=company_id,
                response_status=response_status,
                response_body=response_body,
            )
            return {
                "status": "failed",
                "order_number": order_number,
                "company_id": company_id,
                "response_status": response_status,
                "error": f"HTTP {response_status}",
                "event_id": event_id,
            }
    
    except httpx.HTTPError as exc:
        logger.error("Xero API request failed for order", order_number=order_number, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=response_status,
                    response_body=response_body,
                    request_headers=request_headers,
                    request_body=xero_request_payload,
                    response_headers=response_headers,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error for order",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "order_number": order_number,
            "company_id": company_id,
            "error": str(exc),
            "event_id": event_id,
        }
    except Exception as exc:
        logger.error("Unexpected error sending order to Xero", order_number=order_number, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=None,
                    response_body=None,
                    request_headers=request_headers,
                    request_body=xero_request_payload,
                    response_headers=None,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error for order",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "order_number": order_number,
            "company_id": company_id,
            "error": str(exc),
            "event_id": event_id,
        }


async def send_quote_to_xero(
    quote_number: str,
    company_id: int,
    user_name: str | None = None,
) -> dict[str, Any]:
    """Send a quote to Xero for invoicing."""
    module = await modules_service.get_module("xero", redact=False)
    if not module or not module.get("enabled"):
        return {
            "status": "skipped",
            "reason": "Xero module is disabled",
            "quote_number": quote_number,
            "company_id": company_id,
        }

    settings = dict(module.get("settings") or {})
    required_fields = ["client_id", "client_secret", "refresh_token", "tenant_id"]
    missing = [field for field in required_fields if not str(settings.get(field) or "").strip()]
    if missing:
        return {
            "status": "skipped",
            "reason": "Xero module not fully configured",
            "missing": missing,
            "quote_number": quote_number,
            "company_id": company_id,
        }

    account_code = str(settings.get("account_code", "")).strip() or "200"
    tax_type = str(settings.get("tax_type", "")).strip() or None
    line_amount_type = str(settings.get("line_amount_type", "")).strip() or "Exclusive"
    tenant_id = str(settings.get("tenant_id", "")).strip()
    auto_create_products_raw = settings.get("auto_create_products", True)
    if isinstance(auto_create_products_raw, str):
        auto_create_products = auto_create_products_raw.strip().lower() in {"1", "true", "yes", "on"}
    else:
        auto_create_products = bool(auto_create_products_raw)

    try:
        access_token = await modules_service.acquire_xero_access_token()
    except Exception as exc:
        logger.error("Failed to acquire Xero access token for quote", error=str(exc))
        return {
            "status": "error",
            "reason": "Failed to acquire access token",
            "error": str(exc),
            "quote_number": quote_number,
            "company_id": company_id,
        }

    from app.repositories import shop as shop_repo

    invoice_data = await build_quote_invoice(
        quote_number=quote_number,
        company_id=company_id,
        account_code=account_code,
        tax_type=tax_type,
        line_amount_type=line_amount_type,
        fetch_summary=shop_repo.get_quote_summary,
        fetch_items=shop_repo.list_quote_items,
        fetch_company=company_repo.get_company_by_id,
        user_name=user_name,
    )
    if not invoice_data:
        return {
            "status": "skipped",
            "reason": "Quote not found or has no items",
            "quote_number": quote_number,
            "company_id": company_id,
        }

    company = await company_repo.get_company_by_id(company_id)
    if not company:
        return {
            "status": "error",
            "reason": "Company not found",
            "quote_number": quote_number,
            "company_id": company_id,
        }

    if not invoice_data["contact"].get("ContactID"):
        async with httpx.AsyncClient(timeout=30.0) as resolve_client:
            invoice_data["contact"] = await _resolve_xero_contact_payload(
                invoice_data["contact"],
                client=resolve_client,
                tenant_id=tenant_id,
                access_token=access_token,
            )

    xero_payload = {
        "Contact": invoice_data["contact"],
        "LineItems": invoice_data["line_items"],
        "LineAmountTypes": invoice_data["line_amount_type"],
        "Reference": invoice_data["reference"],
        "Date": date.today().isoformat(),
        "Status": "DRAFT",
    }

    api_url = "https://api.xero.com/api.xro/2.0/Quotes"
    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    webhook_payload = {"Quotes": [xero_payload]}

    try:
        event = await webhook_monitor.create_manual_event(
            name="xero.quote.created",
            target_url=api_url,
            payload=webhook_payload,
            headers=request_headers,
            max_attempts=1,
            backoff_seconds=0,
        )
    except Exception as exc:
        logger.error("Failed to create webhook monitor event for quote", error=str(exc))
        event = None

    event_id: int | None = None
    if event and event.get("id") is not None:
        try:
            event_id = int(event["id"])
        except (TypeError, ValueError):
            event_id = None

    response_status: int | None = None
    response_body: str | None = None
    response_headers: dict[str, Any] | None = None
    xero_quote_number: str | None = None
    xero_request_payload = {"Quotes": [xero_payload]}

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response, _item_ensure_result = await _post_xero_invoice_with_product_retry(
                client=client,
                api_url=api_url,
                payload=xero_request_payload,
                request_headers=request_headers,
                tenant_id=tenant_id,
                access_token=access_token,
                account_code=account_code,
                tax_type=tax_type,
                auto_create_products=auto_create_products,
                payload_key="Quotes",
            )
            response_status = response.status_code
            response_body = response.text
            response_headers = dict(response.headers)

        success = 200 <= response_status < 300
        if success and response_body:
            try:
                response_data = json.loads(response_body)
                quotes_list = response_data.get("Quotes", [])
                if quotes_list:
                    xero_quote_number = quotes_list[0].get("QuoteNumber")
            except Exception as parse_exc:
                logger.warning(
                    "Failed to parse Xero quote number from quote response",
                    error=str(parse_exc),
                )

        if event_id is not None:
            if success:
                try:
                    await webhook_monitor.record_manual_success(
                        event_id,
                        attempt_number=1,
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook success for quote",
                        event_id=event_id,
                        error=str(record_exc),
                    )
            else:
                try:
                    await webhook_monitor.record_manual_failure(
                        event_id,
                        attempt_number=1,
                        status="failed",
                        error_message=f"HTTP {response_status}",
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook failure for quote",
                        event_id=event_id,
                        error=str(record_exc),
                    )

        if success:
            return {
                "status": "succeeded",
                "quote_number": quote_number,
                "company_id": company_id,
                "xero_quote_number": xero_quote_number,
                "response_status": response_status,
                "event_id": event_id,
            }
        return {
            "status": "failed",
            "quote_number": quote_number,
            "company_id": company_id,
            "response_status": response_status,
            "error": f"HTTP {response_status}",
            "event_id": event_id,
        }

    except httpx.HTTPError as exc:
        logger.error("Xero API request failed for quote", quote_number=quote_number, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=response_status,
                    response_body=response_body,
                    request_headers=request_headers,
                    request_body=xero_request_payload,
                    response_headers=response_headers,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error for quote",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "quote_number": quote_number,
            "company_id": company_id,
            "error": str(exc),
            "event_id": event_id,
        }
    except Exception as exc:
        logger.error("Unexpected error sending quote to Xero", quote_number=quote_number, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=None,
                    response_body=None,
                    request_headers=request_headers,
                    request_body=xero_request_payload,
                    response_headers=None,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error for quote",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "quote_number": quote_number,
            "company_id": company_id,
            "error": str(exc),
            "event_id": event_id,
        }


async def send_subscription_charge_to_xero(
    subscription_id: str,
    change_request_id: str,
    customer_id: int,
    product_name: str,
    product_code: str | None,
    quantity_change: int,
    prorated_charge: Decimal,
    end_date: date,
) -> dict[str, Any]:
    """Send a subscription charge to Xero for invoicing.
    
    Args:
        subscription_id: The subscription ID
        change_request_id: The change request ID
        customer_id: The customer/company ID
        product_name: The product/subscription name
        quantity_change: Number of licenses added
        prorated_charge: The prorated charge amount
        end_date: The subscription end date
        
    Returns:
        Dictionary with status and details of the operation
    """
    
    # Check if Xero module is enabled and configured
    module = await modules_service.get_module("xero", redact=False)
    if not module or not module.get("enabled"):
        return {
            "status": "skipped",
            "reason": "Xero module is disabled",
            "subscription_id": subscription_id,
            "customer_id": customer_id,
        }
    
    settings = dict(module.get("settings") or {})
    required_fields = ["client_id", "client_secret", "refresh_token", "tenant_id"]
    missing = [field for field in required_fields if not str(settings.get(field) or "").strip()]
    if missing:
        return {
            "status": "skipped",
            "reason": "Xero module not fully configured",
            "missing": missing,
            "subscription_id": subscription_id,
            "customer_id": customer_id,
        }
    
    # Get settings for invoice
    account_code = str(settings.get("account_code", "")).strip() or "200"
    tax_type = str(settings.get("tax_type", "")).strip() or None
    line_amount_type = str(settings.get("line_amount_type", "")).strip() or "Exclusive"
    tenant_id = str(settings.get("tenant_id", "")).strip()
    reference_prefix = str(settings.get("reference_prefix", "")).strip() or "Support"
    
    # Get access token
    try:
        access_token = await modules_service.acquire_xero_access_token()
    except Exception as exc:
        logger.error("Failed to acquire Xero access token for subscription charge", error=str(exc))
        return {
            "status": "error",
            "reason": "Failed to acquire access token",
            "error": str(exc),
            "subscription_id": subscription_id,
            "customer_id": customer_id,
        }
    
    # Get company details
    company = await company_repo.get_company_by_id(customer_id)
    if not company:
        return {
            "status": "error",
            "reason": "Company not found",
            "subscription_id": subscription_id,
            "customer_id": customer_id,
        }
    
    # Build invoice line item
    charge_decimal = _to_decimal(prorated_charge) or Decimal("0")
    line_items: list[dict[str, Any]] = []
    
    description = f"Subscription: {product_name} - {quantity_change} license(s) added (prorated to {end_date.isoformat()})"
    
    line_item: dict[str, Any] = {
        "Description": description,
        "Quantity": 1,
        "UnitAmount": float(_quantize(charge_decimal)),
        "AccountCode": str(account_code or "").strip(),
    }
    
    if tax_type:
        line_item["TaxType"] = str(tax_type).strip()
    if str(product_code or "").strip():
        line_item["ItemCode"] = str(product_code).strip()
    
    line_items.append(line_item)
    
    # Build contact payload
    company_name = str(company.get("name") or f"Company #{customer_id}").strip()
    xero_id = str(company.get("xero_id") or "").strip()
    contact_payload: dict[str, Any] = {"Name": company_name}
    if xero_id:
        contact_payload["ContactID"] = xero_id

    if not contact_payload.get("ContactID"):
        async with httpx.AsyncClient(timeout=30.0) as resolve_client:
            contact_payload = await _resolve_xero_contact_payload(
                contact_payload,
                client=resolve_client,
                tenant_id=tenant_id,
                access_token=access_token,
            )

    # Build reference
    reference = f"{reference_prefix} - Subscription {subscription_id[:8]}"
    
    # Build Xero invoice payload
    auto_send = bool(company.get("xero_auto_send_subscription_invoices", 1))
    due_date = date.today() + timedelta(days=resolve_invoice_due_days(company))
    xero_payload = {
        "Type": "ACCREC",
        "Contact": contact_payload,
        "LineItems": line_items,
        "LineAmountTypes": line_amount_type,
        "Reference": reference,
        "Date": date.today().isoformat(),
        "DueDate": due_date.isoformat(),
        "Status": "AUTHORISED" if auto_send else "DRAFT",
    }
    # Make API call to Xero
    api_url = "https://api.xero.com/api.xro/2.0/Invoices"
    request_headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    
    # Create webhook monitor event
    webhook_payload = {
        "subscription_id": subscription_id,
        "change_request_id": change_request_id,
        "customer_id": customer_id,
        "company_name": company.get("name"),
        "product_name": product_name,
        "quantity_change": quantity_change,
        "prorated_charge": float(charge_decimal),
        "invoice": xero_payload,
    }
    
    try:
        event = await webhook_monitor.create_manual_event(
            name="xero.subscription.charge",
            target_url=api_url,
            payload=webhook_payload,
            headers=request_headers,
            max_attempts=1,
            backoff_seconds=0,
        )
    except Exception as exc:
        logger.error("Failed to create webhook monitor event for subscription charge", error=str(exc))
        event = None
    
    event_id: int | None = None
    if event and event.get("id") is not None:
        try:
            event_id = int(event["id"])
        except (TypeError, ValueError):
            event_id = None
    
    # Make HTTP request to Xero
    response_status: int | None = None
    response_body: str | None = None
    response_headers: dict[str, Any] | None = None
    xero_invoice_number: str | None = None
    xero_invoice_id: str | None = None
    email_error: str | None = None
    
    xero_request_payload = {"Invoices": [xero_payload]}

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                api_url,
                json=xero_request_payload,
                headers=request_headers,
            )
            response_status = response.status_code
            response_body = response.text
            response_headers = dict(response.headers)
        
        success = 200 <= response_status < 300
        
        # Parse invoice number from response
        if success and response_body:
            try:
                response_data = json.loads(response_body)
                invoices_list = response_data.get("Invoices", [])
                if invoices_list:
                    xero_invoice_number = invoices_list[0].get("InvoiceNumber")
                    xero_invoice_id = invoices_list[0].get("InvoiceID")
            except Exception as parse_exc:
                logger.warning(
                    "Failed to parse Xero invoice number from subscription charge response",
                    error=str(parse_exc),
                )
        
        if success and auto_send:
            email_error = await _email_xero_invoice(
                xero_invoice_id=xero_invoice_id,
                request_headers=request_headers,
            )

        if event_id is not None:
            if success:
                try:
                    await webhook_monitor.record_manual_success(
                        event_id,
                        attempt_number=1,
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook success for subscription charge",
                        event_id=event_id,
                        error=str(record_exc),
                    )
            else:
                try:
                    await webhook_monitor.record_manual_failure(
                        event_id,
                        attempt_number=1,
                        status="failed",
                        error_message=f"HTTP {response_status}",
                        response_status=response_status,
                        response_body=response_body,
                        request_headers=request_headers,
                        request_body=xero_request_payload,
                        response_headers=response_headers,
                    )
                except Exception as record_exc:
                    logger.error(
                        "Failed to record webhook failure for subscription charge",
                        event_id=event_id,
                        error=str(record_exc),
                    )
        
        if success:
            logger.info(
                "Successfully sent subscription charge to Xero",
                subscription_id=subscription_id,
                customer_id=customer_id,
                invoice_number=xero_invoice_number,
                response_status=response_status,
                event_id=event_id,
            )
            return {
                "status": "succeeded",
                "subscription_id": subscription_id,
                "customer_id": customer_id,
                "invoice_number": xero_invoice_number,
                "email_error": email_error,
                "response_status": response_status,
                "event_id": event_id,
            }
        else:
            logger.error(
                "Xero API returned error status for subscription charge",
                subscription_id=subscription_id,
                customer_id=customer_id,
                response_status=response_status,
                response_body=response_body,
            )
            return {
                "status": "failed",
                "subscription_id": subscription_id,
                "customer_id": customer_id,
                "response_status": response_status,
                "error": f"HTTP {response_status}",
                "event_id": event_id,
            }
    
    except httpx.HTTPError as exc:
        logger.error("Xero API request failed for subscription charge", subscription_id=subscription_id, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=response_status,
                    response_body=response_body,
                    request_headers=request_headers,
                    request_body=xero_payload,
                    response_headers=response_headers,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error for subscription charge",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "subscription_id": subscription_id,
            "customer_id": customer_id,
            "error": str(exc),
            "event_id": event_id,
        }
    except Exception as exc:
        logger.error("Unexpected error sending subscription charge to Xero", subscription_id=subscription_id, error=str(exc))
        if event_id is not None:
            try:
                await webhook_monitor.record_manual_failure(
                    event_id,
                    attempt_number=1,
                    status="error",
                    error_message=str(exc),
                    response_status=None,
                    response_body=None,
                    request_headers=request_headers,
                    request_body=xero_payload,
                    response_headers=None,
                )
            except Exception as record_exc:
                logger.error(
                    "Failed to record webhook error for subscription charge",
                    event_id=event_id,
                    error=str(record_exc),
                )
        return {
            "status": "error",
            "subscription_id": subscription_id,
            "customer_id": customer_id,
            "error": str(exc),
            "event_id": event_id,
        }
