"""HTTP routes for the MyPortal Tray App.

Routes are split into two groups:

* Device-facing endpoints (``/api/tray/enrol``, ``/api/tray/config``,
  ``/api/tray/heartbeat``) authenticated either with a one-shot install
  token (enrolment) or the long-lived per-device auth token.
* Admin / technician endpoints (``/api/tray/admin/...``) authenticated as
  a normal portal user.

The websocket handler ``/ws/tray/{device_uid}`` is registered in
``app/main.py`` because that module owns all websocket routing.
"""

from __future__ import annotations

import re

import asyncio
import hashlib
import html as _html
import json
import ipaddress
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app.api.dependencies.auth import (
    get_current_tray_device,
    get_current_user,
    get_tray_ui_device,
    get_optional_user,
    require_helpdesk_technician,
    require_super_admin,
)
from app.api.dependencies.api_keys import enforce_api_key_company_limit, require_api_key
from app.core.config import get_settings
from app.core.logging import log_error, log_info, log_warning
from app.security.client_ip import get_client_ip
from app.repositories import assets as assets_repo
from app.repositories import chat as chat_repo
from app.repositories import companies as companies_repo
from app.repositories import tray as tray_repo
from app.repositories import tickets as tickets_repo
from app.repositories import site_settings as site_settings_repo
from app.repositories import users as users_repo
from app.repositories import user_companies as user_company_repo
from app.repositories import staff as staff_repo
from app.schemas.tray import (
    TrayChatAppResponse,
    TrayChatStartRequest,
    TrayChatStartResponse,
    TrayChatTokenResponse,
    TrayDeviceKeyRequest,
    TrayDeviceKeyResponse,
    TrayUITokenResponse,
    TrayConfigResponse,
    TrayEnrolRequest,
    TrayEnrolResponse,
    TrayHeartbeatRequest,
    TrayOverseerReport,
    TrayOverseerStatus,
    TrayOutlookSignaturesRequest,
    TrayOutlookSignaturesResponse,
    NetworkScanRequest,
    PortCheckResultRequest,
    TrayInstallTokenCreate,
    TrayInstallTokenResponse,
    TrayMenuConfigCreate,
    TrayMenuConfigUpdate,
    TrayMenuNode,
    TrayMenuTargetingPreview,
    TrayTicketQuestionCreate,
    TrayTicketQuestionsResponse,
    TrayTicketTokenResponse,
    TrayTicketQuestionUpdate,
    TrayTicketSubmitRequest,
    TrayTicketSubmitResponse,
    TrayRMMScriptRunRequest,
    TrayRMMScriptRunResponse,
    TrayTRMMScriptRunRequest,
    TrayTRMMScriptRunResponse,
    TrayTRMMSyncRequest,
    TrayTRMMSyncResponse,
    TrayTroubleshootRequest,
    TrayTroubleshootResponse,
)
from app.services import ai_consent
from app.services import audit as audit_service
from app.services import chat_media
from app.services import chat_ticket_sync
from app.services import tray_overseer
from app.services import chat_ntfy_notifications
from app.services import m365_signature_deployment as signature_deploy_service
from app.services import matrix as matrix_service
from app.services import matrix_ai_waiting_assistant
from app.services import rmm_agent_deploy
from app.services import tray_device_key
from app.services import rmm_scripts
from app.services import tacticalrmm as tacticalrmm_service
from app.services import tray_installer
from app.services import tickets as tickets_service
from app.services import syncro as syncro_service
from app.services import tray as tray_service
from app.services import tray_ticket_questions as tq_service
from app.services import asset_importer
from app.services.sanitization import sanitize_rich_text
from app.security.csp_nonce import get_nonce
from app.security.encryption import decrypt_secret, encrypt_secret
from app.repositories import tray_ticket_questions as tq_repo
from app.repositories import network_devices as network_devices_repo
from app.services import port_checks as port_checks_service

router = APIRouter(prefix="/api/tray", tags=["Tray App"])

_settings = get_settings()


def _serialise_popup_chat_value(obj: Any) -> Any:
    """Convert popup chat payload values into JSON-compatible objects."""

    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        if obj == obj.to_integral():
            return int(obj)
        return float(obj)
    if isinstance(obj, dict):
        return {key: _serialise_popup_chat_value(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_serialise_popup_chat_value(item) for item in obj]
    return obj


def _compose_ticket_description(
    *,
    payload: TrayTicketSubmitRequest,
    normalised_email: str,
    include_contact_block: bool,
    questions: list[Any] | None,
    submitted_answers: list[dict[str, Any]],
) -> str | None:
    """Build the shared tray ticket description for MyPortal and Syncro."""

    description_parts: list[str] = []
    if include_contact_block:
        safe_name = _html.escape(payload.name)
        safe_email = _html.escape(normalised_email)
        contact_line = f"**Name:** {safe_name}"
        if payload.phone:
            safe_phone = _html.escape(payload.phone)
            contact_line += f"  |  **Phone:** {safe_phone}"
        contact_line += f"  |  **Email:** {safe_email}"
        description_parts.append(contact_line)
        description_parts.append("")

    if payload.description:
        description_parts.append(payload.description)

    if questions and submitted_answers:
        additional = tq_service.build_additional_details(questions, submitted_answers)
        if additional:
            if description_parts:
                description_parts.append("")
            description_parts.append(additional)

    return "\n".join(description_parts) if description_parts else None


async def _resolve_tray_device(
    payload: TrayTicketSubmitRequest, request: Request
) -> dict[str, Any]:
    device = None
    auth_header = request.headers.get("Authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    # The bearer auth token is the only accepted device identity: a
    # client-supplied ``device_uid`` is not a secret and must not be enough
    # to file tickets into the device's company.
    if not token:
        raise HTTPException(
            status_code=401, detail="Tray device authentication required"
        )
    device = await tray_repo.get_device_by_auth_hash(tray_service.hash_token(token))
    if not device:
        raise HTTPException(
            status_code=401, detail="Tray device authentication failed"
        )
    if device.get("status") == "revoked":
        raise HTTPException(status_code=404, detail="Device not found")
    return device


async def _user_belongs_to_company(
    user: dict[str, Any] | None, company_id: int | None
) -> bool:
    """Return whether ``user`` is a member of the tray device's company."""

    if not user or company_id is None:
        return False
    if user.get("company_id") is not None and int(user["company_id"]) == int(company_id):
        return True
    try:
        membership = await user_company_repo.get_user_company(int(user["id"]), int(company_id))
    except (KeyError, TypeError, ValueError):
        return False
    return membership is not None


async def _validate_tray_answers(
    company_id: int | None, payload: TrayTicketSubmitRequest
) -> tuple[list[Any], list[dict[str, Any]]]:
    submitted_answers = [
        {"question_id": a.question_id, "value": a.value}
        for a in (payload.answers or [])
    ]
    questions = await tq_service.get_questions_for_company(company_id)
    if questions:
        errors = tq_service.validate_answers(questions, submitted_answers)
        if errors:
            raise HTTPException(status_code=422, detail="; ".join(errors))
    return questions, submitted_answers


# ---------------------------------------------------------------------------
# Device-facing endpoints
# ---------------------------------------------------------------------------


_UNCLAIMED_ENROLMENT_WINDOW = timedelta(days=7)


def _is_unclaimed_enrolment(device: dict[str, Any]) -> bool:
    """Return whether ``device`` was enrolled recently and never checked in.

    Such a row belongs to a tray whose enrolment response was lost, so the
    install token may re-issue its auth token. Any device that has ever
    reported in has proven possession of its token and is not re-keyable.
    """

    for key in ("last_seen_utc", "ws_last_seen_utc", "overseer_last_seen_utc"):
        if device.get(key):
            return False
    created_at = device.get("created_at")
    if isinstance(created_at, str):
        try:
            created_at = datetime.fromisoformat(created_at)
        except ValueError:
            return False
    if not isinstance(created_at, datetime):
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created_at <= _UNCLAIMED_ENROLMENT_WINDOW


@router.post(
    "/enrol",
    response_model=TrayEnrolResponse,
    summary="Enrol a tray device using an install token",
)
async def enrol_device(
    payload: TrayEnrolRequest, request: Request
) -> TrayEnrolResponse:
    """Validate an install token, create or update a ``tray_devices`` row,
    and return the long-lived auth token the client must use thereafter."""

    install_token = (payload.install_token or "").strip()
    if not install_token:
        raise HTTPException(status_code=400, detail="install_token is required")

    token_record = await tray_repo.get_install_token_by_hash(
        tray_service.hash_token(install_token)
    )
    if not token_record:
        raise HTTPException(status_code=401, detail="Invalid install token")
    if token_record.get("revoked_at"):
        raise HTTPException(status_code=401, detail="Install token has been revoked")
    expires_at = token_record.get("expires_at")
    if isinstance(expires_at, datetime):
        if expires_at.replace(tzinfo=expires_at.tzinfo or timezone.utc) < datetime.now(
            timezone.utc
        ):
            raise HTTPException(status_code=401, detail="Install token has expired")

    public_key = None
    if payload.public_key:
        try:
            public_key = tray_device_key.normalise_public_key(payload.public_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    company_id = token_record.get("company_id")
    device_uid = tray_service.normalise_device_uid(payload.device_uid)
    auth_token = tray_service.generate_auth_token()
    auth_hash = tray_service.hash_token(auth_token)
    auth_prefix = tray_service.token_prefix(auth_token)

    existing = await tray_repo.get_device_by_uid(device_uid)
    if existing:
        # An install token only authorises (re-)enrolment within its own
        # company, and must never resurrect a device an admin has revoked.
        if existing.get("status") == "revoked":
            log_warning(
                "Tray re-enrolment refused for revoked device",
                device_uid=device_uid,
                install_token_id=token_record.get("id"),
            )
            raise HTTPException(status_code=403, detail="Device has been revoked")
        existing_company = existing.get("company_id")
        if (int(existing_company) if existing_company is not None else None) != (
            int(company_id) if company_id is not None else None
        ):
            log_warning(
                "Tray re-enrolment refused for device owned by another company",
                device_uid=device_uid,
                install_token_id=token_record.get("id"),
            )
            raise HTTPException(
                status_code=409, detail="Device is already enrolled to another company"
            )
        # An install token is shared by every machine in the company, so it
        # must not re-key a device that is already in use. The only
        # legitimate re-enrolment is a tray retrying after a timed-out
        # request, before it has ever used the token it was issued.
        if not _is_unclaimed_enrolment(existing):
            log_warning(
                "Tray re-enrolment refused for device already in use",
                device_uid=device_uid,
                device_id=existing.get("id"),
                install_token_id=token_record.get("id"),
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "Device is already enrolled. Revoke and delete it in "
                    "MyPortal before enrolling it again."
                ),
            )
        await tray_repo.update_device_auth(
            int(existing["id"]),
            auth_token_hash=auth_hash,
            auth_token_prefix=auth_prefix,
        )
        device = await tray_repo.get_device_by_uid(device_uid) or existing
    else:
        device = await tray_repo.create_device(
            company_id=company_id,
            asset_id=None,
            device_uid=device_uid,
            enrolment_token_id=int(token_record["id"]),
            auth_token_hash=auth_hash,
            auth_token_prefix=auth_prefix,
            os=payload.os,
            os_version=payload.os_version,
            hostname=payload.hostname,
            serial_number=payload.serial_number,
            agent_version=payload.agent_version,
            console_user=payload.console_user,
            status="active",
        )
    # A new device, or one that never used its first token, takes the key it
    # enrols with (or none, from an older release).
    if public_key or device.get("public_key"):
        await tray_repo.set_device_public_key(int(device["id"]), public_key)
        device["public_key"] = public_key

    # Do this only after ownership/revocation checks and device persistence.
    # Facts supplied on re-enrolment can fill gaps in older device records.
    for key in ("hostname", "serial_number", "os", "os_version", "console_user"):
        if not device.get(key) and getattr(payload, key):
            device[key] = getattr(payload, key)
    asset_id = await tray_service.provision_device_for_checkin(device)
    await tray_repo.mark_install_token_used(int(token_record["id"]))
    if payload.agent_version:
        device["agent_version"] = payload.agent_version
    try:
        await rmm_agent_deploy.upgrade_new_device(device)
    except Exception as exc:  # noqa: BLE001 - never block enrolment
        log_warning("Automatic tray upgrade check failed", device_uid=device_uid, error=str(exc))
    log_info(
        "Tray device enrolled",
        device_uid=device_uid,
        company_id=company_id,
        asset_id=asset_id,
    )

    return TrayEnrolResponse(
        device_uid=device_uid,
        auth_token=auth_token,
        company_id=device.get("company_id"),
        asset_id=device.get("asset_id"),
    )


@router.post(
    "/trmm-sync",
    response_model=TrayTRMMSyncResponse,
    summary="Immediately link a Tactical RMM agent to an enrolled tray device",
)
async def sync_trmm_agent(
    payload: TrayTRMMSyncRequest,
    request: Request,
    api_key: dict = Depends(require_api_key),
) -> TrayTRMMSyncResponse:
    """Synchronise one agent without waiting for the scheduled TRMM import.

    This endpoint is intended for an agent-side Tactical RMM script.  The
    MyPortal API key may be restricted to this exact route and POST method.
    """

    tray_agent_id = payload.tray_agent_id.strip()
    agent_id = payload.agent_id.strip()
    device = await tray_repo.get_device_by_uid(tray_agent_id)
    if not device or device.get("status") == "revoked":
        raise HTTPException(status_code=404, detail="Tray device not found")
    company_id = device.get("company_id")
    if company_id is None:
        raise HTTPException(
            status_code=409, detail="Tray device is not assigned to a company"
        )
    enforce_api_key_company_limit(api_key, int(company_id))

    try:
        asset_id = await asset_importer.sync_tactical_agent(
            int(company_id),
            agent_id=agent_id,
            tray_device_uid=tray_agent_id,
            create_asset_if_missing=payload.create_asset_if_missing,
        )
    except tacticalrmm_service.TacticalRMMConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except tacticalrmm_service.TacticalRMMAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    log_info(
        "Tactical RMM agent pushed tray link",
        api_key_id=api_key.get("id"),
        company_id=company_id,
        device_id=device.get("id"),
        asset_id=asset_id,
        trmm_agent_id=agent_id,
    )
    await audit_service.record(
        action="tray.trmm.link",
        request=request,
        entity_type="tray_device",
        entity_id=int(device["id"]),
        metadata={"company_id": int(company_id), "asset_id": asset_id, "agent_id": agent_id},
    )
    return TrayTRMMSyncResponse(
        status="linked",
        device_id=int(device["id"]),
        asset_id=asset_id,
        agent_id=agent_id,
    )


@router.get(
    "/config",
    response_model=TrayConfigResponse,
    summary="Fetch the resolved tray menu configuration for this device",
)
async def get_device_config(
    device: dict = Depends(get_current_tray_device),
) -> TrayConfigResponse:
    config = await tray_service.resolve_config_for_device(device)
    chat_enabled = False
    if device.get("company_id"):
        company = await companies_repo.get_company_by_id(int(device["company_id"]))
        chat_enabled = bool(
            company
            and company.get("tray_chat_enabled", True)
            and _settings.matrix_enabled
        )
    return TrayConfigResponse(
        version=int(config.get("version") or 1),
        menu=config.get("menu") or [],
        display_text=config.get("display_text"),
        branding_icon_url=config.get("branding_icon_url"),
        branding_display_name=config.get("branding_display_name"),
        env_allowlist=config.get("env_allowlist") or [],
        chat_enabled=chat_enabled,
        chat_client_mode=config.get("chat_client_mode") or None,
        network_scanner_enabled=bool(device.get("network_scanner_enabled")),
        network_scan_interval_minutes=max(
            5, int(device.get("network_scan_interval_minutes") or 360)
        ),
        network_scan_wan_cidrs=[
            item
            for item in str(device.get("network_scan_wan_cidrs") or "").splitlines()
            if item
        ],
        network_scan_local_cidrs=[
            item
            for item in str(device.get("network_scan_local_cidrs") or "").splitlines()
            if item
        ],
    )


@router.post(
    "/outlook-signatures",
    response_model=TrayOutlookSignaturesResponse,
    summary="Render the signatures available to this device's Classic Outlook accounts",
)
async def get_outlook_signatures(
    payload: TrayOutlookSignaturesRequest,
    device: dict = Depends(get_tray_ui_device),
) -> TrayOutlookSignaturesResponse:
    """Return rendered signatures for Outlook accounts found on the device.

    Signatures are only returned when the device's company has opted in, and
    only for addresses on that company's email domains that match an active
    staff record, so a device cannot read signatures for another company.
    """
    company_id = device.get("company_id")
    company = (
        await companies_repo.get_company_by_id(int(company_id)) if company_id else None
    )
    if not company or not company.get("classic_outlook_signatures_enabled"):
        return TrayOutlookSignaturesResponse(enabled=False)
    result = await signature_deploy_service.render_classic_outlook_signatures(
        int(company_id), payload.addresses
    )
    return TrayOutlookSignaturesResponse(enabled=True, **result)


@router.post("/network-scan", summary="Upload network discovery results")
async def upload_network_scan(
    payload: NetworkScanRequest, device: dict = Depends(get_current_tray_device)
) -> dict[str, int]:
    if not device.get("network_scanner_enabled") or not device.get("company_id"):
        raise HTTPException(
            status_code=403, detail="Network scanning is not enabled for this device"
        )
    configured_wan = [
        ipaddress.ip_network(item)
        for item in str(device.get("network_scan_wan_cidrs") or "").splitlines()
        if item
    ]
    if configured_wan and not any(
        payload.wan_ip in network for network in configured_wan
    ):
        raise HTTPException(
            status_code=403, detail="WAN IP is outside this scanner's allowed ranges"
        )
    configured_local = [
        ipaddress.ip_network(item)
        for item in str(device.get("network_scan_local_cidrs") or "").splitlines()
        if item
    ]
    hosts = []
    for item in payload.hosts:
        host = item.model_dump()
        mac = str(host.get("mac_address") or "").upper().replace("-", ":").strip()
        host["mac_address"] = mac or None
        hosts.append(host)
    subnets: list[str] = []
    for raw_subnet in payload.subnets:
        try:
            parsed_subnet = ipaddress.ip_network(raw_subnet, strict=False)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Invalid subnet: {raw_subnet}")
        if configured_local and not any(
            parsed_subnet.subnet_of(network) for network in configured_local
        ):
            raise HTTPException(
                status_code=403,
                detail=f"Subnet is outside this scanner's allowed ranges: {raw_subnet}",
            )
        subnet = str(parsed_subnet)
        if subnet not in subnets:
            subnets.append(subnet)
    # Older agents do not report scan targets. A /24 baseline preserves the
    # no-alert-on-first-scan guarantee until those agents upgrade.
    if not subnets:
        for host in hosts:
            try:
                subnet = str(
                    ipaddress.ip_network(f"{host['ip_address']}/24", strict=False)
                )
            except ValueError:
                continue
            if subnet not in subnets:
                subnets.append(subnet)
    baseline_subnets = await network_devices_repo.register_scanned_subnets(
        int(device["company_id"]), int(device["id"]), subnets
    )
    new_devices = await network_devices_repo.upsert_scan(
        int(device["company_id"]), int(device["id"]), str(payload.wan_ip), hosts
    )
    company = await companies_repo.get_company_by_id(int(device["company_id"]))
    if company and company.get("network_device_ticket_alerts_enabled"):
        baseline_networks = [ipaddress.ip_network(item) for item in baseline_subnets]
        for discovered in new_devices:
            try:
                address = ipaddress.ip_address(discovered["ip_address"])
            except ValueError:
                continue
            if discovered.get("matched_asset_id") or any(
                address in network for network in baseline_networks
            ):
                continue
            label = discovered.get("hostname") or discovered["ip_address"]
            description = (
                "A previously unseen device was discovered during a network scan.\n\n"
                f"Device: {label}\n"
                f"IP address: {discovered['ip_address']}\n"
                f"MAC address: {discovered.get('mac_address') or 'Not reported'}\n"
                f"MAC vendor: {discovered.get('vendor') or 'Not reported'}\n\n"
                "Investigate this device and determine whether a management agent "
                "needs to be installed."
            )
            try:
                await tickets_service.create_ticket(
                    subject=f"New network device discovered: {label}",
                    description=description,
                    requester_id=None,
                    company_id=int(device["company_id"]),
                    assigned_user_id=None,
                    priority="normal",
                    status=None,
                    category=None,
                    module_slug="network-discovery",
                    external_reference=f"network-device:{discovered['id']}",
                    trigger_automations=True,
                )
            except Exception as exc:  # pragma: no cover - scan ingestion must continue
                log_error(
                    "Failed to create network discovery ticket",
                    device_id=discovered["id"],
                    error=str(exc),
                )
    return {"accepted": len(hosts)}


@router.post(
    "/network-scan/port-checks/{check_id}",
    summary="Report a discovered device port check",
)
async def report_port_check(
    check_id: int,
    payload: PortCheckResultRequest,
    device: dict = Depends(get_current_tray_device),
) -> dict[str, str]:
    """Store which requested ports answered on the scanner's target device."""
    check = await network_devices_repo.get_port_check_for_scanner(
        check_id, int(device["id"])
    )
    if not check or int(check.get("command_id") or 0) != payload.command_id:
        raise HTTPException(status_code=404, detail="Port check not found")
    requested = set(port_checks_service.parse_port_spec(str(check.get("ports") or "")))
    open_ports = sorted(set(payload.open_ports))
    if any(port not in requested for port in open_ports):
        raise HTTPException(status_code=422, detail="Reported a port that was not requested")
    error = (payload.error or "").strip() or None
    await network_devices_repo.complete_port_check(
        check_id,
        open_ports=",".join(str(port) for port in open_ports),
        checked_count=payload.checked_count,
        error=error,
    )
    await tray_repo.mark_command_completed(payload.command_id, error=error)
    return {"status": "ok"}


@router.get("/wan-ip", summary="Determine this scanner's WAN IP address")
async def get_scanner_wan_ip(
    request: Request, _device: dict = Depends(get_current_tray_device)
) -> dict[str, str]:
    """Tell the agent how to determine its public address.

    The agent, rather than the portal, calls the configured source so the
    result describes the network being scanned.  Without a configured source,
    retain the legacy portal-observed address behaviour.
    """
    if _settings.wan_ip_source_url:
        return {
            "source_url": str(_settings.wan_ip_source_url),
            "source_field": _settings.wan_ip_source_field.strip(),
        }
    wan_ip = get_client_ip(request, default=None)
    if not wan_ip:
        raise HTTPException(status_code=503, detail="Unable to determine WAN IP")
    return {"wan_ip": wan_ip}


def _find_trmm_script_node(
    nodes: list[dict[str, Any]], script_id: int
) -> dict[str, Any] | None:
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_type = str(node.get("type") or "").strip().lower()
        try:
            node_script_id = int(node.get("script_id") or 0)
        except (TypeError, ValueError):
            node_script_id = 0
        if node_type == "trmm_script" and node_script_id == int(script_id):
            return node
        children = node.get("children")
        if isinstance(children, list):
            found = _find_trmm_script_node(children, script_id)
            if found:
                return found
    return None


def _find_rmm_script_node(
    nodes: list[dict[str, Any]], script_id: int, node_id: str | None
) -> dict[str, Any] | None:
    """The ``rmm_script`` menu item for ``script_id``; with ``node_id``, that item.

    Items saved before ``node_id`` existed have none, so a request without one
    takes the first item for the script.
    """
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_type = str(node.get("type") or "").strip().lower()
        try:
            node_script_id = int(node.get("script_id") or 0)
        except (TypeError, ValueError):
            node_script_id = 0
        if (
            node_type == "rmm_script"
            and node_script_id == int(script_id)
            and (not node_id or str(node.get("node_id") or "") == node_id)
        ):
            return node
        children = node.get("children")
        if isinstance(children, list):
            found = _find_rmm_script_node(children, script_id, node_id)
            if found:
                return found
    return None


@router.post(
    "/rmm-script",
    response_model=TrayRMMScriptRunResponse,
    summary="Run a configured MyPortal RMM script on this tray device's computer",
)
async def run_rmm_script(
    payload: TrayRMMScriptRunRequest,
    device: dict = Depends(get_tray_ui_device),
) -> TrayRMMScriptRunResponse:
    """Queue a menu-approved MyPortal RMM script on this computer's RMM agent.

    Like ``/trmm-script``, the script must be an item in this device's resolved
    tray menu, so a tray client cannot run anything an administrator did not
    put there. The values the script runs with come from that menu item on the
    server, never from the request. The run appears in RMM run history.
    """

    config = await tray_service.resolve_config_for_device(device)
    node = _find_rmm_script_node(
        config.get("menu") or [], int(payload.script_id), payload.node_id
    )
    if not node:
        raise HTTPException(
            status_code=403, detail="This script is not enabled for this computer"
        )
    try:
        result = await rmm_scripts.queue_tray_run(device=device, node=node)
    except rmm_scripts.RunRequestError as exc:
        log_warning(
            "Tray RMM script request refused",
            device_id=device.get("id"),
            asset_id=device.get("asset_id"),
            script_id=payload.script_id,
            reason=sorted(exc.errors),
        )
        raise HTTPException(
            status_code=409, detail=" ".join(exc.errors.values())
        ) from exc
    log_info(
        "Tray queued an RMM script",
        device_id=device.get("id"),
        asset_id=device.get("asset_id"),
        script_id=payload.script_id,
        run_id=result["run_id"],
        console_user=device.get("console_user"),
    )
    script_name = str(node.get("label") or result["script"]["name"] or "")
    return TrayRMMScriptRunResponse(
        status="queued",
        run_id=int(result["run_id"]),
        script_id=int(payload.script_id),
        script_name=script_name or None,
        message=f"{script_name or 'The script'} will run on this computer shortly.",
    )


@router.post(
    "/trmm-script",
    response_model=TrayTRMMScriptRunResponse,
    summary="Run a configured Tactical RMM script for this tray device",
)
async def run_trmm_script(
    payload: TrayTRMMScriptRunRequest,
    device: dict = Depends(get_tray_ui_device),
) -> TrayTRMMScriptRunResponse:
    """Run a menu-approved Tactical RMM script against the linked asset.

    The script ID must exist in this device's resolved tray menu. This prevents
    a compromised tray client from asking MyPortal to execute arbitrary scripts
    that an administrator did not expose in the menu designer.
    """

    log_info(
        "Tray Tactical RMM script request received",
        device_id=device.get("id"),
        asset_id=device.get("asset_id"),
        script_id=payload.script_id,
    )

    config = await tray_service.resolve_config_for_device(device)
    script_node = _find_trmm_script_node(
        config.get("menu") or [], int(payload.script_id)
    )
    if not script_node:
        raise HTTPException(
            status_code=403, detail="TRMM script is not enabled for this tray device"
        )

    asset_id = device.get("asset_id")
    if not asset_id:
        raise HTTPException(
            status_code=409, detail="Tray device is not linked to an asset"
        )
    asset = await assets_repo.get_asset_by_id(int(asset_id))
    if not asset:
        raise HTTPException(status_code=409, detail="Linked asset was not found")
    trmm_agent_id = str(asset.get("tactical_asset_id") or "").strip()
    if not trmm_agent_id:
        raise HTTPException(
            status_code=409, detail="Linked asset does not have a Tactical RMM agent ID"
        )

    try:
        result = await tacticalrmm_service.run_script_on_agent(
            trmm_agent_id, int(payload.script_id)
        )
    except tacticalrmm_service.TacticalRMMConfigurationError as exc:
        log_error(
            "Tray Tactical RMM script request rejected by integration configuration",
            device_id=device.get("id"),
            asset_id=asset_id,
            trmm_agent_id=trmm_agent_id,
            script_id=payload.script_id,
            error=str(exc),
        )
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except tacticalrmm_service.TacticalRMMAPIError as exc:
        log_error(
            "Tray Tactical RMM script request failed",
            device_id=device.get("id"),
            asset_id=asset_id,
            trmm_agent_id=trmm_agent_id,
            script_id=payload.script_id,
            error=str(exc),
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    response = result.get("response") if isinstance(result, dict) else None
    event_id = None
    if isinstance(response, dict) and response.get("event_id") is not None:
        try:
            event_id = int(response["event_id"])
        except (TypeError, ValueError):
            event_id = None
    log_info(
        "Tray requested Tactical RMM script",
        device_id=device.get("id"),
        asset_id=asset_id,
        trmm_agent_id=trmm_agent_id,
        script_id=payload.script_id,
        event_id=event_id,
    )
    return TrayTRMMScriptRunResponse(
        status="queued",
        script_id=int(payload.script_id),
        script_name=str(
            script_node.get("script_name") or script_node.get("label") or ""
        )
        or None,
        event_id=event_id,
        message="The requested automation has been scheduled and will run in the background shortly.",
    )


@router.post(
    "/heartbeat",
    summary="Lightweight liveness ping; updates last_seen / console user / IP",
    description=(
        "Records the device's liveness, signed-in user and agent version. When the agent "
        "sends `wan_ipv4` / `wan_ipv6` (its network's public addresses from the "
        "WAN_IP_SOURCE_URL whoami source or icanhazip.com) they are stored on the linked "
        "asset, with `wan_city` / `wan_country` / `wan_region_code` from whoami's "
        "Cf-Ipcity, Cf-Ipcountry and Cf-Region-Code headers when present; otherwise "
        "the public address the portal observed is recorded."
    ),
)
async def heartbeat(
    payload: TrayHeartbeatRequest,
    request: Request,
    device: dict = Depends(get_current_tray_device),
) -> JSONResponse:
    client_ip = payload.last_ip or (request.client.host if request.client else None)
    await tray_repo.update_device_heartbeat(
        int(device["id"]),
        console_user=payload.console_user,
        last_ip=client_ip,
        agent_version=payload.agent_version,
        console_user_active=payload.console_user_active,
    )
    asset_id = device.get("asset_id")
    if not asset_id or not device.get("setup_ticket_processed", 1):
        asset_id = await tray_service.provision_device_for_checkin(device) or asset_id
    if asset_id:
        try:
            await _record_wan_addresses(int(asset_id), payload, request)
        except Exception as exc:  # WAN details must never fail the liveness ping.
            log_warning(
                "Could not record tray WAN addresses",
                device_id=device.get("id"),
                error=f"{type(exc).__name__}: {exc}",
            )
    return JSONResponse({"status": "ok"})


def _reported_wan_address(value: str | None, version: int) -> str | None:
    """Return a usable agent-reported address of the given IP version."""
    try:
        address = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return None
    if (
        address.version != version
        or address.is_loopback
        or address.is_unspecified
        or address.is_link_local
        or address.is_multicast
    ):
        return None
    return str(address)


def _wan_geo_value(value: str | None, limit: int) -> str | None:
    """Keep a short, printable whoami location value; blank becomes ``None``."""
    text = "".join(ch for ch in str(value or "") if ch.isprintable()).strip()
    return text[:limit] or None


async def _record_wan_addresses(
    asset_id: int, payload: TrayHeartbeatRequest, request: Request
) -> None:
    """Store the agent's WAN IPv4/IPv6, or the public address the portal saw."""
    wan_ipv4 = _reported_wan_address(payload.wan_ipv4, 4)
    wan_ipv6 = _reported_wan_address(payload.wan_ipv6, 6)
    if wan_ipv4 or wan_ipv6:
        await assets_repo.update_asset_wan_ips(
            asset_id,
            wan_ipv4=wan_ipv4,
            wan_ipv6=wan_ipv6,
            wan_city=_wan_geo_value(payload.wan_city, 128),
            wan_country=_wan_geo_value(payload.wan_country, 8),
            wan_region_code=_wan_geo_value(payload.wan_region_code, 16),
        )
        return
    # Older agents (or a lookup that failed both ways) report nothing; use the
    # connecting address when it is genuinely public, never a proxy or LAN IP.
    observed = get_client_ip(request, default=None)
    try:
        address = ipaddress.ip_address(str(observed or ""))
    except ValueError:
        return
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if not address.is_global:
        return
    await assets_repo.update_asset_wan_ips(
        asset_id,
        wan_ipv4=str(address) if address.version == 4 else None,
        wan_ipv6=str(address) if address.version == 6 else None,
        replace_both=False,
    )


@router.post(
    "/overseer/report",
    response_model=TrayOverseerStatus,
    summary="Overseer report: local agent state and recoveries; returns agent connectivity",
    description=(
        "Called every few minutes by the device's overseer service with the tray device token. "
        "Records the overseer's version, audits each start or restart it performed, and returns "
        "how many seconds ago MyPortal last heard from the tray's WebSocket and the device's RMM "
        "agent so the overseer can restart an agent that has lost its connection."
    ),
)
async def overseer_report(
    payload: TrayOverseerReport,
    device: dict = Depends(get_current_tray_device),
) -> TrayOverseerStatus:
    status_payload = await tray_overseer.record_report(device, payload.model_dump())
    return TrayOverseerStatus(**status_payload)


@router.get(
    "/ticket-questions",
    response_model=TrayTicketQuestionsResponse,
    summary="Fetch dynamic intake questions for the Submit Ticket dialog",
)
async def get_ticket_questions(
    device: dict = Depends(get_current_tray_device),
) -> TrayTicketQuestionsResponse:
    """Return the ordered list of dynamic intake questions for this device.

    Global questions are returned first, followed by company-scoped questions.
    Each question includes its conditional visibility rules so the client can
    show or hide follow-up questions based on earlier answers.
    """
    company_id: int | None = device.get("company_id")
    questions = await tq_service.get_questions_for_company(company_id)
    return TrayTicketQuestionsResponse(questions=questions)


@router.post(
    "/submit-ticket",
    response_model=TrayTicketSubmitResponse,
    summary="Submit a support ticket from a tray device",
)
async def tray_submit_ticket(
    payload: TrayTicketSubmitRequest,
    request: Request,
) -> TrayTicketSubmitResponse:
    """Create a support ticket submitted via the tray icon.

    The bearer auth token is required and identifies the device, which links
    the ticket to the corresponding asset and company.  A body ``device_uid``
    is ignored for authentication. Name, email, and phone are provided by the
    user in the tray dialog. The requester is matched (within the device's
    company only) by email first, then by phone number when no email match
    exists.

    Dynamic question answers are validated server-side against the current
    question definitions.  Required visible questions must have a non-empty
    value; select questions must use a declared option.
    """
    device = await _resolve_tray_device(payload, request)
    return await _create_tray_ticket(payload, device)


async def _create_tray_ticket(
    payload: TrayTicketSubmitRequest,
    device: dict[str, Any],
    *,
    external_reference: str | None = None,
) -> TrayTicketSubmitResponse:
    """Create a MyPortal ticket for an already-authenticated tray device."""

    company_id: int | None = device.get("company_id")
    asset_id: int | None = device.get("asset_id")

    # Normalise email once; reused for both lookup and ticket creation.
    normalised_email = payload.email.strip().lower()

    # Resolve an existing portal user so the ticket appears under their account
    # and they receive notifications normally. Email takes precedence over a
    # phone match, including when the phone belongs to another user.
    requester_id: int | None = None
    requester_staff_id: int | None = None
    # Only match portal users that belong to the device's company so a tray
    # submission cannot attach a ticket to another tenant's user account.
    existing_user = await users_repo.get_user_by_email(normalised_email)
    if not await _user_belongs_to_company(existing_user, company_id):
        existing_user = None
    if existing_user is None and company_id is not None:
        staff_member = await staff_repo.get_staff_by_company_and_email(
            int(company_id), normalised_email
        )
        if staff_member and staff_member.get("enabled"):
            requester_staff_id = int(staff_member["id"])
    if existing_user is None and requester_staff_id is None and payload.phone:
        existing_user = await users_repo.get_user_by_phone(payload.phone)
        if not await _user_belongs_to_company(existing_user, company_id):
            existing_user = None
    if existing_user:
        requester_id = int(existing_user["id"])

    # ---------------------------------------------------------------------------
    # Validate dynamic answers (if any questions are configured)
    # ---------------------------------------------------------------------------
    submitted_answers = [
        {"question_id": a.question_id, "value": a.value}
        for a in (payload.answers or [])
    ]
    questions = await tq_service.get_questions_for_company(company_id)
    if questions:
        errors = tq_service.validate_answers(questions, submitted_answers)
        if errors:
            raise HTTPException(status_code=422, detail="; ".join(errors))

    # ---------------------------------------------------------------------------
    # Build description
    # ---------------------------------------------------------------------------
    # Contact block: include when no portal account is matched.
    # Values are HTML-escaped before embedding to prevent markdown injection.
    description_parts: list[str] = []
    if requester_id is None and requester_staff_id is None:
        safe_name = _html.escape(payload.name)
        safe_email = _html.escape(normalised_email)
        contact_line = f"**Name:** {safe_name}"
        if payload.phone:
            safe_phone = _html.escape(payload.phone)
            contact_line += f"  |  **Phone:** {safe_phone}"
        contact_line += f"  |  **Email:** {safe_email}"
        description_parts.append(contact_line)
        description_parts.append("")  # blank line before user content

    if payload.description:
        description_parts.append(payload.description)

    # Append additional details block from dynamic answers.
    if questions and submitted_answers:
        additional = tq_service.build_additional_details(questions, submitted_answers)
        if additional:
            if description_parts:
                description_parts.append("")
            description_parts.append(additional)

    full_description = "\n".join(description_parts) if description_parts else None

    sanitized = sanitize_rich_text(full_description) if full_description else None
    description_html = sanitized.html if sanitized else None

    status_value = await tickets_service.resolve_status_or_default(None)
    ticket = await tickets_service.create_ticket(
        subject=payload.subject.strip(),
        description=description_html,
        requester_id=requester_id,
        requester_staff_id=requester_staff_id,
        company_id=company_id,
        assigned_user_id=None,
        priority="normal",
        status=status_value,
        category=None,
        module_slug=None,
        external_reference=external_reference,
        trigger_automations=True,
        initial_reply_author_id=requester_id,
        requester_email=(
            normalised_email
            if requester_id is None and requester_staff_id is None
            else None
        ),
    )

    # Link to the device's asset when one is known.
    if asset_id:
        try:
            await tickets_repo.replace_ticket_assets(int(ticket["id"]), [int(asset_id)])
        except Exception as exc:  # pragma: no cover - defensive
            log_info(
                "tray_submit_ticket: could not link asset",
                ticket_id=ticket.get("id"),
                asset_id=asset_id,
                error=str(exc),
            )

    # Persist answer snapshots for audit.
    if questions and submitted_answers:
        try:
            snapshots = tq_service.build_answer_snapshots(questions, submitted_answers)
            if snapshots:
                await tq_repo.create_answers(int(ticket["id"]), snapshots)
        except Exception as exc:  # pragma: no cover - defensive
            log_info(
                "tray_submit_ticket: could not persist answer snapshots",
                ticket_id=ticket.get("id"),
                error=str(exc),
            )

    log_info(
        "Tray ticket submitted",
        device_uid=device.get("uid") or payload.device_uid,
        ticket_id=ticket.get("id"),
        requester_id=requester_id,
        requester_staff_id=requester_staff_id,
    )

    return TrayTicketSubmitResponse(
        ticket_id=int(ticket["id"]),
        ticket_number=ticket.get("ticket_number"),
    )


@router.post(
    "/submit-syncro-ticket",
    response_model=TrayTicketSubmitResponse,
    summary="Submit a support ticket from a tray device directly to Syncro",
)
async def tray_submit_syncro_ticket(
    payload: TrayTicketSubmitRequest,
    request: Request,
) -> TrayTicketSubmitResponse:
    """Create a Syncro ticket using the same tray Submit Ticket form.

    The tray device is authenticated the same way as normal MyPortal ticket
    submission.  The requester email is resolved against local Syncro-backed
    staff data first, then against Syncro contacts, so the created ticket is
    linked directly to the matching Syncro contact and customer where possible.
    """

    device = await _resolve_tray_device(payload, request)
    return await _create_syncro_tray_ticket(payload, device)


async def _create_syncro_tray_ticket(
    payload: TrayTicketSubmitRequest, device: dict[str, Any]
) -> TrayTicketSubmitResponse:
    """Create a Syncro ticket for an already-authenticated tray device."""

    company_id: int | None = device.get("company_id")
    normalised_email = payload.email.strip().lower()

    questions, submitted_answers = await _validate_tray_answers(company_id, payload)

    syncro_customer_id: str | int | None = None
    syncro_contact_id: str | int | None = None

    if company_id is not None:
        company = await companies_repo.get_company_by_id(int(company_id))
        if company and company.get("syncro_company_id"):
            syncro_customer_id = str(company.get("syncro_company_id"))
        staff = await staff_repo.get_staff_by_company_and_email(
            int(company_id), normalised_email
        )
        if staff and staff.get("syncro_contact_id"):
            syncro_contact_id = str(staff.get("syncro_contact_id"))

    # Requester matching is limited to the device's company: a claimed email
    # must never link the ticket to another tenant's Syncro contact/customer.
    if syncro_contact_id is None and syncro_customer_id is not None:
        contact = await syncro_service.find_contact_by_email(normalised_email)
        if contact:
            contact_customer_id = contact.get("customer_id") or contact.get("customerId")
            if str(contact_customer_id) == str(syncro_customer_id):
                syncro_contact_id = contact.get("id")

    full_description = _compose_ticket_description(
        payload=payload,
        normalised_email=normalised_email,
        include_contact_block=True,
        questions=questions,
        submitted_answers=submitted_answers,
    )

    syncro_payload = syncro_service.build_ticket_payload(
        subject=payload.subject.strip(),
        description=full_description,
        customer_id=syncro_customer_id,
        contact_id=syncro_contact_id,
        requester_email=normalised_email if syncro_contact_id is None else None,
        requester_name=payload.name.strip() if syncro_contact_id is None else None,
    )
    try:
        ticket = await syncro_service.create_ticket(syncro_payload)
    except syncro_service.SyncroConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except syncro_service.SyncroAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    raw_ticket_id = ticket.get("id") or ticket.get("number") or 0
    try:
        ticket_id = int(raw_ticket_id)
    except (TypeError, ValueError):
        ticket_id = 0

    log_info(
        "Tray Syncro ticket submitted",
        device_uid=device.get("uid") or payload.device_uid,
        syncro_ticket_id=raw_ticket_id,
        syncro_customer_id=syncro_customer_id,
        syncro_contact_id=syncro_contact_id,
    )

    return TrayTicketSubmitResponse(
        ticket_id=ticket_id,
        ticket_number=str(ticket.get("number") or raw_ticket_id or "") or None,
    )


_TICKET_TOKEN_TTL_SECONDS = 300
_TICKET_FORM_SUBMISSION_LOCKS: dict[str, asyncio.Lock] = {}


def _ticket_form_submission_reference(session: dict[str, Any], token: str) -> str:
    """Return a stable idempotency reference for one tray ticket form token."""

    sid = str(session.get("sid") or "").strip()
    if not sid:
        sid = hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
    return f"tray-form:{sid}"


def _issue_ticket_form_token(device: dict[str, Any], mode: str) -> tuple[str, str]:
    csrf = secrets.token_urlsafe(24)
    exp = (
        datetime.now(timezone.utc) + timedelta(seconds=_TICKET_TOKEN_TTL_SECONDS)
    ).isoformat()
    raw = json.dumps(
        {
            "device_id": int(device["id"]),
            "mode": "syncro" if mode == "syncro" else "myportal",
            "csrf": csrf,
            "sid": secrets.token_urlsafe(18),
            "exp": exp,
        }
    )
    return encrypt_secret(raw), csrf


def _parse_ticket_form_token(token: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(decrypt_secret(token, allow_plaintext=False))
    except Exception:
        return None
    try:
        exp = datetime.fromisoformat(str(payload.get("exp") or ""))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < datetime.now(timezone.utc):
            return None
    except Exception:
        return None
    mode = str(payload.get("mode") or "myportal")
    if mode not in {"myportal", "syncro"}:
        return None
    return payload


def _ticket_form_url(token: str, request: Request) -> str:
    portal_url = (_settings.public_base_url or str(request.base_url)).rstrip("/")
    return f"{portal_url}/api/tray/ticket-form?token={quote(token, safe='')}"


def _render_ticket_form(
    *,
    token: str,
    csrf: str,
    mode: str,
    questions: list[Any],
    error: str | None = None,
    values: dict[str, str] | None = None,
    success: str | None = None,
    branding_display_name: str | None = None,
    branding_icon_url: str = "/tray/icon.ico",
    unauthenticated: bool = False,
) -> str:
    values = values or {}
    title = "Create Syncro Ticket" if mode == "syncro" else "Submit Ticket"
    brand_name = (
        branding_display_name or "MyPortal Helpdesk"
    ).strip() or "MyPortal Helpdesk"
    intro = "Create a support ticket linked to this computer."
    fields = []
    for name, label, field_type, placeholder, required in [
        ("name", "Name", "text", "e.g. John Smith", True),
        ("email", "Email", "email", "e.g. john@example.com", True),
        ("phone", "Phone", "tel", "The best number to reach you at", False),
        ("subject", "Subject", "text", "e.g. I'm having networking issues", True),
    ]:
        req = " required" if required else ""
        star = " *" if required else ""
        fields.append(
            f'<label class="field"><span>{_html.escape(label + star)}</span>'
            f'<input name="{name}" type="{field_type}" value="{_html.escape(values.get(name, ""))}" '
            f'placeholder="{_html.escape(placeholder)}"{req}></label>'
        )
    if unauthenticated:
        fields.insert(
            3,
            '<label class="field"><span>Computer Name *</span>'
            f'<input name="computer_name" type="text" value="{_html.escape(values.get("computer_name", ""))}" '
            'placeholder="e.g. RECEPTION-PC" maxlength="255" required></label>',
        )
    fields.append(
        '<label class="field"><span>Description</span>'
        f'<textarea name="description" rows="6" placeholder="Please provide details about the issue">{_html.escape(values.get("description", ""))}</textarea></label>'
    )
    question_meta: list[dict[str, Any]] = []
    for q in questions:
        qid = int(q.get("id") if isinstance(q, dict) else q.id)
        label = str(q.get("label") if isinstance(q, dict) else q.label)
        field_type = str(q.get("field_type") if isinstance(q, dict) else q.field_type)
        placeholder = str(
            (q.get("placeholder") if isinstance(q, dict) else q.placeholder) or ""
        )
        is_required = bool(
            q.get("is_required") if isinstance(q, dict) else q.is_required
        )
        options = q.get("options") if isinstance(q, dict) else q.options
        conditions = q.get("conditions") if isinstance(q, dict) else q.conditions
        value = values.get(f"answer_{qid}", "")
        star = " *" if is_required else ""
        conds = []
        for c in conditions or []:
            conds.append(
                {
                    "parent_question_id": int(
                        c.get("parent_question_id")
                        if isinstance(c, dict)
                        else c.parent_question_id
                    ),
                    "operator": str(
                        c.get("operator") if isinstance(c, dict) else c.operator
                    ),
                    "expected_value": str(
                        c.get("expected_value")
                        if isinstance(c, dict)
                        else c.expected_value
                    ),
                }
            )
        question_meta.append(
            {
                "id": qid,
                "field_type": field_type,
                "required": is_required,
                "conditions": conds,
            }
        )
        attrs = f'name="answer_{qid}" data-question-input="{qid}"'
        if field_type == "select":
            option_html = ['<option value="">Select...</option>']
            for opt in options or []:
                opt_s = str(opt)
                selected = " selected" if opt_s == value else ""
                option_html.append(
                    f'<option value="{_html.escape(opt_s)}"{selected}>{_html.escape(opt_s)}</option>'
                )
            control = f"<select {attrs}>{''.join(option_html)}</select>"
        elif field_type == "boolean":
            checked = " checked" if value.lower() in {"yes", "true", "1", "on"} else ""
            control = f'<label class="check"><input type="checkbox" {attrs} value="Yes"{checked}> Yes</label>'
        else:
            control = f'<input type="text" {attrs} value="{_html.escape(value)}" placeholder="{_html.escape(placeholder)}">'
        fields.append(
            f'<div class="field" data-question="{qid}"><span>{_html.escape(label + star)}</span>{control}</div>'
        )
    notice = (
        f'<div class="alert alert-error">{_html.escape(error)}</div>' if error else ""
    )
    done = (
        f'<div class="alert alert-success">{_html.escape(success)}</div>'
        if success
        else ""
    )
    disabled = " disabled" if success else ""
    meta_json = _html.escape(json.dumps(question_meta), quote=True)
    form_action = (
        "/api/tray/ticket-form/fallback" if unauthenticated else "/api/tray/ticket-form"
    )
    device_copy = (
        "Device authentication was unavailable. You can still send a support request; "
        "enter the computer name so we can identify it."
        if unauthenticated
        else "This secure tray form is authenticated by your enrolled tray device and links the request to this computer."
    )
    captcha = ""
    captcha_script = ""
    if unauthenticated:
        captcha = (
            f'<div id="fallback-recaptcha" class="g-recaptcha" data-size="invisible" '
            f'data-sitekey="{_html.escape(_settings.recaptcha_site_key, quote=True)}" '
            'data-callback="submitFallbackTicket"></div>'
            '<p class="recaptcha-notice">This site is protected by reCAPTCHA and the Google '
            '<a href="https://policies.google.com/privacy" target="_blank" rel="noopener noreferrer">Privacy Policy</a> '
            'and <a href="https://policies.google.com/terms" target="_blank" rel="noopener noreferrer">Terms of Service</a> apply.</p>'
        )
        captcha_script = '<script src="https://www.google.com/recaptcha/api.js" async defer></script>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_html.escape(title)} - {_html.escape(brand_name)}</title>
<link rel="icon" href="{_html.escape(branding_icon_url, quote=True)}" type="image/x-icon">
<style>
:root{{--primary:#0f8f8f;--ink:#1f2937;--muted:#64748b;--line:#e5e7eb;--bg:#f8fafc}}
*{{box-sizing:border-box}}body{{margin:0;font-family:Segoe UI,Arial,sans-serif;background:var(--bg);color:var(--ink)}}
.shell{{min-height:100vh;display:grid;grid-template-columns:220px 1fr;grid-template-rows:auto 1fr}}
.nav{{grid-row:1/3;background:#0f172a;color:white;padding:24px}}.brand{{display:flex;align-items:center;gap:10px;margin-bottom:18px}}.brand img{{width:32px;height:32px;border-radius:8px;background:white;padding:4px}}.brand h1{{font-size:18px;margin:0}}.nav p{{color:#cbd5e1;font-size:13px;line-height:1.5}}
.header{{background:white;border-bottom:1px solid var(--line);padding:20px 28px}}.header h2{{margin:0;font-size:24px}}.header p{{margin:6px 0 0;color:var(--muted)}}
.main{{padding:28px;overflow:auto}}.card{{max-width:860px;background:white;border:1px solid var(--line);border-radius:16px;padding:24px;box-shadow:0 10px 30px rgba(15,23,42,.06)}}
.field{{display:grid;gap:8px;margin-bottom:18px}}.field span{{font-weight:600}}input,textarea,select{{width:100%;border:1px solid #cbd5e1;border-radius:10px;padding:11px 12px;font:inherit}}textarea{{resize:vertical}}.check{{display:flex;gap:8px;align-items:center}}.check input{{width:auto}}
.actions{{display:flex;justify-content:flex-end;gap:12px;margin-top:24px}}button{{border:0;border-radius:10px;padding:12px 18px;font-weight:700;cursor:pointer}}.primary{{background:var(--primary);color:white}}.secondary{{background:#e5e7eb;color:#111827}}
.recaptcha-notice{{margin:4px 0 0;color:var(--muted);font-size:13px;line-height:1.5}}.recaptcha-notice a{{color:#0b6f77;text-decoration:underline;text-underline-offset:2px}}
.alert{{border-radius:12px;padding:12px 14px;margin-bottom:18px}}.alert-error{{background:#fef2f2;color:#991b1b;border:1px solid #fecaca}}.alert-success{{background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0}}
@media(max-width:760px){{.shell{{display:block}}.nav{{padding:16px}}.main{{padding:16px}}}}
</style>{captcha_script}</head><body><div class="shell"><aside class="nav"><div class="brand"><img src="{_html.escape(branding_icon_url, quote=True)}" alt=""><h1>{_html.escape(brand_name)}</h1></div><p>{_html.escape(device_copy)}</p></aside><header class="header"><h2>{_html.escape(title)}</h2><p>{_html.escape(intro)}</p></header><main class="main"><form class="card" method="post" action="{form_action}"><input type="hidden" name="token" value="{_html.escape(token)}"><input type="hidden" name="csrf" value="{_html.escape(csrf)}"><input type="hidden" id="question-meta" value="{meta_json}">{notice}{done}{"".join(fields)}{captcha}<div class="actions"><button type="button" class="secondary" id="close-window">Cancel</button><button class="primary" type="submit"{disabled}>Send Request</button></div></form></main></div>
<script nonce="{get_nonce()}">
document.getElementById('close-window').addEventListener('click',()=>window.close());
const meta=JSON.parse(document.getElementById('question-meta').value||'[]');
function valueFor(id){{const el=document.querySelector(`[data-question-input="${{id}}"]`);if(!el)return'';if(el.type==='checkbox')return el.checked?'Yes':'No';return (el.value||'').trim();}}
function matches(c){{const actual=valueFor(c.parent_question_id).toLowerCase();const expected=(c.expected_value||'').toLowerCase();if(c.operator==='not_equals')return actual!==expected;if(c.operator==='contains')return actual.includes(expected);return actual===expected;}}
function updateVisibility(){{for(const q of meta){{const row=document.querySelector(`[data-question="${{q.id}}"]`);if(!row)continue;const visible=!q.conditions||q.conditions.length===0||q.conditions.every(matches);row.style.display=visible?'grid':'none';const input=row.querySelector('[data-question-input]');if(input)input.dataset.visible=visible?'1':'0';}}}}
document.addEventListener('input',updateVisibility);document.addEventListener('change',updateVisibility);updateVisibility();
const form=document.querySelector('form');['name','email','phone'].forEach(k=>{{const el=form.elements[k];const saved=localStorage.getItem('myportal.tray.ticket.'+k);if(el&&!el.value&&saved)el.value=saved;}});form.addEventListener('submit',event=>{{['name','email','phone'].forEach(k=>{{const el=form.elements[k];if(el)localStorage.setItem('myportal.tray.ticket.'+k,el.value||'');}});if(document.getElementById('fallback-recaptcha')&&window.grecaptcha){{event.preventDefault();grecaptcha.execute();}}}});function submitFallbackTicket(){{HTMLFormElement.prototype.submit.call(form);}}
</script></body></html>"""


@router.post(
    "/ticket-token",
    response_model=TrayTicketTokenResponse,
    summary="Issue a short-lived authenticated tray ticket form URL",
)
async def issue_ticket_token(
    request: Request,
    device: dict = Depends(get_tray_ui_device),
) -> TrayTicketTokenResponse:
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception as exc:
        log_info(
            "tray.ticket_token.request_json_unavailable",
            error=str(exc),
        )
        body = {}
    mode = "syncro" if str(body.get("mode") or "").lower() == "syncro" else "myportal"
    if mode == "syncro":
        from app.services import asset_presence

        # With Syncro off, older tray menus' "Create Syncro Ticket" opens a MyPortal ticket.
        if not await asset_presence.module_enabled("syncro"):
            mode = "myportal"
    token, _csrf = _issue_ticket_form_token(device, mode)
    ticket_url = _ticket_form_url(token, request)
    return TrayTicketTokenResponse(
        token=token, expires_in=_TICKET_TOKEN_TTL_SECONDS, ticket_url=ticket_url
    )


@router.get(
    "/ticket-form/url-action",
    response_class=RedirectResponse,
    include_in_schema=False,
)
async def tacticalrmm_ticket_url_action(
    request: Request,
    tray_agent_id: str | None = Query(
        default=None, alias="TrayAgentID", min_length=1, max_length=255
    ),
    current_user: dict | None = Depends(get_optional_user),
) -> RedirectResponse:
    """Launch an asset-linked ticket form from a Tactical RMM URL Action.

    ``TrayAgentID`` is the agent custom field populated by MyPortal's Tactical
    RMM asset sync.  Exchange it for the same short-lived encrypted form token
    used by the tray application rather than exposing an internal device ID in
    the form URL.

    A device UID is not a secret (it appears in the TRMM custom field, the
    device's registry and WebSocket URLs), so the device-bound form is only
    issued to a signed-in helpdesk technician. URL Actions open in the
    technician's browser, where they are normally signed in already; anyone
    else is sent to the login page and back.
    """

    device_uid = (tray_agent_id or "").strip()
    if current_user is None:
        target = "/api/tray/ticket-form/url-action"
        if device_uid:
            target += "?TrayAgentID=" + quote(device_uid, safe="")
        return RedirectResponse(
            url="/login?next=" + quote(target, safe=""),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    await require_helpdesk_technician(current_user)
    device = await tray_repo.get_device_by_uid(device_uid)
    if not device or device.get("status") == "revoked":
        log_info("Tactical RMM URL Action using unauthenticated ticket fallback")
        return RedirectResponse(
            url="/api/tray/ticket-form/fallback",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if not device.get("asset_id"):
        return RedirectResponse(
            url="/api/tray/ticket-form/fallback",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    token, _csrf = _issue_ticket_form_token(device, "myportal")
    log_info(
        "Tactical RMM URL Action launched tray ticket form",
        device_uid=device_uid,
        asset_id=device.get("asset_id"),
    )
    return RedirectResponse(
        url=_ticket_form_url(token, request),
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def _verify_recaptcha(response_token: str, request: Request) -> bool:
    """Verify a fallback-form reCAPTCHA response without exposing the secret."""

    if not _settings.recaptcha_secret_key or not response_token:
        return False
    data = {
        "secret": _settings.recaptcha_secret_key,
        "response": response_token,
    }
    client_ip = get_client_ip(request)
    if client_ip:
        data["remoteip"] = client_ip
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(
                "https://www.google.com/recaptcha/api/siteverify", data=data
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log_error("tray.fallback.recaptcha_unavailable", error=str(exc))
        return False
    return result.get("success") is True


async def _render_fallback_ticket_form(
    *,
    error: str | None = None,
    values: dict[str, str] | None = None,
    success: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    questions = await tq_service.get_questions_for_company(None)
    brand_name = await site_settings_repo.get_tray_icon_tooltip_name()
    return HTMLResponse(
        _render_ticket_form(
            token="",
            csrf="",
            mode="myportal",
            questions=questions,
            branding_display_name=brand_name,
            error=error,
            values=values,
            success=success,
            unauthenticated=True,
        ),
        status_code=status_code,
    )


@router.get(
    "/ticket-form/fallback", response_class=HTMLResponse, include_in_schema=False
)
async def tray_ticket_form_fallback() -> HTMLResponse:
    """Display the public fallback when a tray device cannot authenticate."""

    return await _render_fallback_ticket_form()


@router.post(
    "/ticket-form/fallback", response_class=HTMLResponse, include_in_schema=False
)
async def tray_ticket_form_fallback_submit(request: Request) -> HTMLResponse:
    """Validate reCAPTCHA and create an unlinked ticket without requiring sign-in."""

    form = await request.form()
    values = {
        k: str(v)
        for k, v in form.multi_items()
        if isinstance(k, str) and isinstance(v, str)
    }
    required = ("name", "email", "subject", "computer_name")
    if any(not str(form.get(field) or "").strip() for field in required):
        return await _render_fallback_ticket_form(
            error="Complete all required fields, including Computer Name.",
            values=values,
            status_code=422,
        )
    if not _settings.recaptcha_site_key or not _settings.recaptcha_secret_key:
        return await _render_fallback_ticket_form(
            error="Spam verification is not configured. Please contact support.",
            values=values,
            status_code=503,
        )
    if not await _verify_recaptcha(
        str(form.get("g-recaptcha-response") or ""), request
    ):
        return await _render_fallback_ticket_form(
            error="Spam verification failed. Please complete reCAPTCHA and try again.",
            values=values,
            status_code=400,
        )

    email = str(form.get("email") or "").strip().lower()
    name = str(form.get("name") or "").strip()
    phone = str(form.get("phone") or "").strip()
    computer_name = str(form.get("computer_name") or "").strip()[:255]
    existing_user = await users_repo.get_user_by_email(email)
    requester_id = int(existing_user["id"]) if existing_user else None
    description_parts = [f"**Computer Name:** {_html.escape(computer_name)}"]
    if requester_id is None:
        contact = f"**Name:** {_html.escape(name)}  |  **Email:** {_html.escape(email)}"
        if phone:
            contact += f"  |  **Phone:** {_html.escape(phone)}"
        description_parts.append(contact)
    description = str(form.get("description") or "").strip()
    if description:
        description_parts.extend(["", description])
    questions = await tq_service.get_questions_for_company(None)
    submitted_answers = []
    for question in questions:
        qid = int(question.get("id") if isinstance(question, dict) else question.id)
        field_type = str(
            question.get("field_type")
            if isinstance(question, dict)
            else question.field_type
        )
        answer = (
            "No"
            if field_type == "boolean" and form.get(f"answer_{qid}") is None
            else str(form.get(f"answer_{qid}") or "")
        )
        submitted_answers.append({"question_id": qid, "value": answer})
    answer_errors = tq_service.validate_answers(questions, submitted_answers)
    if answer_errors:
        return await _render_fallback_ticket_form(
            error="; ".join(answer_errors), values=values, status_code=422
        )
    additional = tq_service.build_additional_details(questions, submitted_answers)
    if additional:
        description_parts.extend(["", additional])
    sanitized = sanitize_rich_text("\n".join(description_parts))
    ticket = await tickets_service.create_ticket(
        subject=str(form.get("subject") or "").strip()[:500],
        description=sanitized.html,
        requester_id=requester_id,
        company_id=None,
        assigned_user_id=None,
        priority="normal",
        status=await tickets_service.resolve_status_or_default(None),
        category=None,
        module_slug=None,
        external_reference=None,
        trigger_automations=True,
        initial_reply_author_id=requester_id,
        requester_email=email if requester_id is None else None,
    )
    ticket_number = ticket.get("ticket_number") or f"#{ticket['id']}"
    if questions and submitted_answers:
        snapshots = tq_service.build_answer_snapshots(questions, submitted_answers)
        if snapshots:
            await tq_repo.create_answers(int(ticket["id"]), snapshots)
    log_info(
        "Unauthenticated tray fallback ticket submitted",
        ticket_id=ticket.get("id"),
    )
    return await _render_fallback_ticket_form(
        success=f"Your ticket {ticket_number} has been submitted. We will be in touch soon."
    )


@router.get("/ticket-form", response_class=HTMLResponse, include_in_schema=False)
async def tray_ticket_form(token: str) -> HTMLResponse:
    session = _parse_ticket_form_token(token)
    if not session:
        raise HTTPException(
            status_code=401, detail="Invalid or expired ticket form token"
        )
    device = await tray_repo.get_device_by_id(int(session["device_id"]))
    if not device or device.get("status") == "revoked":
        raise HTTPException(status_code=403, detail="Device not found or revoked")
    questions = await tq_service.get_questions_for_company(device.get("company_id"))
    branding_display_name = await site_settings_repo.get_tray_icon_tooltip_name()
    return HTMLResponse(
        _render_ticket_form(
            token=token,
            csrf=str(session["csrf"]),
            mode=str(session["mode"]),
            questions=questions,
            branding_display_name=branding_display_name,
        )
    )


@router.post("/ticket-form", response_class=HTMLResponse, include_in_schema=False)
async def tray_ticket_form_submit(request: Request) -> HTMLResponse:
    form = await request.form()
    token = str(form.get("token") or "")
    session = _parse_ticket_form_token(token)
    if not session:
        raise HTTPException(
            status_code=401, detail="Invalid or expired ticket form token"
        )
    if str(form.get("csrf") or "") != str(session.get("csrf") or ""):
        raise HTTPException(status_code=403, detail="Invalid form token")
    device = await tray_repo.get_device_by_id(int(session["device_id"]))
    if not device or device.get("status") == "revoked":
        raise HTTPException(status_code=403, detail="Device not found or revoked")
    questions = await tq_service.get_questions_for_company(device.get("company_id"))
    branding_display_name = await site_settings_repo.get_tray_icon_tooltip_name()
    values = {
        k: str(v)
        for k, v in form.multi_items()
        if isinstance(k, str) and isinstance(v, str)
    }
    answers = []
    for q in questions:
        qid = int(q.get("id") if isinstance(q, dict) else q.id)
        field_type = str(q.get("field_type") if isinstance(q, dict) else q.field_type)
        key = f"answer_{qid}"
        value = (
            "No"
            if field_type == "boolean" and form.get(key) is None
            else str(form.get(key) or "")
        )
        answers.append({"question_id": qid, "value": value})
    payload = TrayTicketSubmitRequest(
        device_uid=str(device.get("device_uid") or ""),
        name=str(form.get("name") or "").strip(),
        email=str(form.get("email") or "").strip(),
        phone=str(form.get("phone") or "").strip() or None,
        subject=str(form.get("subject") or "").strip(),
        description=str(form.get("description") or "").strip() or None,
        answers=answers,
    )

    submission_ref = _ticket_form_submission_reference(session, token)
    lock = _TICKET_FORM_SUBMISSION_LOCKS.setdefault(submission_ref, asyncio.Lock())

    try:
        async with lock:
            if str(session.get("mode")) == "syncro":
                result = await _create_syncro_tray_ticket(payload, device)
            else:
                existing_ticket = await tickets_repo.get_ticket_by_external_reference(
                    submission_ref
                )
                if existing_ticket:
                    result = TrayTicketSubmitResponse(
                        ticket_id=int(existing_ticket["id"]),
                        ticket_number=existing_ticket.get("ticket_number"),
                    )
                else:
                    # The signed form token already identified the device,
                    # so create the ticket directly rather than going through
                    # the bearer-authenticated JSON endpoint.
                    result = await _create_tray_ticket(
                        payload,
                        device,
                        external_reference=submission_ref,
                    )
    except HTTPException as exc:
        detail = (
            exc.detail
            if isinstance(exc.detail, str)
            else "Ticket submission failed. Please review the form and try again."
        )
        return HTMLResponse(
            _render_ticket_form(
                token=token,
                csrf=str(session["csrf"]),
                mode=str(session["mode"]),
                questions=questions,
                branding_display_name=branding_display_name,
                error=detail,
                values=values,
            ),
            status_code=exc.status_code if exc.status_code < 500 else 200,
        )
    finally:
        if not lock.locked():
            _TICKET_FORM_SUBMISSION_LOCKS.pop(submission_ref, None)

    ticket_number = result.ticket_number or (
        f"#{result.ticket_id}" if result.ticket_id else ""
    )
    success = (
        f"Your ticket {ticket_number} has been submitted. We will be in touch soon."
        if ticket_number
        else "Your ticket has been submitted. We will be in touch soon."
    )
    return HTMLResponse(
        _render_ticket_form(
            token=token,
            csrf=str(session["csrf"]),
            mode=str(session["mode"]),
            questions=questions,
            branding_display_name=branding_display_name,
            success=success,
            values={},
        )
    )


# ---------------------------------------------------------------------------
# Admin endpoints (install tokens + menu configs)
# ---------------------------------------------------------------------------


@router.get(
    "/admin/install-tokens",
    summary="List install tokens (admin)",
)
async def list_install_tokens(
    company_id: int | None = None,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    rows = await tray_repo.list_install_tokens(company_id=company_id)
    return JSONResponse(jsonable_encoder([_serialise_token(row) for row in rows]))


@router.post(
    "/admin/install-tokens",
    response_model=TrayInstallTokenResponse,
    summary="Generate a new install token (admin)",
)
async def create_install_token(
    payload: TrayInstallTokenCreate,
    current_user: dict = Depends(require_super_admin),
) -> TrayInstallTokenResponse:
    raw_token = tray_service.generate_install_token()
    record = await tray_repo.create_install_token(
        label=payload.label,
        company_id=payload.company_id,
        token_hash=tray_service.hash_token(raw_token),
        token_prefix=tray_service.token_prefix(raw_token),
        created_by_user_id=int(current_user["id"]),
        expires_at=payload.expires_at,
    )
    if payload.company_id is not None:
        company = await companies_repo.get_company_by_id(int(payload.company_id))
        trmm_client_id = str((company or {}).get("tacticalrmm_client_id") or "").strip()
        from app.services import asset_presence

        if trmm_client_id and await asset_presence.module_enabled("tacticalrmm"):
            try:
                await tray_service.update_trmm_client_token_field(
                    trmm_client_id=trmm_client_id,
                    token=raw_token,
                )
            except Exception as exc:  # pragma: no cover - external integration
                log_error(
                    "Failed to publish tray install token to Tactical RMM",
                    company_id=payload.company_id,
                    error=str(exc),
                )
    response = _serialise_token(record)
    response["token"] = raw_token
    return TrayInstallTokenResponse(**response)


@router.post(
    "/admin/install-tokens/{token_id}/revoke",
    summary="Revoke an install token (admin)",
)
async def revoke_install_token(
    token_id: int,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    await tray_repo.revoke_install_token(token_id)
    return JSONResponse({"status": "revoked"})


@router.post(
    "/admin/install-tokens/bulk-purge-revoked",
    summary="Purge all revoked install tokens (admin)",
)
async def bulk_purge_revoked_install_tokens(
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    deleted_count = await tray_repo.delete_revoked_install_tokens()
    return JSONResponse({"status": "ok", "deleted_count": deleted_count})


@router.get(
    "/admin/configs",
    summary="List tray menu configurations",
)
async def list_menu_configs(
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    rows = await tray_repo.list_menu_configs()
    return JSONResponse(jsonable_encoder([_serialise_config(row) for row in rows]))


@router.post(
    "/admin/configs",
    summary="Create a tray menu configuration",
)
async def create_menu_config(
    payload: TrayMenuConfigCreate,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    safe_text = _sanitise_display_text(payload.display_text)
    record = await tray_repo.create_menu_config(
        name=payload.name,
        scope=payload.scope,
        scope_ref_id=payload.scope_ref_id,
        payload_json=_menu_payload_json(payload.payload),
        display_text=safe_text,
        env_allowlist=",".join(payload.env_allowlist),
        branding_icon_url=payload.branding_icon_url,
        enabled=payload.enabled,
        created_by_user_id=int(current_user["id"]),
    )
    await tray_service.broadcast_config_changed()
    return JSONResponse(jsonable_encoder(_serialise_config(record)), status_code=201)


@router.put(
    "/admin/configs/{config_id}",
    summary="Update a tray menu configuration",
)
async def update_menu_config(
    config_id: int,
    payload: TrayMenuConfigUpdate,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    existing = await tray_repo.get_menu_config(config_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Configuration not found")
    payload_json = None
    if payload.payload is not None:
        payload_json = _menu_payload_json(payload.payload)
    safe_text = (
        _sanitise_display_text(payload.display_text)
        if payload.display_text is not None
        else None
    )
    env_csv = (
        ",".join(payload.env_allowlist) if payload.env_allowlist is not None else None
    )
    await tray_repo.update_menu_config(
        config_id,
        name=payload.name,
        payload_json=payload_json,
        display_text=safe_text,
        env_allowlist=env_csv,
        branding_icon_url=payload.branding_icon_url,
        enabled=payload.enabled,
        updated_by_user_id=int(current_user["id"]),
    )
    await tray_service.broadcast_config_changed()
    refreshed = await tray_repo.get_menu_config(config_id)
    return JSONResponse(jsonable_encoder(_serialise_config(refreshed or existing)))


@router.get(
    "/admin/configs/targeting/fields",
    summary="Advanced rule fields and operators for tray menu configurations",
)
async def menu_config_targeting_fields(
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    from app.services import rmm_targeting

    return JSONResponse({"fields": rmm_targeting.field_catalogue()})


@router.post(
    "/admin/configs/targeting/preview",
    summary="Preview tray devices matching a menu configuration's scope and rules",
)
async def menu_config_targeting_preview(
    payload: TrayMenuTargetingPreview,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    from app.services import rmm_targeting

    try:
        matches = rmm_targeting.compile_rules(payload.rules)
    except ValueError as exc:
        log_warning("Invalid tray targeting rules preview request", error=str(exc))
        return JSONResponse(
            {
                "detail": "Invalid target rules.",
                "errors": {"target_rules": "Invalid target rules."},
            },
            status_code=400,
        )
    scope_cfg = {"scope": payload.scope, "scope_ref_id": payload.scope_ref_id}
    devices = [
        device
        for device in await tray_repo.list_devices(status="active")
        if tray_service.config_in_scope(scope_cfg, device)
    ]
    eligible = 0
    matched: list[dict[str, Any]] = []
    for device in devices:
        context = await tray_service.device_rule_context(device)
        if context is None:
            continue
        eligible += 1
        if matches(context):
            matched.append(
                {
                    "id": device.get("id"),
                    "asset_id": device.get("asset_id"),
                    "hostname": device.get("hostname") or device.get("device_uid"),
                    "company_name": (context.get("company") or {}).get("name"),
                }
            )
    return JSONResponse(
        {
            "matched_count": len(matched),
            "eligible_count": eligible,
            "truncated": len(matched) > 100,
            "agents": matched[:100],
        }
    )


@router.delete(
    "/admin/configs/{config_id}",
    summary="Delete a tray menu configuration",
)
async def delete_menu_config(
    config_id: int,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    await tray_repo.delete_menu_config(config_id)
    await tray_service.broadcast_config_changed()
    return JSONResponse({"status": "deleted"})


@router.get(
    "/admin/devices",
    summary="List enrolled tray devices",
)
async def list_devices(
    company_id: int | None = None,
    status_filter: str | None = None,
    current_user: dict = Depends(get_current_user),
) -> JSONResponse:
    if not (
        current_user.get("is_super_admin") or current_user.get("is_helpdesk_technician")
    ):
        raise HTTPException(
            status_code=403, detail="Helpdesk technician privileges required"
        )
    rows = await tray_repo.list_devices(company_id=company_id, status=status_filter)
    return JSONResponse(jsonable_encoder([_serialise_device(row) for row in rows]))


@router.post(
    "/admin/devices/{device_id}/revoke",
    summary="Revoke a tray device (forces re-enrolment)",
)
async def admin_revoke_device(
    device_id: int,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    await tray_service.revoke_device(device_id)
    return JSONResponse({"status": "revoked"})


@router.post(
    "/admin/devices/{device_id}/reactivate",
    summary="Reactivate a revoked tray device",
)
async def admin_reactivate_device(
    device_id: int,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    device = await tray_repo.get_device_by_id(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Tray device not found")
    if device.get("status") != "revoked":
        raise HTTPException(
            status_code=400,
            detail="Cannot reactivate device: device is not in revoked state",
        )
    await tray_repo.reactivate_device(device_id)
    return JSONResponse({"status": "active"})


@router.delete(
    "/admin/devices/{device_id}",
    summary="Delete a revoked tray device",
)
async def admin_delete_device(
    device_id: int,
    _current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    device = await tray_repo.get_device_by_id(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Tray device not found")
    if device.get("status") != "revoked":
        raise HTTPException(
            status_code=400,
            detail="Cannot delete device: device is not in revoked state",
        )
    await tray_repo.delete_device(device_id)
    return JSONResponse({"status": "deleted"})


@router.post(
    "/admin/devices/bulk-delete-revoked",
    summary="Delete all revoked tray devices",
)
async def admin_bulk_delete_revoked_devices(
    _current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    deleted_count = await tray_repo.delete_revoked_devices()
    return JSONResponse({"status": "ok", "deleted_count": deleted_count})


# ---------------------------------------------------------------------------
# Technician chat-start
# ---------------------------------------------------------------------------


@router.post(
    "/{device_uid}/chat/start",
    response_model=TrayChatStartResponse,
    summary="Initiate a chat with a tray device's active console session",
)
async def start_device_chat(
    device_uid: str,
    payload: TrayChatStartRequest,
    current_user: dict = Depends(get_current_user),
) -> TrayChatStartResponse:
    if not _settings.matrix_enabled:
        raise HTTPException(status_code=404, detail="Matrix chat is not enabled")
    device = await tray_repo.get_device_by_uid(device_uid)
    if not device or device.get("status") != "active":
        raise HTTPException(
            status_code=404, detail="Tray device not found or not active"
        )

    company = None
    if device.get("company_id"):
        company = await companies_repo.get_company_by_id(int(device["company_id"]))
    if not tray_service.technician_can_initiate(current_user, company):
        raise HTTPException(
            status_code=403,
            detail="Technician chat with assets is disabled for this company",
        )

    subject = (payload.subject or "Tray support chat").strip()[:500]

    # Reconnect technicians to the device's current open chat first. User-
    # initiated tray chats are linked to the device, so this prevents creating
    # duplicate Matrix rooms while an active support conversation already
    # exists.
    room = await chat_repo.get_open_room_by_device_id(int(device["id"]))
    matrix_room_id = str((room or {}).get("matrix_room_id") or "")

    created_room = False
    if not room:
        # Reuse Matrix room creation + chat_rooms persistence so the message
        # appears in the standard /chat experience.
        try:
            matrix_resp = await matrix_service.create_room(
                name=subject,
                topic=f"Technician-initiated tray support chat for {subject}",
            )
            matrix_room_id = matrix_resp.get("room_id", "")
        except Exception as exc:
            log_error("Failed to create Matrix room for tray chat", error=str(exc))
            raise HTTPException(
                status_code=502, detail="Failed to create chat room"
            ) from exc

        room = await chat_repo.create_room(
            subject=subject,
            matrix_room_id=matrix_room_id,
            room_alias=matrix_resp.get("room_alias"),
            created_by_user_id=int(current_user["id"]),
            company_id=int(device.get("company_id") or 0),
            linked_ticket_id=None,
        )

        # Link the room back to its device so the UI can highlight it.
        await _attach_room_to_device(int(room["id"]), int(device["id"]))
        created_room = True

    if created_room and not room.get("assigned_tech_user_id"):
        room_id = int(room["id"])
        user_id = int(current_user["id"])
        await chat_repo.reassign_tech(room_id, user_id)
        await matrix_ai_waiting_assistant.handle_technician_takeover(room_id, user_id)

        tech_mxid = current_user.get("matrix_user_id") or ""
        bot_mxid = _settings.matrix_bot_user_id or ""
        if tech_mxid:
            try:
                await matrix_service.invite_user(matrix_room_id, tech_mxid)
            except Exception as exc:
                log_error(
                    "Failed to invite technician to tray chat during auto-assign",
                    room_id=room_id,
                    mxid=tech_mxid,
                    error=str(exc),
                )
            try:
                await matrix_service.set_user_power_level(
                    matrix_room_id, tech_mxid, 100
                )
            except Exception as exc:
                log_error(
                    "Failed to set Matrix power level during tray chat auto-assign",
                    room_id=room_id,
                    mxid=tech_mxid,
                    error=str(exc),
                )
            await chat_repo.add_participant(
                room_id, tech_mxid, role="technician", user_id=user_id
            )
        elif bot_mxid:
            try:
                await matrix_service.invite_user(matrix_room_id, bot_mxid)
            except Exception as exc:
                log_error(
                    "Failed to invite bot user to tray chat during auto-assign",
                    room_id=room_id,
                    mxid=bot_mxid,
                    error=str(exc),
                )
            await chat_repo.add_participant(
                room_id, bot_mxid, role="technician", user_id=user_id
            )

    initial_message = (payload.message or "").strip()[:4000]
    initiator_name = current_user.get("display_name") or current_user.get("email")
    if initial_message:
        matrix_event_id: str | None = None
        try:
            matrix_event = await matrix_service.send_message(
                room_id=matrix_room_id,
                body=initial_message,
                sender_display_name=initiator_name,
            )
            matrix_event_id = matrix_event.get("event_id")
        except Exception as exc:
            log_error(
                "Failed to send initial tray chat message",
                room_id=room["id"],
                error=str(exc),
            )

        sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await chat_repo.add_message(
            room_id=int(room["id"]),
            matrix_event_id=matrix_event_id,
            sender_matrix_id=(
                current_user.get("matrix_user_id") or _settings.matrix_bot_user_id or ""
            ),
            body=initial_message,
            sender_user_id=int(current_user["id"]),
            sender_display_name=initiator_name,
            sent_at=sent_at,
        )
        await chat_repo.update_room(
            int(room["id"]),
            last_message_at=sent_at,
            updated_at=sent_at,
        )

    delivered = await tray_service.send_to_device(
        device_uid,
        {
            "type": "chat_open",
            "room_id": int(room["id"]),
            "matrix_room_id": matrix_room_id,
            "subject": subject,
            "initiated_by": initiator_name,
            "message": initial_message,
        },
    )
    await tray_repo.log_command(
        device_id=int(device["id"]),
        command="chat_open",
        payload_json=json.dumps({"room_id": int(room["id"])}),
        initiated_by_user_id=int(current_user["id"]),
        status="delivered" if delivered else "queued",
    )

    await audit_service.log_action(
        action="tray_chat_start",
        entity_type="tray_device",
        entity_id=int(device["id"]),
        user_id=int(current_user["id"]),
        new_value={"room_id": int(room["id"]), "delivered": delivered},
    )

    return TrayChatStartResponse(
        room_id=int(room["id"]),
        matrix_room_id=matrix_room_id,
        delivered=delivered,
    )


# ---------------------------------------------------------------------------
# Admin — ticket question management
# ---------------------------------------------------------------------------


def _serialise_question(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "scope": row.get("scope"),
        "company_id": row.get("company_id"),
        "field_type": row.get("field_type"),
        "label": row.get("label"),
        "placeholder": row.get("placeholder"),
        "is_required": bool(row.get("is_required")),
        "options": row.get("options") or [],
        "sort_order": int(row.get("sort_order") or 0),
        "is_active": bool(row.get("is_active")),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


@router.get(
    "/admin/ticket-questions",
    summary="List ticket intake question definitions (admin)",
)
async def admin_list_ticket_questions(
    scope: str | None = None,
    company_id: int | None = None,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    rows = await tq_repo.list_questions(scope=scope, company_id=company_id)
    all_ids = [int(r["id"]) for r in rows]
    cond_rows = await tq_repo.list_conditions_for_questions(all_ids)
    cond_index: dict[int, list[dict[str, Any]]] = {}
    for cond in cond_rows:
        cond_index.setdefault(int(cond["question_id"]), []).append(dict(cond))
    out = []
    for r in rows:
        q = _serialise_question(r)
        q["conditions"] = cond_index.get(int(r["id"]), [])
        out.append(q)
    return JSONResponse(jsonable_encoder(out))


@router.post(
    "/admin/ticket-questions",
    summary="Create a ticket intake question definition (admin)",
    status_code=status.HTTP_201_CREATED,
)
async def admin_create_ticket_question(
    payload: TrayTicketQuestionCreate,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    if payload.scope == "company" and payload.company_id is None:
        raise HTTPException(
            status_code=422,
            detail="company_id is required for company-scoped questions",
        )
    record = await tq_repo.create_question(
        scope=payload.scope,
        company_id=payload.company_id,
        field_type=payload.field_type,
        label=payload.label,
        placeholder=payload.placeholder,
        is_required=payload.is_required,
        options=payload.options,
        sort_order=payload.sort_order,
        is_active=payload.is_active,
        created_by_user_id=int(current_user["id"]),
    )
    if payload.conditions:
        await tq_repo.replace_conditions_for_question(
            int(record["id"]),
            [c.model_dump() for c in payload.conditions],
        )
    record["conditions"] = [c.model_dump() for c in payload.conditions]
    return JSONResponse(
        jsonable_encoder(_serialise_question(record) | {"conditions": record["conditions"]})
    )


@router.put(
    "/admin/ticket-questions/{question_id}",
    summary="Update a ticket intake question definition (admin)",
)
async def admin_update_ticket_question(
    question_id: int,
    payload: TrayTicketQuestionUpdate,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    existing = await tq_repo.get_question(question_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Question not found")
    updated = await tq_repo.update_question(
        question_id,
        field_type=payload.field_type,
        label=payload.label,
        placeholder=payload.placeholder,
        is_required=payload.is_required,
        options=payload.options,
        sort_order=payload.sort_order,
        is_active=payload.is_active,
    )
    if payload.conditions is not None:
        await tq_repo.replace_conditions_for_question(
            question_id,
            [c.model_dump() for c in payload.conditions],
        )
    conditions = await tq_repo.list_conditions_for_question(question_id)
    out = _serialise_question(updated or existing)
    out["conditions"] = conditions
    return JSONResponse(jsonable_encoder(out))


@router.delete(
    "/admin/ticket-questions/{question_id}",
    summary="Delete a ticket intake question definition (admin)",
)
async def admin_delete_ticket_question(
    question_id: int,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    existing = await tq_repo.get_question(question_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Question not found")
    await tq_repo.delete_question(question_id)
    return JSONResponse({"status": "deleted"})


def _sanitise_display_text(value: str | None) -> str | None:
    if not value:
        return value
    sanitized = sanitize_rich_text(value)
    return sanitized.html if sanitized else None


def _serialise_token(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "label": row.get("label"),
        "company_id": row.get("company_id"),
        "token": None,
        "token_prefix": row.get("token_prefix") or "",
        "created_at": row.get("created_at"),
        "expires_at": row.get("expires_at"),
        "revoked_at": row.get("revoked_at"),
        "last_used_at": row.get("last_used_at"),
        "use_count": int(row.get("use_count") or 0),
    }


def _menu_payload_json(nodes: list[TrayMenuNode]) -> str:
    """Serialise menu nodes, normalising item device rules (422 when invalid)."""

    dumped = [n.model_dump(exclude_none=True) for n in nodes]
    try:
        tray_service.normalise_menu_rules(dumped)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return json.dumps(dumped)


def _serialise_config(row: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(row.get("payload_json") or "[]")
    except (ValueError, TypeError):
        payload = []
    return {
        "id": int(row["id"]),
        "name": row.get("name"),
        "scope": row.get("scope"),
        "scope_ref_id": row.get("scope_ref_id"),
        "payload": payload,
        "display_text": row.get("display_text"),
        "env_allowlist": [
            v.strip()
            for v in str(row.get("env_allowlist") or "").split(",")
            if v.strip()
        ],
        "branding_icon_url": row.get("branding_icon_url"),
        "enabled": bool(row.get("enabled")),
        "version": int(row.get("version") or 1),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _serialise_device(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "device_uid": row.get("device_uid"),
        "company_id": row.get("company_id"),
        "asset_id": row.get("asset_id"),
        "hostname": row.get("hostname"),
        "os": row.get("os"),
        "os_version": row.get("os_version"),
        "console_user": row.get("console_user"),
        "last_ip": row.get("last_ip"),
        "last_seen_utc": row.get("last_seen_utc"),
        "status": row.get("status"),
        "agent_version": row.get("agent_version"),
        "auth_token_prefix": row.get("auth_token_prefix"),
    }


def room_accessible_to_device(room: dict[str, Any] | None, device: dict[str, Any]) -> bool:
    """Return whether a tray ``device`` may open popup chat for ``room``.

    The room must belong to the device's company and be linked to this
    device.
    """

    if not room:
        return False
    try:
        device_company = int(device.get("company_id") or 0)
        room_company = int(room.get("company_id") or 0)
    except (TypeError, ValueError):
        return False
    if not device_company or room_company != device_company:
        return False
    # Only rooms bound to this device: portal chats with no device are other
    # people's conversations, and room IDs are easy to guess.
    room_device = room.get("tray_device_id")
    if room_device is None:
        return False
    try:
        return int(room_device) == int(device.get("id") or 0)
    except (TypeError, ValueError):
        return False


async def _attach_room_to_device(room_id: int, device_id: int) -> None:
    """Set the ``tray_device_id`` link on ``chat_rooms``.

    This is implemented here (rather than in chat_repo) because the column
    is owned by the tray feature and is nullable for non-tray rooms.
    """
    from app.core.database import db

    placeholder = "?" if db.is_sqlite() else "%s"
    try:
        # Backend placeholder token is selected from the active DB adapter; both values stay bound.
        await db.execute(
            f"UPDATE chat_rooms SET tray_device_id = {placeholder} "  # nosec B608
            f"WHERE id = {placeholder}",
            (device_id, room_id),
        )
    except Exception as exc:  # pragma: no cover - defensive
        log_error(
            "Failed to link chat room to tray device", room_id=room_id, error=str(exc)
        )


# ---------------------------------------------------------------------------
# Phase 5 – Auto-update version endpoint
# ---------------------------------------------------------------------------


# Assigns a device to a rollout cohort.
_rollout_bucket = tray_service.rollout_bucket


# An update pushed from the portal is honoured by the version check the
# device makes within this window of the command being delivered.
_PUSHED_UPDATE_WINDOW = timedelta(minutes=30)

_TRAY_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)")


def _tray_version_key(value: Any) -> tuple[int, ...] | None:
    match = _TRAY_VERSION_RE.match(str(value or "").strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _is_newer_tray_version(candidate: Any, current: Any) -> bool:
    candidate_key = _tray_version_key(candidate)
    if candidate_key is None:
        return False
    current_key = _tray_version_key(current)
    if current_key is None:
        return True
    width = max(len(candidate_key), len(current_key))
    candidate_key += (0,) * (width - len(candidate_key))
    current_key += (0,) * (width - len(current_key))
    return candidate_key > current_key


async def _device_from_auth_header(request: Request) -> dict[str, Any] | None:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return None
    raw_token = auth_header.split(" ", 1)[1].strip()
    if not raw_token:
        return None
    return await tray_repo.get_device_by_auth_hash(tray_service.hash_token(raw_token))


def _cached_installer_for(request: Request, agent_os: str) -> dict[str, Any] | None:
    """Return the installer this server has cached for ``agent_os``, if any."""

    from app.services import tray_deployment

    portal_url = tray_deployment.resolve_portal_url(request)
    for installer in tray_installer.cached_server_installers(portal_url):
        if installer.get("platform") == agent_os:
            return installer
    return None


@router.get(
    "/chat-app",
    response_model=TrayChatAppResponse,
    summary="Find the chat app build to install",
    responses={404: {"description": "No signed chat app is cached on this server"}},
)
async def get_tray_chat_app(
    os_name: str = Query("windows", alias="os", max_length=20, description="windows or darwin"),
    arch: str = Query("amd64", max_length=20, description="amd64 or arm64"),
    _device: dict = Depends(get_current_tray_device),
) -> TrayChatAppResponse:
    """Device-facing endpoint used by the Windows and macOS tray service.

    The installers do not include the chat app. Devices with chat
    enabled download it from ``download_path`` and verify its release
    signature before installing it.
    """
    chat_app = await asyncio.to_thread(tray_installer.cached_chat_app, os_name, arch)
    if chat_app is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No chat app is available"
        )
    return TrayChatAppResponse(**chat_app)


@router.get(
    "/version",
    summary="Check the latest available tray installer version",
    tags=["Tray App"],
)
async def get_tray_version(request: Request) -> JSONResponse:
    """Device-facing endpoint; polled on a jittered ~6-hour timer.

    Returns the version the calling device should install.  When the
    newest published version has ``rollout_percent < 100`` (a staged
    rollout) the server uses the device's auth token to look up its
    ``device_uid`` and places it in a deterministic bucket
    ``crc32(device_uid) % 100``.  Devices whose bucket ≥
    ``rollout_percent`` are held back and receive the previous fully-
    rolled-out (``rollout_percent = 100``) version instead, spreading
    downloads across the fleet and avoiding a thundering-herd effect.

    When an admin has just pushed an ``update`` command to the device, the
    check also considers the tray release cached on this server, the same
    release the portal compares devices against to mark them outdated. A
    pushed update therefore installs that release even when it has not been
    published as a version here, or the published version is older.

    Devices that are not authenticated (no Authorization header) are always
    served the latest version.
    """
    agent_os = request.headers.get("X-Tray-OS", "all").lower()
    device = await _device_from_auth_header(request)

    row = await tray_repo.get_latest_tray_version(agent_os)
    if not row and agent_os != "linux":
        row = await tray_repo.get_latest_tray_version("all")

    rollout_percent = int(row.get("rollout_percent") or 100) if row else 100

    # When the newest version is not fully rolled out, check whether this
    # device falls within the rollout cohort.
    if row and rollout_percent < 100 and device:
        device_uid = str(device.get("device_uid", ""))
        if device_uid and _rollout_bucket(device_uid) >= rollout_percent:
            # This device is outside the current rollout window — serve the
            # most recent fully-rolled-out version instead.
            fallback = await tray_repo.get_stable_tray_version(agent_os)
            if not fallback and agent_os != "linux":
                fallback = await tray_repo.get_stable_tray_version("all")
            if fallback:
                row = fallback

    if device:
        since = datetime.now(timezone.utc).replace(tzinfo=None) - _PUSHED_UPDATE_WINDOW
        pushed = await tray_repo.get_recent_delivered_command(
            int(device["id"]), "update", since=since
        )
        if pushed:
            installer = _cached_installer_for(request, agent_os)
            if installer and (
                not row or _is_newer_tray_version(installer["version"], row.get("version"))
            ):
                row = {**installer, "required": False}
            await tray_repo.mark_command_completed(int(pushed["id"]))
            log_info(
                "Tray device checked for a pushed update",
                device_uid=device.get("device_uid"),
                command_id=pushed.get("id"),
                current_version=device.get("agent_version"),
                offered_version=row.get("version") if row else None,
            )

    if not row:
        return JSONResponse(
            {"version": "0.0.0", "download_url": None, "required": False}
        )

    return JSONResponse(
        {
            "version": row["version"],
            "download_url": row.get("download_url"),
            "required": bool(row.get("required")),
            "sha256": row.get("sha256"),
            "signature": row.get("signature")
            or tray_installer.cached_installer_signature(row.get("sha256")),
        }
    )


# ---------------------------------------------------------------------------
# Phase 5 – Diagnostics upload
# ---------------------------------------------------------------------------


@router.post(
    "/{device_uid}/diagnostics",
    summary="Upload a diagnostic log bundle from the tray service",
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_diagnostics(
    device_uid: str,
    request: Request,
    device: dict = Depends(get_current_tray_device),
) -> JSONResponse:
    """Accept a ZIP bundle of tray service logs uploaded by the client.

    * Capped at 20 MB.
    * Stored to the ``tray_diagnostics`` table with a path under the
      configured media directory.
    * Viewable from the admin Diagnostics page.
    """
    import os
    import uuid as _uuid

    MAX_SIZE = 20 * 1024 * 1024  # 20 MB

    content_type = request.headers.get("content-type", "application/zip")
    body = await request.body()
    if len(body) > MAX_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Diagnostic bundle exceeds {MAX_SIZE // 1024 // 1024} MB limit.",
        )

    # Determine storage path.
    media_root = _settings.media_root if hasattr(_settings, "media_root") else "media"
    diag_dir = os.path.join(str(media_root), "tray_diagnostics")
    os.makedirs(diag_dir, exist_ok=True)
    device_uid_value = device.get("device_uid")
    raw_device_uid = device_uid_value if device_uid_value is not None else device_uid
    safe_device_uid = tray_service.normalise_device_uid(raw_device_uid)
    filename = f"{safe_device_uid}_{_uuid.uuid4().hex}.zip"
    diag_root = os.path.realpath(diag_dir)
    stored_path = os.path.realpath(os.path.join(diag_root, filename))
    if not stored_path.startswith(diag_root + os.sep):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid device identifier.")
    with open(stored_path, "wb") as f:
        f.write(body)

    await tray_repo.save_diagnostic(
        device_id=int(device["id"]),
        filename=filename,
        content_type=content_type,
        size_bytes=len(body),
        stored_path=stored_path,
    )
    log_info(
        "Tray diagnostic bundle received",
        device_uid=device_uid,
        size=len(body),
    )
    return JSONResponse({"accepted": True, "filename": filename})


# ---------------------------------------------------------------------------
# Phase 5 – Admin: diagnostics list
# ---------------------------------------------------------------------------


@router.get(
    "/admin/diagnostics",
    summary="List uploaded diagnostic bundles",
)
async def admin_list_diagnostics(
    device_id: int | None = None,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    rows = await tray_repo.list_diagnostics(device_id=device_id)
    return JSONResponse(
        [
            {
                "id": int(r["id"]),
                "device_id": int(r["device_id"]),
                "device_uid": r.get("device_uid"),
                "hostname": r.get("hostname"),
                "filename": r["filename"],
                "size_bytes": int(r.get("size_bytes") or 0),
                "uploaded_at": (
                    r["uploaded_at"].isoformat()
                    if hasattr(r.get("uploaded_at"), "isoformat")
                    else str(r.get("uploaded_at"))
                ),
            }
            for r in rows
        ]
    )


# ---------------------------------------------------------------------------
# Phase 5 – Admin: publish a new tray version
# ---------------------------------------------------------------------------


@router.post(
    "/admin/versions",
    summary="Publish a new tray installer version",
    status_code=status.HTTP_201_CREATED,
)
async def admin_publish_version(
    request: Request,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    body = await request.json()
    version = str(body.get("version", "")).strip()
    platform = str(body.get("platform", "all")).strip().lower()
    download_url = str(body.get("download_url", "")).strip()
    required = bool(body.get("required", False))
    release_notes = body.get("release_notes")
    rollout_percent = int(body.get("rollout_percent", 100))
    rollout_percent = max(1, min(100, rollout_percent))
    sha256 = str(body.get("sha256") or "").strip().lower() or None

    if not version or not download_url:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="version and download_url are required.",
        )
    if sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="sha256 must be a 64-character hex digest.",
        )
    # When the published installer is one the server downloaded and cached
    # from GitHub Releases, attach the digest of the exact cached bytes so
    # devices can verify the download before executing it.
    if sha256 is None:
        sha256 = tray_installer.cached_installer_sha256(download_url)

    await tray_repo.publish_tray_version(
        version=version,
        platform=platform,
        download_url=download_url,
        required=required,
        release_notes=release_notes,
        published_by_user_id=int(current_user["id"]),
        rollout_percent=rollout_percent,
        sha256=sha256,
    )
    return JSONResponse(
        {"published": True, "version": version, "rollout_percent": rollout_percent}
    )


@router.patch(
    "/admin/versions/{version_id}/rollout",
    summary="Update the rollout percentage for a published tray version",
)
async def admin_update_version_rollout(
    version_id: int,
    request: Request,
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    """Incrementally widen (or reduce) the staged rollout for a version.

    Send ``{"rollout_percent": <1–100>}`` to update the percentage of
    the device fleet that will receive this version on their next poll.
    """
    body = await request.json()
    rollout_percent = int(body.get("rollout_percent", 100))
    rollout_percent = max(1, min(100, rollout_percent))
    await tray_repo.update_tray_version_rollout(
        version_id, rollout_percent=rollout_percent
    )
    return JSONResponse(
        {"updated": True, "version_id": version_id, "rollout_percent": rollout_percent}
    )


@router.get(
    "/admin/versions",
    summary="List published tray installer versions",
)
async def admin_list_versions(
    current_user: dict = Depends(require_super_admin),
) -> JSONResponse:
    rows = await tray_repo.list_tray_versions()
    total_devices = await tray_repo.count_active_devices()
    device_counts = await tray_repo.count_devices_by_version()
    result = []
    for r in rows:
        devices_on_version = device_counts.get((str(r["version"]), str(r["platform"])), 0)
        rollout_start = r.get("rollout_start_at")
        result.append(
            {
                "id": int(r["id"]),
                "version": r["version"],
                "platform": r["platform"],
                "download_url": r["download_url"],
                "required": bool(r.get("required")),
                "enabled": bool(r.get("enabled")),
                "rollout_percent": int(r.get("rollout_percent") or 100),
                "rollout_start_at": (
                    rollout_start.isoformat()
                    if hasattr(rollout_start, "isoformat")
                    else str(rollout_start)
                    if rollout_start
                    else None
                ),
                "devices_on_version": devices_on_version,
                "total_devices": total_devices,
                "published_at": (
                    r["published_at"].isoformat()
                    if hasattr(r.get("published_at"), "isoformat")
                    else str(r.get("published_at"))
                ),
            }
        )
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# Phase 6 – Push notification to device
# ---------------------------------------------------------------------------


@router.post(
    "/{device_uid}/notify",
    summary="Push a notification to a connected tray device (Phase 6)",
    status_code=status.HTTP_200_OK,
)
async def push_notification_to_device(
    device_uid: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> JSONResponse:
    """Send an OS notification to a tray device's UI agent.

    Requires the technician / super admin to be authenticated.
    The device must be active and connected (or the message is queued
    in ``tray_command_log`` for delivery on next WS reconnect —
    full queuing is Phase 5.2).
    """
    if not (
        current_user.get("is_super_admin") or current_user.get("is_helpdesk_technician")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Helpdesk access required."
        )

    device = await tray_repo.get_device_by_uid(device_uid)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Device not found."
        )
    if device.get("status") != "active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Device is not active."
        )

    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Send a JSON object."
        )
    title = str(body.get("title", "MyPortal")).strip()[:200]
    notification_body = str(body.get("body", "")).strip()[:1000]

    payload = {
        "type": "show_notification",
        "payload": {"title": title, "body": notification_body},
    }
    delivered = await tray_service.send_to_device(device_uid, payload)
    await tray_repo.log_command(
        device_id=int(device["id"]),
        command="show_notification",
        payload_json=json.dumps(payload),
        initiated_by_user_id=int(current_user["id"]),
        status="delivered" if delivered else "queued",
    )
    return JSONResponse(
        {
            "delivered": delivered,
        }
    )


@router.post(
    "/{device_uid}/troubleshoot",
    response_model=TrayTroubleshootResponse,
    summary="Run the AI troubleshooting agent on a device (Phase 9)",
)
async def run_troubleshoot(
    device_uid: str,
    payload: TrayTroubleshootRequest,
    current_user: dict = Depends(require_helpdesk_technician),
) -> TrayTroubleshootResponse:
    """Ask a tray device to run the AI troubleshooting agent.

    The device collects the endpoint's recent read-only logs, calls the
    configured LLM for guidance, and reports back to
    ``POST /api/tickets/{ticket_id}/troubleshoot-complete`` which stores the
    result as an internal ticket note plus a log-bundle attachment.

    Requires helpdesk / super-admin access. The target ticket must belong to
    the same company as the device. The command is queued in
    ``tray_command_log`` and pushed live when the device is connected.
    """

    device = await tray_repo.get_device_by_uid(device_uid)
    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Device not found."
        )
    if device.get("status") != "active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Device is not active."
        )

    ticket = await tickets_repo.get_ticket(int(payload.ticket_id))
    if not ticket:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found."
        )
    if not await ai_consent.is_ai_allowed_for_ticket(ticket):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=tray_service.TROUBLESHOOT_AI_OPT_OUT_DETAIL,
        )
    ticket_company_id = ticket.get("company_id")
    if (
        ticket_company_id is not None
        and int(device.get("company_id") or 0) != int(ticket_company_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Ticket does not belong to the device's company.",
        )

    llm = tray_service.build_troubleshoot_llm_config(payload.model)
    if not llm["model"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No LLM model is configured for the AI assistant.",
        )

    troubleshoot_payload = {
        "ticket_id": int(payload.ticket_id),
        "prompt": payload.prompt,
        "llm_base_url": llm["base_url"],
        "llm_model": llm["model"],
        # The provider API key never leaves the server: devices would keep
        # it, and the command log stores this payload.
    }
    command_id, delivered = await tray_service.dispatch_troubleshoot_command(
        device_id=int(device["id"]),
        device_uid=device_uid,
        payload=troubleshoot_payload,
        initiated_by_user_id=int(current_user["id"]),
    )
    await tray_service.add_troubleshoot_requested_note(
        ticket_id=int(payload.ticket_id),
        command_id=command_id,
        delivered=delivered,
        device=device,
        model=llm["model"],
        requested_by=current_user,
    )
    return TrayTroubleshootResponse(
        command_id=command_id,
        device_uid=device_uid,
        ticket_id=int(payload.ticket_id),
        status="delivered" if delivered else "queued",
        delivered=delivered,
        model=llm["model"],
    )


# ---------------------------------------------------------------------------
# Tray chat popup — device-initiated popup chat (Phase 8)
# ---------------------------------------------------------------------------

_CHAT_TOKEN_TTL_SECONDS = 300  # 5 minutes for the one-time URL token
_POPUP_SESSION_COOKIE = "tray_popup"
_POPUP_SESSION_TTL_SECONDS = 7200  # 2-hour session for the popup window


def _build_popup_session_payload(
    *,
    device_id: int,
    room_id: int,
    company_id: int,
    csrf_token: str,
) -> str:
    """Return an encrypted cookie value for the popup chat session."""
    exp = (
        datetime.now(timezone.utc) + timedelta(seconds=_POPUP_SESSION_TTL_SECONDS)
    ).isoformat()
    raw = json.dumps(
        {
            "device_id": device_id,
            "room_id": room_id,
            "company_id": company_id,
            "csrf": csrf_token,
            "exp": exp,
        }
    )
    return encrypt_secret(raw)


def _parse_popup_session(request: Request) -> dict[str, Any] | None:
    """Decode and validate the ``tray_popup`` cookie.

    Returns the payload dict (device_id, room_id, company_id, csrf) or
    ``None`` when the cookie is missing, corrupted, or expired.
    """
    raw = request.cookies.get(_POPUP_SESSION_COOKIE)
    if not raw:
        return None
    try:
        decoded = decrypt_secret(raw, allow_plaintext=False)
        payload = json.loads(decoded)
    except Exception:
        return None
    exp_str = payload.get("exp", "")
    try:
        exp = datetime.fromisoformat(exp_str)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < datetime.now(timezone.utc):
            return None
    except Exception:
        return None
    return payload


@router.post(
    "/device-key",
    response_model=TrayDeviceKeyResponse,
    summary="Register the device's public key (device authenticated)",
    tags=["Tray App"],
    responses={409: {"description": "A different key is already registered for this device"}},
)
async def register_device_key(
    payload: TrayDeviceKeyRequest,
    request: Request,
    device: dict = Depends(get_current_tray_device),
) -> TrayDeviceKeyResponse:
    """Register the Ed25519 public key of a device enrolled by an older
    release. A device can register a key only once: after that its WebSocket
    must sign a challenge with the matching private key, and only a super
    administrator can reset the key (Tray → Devices → Reset key)."""

    try:
        public_key = tray_device_key.normalise_public_key(payload.public_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    device_id = int(device["id"])
    if device.get("public_key") == public_key:
        return TrayDeviceKeyResponse(status="unchanged")
    if device.get("public_key") or not await tray_repo.register_device_public_key(device_id, public_key):
        current = await tray_repo.get_device_by_id(device_id)
        if current and current.get("public_key") == public_key:
            return TrayDeviceKeyResponse(status="unchanged")
        log_warning(
            "Tray device tried to replace its registered key",
            device_id=device_id,
            device_uid=device.get("device_uid"),
        )
        await audit_service.log_action(
            action="tray_device_key_conflict",
            entity_type="tray_device",
            entity_id=device_id,
            user_id=None,
            request=request,
        )
        raise HTTPException(
            status_code=409,
            detail="A different key is already registered for this device. "
            "A super administrator can reset it in MyPortal.",
        )
    await audit_service.log_action(
        action="tray_device_key_registered",
        entity_type="tray_device",
        entity_id=device_id,
        user_id=None,
        request=request,
    )
    log_info("Tray device key registered", device_id=device_id)
    return TrayDeviceKeyResponse(status="registered")


@router.post(
    "/ui-token",
    response_model=TrayUITokenResponse,
    summary="Issue the low-privilege token the tray UI uses (device authenticated)",
    tags=["Tray App"],
)
async def issue_ui_token(
    device: dict = Depends(get_current_tray_device),
) -> TrayUITokenResponse:
    """Issue a new UI token for this device, replacing any earlier one.

    The tray service calls this with the device token and hands the result to
    the tray UI, which runs as the signed-in user. The UI token only opens
    chat, the ticket form, Outlook signatures and menu scripts, so the device
    token can stay readable by SYSTEM/root alone. Re-enrolling the device
    clears the UI token.
    """

    ui_token = tray_service.generate_auth_token()
    await tray_repo.set_device_ui_token(
        int(device["id"]),
        ui_token_hash=tray_service.hash_token(ui_token),
        ui_token_prefix=tray_service.token_prefix(ui_token),
    )
    log_info("Tray UI token issued", device_id=device.get("id"))
    return TrayUITokenResponse(ui_token=ui_token)


@router.post(
    "/chat-token",
    response_model=TrayChatTokenResponse,
    summary="Issue a one-time popup chat token (device authenticated)",
)
async def issue_chat_token(
    request: Request,
    device: dict = Depends(get_tray_ui_device),
) -> TrayChatTokenResponse:
    """Issue a short-lived one-time URL token so the tray client can open
    ``/tray/chat?token=<token>`` in a popup webview without requiring the end
    user to log into the portal manually.

    The optional ``room_id`` JSON body field pre-binds the token to an
    existing chat room (for technician-initiated chats where the room already
    exists).  When omitted, a new room is created when the popup loads.
    """
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}

    room_id: int | None = body.get("room_id") or None
    if room_id is not None:
        room_id = int(room_id)

    # Verify chat is enabled for this device's company.
    company_id: int | None = device.get("company_id")
    if company_id:
        company = await companies_repo.get_company_by_id(int(company_id))
        if not (
            company
            and company.get("tray_chat_enabled", True)
            and _settings.matrix_enabled
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Chat is not enabled for this device",
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Device has no associated company",
        )

    # Explicit room requests come from technician-initiated chats and reply
    # notifications. Never issue a token for a closed/stale room because the
    # popup must not turn that stale launch into a brand-new user chat.
    if room_id is not None:
        requested_room = await chat_repo.get_room(int(room_id))
        if not requested_room or not room_accessible_to_device(requested_room, device):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Chat room not found"
            )
        if requested_room.get("status") != "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Chat room is closed"
            )
    else:
        # When no room was explicitly requested, reconnect to the device's
        # existing open chat room (if any) so the user continues the same
        # conversation. If none exists, the popup may create a user-initiated
        # chat when the tray icon/menu action is used.
        existing = await chat_repo.get_open_room_by_device_id(int(device["id"]))
        if existing:
            room_id = int(existing["id"])

    # Generate the one-time token.
    token = secrets.token_urlsafe(32)
    token_hash = tray_service.hash_token(token)
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
        seconds=_CHAT_TOKEN_TTL_SECONDS
    )
    await tray_repo.create_chat_token(
        device_id=int(device["id"]),
        token_hash=token_hash,
        room_id=room_id,
        expires_at=expires_at,
    )

    portal_url = (_settings.public_base_url or "").rstrip("/")
    room_param = f"&room={room_id}" if room_id else ""
    chat_url = f"{portal_url}/tray/chat?token={token}{room_param}"

    log_info(
        "Tray chat token issued",
        device_uid=device.get("device_uid"),
        device_id=device.get("id"),
        room_id=room_id,
    )
    return TrayChatTokenResponse(
        token=token,
        expires_in=_CHAT_TOKEN_TTL_SECONDS,
        chat_url=chat_url,
    )


@router.get(
    "/popup-chat/{room_id}",
    summary="Get chat room state for the popup (popup-session cookie auth)",
)
async def popup_chat_get_room(
    request: Request,
    room_id: int,
) -> JSONResponse:
    """Return the chat room details and messages for the popup window.

    Authenticated by the ``tray_popup`` encrypted session cookie set when
    ``GET /tray/chat?token=...`` is visited.
    """
    session = await _require_popup_room_session(request, room_id)

    room = await chat_repo.get_room(room_id)
    if not room:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Room not found"
        )

    messages = await chat_repo.get_messages(room_id, limit=50)
    messages = [chat_media.popup_message_view(message) for message in messages]

    return JSONResponse(
        {
            "room": _serialise_popup_chat_value(dict(room)),
            "messages": _serialise_popup_chat_value(messages),
            "csrf_token": session.get("csrf"),
        }
    )


async def _after_popup_chat_message(
    *,
    room: dict[str, Any],
    room_id: int,
    msg: dict[str, Any],
    sent_at: datetime,
    text: str,
) -> dict[str, Any]:
    """Run the follow-up work for a message sent from the tray chat window.

    Updates the room, wakes the waiting assistant, mirrors the message to a
    linked ticket, refreshes portal viewers and sends ntfy notifications.
    Returns the JSON-ready message for the chat window.
    """
    await chat_repo.update_room(room_id, last_message_at=sent_at, updated_at=sent_at)
    await matrix_ai_waiting_assistant.handle_user_message(room_id, sent_at, text)

    try:
        await chat_ticket_sync.sync_chat_message_to_ticket(
            room=room,
            message=msg,
            author_id=None,
        )
    except Exception as exc:
        log_error(
            "popup_chat_send_message: failed to sync chat message to linked ticket",
            room_id=room_id,
            error=str(exc),
        )

    # Notify portal users of new message.
    try:
        from app.services.realtime import refresh_notifier

        await refresh_notifier.broadcast_refresh(
            topics=[f"chat:room:{room_id}"],
            data={
                "message": {
                    k: (v.isoformat() if isinstance(v, datetime) else v)
                    for k, v in msg.items()
                },
                "room_id": room_id,
            },
        )
    except Exception as exc:
        log_error(
            "popup_chat_send_message: failed to broadcast refresh",
            room_id=room_id,
            error=str(exc),
        )

    msg_data = {
        k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in msg.items()
    }
    await chat_ntfy_notifications.notify_chat_reply(
        room=room, message=msg_data, actor=None
    )

    return _serialise_popup_chat_value(chat_media.popup_message_view(msg))


@router.post(
    "/popup-chat/{room_id}/messages",
    summary="Send a chat message from the popup (popup-session cookie auth)",
)
async def popup_chat_send_message(
    request: Request,
    room_id: int,
) -> JSONResponse:
    """Send a message from the popup chat window.

    Authenticated by the ``tray_popup`` session cookie and the CSRF token
    that was embedded in the popup page.
    """
    session = await _require_popup_room_session(request, room_id)

    # Validate CSRF token from the X-Tray-CSRF header.
    csrf_header = request.headers.get("X-Tray-CSRF", "")
    if not secrets.compare_digest(csrf_header, session.get("csrf", "")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="CSRF validation failed"
        )

    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body"
        )

    message_body = str(body.get("body", "")).strip()
    if not message_body:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Message body is required"
        )
    if len(message_body) > 65535:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Message too long"
        )

    room = await chat_repo.get_room(room_id)
    if not room:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Room not found"
        )
    if room.get("status") != "open":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Chat room is closed"
        )

    device_id: int = int(session["device_id"])
    device = await tray_repo.get_device_by_id(device_id)
    hostname = (device or {}).get("hostname") or "Tray Device"

    # Send via Matrix if available.
    matrix_event_id: str | None = None
    matrix_room_id = room.get("matrix_room_id") or ""
    if matrix_room_id and _settings.matrix_enabled:
        try:
            event = await matrix_service.send_message(
                room_id=matrix_room_id,
                body=message_body,
                sender_display_name=hostname,
            )
            matrix_event_id = event.get("event_id")
        except Exception as exc:
            log_error("popup_chat_send_message: Matrix send failed", error=str(exc))

    sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
    msg = await chat_repo.add_message(
        room_id=room_id,
        matrix_event_id=matrix_event_id,
        sender_matrix_id=f"@tray-device-{device_id}:tray",
        body=message_body,
        sender_user_id=None,
        sender_display_name=hostname,
        sent_at=sent_at,
    )
    msg_data = await _after_popup_chat_message(
        room=room, room_id=room_id, msg=msg, sent_at=sent_at, text=message_body
    )

    return JSONResponse(
        msg_data,
        status_code=status.HTTP_201_CREATED,
    )


async def _require_popup_room_session(request: Request, room_id: int) -> dict[str, Any]:
    """Return the popup session for ``room_id`` while its device is still active.

    The cookie lasts two hours, so revoking the device must end it too.
    """
    session = _parse_popup_session(request)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid popup session"
        )
    if session.get("room_id") != room_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Room mismatch"
        )
    try:
        device_id = int(session.get("device_id") or 0)
    except (TypeError, ValueError):
        device_id = 0
    device = await tray_repo.get_device_by_id(device_id) if device_id else None
    if not device or device.get("status") != "active":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid popup session"
        )
    return session


async def _read_upload_limited(upload: UploadFile, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Attachments can be up to "
                + str(max_bytes // (1024 * 1024))
                + " MB",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/popup-chat/{room_id}/attachments",
    summary="Send a photo, video or file from the popup (popup-session cookie auth)",
    status_code=status.HTTP_201_CREATED,
)
async def popup_chat_send_attachment(
    request: Request,
    room_id: int,
    file: UploadFile = File(..., description="The photo, video or file to send"),
) -> JSONResponse:
    """Upload an attachment to the chat server and post it to the room.

    Authenticated by the ``tray_popup`` session cookie and the ``X-Tray-CSRF``
    header.  Attachments are stored in the Matrix media repository so that
    technicians receive them in their Matrix client like any other photo or
    file.
    """
    session = await _require_popup_room_session(request, room_id)
    csrf_header = request.headers.get("X-Tray-CSRF", "")
    if not secrets.compare_digest(csrf_header, session.get("csrf", "")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="CSRF validation failed"
        )

    room = await chat_repo.get_room(room_id)
    if not room:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Room not found"
        )
    if room.get("status") != "open":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Chat room is closed"
        )
    matrix_room_id = room.get("matrix_room_id") or ""
    if not (matrix_room_id and _settings.matrix_enabled):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Attachments are not available for this chat",
        )

    data = await _read_upload_limited(file, chat_media.MAX_UPLOAD_BYTES)
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="The file is empty"
        )
    filename = chat_media.clean_filename(file.filename)
    mimetype = chat_media.clean_mimetype(file.content_type) or "application/octet-stream"
    msgtype = chat_media.msgtype_for_mimetype(mimetype)
    info: dict[str, Any] = {"mimetype": mimetype, "size": len(data)}

    try:
        content_uri = await matrix_service.upload_media(
            data, content_type=mimetype, filename=filename
        )
        event = await matrix_service.send_media_message(
            matrix_room_id,
            msgtype=msgtype,
            filename=filename,
            content_uri=content_uri,
            info=info,
        )
    except (matrix_service.MatrixError, matrix_service.MatrixConfigError) as exc:
        log_error(
            "popup_chat_send_attachment: Matrix upload failed",
            room_id=room_id,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The attachment could not be sent. Please try again.",
        ) from exc

    device_id = int(session["device_id"])
    device = await tray_repo.get_device_by_id(device_id)
    hostname = (device or {}).get("hostname") or "Tray Device"
    sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
    msg = await chat_repo.add_message(
        room_id=room_id,
        matrix_event_id=event.get("event_id"),
        sender_matrix_id=f"@tray-device-{device_id}:tray",
        body=filename,
        msgtype=msgtype,
        sender_user_id=None,
        sender_display_name=hostname,
        sent_at=sent_at,
        media_json=chat_media.dump_media({"url": content_uri, "filename": filename, **info}),
    )
    msg_data = await _after_popup_chat_message(
        room=room, room_id=room_id, msg=msg, sent_at=sent_at, text=filename
    )
    return JSONResponse(msg_data, status_code=status.HTTP_201_CREATED)


@router.get(
    "/popup-chat/{room_id}/messages/{message_id}/media",
    summary="Download a chat attachment for the popup (popup-session cookie auth)",
)
async def popup_chat_get_media(
    request: Request,
    room_id: int,
    message_id: int,
    download: bool = Query(False, description="Save the file instead of showing it"),
) -> Response:
    """Relay a photo, video or file from the chat server to the chat window.

    Only attachments of messages in the popup session's own room are served.
    Types that are not safe to show inline are always sent as downloads.
    """
    await _require_popup_room_session(request, room_id)
    message = await chat_repo.get_room_message(room_id, message_id)
    public = chat_media.public_media(message or {}, media_url="")
    media = chat_media.load_media(message or {})
    if not message or not public or not media or public.get("kind") == "location":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found"
        )

    try:
        data, served_type = await matrix_service.download_media(
            str(media.get("url") or ""), max_bytes=chat_media.MAX_DOWNLOAD_BYTES
        )
    except matrix_service.MatrixMediaTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="This attachment is too large to open here",
        ) from exc
    except (matrix_service.MatrixError, matrix_service.MatrixConfigError) as exc:
        log_error(
            "popup_chat_get_media: Matrix download failed",
            room_id=room_id,
            message_id=message_id,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The attachment could not be loaded",
        ) from exc

    mimetype = public.get("mimetype") or chat_media.clean_mimetype(served_type)
    inline = not download and chat_media.inline_mimetype(mimetype)
    filename = str(public.get("filename") or "attachment")
    ascii_name = filename.encode("ascii", "ignore").decode().replace('"', "") or "attachment"
    disposition = (
        ("inline" if inline else "attachment")
        + '; filename="'
        + ascii_name
        + "\"; filename*=UTF-8''"
        + quote(filename, safe="")
    )
    return Response(
        content=data,
        media_type=mimetype if inline else "application/octet-stream",
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )
