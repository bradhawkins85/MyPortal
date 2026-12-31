from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import EmailStr, TypeAdapter, ValidationError

from app.api.dependencies.auth import get_current_user, require_helpdesk_technician, require_super_admin
from app.api.dependencies.database import require_database
from app.core.logging import log_error
from app.repositories import assets as assets_repo
from app.repositories import companies as company_repo
from app.repositories import company_addresses as company_addresses_repo
from app.repositories import company_logos as company_logos_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import company_phone_numbers as company_phone_numbers_repo
from app.repositories import company_recurring_invoice_items as recurring_items_repo
from app.repositories import staff as staff_repo
from app.repositories import tray as tray_repo
from app.repositories import user_companies as user_company_repo
from app.schemas.assets import AssetResponse
from app.schemas.companies import CompanyCreate, CompanyResponse, CompanyUpdate
from app.schemas.company_addresses import CompanyAddressInput, CompanyAddressResponse
from app.schemas.company_logos import CompanyLogoResponse
from app.schemas.company_phone_numbers import CompanyPhoneNumberInput, CompanyPhoneNumberResponse
from app.schemas.company_recurring_invoice_items import (
    RecurringItemConversionPreview,
    RecurringItemConversionRequest,
    RecurringItemConversionResult,
    RecurringInvoiceItemCreate,
    RecurringInvoiceItemResponse,
    RecurringInvoiceItemUpdate,
)
from app.schemas.users import StaffRequesterOption
from app.services import audit as audit_service
from app.services import company_id_lookup
from app.services import company_icon_finder
from app.services import company_logo_files
from app.services import company_logos as company_logos_service
from app.services import m365 as m365_service
from app.services import recurring_item_conversion

router = APIRouter(prefix="/api/companies", tags=["Companies"])
EMAIL_ADAPTER = TypeAdapter(EmailStr)


@router.get("", response_model=list[CompanyResponse])
async def list_companies(
    include_archived: bool = False,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    rows = await company_repo.list_companies(include_archived=include_archived)
    return rows


@router.post("", response_model=CompanyResponse, status_code=status.HTTP_201_CREATED)
async def create_company(
    payload: CompanyCreate,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    created = await company_repo.create_company(**payload.model_dump())
    company_id = created.get("id")
    
    # Lookup missing external IDs after creating the company
    if company_id:
        try:
            await company_id_lookup.lookup_missing_company_ids(company_id)
            # Fetch the updated company to return with any newly found IDs
            updated = await company_repo.get_company_by_id(company_id)
            if updated:
                created = updated
        except Exception as exc:
            # If lookup fails, still return the created company
            log_error(
                "Post-create company ID lookup failed",
                company_id=company_id,
                error=str(exc),
            )

    await audit_service.record(
        action="company.create",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="company",
        entity_id=int(created["id"]) if created.get("id") is not None else None,
        before=None,
        after=created,
    )
    if company_id:
        company_icon_finder.request_search(int(company_id))
    return created


@router.get("/{company_id}", response_model=CompanyResponse)
async def get_company(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    return company


async def _require_company(company_id: int) -> None:
    if not await company_repo.get_company_by_id(company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")


@router.get("/{company_id}/addresses", response_model=list[CompanyAddressResponse])
async def list_company_addresses(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """List the delivery addresses available to a company's cart users."""
    await _require_company(company_id)
    return await company_addresses_repo.list_for_company(company_id)


@router.post(
    "/{company_id}/addresses",
    response_model=CompanyAddressResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_company_address(
    company_id: int,
    payload: CompanyAddressInput,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Add a selectable delivery address to a company."""
    await _require_company(company_id)
    try:
        return await company_addresses_repo.create(company_id, **payload.model_dump())
    except Exception as exc:
        if "Duplicate" in str(exc) or "UNIQUE constraint" in str(exc):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Address label already exists") from exc
        raise


@router.put("/{company_id}/addresses/{address_id}", response_model=CompanyAddressResponse)
async def update_company_address(
    company_id: int,
    address_id: int,
    payload: CompanyAddressInput,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Replace one of a company's delivery addresses."""
    updated = await company_addresses_repo.update(company_id, address_id, **payload.model_dump())
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Address not found")
    return updated


@router.delete("/{company_id}/addresses/{address_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_company_address(
    company_id: int,
    address_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Delete one of a company's delivery addresses."""
    if not await company_addresses_repo.delete(company_id, address_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Address not found")
    return None


@router.get("/{company_id}/phone-numbers", response_model=list[CompanyPhoneNumberResponse])
async def list_company_phone_numbers(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """List a company's labelled phone numbers (sites, departments and so on)."""
    await _require_company(company_id)
    return await company_phone_numbers_repo.list_for_company(company_id)


@router.post(
    "/{company_id}/phone-numbers",
    response_model=CompanyPhoneNumberResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_company_phone_number(
    company_id: int,
    payload: CompanyPhoneNumberInput,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Add a labelled phone number to a company."""
    await _require_company(company_id)
    return await company_phone_numbers_repo.create(company_id, **payload.model_dump())


@router.put("/{company_id}/phone-numbers/{phone_id}", response_model=CompanyPhoneNumberResponse)
async def update_company_phone_number(
    company_id: int,
    phone_id: int,
    payload: CompanyPhoneNumberInput,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Replace the label and number of one of a company's phone numbers."""
    updated = await company_phone_numbers_repo.update(company_id, phone_id, **payload.model_dump())
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Phone number not found")
    return updated


@router.delete("/{company_id}/phone-numbers/{phone_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_company_phone_number(
    company_id: int,
    phone_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Delete one of a company's labelled phone numbers."""
    if not await company_phone_numbers_repo.delete(company_id, phone_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Phone number not found")
    return None


@router.get("/{company_id}/logos", response_model=list[CompanyLogoResponse])
async def list_company_logos(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """List the images (banner and icon) a company has."""
    await _require_company(company_id)
    return await company_logos_repo.list_for_company(company_id)


@router.get(
    "/{company_id}/logos/{kind}",
    response_class=FileResponse,
    responses={200: {"content": {"image/png": {}}}},
)
async def get_company_logo(
    company_id: int,
    kind: str,
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    """A company's `banner` or `icon` image, for anyone with access to the company."""
    not_found = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found")
    if not current_user.get("is_super_admin"):
        if not await user_company_repo.get_user_company(int(current_user["id"]), company_id):
            raise not_found
    logo = await company_logos_repo.get(company_id, kind)
    path = company_logo_files.logo_path(logo) if logo else None
    if path is None or not path.is_file():
        raise not_found
    return FileResponse(
        path,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )


@router.put("/{company_id}/logos/{kind}", response_model=CompanyLogoResponse)
async def upload_company_logo(
    company_id: int,
    kind: str,
    request: Request,
    image: UploadFile = File(description="PNG, JPEG or WebP, up to 5 MB"),
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Add or replace a company's `banner` or `icon`. Icons are padded to a square."""
    await _require_company(company_id)
    saved = await company_logos_service.save_logo(company_id, kind, image, user_id=int(current_user["id"]))
    await audit_service.record(
        action="company.logo.upload", request=request, user_id=int(current_user["id"]),
        entity_type="company", entity_id=company_id, metadata={"kind": kind},
    )
    return saved


@router.post("/{company_id}/logos/icon/find", response_model=CompanyLogoResponse)
async def find_company_icon(
    company_id: int,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Look for an icon on the company's website now. Never replaces an uploaded icon (409)."""
    await _require_company(company_id)
    result = await company_icon_finder.find_icon(company_id, force=True)
    if result != "found":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT if result == "skipped" else status.HTTP_404_NOT_FOUND,
            detail=company_icon_finder.MESSAGES[result],
        )
    await audit_service.record(
        action="company.logo.find", request=request, user_id=int(current_user["id"]),
        entity_type="company", entity_id=company_id, metadata={"kind": "icon"},
    )
    return await company_logos_repo.get(company_id, "icon")


@router.delete("/{company_id}/logos/{kind}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_company_logo(
    company_id: int,
    kind: str,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Remove a company's `banner` or `icon`."""
    if not await company_logos_service.remove_logo(company_id, kind):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found")
    await audit_service.record(
        action="company.logo.delete", request=request, user_id=int(current_user["id"]),
        entity_type="company", entity_id=company_id, metadata={"kind": kind},
    )
    return None


@router.patch("/{company_id}", response_model=CompanyResponse)
async def update_company(
    company_id: int,
    payload: CompanyUpdate,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    data = payload.model_dump(exclude_unset=True)
    updated = await company_repo.update_company(company_id, **data)
    
    # Check if any external IDs are missing and lookup if needed
    has_missing_ids = (
        not updated.get("syncro_company_id") or
        not updated.get("tacticalrmm_client_id") or
        not updated.get("xero_id") or
        not updated.get("huntress_organization_id")
        or not updated.get("huntress_sat_account_id")
    )
    
    final_record: dict[str, Any] = updated
    if has_missing_ids:
        try:
            await company_id_lookup.lookup_missing_company_ids(company_id)
            # Fetch the updated company to return with any newly found IDs
            refreshed = await company_repo.get_company_by_id(company_id)
            if refreshed:
                final_record = refreshed
        except Exception as exc:
            # If lookup fails, still return the updated company
            log_error(
                "Post-update company ID lookup failed",
                company_id=company_id,
                error=str(exc),
            )

    await audit_service.record(
        action="company.update",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="company",
        entity_id=company_id,
        before=company,
        after=final_record,
    )
    if "email_domains" in data:
        company_icon_finder.request_search(company_id)
    return final_record


@router.delete("/{company_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_company(
    company_id: int,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    await company_repo.delete_company(company_id)
    company_logo_files.remove_files(company_id)
    await audit_service.record(
        action="company.delete",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="company",
        entity_id=company_id,
        before=company,
        after=None,
    )
    return None


@router.post("/{company_id}/archive", response_model=CompanyResponse)
async def archive_company(
    company_id: int,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Archive a company. Archived companies are hidden throughout the platform."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    updated = await company_repo.archive_company(company_id)
    await audit_service.record(
        action="company.archive",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="company",
        entity_id=company_id,
        before=company,
        after=updated,
    )
    return updated


@router.post("/{company_id}/unarchive", response_model=CompanyResponse)
async def unarchive_company(
    company_id: int,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Unarchive a company."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    updated = await company_repo.unarchive_company(company_id)
    await audit_service.record(
        action="company.unarchive",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="company",
        entity_id=company_id,
        before=company,
        after=updated,
    )
    return updated


@router.get("/{company_id}/staff-users", response_model=list[StaffRequesterOption])
async def list_company_staff_users(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_helpdesk_technician),
):
    """Get enabled staff members as users for the specified company.
    
    This endpoint returns user records (with user IDs) for enabled staff members,
    which can be used for selecting requesters when creating tickets. Staff
    outside the company's email domains are left out.
    """
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    users = await staff_repo.list_ticket_requester_options(company_id)
    requester_options: list[StaffRequesterOption] = []
    for user in users:
        try:
            EMAIL_ADAPTER.validate_python(user.get("email"))
        except ValidationError:
            continue
        requester_options.append(StaffRequesterOption.model_validate(user))
    return requester_options




@router.get("/{company_id}/members")
async def list_company_members(
    company_id: int,
    _: None = Depends(require_database),
    current_user: dict = Depends(get_current_user),
):
    """Get company members (users with active memberships).
    
    This endpoint returns users who are members of the company,
    which can be used for assigning quotes and other company-specific tasks.
    Returns a list in the format: {"members": [{"user_id": X, "email": "..."}]}
    """
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    if not current_user.get("is_super_admin"):
        try:
            user_id = int(current_user.get("id"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied") from None

        has_helpdesk_access = await membership_repo.user_has_permission_in_any_company(user_id, "helpdesk.technician")
        membership = await membership_repo.get_membership_by_company_user(company_id, user_id)
        is_company_member = bool(membership and membership.get("status") == "active")
        if not has_helpdesk_access and not is_company_member:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    # Get all memberships for this company
    memberships = await membership_repo.list_company_memberships(company_id)
    
    # Transform to the format expected by the frontend
    members = [
        {
            "user_id": membership.get("user_id"),
            "email": membership.get("user_email"),
        }
        for membership in memberships
    ]

    return {"members": members}
@router.get("/{company_id}/assets", response_model=list[AssetResponse])
async def list_company_assets(
    company_id: int,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_helpdesk_technician),
):
    if not current_user.get("is_super_admin"):
        user_id = current_user.get("id")
        try:
            user_id_int = int(user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied") from None

        membership = await membership_repo.get_membership_by_company_user(company_id, user_id_int)
        if not membership or membership.get("status") != "active":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    rows = await assets_repo.list_company_assets(company_id)
    asset_ids = []
    for row in rows:
        try:
            asset_ids.append(int(row.get("id")))
        except (AttributeError, TypeError, ValueError):
            continue
    tray_devices_by_asset = await tray_repo.list_active_devices_by_asset_ids(asset_ids)
    active_tray_devices = await tray_repo.list_devices(company_id=company_id, status="active")

    def _matching_tray_device(record: dict[str, Any]) -> dict[str, Any] | None:
        try:
            asset_id = int(record.get("id"))
        except (TypeError, ValueError):
            asset_id = None
        if asset_id and asset_id in tray_devices_by_asset:
            return tray_devices_by_asset[asset_id]
        serial_number = str(record.get("serial_number") or "").strip().lower()
        asset_name = str(record.get("name") or "").strip().lower()
        for device in active_tray_devices:
            if device.get("asset_id"):
                continue
            device_serial = str(device.get("serial_number") or "").strip().lower()
            device_hostname = str(device.get("hostname") or "").strip().lower()
            if (serial_number and device_serial == serial_number) or (asset_name and device_hostname == asset_name):
                return device
        return None

    assets: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        tray_device = _matching_tray_device(record)
        record["tray_device_uid"] = (str(tray_device.get("device_uid") or "").strip() or None) if tray_device else None
        for numeric_key in ("ram_gb", "approx_age", "performance_score"):
            value = record.get(numeric_key)
            if value is None or value == "":
                record[numeric_key] = None
                continue
            try:
                record[numeric_key] = float(value)
            except (TypeError, ValueError):
                record[numeric_key] = None
        assets.append(record)
    return assets

@router.get("/{company_id}/recurring-invoice-items", response_model=list[RecurringInvoiceItemResponse])
async def list_company_recurring_invoice_items(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    items = await recurring_items_repo.list_company_recurring_invoice_items(company_id)
    return items


@router.post(
    "/{company_id}/recurring-invoice-items",
    response_model=RecurringInvoiceItemResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_recurring_invoice_item(
    company_id: int,
    payload: RecurringInvoiceItemCreate,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    item = await recurring_items_repo.create_recurring_invoice_item(
        company_id=company_id,
        **payload.model_dump(),
    )
    return item


@router.patch(
    "/{company_id}/recurring-invoice-items/{item_id}",
    response_model=RecurringInvoiceItemResponse,
)
async def update_recurring_invoice_item(
    company_id: int,
    item_id: int,
    payload: RecurringInvoiceItemUpdate,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    item = await recurring_items_repo.get_recurring_invoice_item(item_id)
    if not item or item.get("company_id") != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring invoice item not found")
    update_data = payload.model_dump(exclude_unset=True)
    fields_set = payload.model_fields_set
    if "price_override" in fields_set and payload.price_override is None:
        update_data.pop("price_override", None)
        update_data["clear_price_override"] = True
    if "billing_interval" in fields_set and payload.billing_interval is None:
        update_data.pop("billing_interval", None)
        update_data["clear_billing_interval"] = True
    if "start_date" in fields_set and payload.start_date is None:
        update_data.pop("start_date", None)
        update_data["clear_start_date"] = True
    if "end_date" in fields_set and payload.end_date is None:
        update_data.pop("end_date", None)
        update_data["clear_end_date"] = True
    updated = await recurring_items_repo.update_recurring_invoice_item(
        item_id,
        **update_data,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring invoice item not found")
    return updated


@router.delete("/{company_id}/recurring-invoice-items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_recurring_invoice_item(
    company_id: int,
    item_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    item = await recurring_items_repo.get_recurring_invoice_item(item_id)
    if not item or item.get("company_id") != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring invoice item not found")
    await recurring_items_repo.delete_recurring_invoice_item(item_id)
    return None


@router.get(
    "/{company_id}/recurring-invoice-items/{item_id}/subscription-conversion",
    response_model=RecurringItemConversionPreview,
)
async def preview_recurring_item_subscription_conversion(
    company_id: int,
    item_id: int,
    next_charge_date: date | None = None,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Preview converting a recurring invoice item into a shop subscription."""
    try:
        plan = await recurring_item_conversion.preview_conversion(
            company_id, item_id, next_charge_date=next_charge_date
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except recurring_item_conversion.ConversionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return plan.as_dict()


@router.post(
    "/{company_id}/recurring-invoice-items/{item_id}/subscription-conversion",
    response_model=RecurringItemConversionResult,
    status_code=status.HTTP_201_CREATED,
)
async def convert_recurring_item_to_subscription(
    company_id: int,
    item_id: int,
    payload: RecurringItemConversionRequest,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Convert a recurring invoice item into a subscription for the matching shop product."""
    try:
        subscription, item = await recurring_item_conversion.convert_item(
            company_id,
            item_id,
            user_id=int(current_user["id"]),
            next_charge_date=payload.next_charge_date,
            quantity=payload.quantity,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except recurring_item_conversion.ConversionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await audit_service.record(
        action="company.recurring_item.convert_to_subscription",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="company_recurring_invoice_item",
        entity_id=item_id,
        before=None,
        after={"subscription_id": subscription.get("id"), "item": item},
        metadata={"company_id": company_id},
    )
    return {
        "subscription_id": str(subscription["id"]),
        "start_date": subscription["start_date"],
        "end_date": subscription["end_date"],
        "next_charge_date": item.get("start_date"),
    }


@router.post("/{company_id}/lookup-tactical-id")
async def lookup_tactical_rmm_client_id(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Lookup Tactical RMM client ID for a company by searching the API."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    
    company_name = company.get("name", "")
    if not company_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Company name is required")
    
    try:
        tactical_id = await company_id_lookup._lookup_tactical_client_id(company_name)
        if tactical_id:
            # Update the company with the found ID
            await company_repo.update_company(company_id, tacticalrmm_client_id=tactical_id)
            return {"status": "found", "id": tactical_id}
        else:
            return {"status": "not_found", "id": None}
    except company_id_lookup.tacticalrmm.TacticalRMMConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Tactical RMM not configured: {str(exc)}"
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error looking up Tactical RMM client ID: {str(exc)}"
        )


@router.post("/{company_id}/lookup-xero-id")
async def lookup_xero_contact_id(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Lookup Xero contact ID for a company by searching the API."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    
    company_name = company.get("name", "")
    if not company_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Company name is required")
    
    try:
        xero_id = await company_id_lookup._lookup_xero_contact_id(company_name)
        if xero_id:
            # Update the company with the found ID
            await company_repo.update_company(company_id, xero_id=xero_id)
            return {"status": "found", "id": xero_id}
        else:
            return {"status": "not_found", "id": None}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error looking up Xero contact ID: {str(exc)}"
        )


@router.get("/{company_id}/onedrive-export-sites")
async def list_onedrive_export_sites(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Lookup SharePoint sites and default drives for OneDrive export selection on demand."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    try:
        sites = await m365_service.list_sharepoint_export_sites(company_id)
    except m365_service.M365Error as exc:
        raise HTTPException(
            status_code=exc.http_status or status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error loading SharePoint sites: {str(exc)}",
        ) from exc

    return {"sites": sites}


@router.post("/{company_id}/onedrive-export-sites/offboarded-staff")
async def create_offboarded_staff_export_site(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Create the default Offboarded Staff SharePoint export site on demand."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    try:
        return await m365_service.create_offboarded_staff_export_site(company_id)
    except m365_service.M365Error as exc:
        raise HTTPException(
            status_code=exc.http_status or status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error creating Offboarded Staff site: {str(exc)}",
        ) from exc


@router.post("/{company_id}/lookup-hudu-id")
async def lookup_hudu_company_id(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Lookup Hudu company ID for a company by searching the API."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    company_name = company.get("name", "")
    if not company_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Company name is required")

    try:
        hudu_id = await company_id_lookup._lookup_hudu_company_id(company_name)
        if hudu_id:
            await company_repo.update_company(company_id, hudu_id=hudu_id)
            return {"status": "found", "id": hudu_id}
        else:
            return {"status": "not_found", "id": None}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error looking up Hudu company ID: {str(exc)}"
        )


@router.post("/{company_id}/lookup-huntress-id")
async def lookup_huntress_organization_id(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Lookup Huntress organisation ID for a company by searching the API."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    company_name = company.get("name", "")
    if not company_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Company name is required")

    try:
        huntress_id = await company_id_lookup._lookup_huntress_organization_id(company_name)
        if huntress_id:
            await company_repo.update_company(company_id, huntress_organization_id=huntress_id)
            return {"status": "found", "id": huntress_id}
        else:
            return {"status": "not_found", "id": None}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error looking up Huntress organisation ID: {str(exc)}"
        )


@router.post("/{company_id}/lookup-huntress-sat-id")
async def lookup_huntress_sat_account_id(
    company_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Lookup a Managed SAT account ID by the company's name."""
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    company_name = company.get("name", "")
    if not company_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Company name is required")
    sat_id = await company_id_lookup._lookup_huntress_sat_account_id(company_name)
    if sat_id:
        await company_repo.update_company(company_id, huntress_sat_account_id=sat_id)
        return {"status": "found", "id": sat_id}
    return {"status": "not_found", "id": None}
