"""Local invoice generation service.

Generates invoices from company recurring invoice items and billable tickets,
storing them locally in MyPortal (no external accounting system required).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from loguru import logger

from app.repositories import companies as company_repo
from app.repositories import invoice_lines as invoice_lines_repo
from app.repositories import invoices as invoice_repo
from app.repositories import company_recurring_invoice_items as recurring_items_repo
from app.repositories import ticket_billed_time_entries as billed_time_repo
from app.repositories import ticket_expenses as expenses_repo
from app.repositories import tickets as tickets_repo
from app.services import modules as modules_service
from app.services import xero as xero_service

DEFAULT_XERO_LINE_ITEM_TEMPLATE = (
    "Ticket {ticket_id}: {ticket_subject} {labour_suffix} ({labour_duration})"
)


def _env_xero_line_item_template() -> str:
    return str(os.getenv("XERO_LINE_ITEM_TEMPLATE", "")).strip()


def _get_env_xero_billable_statuses() -> set[str]:
    """Return ticket statuses that may be billed by local invoice generation.

    The Generate Invoice scheduled task must follow the XERO_BILLABLE_STATUSES
    environment setting so tickets in other workflow states are not pulled into
    local invoices just because they have unbilled time or expenses.
    """

    return (
        xero_service._normalise_status_filter(os.getenv("XERO_BILLABLE_STATUSES", ""))
        or set()
    )


def _minutes_to_hours(minutes: int) -> Decimal:
    return (Decimal(minutes) / Decimal(60)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def _coerce_minutes(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


async def _get_xero_line_item_template() -> str:
    env_template = _env_xero_line_item_template()
    if env_template:
        return env_template

    try:
        settings = await modules_service.get_module_settings("xero") or {}
    except RuntimeError:
        settings = {}
    return (
        str(settings.get("line_item_description_template") or "").strip()
        or DEFAULT_XERO_LINE_ITEM_TEMPLATE
    )


def _strip_empty_description_segments(description: str) -> str:
    """Clean up punctuation left by invoice template placeholders removed for expenses."""

    cleaned = re.sub(r"\s*\(\s*\)", "", description)
    cleaned = re.sub(r"\s+-\s*(?=$|\n)", "", cleaned)
    cleaned = re.sub(r"\s+·\s*(?=$|\n)", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip(" -·")


def _build_expense_line_description(
    template: str,
    ticket: dict[str, Any],
    expenses: list[dict[str, Any]],
    *,
    requester_name: str = "",
    requester_email: str = "",
) -> str:
    """Build an expense invoice description without time or amount details."""

    expense_template = template
    for placeholder in (
        "{labour_duration}",
        "{labour_minutes}",
        "{labour_hours}",
        "{billable_minutes}",
        "{non_billable_minutes}",
    ):
        expense_template = expense_template.replace(placeholder, "")

    base_description = _build_ticket_line_description(
        expense_template,
        ticket,
        {"minutes": 0, "code": None, "name": "Expenses", "rate": None},
        0,
        billable_minutes=0,
        requester_name=requester_name,
        requester_email=requester_email,
    )
    base_description = _strip_empty_description_segments(base_description)

    expense_descriptions = [
        str(expense.get("description") or "Expense").strip() or "Expense"
        for expense in expenses
    ]
    if not expense_descriptions:
        return base_description
    if len(expense_descriptions) == 1:
        return (
            f"{base_description} - {expense_descriptions[0]}"
            if base_description
            else expense_descriptions[0]
        )
    expenses_text = "\n".join(expense_descriptions)
    return f"{base_description}\n{expenses_text}" if base_description else expenses_text


def _build_ticket_line_description(
    template: str,
    ticket: dict[str, Any],
    labour_group: dict[str, Any],
    minutes: int,
    *,
    billable_minutes: int,
    non_billable_minutes: int = 0,
    requester_name: str = "",
    requester_email: str = "",
) -> str:
    return xero_service._format_line_description(
        template,
        ticket,
        labour_group,
        minutes,
        billable_minutes=billable_minutes,
        non_billable_minutes=non_billable_minutes,
        requester_name=requester_name,
        requester_email=requester_email,
    )


async def resolve_ticket_requester(ticket: dict[str, Any]) -> tuple[str, str]:
    """Resolve requester display fields for invoice template substitutions."""

    return await xero_service.resolve_ticket_requester(ticket)


async def _generate_invoice_number() -> str:
    """Generate the next invoice number in the format INV-YYYYMM-NNNN."""
    now = datetime.now(timezone.utc)
    prefix = now.strftime("INV-%Y%m-")
    seq = await invoice_repo.get_max_invoice_seq(prefix)
    return f"{prefix}{seq + 1:04d}"


async def _get_xero_rate_lookup_credentials() -> tuple[str | None, str | None]:
    """Return Xero tenant/access token when item-price lookup is available.

    Recurring invoice items can intentionally omit a local price override so
    Xero remains the source of truth for product pricing. Rate lookup is best
    effort: invoice generation should still work when Xero is disabled or
    temporarily unavailable, but callers that can reach Xero should pass these
    credentials into the recurring line builder.
    """

    try:
        module = await modules_service.get_module("xero", redact=False)
    except Exception as exc:
        logger.warning(
            "Failed to load Xero module for recurring item price lookup", error=str(exc)
        )
        return None, None

    if not module or not module.get("enabled"):
        return None, None

    settings = dict(module.get("settings") or {})
    try:
        credentials = await modules_service.get_xero_credentials() or {}
    except Exception as exc:
        logger.warning(
            "Failed to load Xero credentials for recurring item price lookup",
            error=str(exc),
        )
        credentials = {}

    tenant_id = str(
        credentials.get("tenant_id") or settings.get("tenant_id") or ""
    ).strip()
    if not tenant_id:
        return None, None

    try:
        access_token = await modules_service.acquire_xero_access_token()
    except Exception as exc:
        logger.warning(
            "Failed to acquire Xero access token for recurring item price lookup",
            error=str(exc),
        )
        return None, None

    return tenant_id, access_token


async def generate_invoice(
    company_id: int,
    *,
    created_by: int | None = None,
    ticket_ids: list[int] | None = None,
    include_recurring_items: bool = True,
    recurring_line_items: list[dict[str, Any]] | None = None,
    include_ticket_items: bool = True,
    approval_required: bool = False,
) -> dict[str, Any]:
    """Generate a local invoice for the given company.

    Builds invoice line items from:
    - Company recurring invoice items
    - Billable tickets with unbilled time entries or expenses

    The generated invoice is stored locally in MyPortal and accessible
    via the /invoices page.

    Args:
        company_id: The company to generate an invoice for.

    Returns:
        A dictionary with the result status and details.
    """
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        return {
            "status": "skipped",
            "reason": "Company not found",
            "company_id": company_id,
        }

    # Build context for template substitution (device counts etc.)
    context = await xero_service.build_invoice_context(company_id)

    tenant_id, access_token = await _get_xero_rate_lookup_credentials()

    # Build recurring invoice items. When Xero is configured, pass credentials
    # so items without a local price override use their Xero sales price.
    generated_recurring_line_items: list[dict[str, Any]] = []
    if recurring_line_items is not None:
        generated_recurring_line_items = list(recurring_line_items)
    elif include_recurring_items:
        generated_recurring_line_items = await xero_service.build_recurring_invoice_items(
            company_id,
            tax_type=None,
            context=context,
            tenant_id=tenant_id,
            access_token=access_token,
            include_metadata=True,
        )

    line_item_template = await _get_xero_line_item_template()

    # Build ticket line items for billable tickets
    ticket_line_items: list[dict[str, Any]] = []
    tickets_context: list[dict[str, Any]] = []
    billable_tickets_found = 0

    billable_statuses = _get_env_xero_billable_statuses()

    requested_ticket_ids = {int(ticket_id) for ticket_id in ticket_ids or [] if ticket_id}

    # Fetch all tickets for the company and find unbilled ones
    try:
        # Do not silently omit older tickets for companies with more than 1,000
        # records. Status filtering below still protects tickets which are not in
        # a billable workflow state.
        all_tickets = await tickets_repo.list_tickets(company_id=company_id, limit=None)
    except Exception as exc:
        logger.warning(
            "Failed to fetch tickets for invoice generation",
            company_id=company_id,
            error=str(exc),
        )
        all_tickets = []

    # Time on fixed-fee project tasks is billed by milestone, never as ticket
    # time; their expenses are still invoiced.
    from app.services import project_billing

    fixed_fee_ticket_ids = (
        await project_billing.fixed_fee_ticket_ids(ticket.get("id") for ticket in all_tickets)
        if include_ticket_items
        else set()
    )

    for ticket in all_tickets if include_ticket_items else []:
        try:
            ticket_id = int(ticket.get("id")) if ticket.get("id") is not None else None
        except (TypeError, ValueError):
            ticket_id = None
        if requested_ticket_ids and ticket_id not in requested_ticket_ids:
            continue

        ticket_status = str(ticket.get("status") or "").strip().lower()
        if ticket_status not in billable_statuses:
            continue
        if not ticket_id:
            continue

        unbilled_reply_ids = await billed_time_repo.get_unbilled_reply_ids(ticket_id)
        if ticket_id in fixed_fee_ticket_ids:
            unbilled_reply_ids = set()
            unbilled_recordings = []
        else:
            unbilled_recordings = await billed_time_repo.list_unbilled_call_recordings(ticket_id)
        unbilled_expenses = await expenses_repo.list_expenses(
            ticket_id, unbilled_only=True
        )
        expense_total = sum(
            (_to_decimal(expense.get("amount")) or Decimal("0"))
            for expense in unbilled_expenses
        )
        if not unbilled_reply_ids and not unbilled_recordings and expense_total <= 0:
            continue

        billable_tickets_found += 1
        # Internal notes can carry technician time in exactly the same way as
        # public replies.  Always load both visibilities here so billable time
        # is not silently omitted merely because the customer cannot see the
        # underlying note.
        all_replies = await tickets_repo.list_replies(ticket_id, include_internal=True)
        unbilled_replies = [r for r in all_replies if r.get("id") in unbilled_reply_ids]

        # Group by labour type
        labour_map: dict[tuple[str | None, str | None], dict[str, Any]] = {}
        billable_minutes = 0
        billed_replies: list[dict[str, Any]] = []
        billed_recordings: list[dict[str, Any]] = []

        time_entries = [(reply, billed_replies) for reply in unbilled_replies]
        time_entries += [(recording, billed_recordings) for recording in unbilled_recordings]
        for entry, billed_entries in time_entries:
            minutes = _coerce_minutes(entry.get("minutes_spent"))
            if minutes <= 0:
                continue
            if not entry.get("is_billable"):
                continue
            billable_minutes += minutes
            billed_entries.append(
                {
                    "id": int(entry["id"]),
                    "minutes": minutes,
                    "labour_type_id": entry.get("labour_type_id"),
                }
            )
            labour_code = str(entry.get("labour_type_code") or "").strip() or None
            labour_name = str(entry.get("labour_type_name") or "").strip() or None
            labour_rate = entry.get("labour_type_rate")
            key = (labour_code, labour_name)
            bucket = labour_map.get(key)
            if not bucket:
                bucket = {
                    "minutes": 0,
                    "code": labour_code,
                    "name": labour_name,
                    "rate": labour_rate,
                }
                labour_map[key] = bucket
            bucket["minutes"] += minutes

        labour_groups = list(labour_map.values())
        requester_name, requester_email = await resolve_ticket_requester(ticket)
        for group in labour_groups:
            group_minutes = int(group.get("minutes") or 0)
            if group_minutes <= 0:
                continue
            labour_name = str(group.get("name") or "").strip()
            labour_code = str(group.get("code") or "").strip()
            description = _build_ticket_line_description(
                line_item_template,
                ticket,
                group,
                group_minutes,
                billable_minutes=billable_minutes,
                requester_name=requester_name,
                requester_email=requester_email,
            )

            local_rate = group.get("rate")
            rate: Decimal
            if local_rate is not None:
                rate = _to_decimal(local_rate) or Decimal("0")
            else:
                rate = Decimal("0")

            line_item: dict[str, Any] = {
                "Description": description,
                "Quantity": group_minutes,
                "UnitAmount": float(rate),
                "ItemCode": labour_code,
            }
            ticket_line_items.append(line_item)

        tickets_context.append(
            {
                "id": ticket_id,
                "subject": ticket.get("subject"),
                "status": ticket.get("status"),
                "billable_minutes": billable_minutes,
                "labour_groups": labour_groups,
                "requester_name": requester_name,
                "requester_email": requester_email,
                # Preserve the exact entries used to construct the invoice. A
                # reply added or edited while the invoice is being saved must
                # not be marked as billed without appearing on an invoice line.
                "billed_replies": billed_replies,
                "billed_call_recordings": billed_recordings,
                "expense_ids": [
                    int(expense["id"])
                    for expense in unbilled_expenses
                    if expense.get("id")
                ],
            }
        )

        if expense_total > 0:
            description = _build_expense_line_description(
                line_item_template,
                ticket,
                unbilled_expenses,
                requester_name=requester_name,
                requester_email=requester_email,
            )
            ticket_line_items.append(
                {
                    "Description": description,
                    "Quantity": 1.0,
                    "UnitAmount": float(
                        expense_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    ),
                    "ItemCode": "",
                    "MyPortalTicketExpenseIds": [
                        int(expense["id"])
                        for expense in unbilled_expenses
                        if expense.get("id")
                    ],
                }
            )

    combined_line_items = generated_recurring_line_items + ticket_line_items

    if not combined_line_items:
        logger.info(
            "No active recurring invoice items or billable tickets for company",
            company_id=company_id,
            billable_tickets_found=billable_tickets_found,
        )
        return {
            "status": "skipped",
            "reason": "No active recurring invoice items or billable tickets",
            "company_id": company_id,
            "billable_tickets_found": billable_tickets_found,
        }

    # Calculate total amount
    total_amount = Decimal("0.00")
    for item in combined_line_items:
        qty = Decimal(str(item.get("Quantity") or 0))
        unit = Decimal(str(item.get("UnitAmount") or 0))
        total_amount += (qty * unit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Generate invoice number
    invoice_number = await _generate_invoice_number()

    # Keep the local invoice aligned with the terms sent to Xero.
    due_date = date.today() + timedelta(
        days=xero_service.resolve_invoice_due_days(company)
    )

    # Create the invoice record
    try:
        invoice = await invoice_repo.create_invoice(
            company_id=company_id,
            invoice_number=invoice_number,
            amount=total_amount,
            due_date=due_date,
            status="pending_approval" if approval_required else "draft",
            approval_required=approval_required,
            created_by=created_by,
        )
    except Exception as exc:
        logger.error(
            "Failed to create local invoice",
            company_id=company_id,
            invoice_number=invoice_number,
            error=str(exc),
        )
        return {
            "status": "error",
            "reason": "Failed to create invoice record",
            "error": str(exc),
            "company_id": company_id,
        }

    invoice_id = invoice["id"]

    # Create invoice line records
    line_creation_error: Exception | None = None
    for item in combined_line_items:
        raw_quantity = item.get("Quantity")
        qty = Decimal(str(1 if raw_quantity is None else raw_quantity))
        unit = Decimal(str(item.get("UnitAmount") or 0))
        line_amount = (qty * unit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        description = str(item.get("Description") or "").strip() or None
        product_code = str(item.get("ItemCode") or "").strip() or None
        try:
            await invoice_lines_repo.create_invoice_line(
                invoice_id=invoice_id,
                description=description,
                quantity=qty.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
                unit_amount=unit.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                amount=line_amount,
                product_code=product_code,
            )
        except Exception as exc:
            logger.error(
                "Failed to create invoice line",
                invoice_id=invoice_id,
                error=str(exc),
            )
            line_creation_error = exc
            break

    if line_creation_error is not None:
        # An incomplete draft must never consume ticket time/expenses. Remove it
        # (and its lines via the invoice_lines FK) before returning the failure.
        try:
            await invoice_repo.delete_invoice(invoice_id)
        except Exception as cleanup_exc:
            logger.error(
                "Failed to remove incomplete local invoice",
                invoice_id=invoice_id,
                error=str(cleanup_exc),
            )
        return {
            "status": "error",
            "reason": "Failed to create invoice lines",
            "error": str(line_creation_error),
            "company_id": company_id,
            "invoice_id": invoice_id,
        }

    recurring_item_ids = [
        int(item["MyPortalRecurringItemId"])
        for item in generated_recurring_line_items
        if item.get("MyPortalRecurringItemId")
    ]
    now = datetime.now(timezone.utc)
    try:
        await recurring_items_repo.mark_recurring_invoice_items_billed(
            recurring_item_ids, billed_at=now
        )
    except Exception as exc:
        logger.error(
            "Failed to update recurring invoice item billing timestamps",
            company_id=company_id,
            invoice_id=invoice_id,
            error=str(exc),
        )
        try:
            await invoice_repo.delete_invoice(invoice_id)
        except Exception as cleanup_exc:
            logger.error(
                "Failed to remove invoice after recurring billing update failed",
                invoice_id=invoice_id,
                error=str(cleanup_exc),
            )
        return {
            "status": "error",
            "reason": "Failed to mark recurring invoice items as billed",
            "error": str(exc),
            "company_id": company_id,
            "invoice_id": invoice_id,
        }

    # Mark time entries as billed and update ticket statuses
    billed_count = 0

    for ticket_ctx in tickets_context:
        ticket_id = ticket_ctx.get("id")
        if not ticket_id:
            continue

        billed_entries = [
            ({"reply_id": entry["id"]}, entry)
            for entry in ticket_ctx.get("billed_replies") or []
        ] + [
            ({"call_recording_id": entry["id"]}, entry)
            for entry in ticket_ctx.get("billed_call_recordings") or []
        ]
        for source, entry in billed_entries:
            try:
                await billed_time_repo.create_billed_time_entry(
                    ticket_id=ticket_id,
                    **source,
                    xero_invoice_number=invoice_number,
                    minutes_billed=entry["minutes"],
                    labour_type_id=entry.get("labour_type_id"),
                )
                billed_count += 1
            except Exception as exc:
                logger.error(
                    "Failed to record billed time entry",
                    ticket_id=ticket_id,
                    **source,
                    error=str(exc),
                )

        try:
            await expenses_repo.mark_expenses_billed(
                list(ticket_ctx.get("expense_ids") or []),
                invoice_number=invoice_number,
                billed_at=now,
            )
        except Exception as exc:
            logger.error(
                "Failed to mark ticket expenses billed",
                ticket_id=ticket_id,
                error=str(exc),
            )

        # Update ticket: mark as billed and move to the configured invoiced status.
        invoiced_status = xero_service.resolve_invoiced_ticket_status()
        previous_status = await xero_service.ticket_status_before_invoicing(ticket_id, invoiced_status)
        try:
            await tickets_repo.update_ticket(
                ticket_id,
                xero_invoice_number=invoice_number,
                billed_at=now,
                status=invoiced_status,
                closed_at=now,
            )
        except Exception as exc:
            logger.error(
                "Failed to update ticket billing status",
                ticket_id=ticket_id,
                error=str(exc),
            )
        else:
            from app.services import tickets as tickets_service

            await tickets_service.emit_ticket_closed_event(
                ticket_id, before=previous_status, after=invoiced_status, actor_type="system"
            )

    logger.info(
        "Generated local invoice",
        company_id=company_id,
        invoice_id=invoice_id,
        invoice_number=invoice_number,
        total_amount=str(total_amount),
        line_items=len(combined_line_items),
        tickets_billed=len(tickets_context),
        time_entries_recorded=billed_count,
    )

    return {
        "status": "succeeded",
        "company_id": company_id,
        "invoice_id": invoice_id,
        "invoice_number": invoice_number,
        "total_amount": str(total_amount),
        "line_items": len(combined_line_items),
        "recurring_items": len(generated_recurring_line_items),
        "ticket_items": len(ticket_line_items),
        "tickets_billed": len(tickets_context),
        "time_entries_recorded": billed_count,
    }


async def generate_subscription_invoice(
    company_id: int,
    *,
    recurring_item: dict[str, Any],
    quantity: int,
    unit_amount: Decimal,
    coterm_end_date: date | datetime | str | None = None,
) -> dict[str, Any]:
    """Invoice one subscription charge locally, then sync it using its send policy."""
    if int(recurring_item.get("company_id") or 0) != int(company_id):
        raise ValueError("Recurring invoice item does not belong to the company")
    if quantity <= 0 or unit_amount < 0:
        raise ValueError("Subscription invoice quantity and unit amount must be valid")

    description = str(
        recurring_item.get("description_template")
        or recurring_item.get("product_code")
        or "Subscription"
    )
    if coterm_end_date:
        if isinstance(coterm_end_date, datetime):
            coterm_text = coterm_end_date.date().isoformat()
        elif isinstance(coterm_end_date, date):
            coterm_text = coterm_end_date.isoformat()
        else:
            try:
                coterm_text = date.fromisoformat(str(coterm_end_date)[:10]).isoformat()
            except ValueError as exc:
                raise ValueError("Co-term end date must be a valid ISO date") from exc
        description = f"{description}\nCo-Term Expiry: {coterm_text}"

    line_item = {
        "Description": description,
        "Quantity": quantity,
        "UnitAmount": float(unit_amount),
        "ItemCode": str(recurring_item.get("product_code") or ""),
        "MyPortalRecurringItemId": int(recurring_item["id"]),
    }
    result = await generate_invoice(
        company_id,
        include_recurring_items=False,
        recurring_line_items=[line_item],
        include_ticket_items=False,
    )
    if result.get("status") != "succeeded":
        return result

    company = await company_repo.get_company_by_id(company_id) or {}
    auto_send = bool(company.get("xero_auto_send_subscription_invoices", 1))
    result["xero_result"] = await xero_service.sync_invoice(
        int(result["invoice_id"]), auto_send=auto_send
    )
    return result


async def generate_order_invoice(
    *,
    order_number: str,
    company_id: int,
    created_by: int | None = None,
    order_items: list[dict[str, Any]],
    user_name: str | None = None,
    freight_amount: Decimal | None = None,
) -> dict[str, Any]:
    """Create a durable MyPortal invoice for a cart order, then sync it to Xero.

    Subscription products are deliberately excluded by the caller because their
    charges use the subscription invoice workflow.  Keeping the local invoice
    as the source of truth lets administrators retry a failed Xero sync from the
    normal invoice screens.
    """
    line_items: list[dict[str, Any]] = []
    for item in order_items:
        quantity = max(0, int(item.get("quantity") or 0))
        if quantity == 0:
            continue
        unit_amount = item.get("coterm_price") if item.get("coterm_enabled") else None
        if unit_amount is None:
            unit_amount = item.get("unit_price")
        amount = _to_decimal(unit_amount) or Decimal("0")
        line_items.append(
            {
                "Description": str(item.get("product_name") or "Item").strip(),
                "Quantity": quantity,
                "UnitAmount": float(amount),
                "ItemCode": str(item.get("product_sku") or "").strip(),
            }
        )

    freight = _to_decimal(freight_amount) or Decimal("0")
    if freight > 0:
        line_items.append(
            {
                "Description": "Freight",
                "Quantity": 1,
                "UnitAmount": float(freight),
                "ItemCode": "",
            }
        )
    if user_name:
        line_items.append(
            {
                "Description": f"Order {order_number} placed by {user_name}",
                "Quantity": 0,
                "UnitAmount": 0,
                "ItemCode": "",
            }
        )

    if not any(Decimal(str(line["Quantity"])) > 0 for line in line_items):
        return {
            "status": "skipped",
            "reason": "Order has no invoiceable product lines",
            "order_number": order_number,
            "company_id": company_id,
        }

    result = await generate_invoice(
        company_id,
        created_by=created_by,
        include_recurring_items=False,
        recurring_line_items=line_items,
        include_ticket_items=False,
    )
    result["order_number"] = order_number
    if result.get("status") != "succeeded":
        return result

    company = await company_repo.get_company_by_id(company_id) or {}
    auto_send = bool(company.get("xero_auto_send_product_invoices", 1))
    result["xero_result"] = await xero_service.sync_invoice(
        int(result["invoice_id"]), auto_send=auto_send
    )
    return result
