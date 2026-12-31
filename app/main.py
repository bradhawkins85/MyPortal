from __future__ import annotations

import asyncio
import base64
import hashlib
from importlib import import_module
import json
import re
import secrets
import sys
from contextlib import suppress
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from decimal import Decimal
from html import escape
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, quote, unquote_to_bytes, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.services.monitored_http import monitored_client
from app.services.incoming_webhooks import IncomingWebhookMonitorMiddleware
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from itsdangerous import BadSignature
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, MutableHeaders, URL
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from http import HTTPStatus

from app.api.routes import (
    agent,
    ai_quality as ai_quality_routes,
    api_keys,
    asset_custom_fields,
    ticket_custom_fields as ticket_custom_fields_api,
    audit_logs,
    auth,
    automations as automations_api,
    backup_jobs as backup_jobs_api,
    bc5,
    bc11,
    bcp,
    business_continuity_plans as bc_plans_api,
    call_recordings as call_recordings_api,
    click_to_call as click_to_call_api,
    companies,
    company_sso as company_sso_api,
    documentation,
    dashboard as dashboard_api,
    essential8 as essential8_api,
    smb1001 as smb1001_api,
    compliance_checks as compliance_checks_api,
    email_blocklist as email_blocklist_api,
    email_tracking as email_tracking_api,
    feedback,
    forms as forms_api,
    invoices as invoices_api,
    issues as issues_api,
    knowledge_base as knowledge_base_api,
    licenses as licenses_api,
    memberships,
    m365 as m365_api,
    message_templates as message_templates_api,
    modules as modules_api,
    notifications,
    orders as orders_api,
    ports,
    plugins as plugins_api,
    quotes as quotes_api,
    scheduler as scheduler_api,
    roles,
    service_status as service_status_api,
    staff as staff_api,
    subscriptions as subscriptions_api,
    tag_exclusions,
    tag_synonyms,
    cpu_release_dates as cpu_release_dates_api,
    tickets as tickets_api,
    tray as tray_api,
    tray_deployment as tray_deployment_api,
    identity_confirmation,
    unifi_talk as unifi_talk_api,
    unifi_talk_contacts as unifi_talk_contacts_routes,
    users,
    vault as vault_api,
    wol as wol_api,
    system,
    chat as chat_api,
    features as features_api,
    portal_search as portal_search_api,
    defender as defender_api,
)
from app.api.dependencies.auth import is_user_active, require_super_admin
from uuid import uuid4

from app.core.ai_identity import get_agent_name
from app.core.config import get_settings, get_templates_config
from app.core.database import DatabaseTimeoutError, db
from app.core.env_reload import EnvReloader, poll_seconds_from_env
from app.core.event_log_database import event_log_db
from app.core.list_page import DEFAULT_PAGE_SIZE, ListPage, submitted_query
from app.core.local_time import register as register_local_time_helpers
from app.core.request_cache import RequestCacheMiddleware
from app.core.stats_database import stats_db
from app.core.static_assets import CompressedStaticFiles, content_hash, content_hash_for, release_files
from app.core.features import init_registry
from app.core.template_whitespace import StripIndentation
from app.core.legal import LEGAL_POLICIES, LEGAL_POLICIES_CHANGE_SUMMARY, LEGAL_POLICIES_UPDATED
from app.core.plugin_loader import get_plugin_loader, init_plugin_loader
from app.core.logging import configure_logging, log_error, log_info, log_warning
from loguru import logger
from app.repositories import access_activity as access_activity_repo
from app.repositories import audit_logs as audit_repo
from app.repositories import sidebar_preferences as sidebar_preferences_repo
from app.repositories import auth as auth_repo
from app.repositories import assets as assets_repo
from app.repositories import companies as company_repo
from app.repositories import credential_features as credential_feature_repo
from app.repositories import company_memberships as membership_repo
from app.repositories import change_log as change_log_repo
from app.repositories import licenses as license_repo
from app.repositories import license_sku_friendly_names as sku_friendly_repo
from app.repositories import forms as forms_repo
from app.repositories import knowledge_base as knowledge_base_repo
from app.repositories import customer_content_audience as customer_content_audience_repo
from app.repositories import m365 as m365_repo
from app.repositories import notifications as notifications_repo
from app.repositories import chat as chat_repo
from app.repositories import defender as defender_repo
from app.repositories import roles as role_repo
from app.repositories import shop as shop_repo
from app.repositories import cart as cart_repo
from app.repositories import scheduled_tasks as scheduled_tasks_repo
from app.repositories import staff as staff_repo
from app.repositories import tickets as tickets_repo
from app.repositories import rag_index as rag_index_repo
from app.repositories import rag_relationships as rag_relationship_repo
from app.repositories import ticket_attachments as attachments_repo
from app.repositories import ticket_expenses as expenses_repo
from app.repositories import user_companies as user_company_repo
from app.repositories import users as user_repo
from app.services import asset_presence
from app.services import knowledge_base as knowledge_base_service
from app.services import product_images
from app.services import system_update_history
from app.services import system_updates as system_updates_service
from app.services import worker_readiness
from app.security.commerce_permissions import COMMERCE_PERMISSION_FIELDS, commerce_scope
from app.security import action_confirmation, admin_sign_in
from app.security.menu_permissions import (
    build_menu_access_map,
    catalogue_for_api,
    membership_menu_can,
    menu_has_access,
)
from app.repositories import site_settings as site_settings_repo
from app.schemas.llm_usage import LLMCostsUpdate, LLMFeatureTierUpdate, LLMModelPrice
from app.security.cache_control import CacheControlMiddleware
from app.security.client_ip import get_client_ip
from app.security.csrf import CSRFMiddleware
from app.security.encryption import decrypt_secret, encrypt_secret
from app.security.flash import clear_flash, flash_redirect, local_redirect, pop_flash, set_flash
from app.security.ip_whitelist import IPWhitelistMiddleware
from app.security.trusted_networks import (
    TrustedNetworkMiddleware,
    TrustedNetworkPolicy,
    client_ip_seen as trusted_network_client_ip,
    is_trusted_network,
)
from app.security.honeypot import HIDDEN_LINK_TRAP_PATH, HoneypotMiddleware
from app.security.maintenance import MaintenanceMiddleware
from app.security.oauth_state import (
    DISCOVERED_TENANT_MAX_AGE_SECONDS,
    discovered_tenant_serializer,
    oauth_state_serializer,
)
from app.security.profile_access import (
    can_edit_profile_technician_tools as _can_edit_profile_technician_tools,
    require_profile_technician_tools,
)
from app.security.rate_limiter import (
    EndpointRateLimiter,
    EndpointRateLimiterMiddleware,
    RateLimiterMiddleware,
    SimpleRateLimiter,
    path_segment_key,
)
from app.security.session import ensure_datetime
from app.security.request_logger import RequestLoggingMiddleware
from app.security.addin_cors import OutlookAddinCORSMiddleware
from app.security.csp_nonce import TemplateNonce, get_nonce
from app.security.security_headers import SecurityHeadersMiddleware
from app.security.session import session_manager
from app.services.scheduler import scheduler_service, COMMANDS_BY_MODULE
from app.services.component_availability import (
    AvailabilityConfigurationError,
    get_component_availability,
)
from app.services import audit as audit_service
from app.services import background as background_tasks
from app.services import automations as automations_service
from app.services import change_log as change_log_service
from app.services import cron_calendar as cron_calendar_service
from app.services import scheduled_task_slots
from app.services.cron_expression import validate as validate_cron_expression
from app.services.company_domains import is_onmicrosoft_address
from app.services import company_access
from app.services import dashboard as dashboard_service
from app.services import user_m365_contacts as user_m365_contacts_service
from app.services import m365_oauth_transactions
from app.services import rag_relationships as rag_relationship_service
from app.services import m365 as m365_service
from app.services import m365_access_copy as m365_access_copy_service
from app.services import m365_sync_schedule as m365_sync_schedule_service
from app.services.m365_connection_health import build_connection_health
from app.repositories import m365_connections as m365_connection_repo
from app.services import cis_benchmark as cis_benchmark_service
from app.services import m365_best_practices as m365_best_practices_service
from app.services import m365_secure_score as m365_secure_score_service
from app.services import modules as modules_service
from app.services import passkeys as passkeys_service
from app.services import message_templates as message_templates_service
from app.services import labour_types as labour_types_service
from app.services import tickets as tickets_service
from app.services import booking_links as booking_links_service
from app.services import rag_index as rag_index_service
from app.services.rag_permissions import can_access_candidate
from app.services.rag_urls import canonical_source_url
from app.services import webhook_monitor
from app.services import integration_operations as integration_operations_service
from app.services import m365_jobs as m365_jobs_service
from app.services import m365_group_cleanup as m365_group_cleanup_service
from app.services import issues as issues_service
from app.services import security_alerts
from app.services import service_status as service_status_service
from app.services import system_state as system_state_service
from app.services import impersonation as impersonation_service
from app.services import role_switching
from app.services.realtime import ConnectionAccess, refresh_notifier
from app.services.redis import close_redis_client, get_redis_client
from app.services.sanitization import sanitize_rich_text
from app.services import custom_forms

configure_logging()
settings = get_settings()
templates_config = get_templates_config()


async def _new_m365_oauth_state(request: Request, **context: Any) -> str:
    """Create opaque state bound to the current authenticated session."""
    session = await session_manager.load_session(request)
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    transaction_id = await m365_oauth_transactions.create(
        user_id=session.user_id, session_id=session.id, **context
    )
    return oauth_state_serializer.dumps({"transaction_id": transaction_id})


_SSO_TRANSACTION_FLOWS = frozenset({"sso_login", "sso_totp"})


def _decode_m365_oauth_state(request: Request, state: str) -> Any:
    """Verify signed OAuth state once per request; ``None`` when it is invalid."""
    cached = getattr(request.state, "m365_oauth_state", None)
    if isinstance(cached, tuple) and cached[0] == state:
        return cached[1]
    try:
        envelope = oauth_state_serializer.loads(state)
    except BadSignature:
        envelope = None
    request.state.m365_oauth_state = (state, envelope)
    return envelope


def _sso_state_envelope(request: Request, state: str | None) -> dict[str, Any] | None:
    """Return the signed Microsoft sign-in envelope, or ``None`` for other state."""
    if not state:
        return None
    envelope = _decode_m365_oauth_state(request, state)
    if isinstance(envelope, dict) and "sso_transaction_id" in envelope:
        return envelope
    return None


async def _consume_m365_oauth_state(request: Request, state: str | None) -> dict[str, Any] | None:
    """Validate, consume, and bind opaque OAuth state to this live session."""
    if not state:
        return None
    envelope = _decode_m365_oauth_state(request, state)
    # Context-bearing legacy state is intentionally rejected (see service docs).
    transaction_id = envelope.get("transaction_id") if isinstance(envelope, dict) else None
    if not isinstance(transaction_id, str):
        return None
    transaction = await m365_oauth_transactions.consume(transaction_id)
    session = await session_manager.load_session(request)
    if not transaction or session is None:
        return None
    # Sign-in transactions only ever travel in the SSO envelope.
    if transaction.get("flow") in _SSO_TRANSACTION_FLOWS:
        return None
    if int(transaction.get("user_id") or 0) != session.user_id or int(transaction.get("session_id") or 0) != session.id:
        return None
    return transaction
PWA_THEME_COLOR = "#0f172a"
PWA_BACKGROUND_COLOR = "#0f172a"
SHOP_LOW_STOCK_THRESHOLD = 5
_TICKET_DASHBOARD_REFERENCE_TTL_SECONDS = 60
_ticket_dashboard_reference_cache: dict[str, Any] = {
    "expires_at": None,
    "modules": [],
    "companies": [],
    "technicians": [],
    "company_lookup": {},
    "user_lookup": {},
}
_ticket_dashboard_reference_lock = asyncio.Lock()
_matrix_sync_task: asyncio.Task[None] | None = None
_transcript_redaction_task: asyncio.Task[None] | None = None
_learned_redaction_refresh_task: asyncio.Task[None] | None = None
_M365_PROVISION_PKCE_TTL_SECONDS = 600
_m365_provision_pkce_cache: dict[str, tuple[str, datetime]] = {}
_m365_provision_pkce_lock = asyncio.Lock()

_LEGACY_MODULE_EXPORTS = {
    "backup_jobs_service": "app.services.backup_jobs",
    "email_service": "app.services.email",
    "m365_mail_service": "app.services.m365_mail",
    "shop_packages_service": "app.services.shop_packages",
    "shop_repo": "app.repositories.shop",
    "shop_service": "app.services.shop",
    "staff_access_service": "app.services.staff_access",
    "staff_field_config_service": "app.services.staff_field_config",
    "staff_onboarding_workflow_service": "app.services.staff_onboarding_workflows",
    "subscription_shop_integration": "app.services.subscription_shop_integration",
    "subscriptions_repo": "app.repositories.subscriptions",
    "xero_service": "app.services.xero",
}


def __getattr__(name: str) -> Any:
    module_path = _LEGACY_MODULE_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_path)
    globals()[name] = module
    return module


async def _store_m365_provision_code_verifier(verifier: str) -> str:
    """Store a one-time PKCE code verifier for the M365 provision flow."""

    verifier_id = secrets.token_urlsafe(24)
    redis_client = get_redis_client()
    if redis_client is not None:
        await redis_client.setex(
            f"m365:provision:pkce:{verifier_id}",
            _M365_PROVISION_PKCE_TTL_SECONDS,
            verifier,
        )
        return verifier_id

    expires_at = datetime.now(timezone.utc) + timedelta(
        seconds=_M365_PROVISION_PKCE_TTL_SECONDS
    )
    async with _m365_provision_pkce_lock:
        _m365_provision_pkce_cache[verifier_id] = (verifier, expires_at)
    return verifier_id


async def _pop_m365_provision_code_verifier(verifier_id: str | None) -> str | None:
    """Return and remove a previously stored one-time PKCE code verifier."""

    if not verifier_id:
        return None

    redis_client = get_redis_client()
    if redis_client is not None:
        key = f"m365:provision:pkce:{verifier_id}"
        pipeline = redis_client.pipeline()
        pipeline.get(key)
        pipeline.delete(key)
        value, _ = await pipeline.execute()
        if not value:
            return None
        return str(value)

    now = datetime.now(timezone.utc)
    async with _m365_provision_pkce_lock:
        stale_keys = [
            key
            for key, (_, expires_at) in _m365_provision_pkce_cache.items()
            if expires_at <= now
        ]
        for key in stale_keys:
            _m365_provision_pkce_cache.pop(key, None)
        entry = _m365_provision_pkce_cache.pop(verifier_id, None)
    if entry is None:
        return None
    verifier, expires_at = entry
    if expires_at <= now:
        return None
    return verifier

# Load app version for cache busting static files
_APP_VERSION = ""
_version_file = Path(__file__).resolve().parent.parent / "version.txt"
if _version_file.is_file():
    try:
        _APP_VERSION = _version_file.read_text().strip()
    except (OSError, UnicodeError) as exc:
        log_warning(
            "Could not read application version file for static cache busting",
            version_file=str(_version_file),
            error=str(exc),
        )
        _APP_VERSION = ""

_PWA_SERVICE_WORKER_PATH = templates_config.static_path / "service-worker.js"
_RELEASE_POLICY_PATH = Path(__file__).resolve().parent.parent / "release.json"
_RELEASE_HASH_ROOTS = (
    templates_config.static_path,
    Path(__file__).resolve().parent / "templates",
)
# User uploads and cached tray installers live under static/ but are not part
# of a release; hashing them on every manifest poll read the installers in
# full and changed the release digest whenever an installer was refreshed.
_RELEASE_EXCLUDED_STATIC_DIRS = frozenset({"uploads", "tray"})
_PWA_ICON_SOURCES = [
    {
        "src": "/static/logo.svg",
        "sizes": "192x192",
        "type": "image/svg+xml",
        "purpose": "any",
    },
    {
        "src": "/static/logo.svg",
        "sizes": "512x512",
        "type": "image/svg+xml",
        "purpose": "any",
    },
    {
        "src": "/static/logo.svg",
        "sizes": "any",
        "type": "image/svg+xml",
        "purpose": "any maskable",
    },
]


def _random_daily_cron() -> str:
    """Return a randomised daily cron expression (``MM HH * * *``)."""
    return m365_sync_schedule_service.random_daily_cron()


def _build_xero_redirect_uri() -> str:
    """Build Xero OAuth redirect URI using PORTAL_URL setting.

    Delegates to the xero routes module so the logic is defined in one place.
    """
    from app.api.routes.xero import _build_xero_redirect_uri as _xero_uri

    return _xero_uri()


def _serialise_for_json(value: Any) -> Any:
    """Convert mappings and sequences to JSON-safe primitives for templates."""

    if isinstance(value, datetime):
        target = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return target.astimezone(timezone.utc).isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {key: _serialise_for_json(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_serialise_for_json(item) for item in value]
    return value
tags_metadata = [
    {
        "name": "API Keys",
        "description": "Super-admin management of API credentials with usage telemetry.",
    },
    {
        "name": "Assets",
        "description": "Device inventory, warranty status, and Syncro asset synchronisation endpoints.",
    },
    {"name": "Audit Logs", "description": "Structured audit trail of privileged actions."},
    {"name": "Auth", "description": "Authentication, registration, and session management."},
    {
        "name": "Automations",
        "description": "Workflow automations combining scheduling, event triggers, and module actions.",
    },
    {
        "name": "Business Continuity (BC5)",
        "description": "Comprehensive BC planning API with templates, plans, versions, workflows, attachments, and exports. Implements RBAC with viewer, editor, approver, and admin roles.",
    },
    {
        "name": "ChatGPT MCP",
        "description": "Expose secure Model Context Protocol tooling for ChatGPT ticket triage and updates.",
    },
    {"name": "Companies", "description": "Company catalogue and membership management."},
    {
        "name": "Forms",
        "description": "Custom form builder, field/access management, and ticket-generating submissions.",
    },
    {
        "name": "Integration Modules",
        "description": "Manage external module credentials for Ollama, SMTP, TacticalRMM, ntfy, and ChatGPT MCP.",
    },
    {"name": "Invoices", "description": "Invoice catalogue, status tracking, and reconciliation APIs."},
    {
        "name": "Knowledge Base",
        "description": "Permission-scoped articles with Ollama-assisted semantic search.",
    },
    {
        "name": "Agent",
        "description": "AI-assisted portal agent powered by the Ollama module with permission-aware context.",
    },
    {
        "name": "Licenses",
        "description": "Software license catalogue, assignments, and ordering workflows.",
    },
    {
        "name": "Memberships",
        "description": "Company membership workflows with approval tracking.",
    },
    {
        "name": "Message Templates",
        "description": "Reusable email and message bodies for automations and integrations.",
    },
    {"name": "Notifications", "description": "System-wide and user-specific notification feeds."},
    {"name": "Office365", "description": "Microsoft 365 credential management and synchronisation APIs."},
    {"name": "Ports", "description": "Port catalogue, document storage, and pricing workflow APIs."},
    {"name": "Roles", "description": "Role definitions and access controls."},
    {"name": "Shop", "description": "Product catalogue management and visibility controls."},
    {
        "name": "Shop Packages",
        "description": "Pre-built bundles of products designed to simplify repeat ordering workflows.",
    },
    {
        "name": "Staff",
        "description": "Staff directory management, Syncro contact synchronisation, and verification workflows.",
    },
    {
        "name": "System",
        "description": "Administrative system controls and realtime refresh notifications.",
    },
    {
        "name": "Tickets",
        "description": "Ticketing workspace with replies, watchers, and module-aligned categorisation.",
    },
    {
        "name": "Users",
        "description": "User administration, profile management, and self-service endpoints.",
    },
]

# Human-readable labels for scheduled task commands used when auto-generating task names.
TASK_COMMAND_LABELS: dict[str, str] = {
    "update_mac_vendors": "Update MAC vendor list",
    "update_chocolatey_catalog": "Update Chocolatey app list",
    "sync_staff": "Sync staff directory",
    "sync_m365_data": "Sync Microsoft 365 data (legacy)",
    "sync_m365_licenses": "Sync Microsoft 365 licenses",
    "sync_m365_contacts": "Sync Microsoft 365 contacts",
    "sync_m365_mailboxes": "Sync Microsoft 365 mailboxes",
    "refresh_m365_consent_status": "Refresh Microsoft 365 consent status",
    "sync_to_xero": "Sync to Xero",
    "sync_to_xero_auto_send": "Sync to Xero (Auto Send)",
    "generate_invoice": "Generate Invoice",
    "process_subscription_renewals": "Process subscription renewals",
    "unbill_time_entries": "Un-Bill Time Entries",
    "send_price_change_notifications": "Send Price Change Notification",
    "create_scheduled_ticket": "Create scheduled ticket",
    "sync_recordings": "Sync call recordings",
    "sync_unifi_talk_recordings": "Sync Unifi Talk recordings",
    "sync_unifi_talk_contacts": "Sync Unifi Talk contacts",
    "queue_transcriptions": "Queue transcriptions",
    "process_transcription": "Process transcription",
    "sync_huntress": "Sync Huntress data",
    "lookup_asset_warranties": "Look up asset warranties",
    "lookup_cpu_release_dates": "Estimate asset ages from CPU launch dates",
    "update_tray_icon_installer": "Update Tray Icon Installer",
    "rag_index_start": "RAG start indexing",
    "rag_index_stop": "RAG stop indexing",
    "rag_matching_pause": "RAG pause matching",
    "rag_matching_resume": "RAG resume matching",
    "rag_cleanup_stale_matches": "RAG cleanup stale matches",
    "sync_tactical_assets": "Sync Tactical RMM assets",
    "system_update": "Update MyPortal system",
    "update_products": "Update Shop Products",
    "update_stock_feed": "Update Shop Stock Feed",
    "refresh_website_checks": "Refresh website checks",
    "refresh_dns_records": "Refresh DNS records",
}


def _scheduled_task_command_label(command: str) -> str:
    """Return a friendly display label for a scheduled task command."""
    if command in TASK_COMMAND_LABELS:
        return TASK_COMMAND_LABELS[command]
    if command.startswith("m365_mail_sync:"):
        account_id = command.partition(":")[2]
        return f"Sync Microsoft 365 mailbox {account_id}"
    return command.replace("_", " ").replace(":", " ").strip().title()


_TASK_COMMAND_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Microsoft 365", ("sync_m365_", "refresh_m365_", "m365_mail_sync:")),
    ("Staff and assets", (
        "sync_staff", "sync_assets", "sync_tactical_assets", "update_mac_vendors",
        "lookup_asset_warranties", "lookup_cpu_release_dates", "update_chocolatey_catalog",
    )),
    ("Billing and Xero", (
        "sync_to_xero", "generate_invoice", "unbill_time_entries",
        "send_price_change_notifications", "process_subscription_renewals",
    )),
    ("Tickets", ("create_scheduled_ticket",)),
    ("Calls and transcription", (
        "sync_recordings", "sync_unifi_talk_recordings", "sync_unifi_talk_contacts", "queue_transcriptions", "process_transcription",
    )),
    ("AI knowledge", ("rag_",)),
    ("Security and monitoring", (
        "sync_huntress", "refresh_website_checks", "refresh_dns_records",
    )),
)


def _scheduled_task_command_group(command: str) -> str:
    """Return the plain-language category a scheduled task command belongs to."""
    for group, prefixes in _TASK_COMMAND_GROUPS:
        if command.startswith(prefixes):
            return group
    return "Maintenance"

app = FastAPI(
    title=settings.app_name,
    description=(
        "Customer portal API exposing authentication, company administration, port catalogue, "
        "and pricing workflow capabilities."
    ),
    docs_url=None,
    openapi_url=None,
    openapi_tags=tags_metadata,
)


@app.on_event("startup")
async def _load_message_template_cache() -> None:
    try:
        await message_templates_service.preload_cache()
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.error("Failed to preload message templates", error=str(exc))
    try:
        from app.services import holidays as holidays_service

        await holidays_service.refresh_cache()
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.error("Failed to preload holidays", error=str(exc))


@app.on_event("startup")
async def _start_refresh_notifier() -> None:
    try:
        await refresh_notifier.start(redis_client=get_redis_client())
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.error("Failed to initialise refresh notifier", error=str(exc))


@app.on_event("shutdown")
async def _shutdown_integrations() -> None:
    await refresh_notifier.stop()
    await close_redis_client()

SWAGGER_UI_PATH = settings.swagger_ui_url or "/docs"
PROTECTED_OPENAPI_PATH = "/internal/openapi.json"


# Configure CORS with security-first defaults
# If ALLOWED_ORIGINS is not configured, only allow same-origin requests (empty list)
allowed_origins = [origin.strip() for origin in settings.allowed_origins.split(",") if origin.strip()] if settings.allowed_origins else []

# Log warning if wildcard CORS is detected (should never happen with current config)
if "*" in allowed_origins:
    logger.warning(
        "SECURITY WARNING: Wildcard CORS origin (*) detected. "
        "This allows any website to make requests to this API. "
        "Configure ALLOWED_ORIGINS in .env for production use."
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    # Restrict to the specific headers the portal actually uses. Using ``*``
    # together with ``allow_credentials=True`` is permissive and hides bugs
    # where the browser would otherwise reject a cross-origin request.
    allow_headers=[
        "Accept",
        "Accept-Language",
        "Authorization",
        "Cache-Control",
        "Content-Language",
        "Content-Type",
        "If-Match",
        "If-None-Match",
        "X-API-Key",
        "X-CSRF-Token",
        "X-CSRFToken",
        "X-Requested-With",
        "X-Request-ID",
    ],
    expose_headers=["X-Request-ID"],
)
# Outlook calls the signature add-in API from outside the portal's origin.
app.add_middleware(OutlookAddinCORSMiddleware)

# Add IP whitelisting middleware for sensitive endpoints
# This provides an additional layer of security by restricting access based on IP address
if settings.ip_whitelist_enabled and settings.ip_whitelist:
    whitelist_entries = [entry.strip() for entry in settings.ip_whitelist.split(",") if entry.strip()]
    
    # Determine which paths to protect
    protected_paths = ["/admin"]
    if not settings.ip_whitelist_admin_only:
        protected_paths.append("/api")
    
    # Exempt public endpoints from IP whitelisting
    exempt_paths = [
        "/static",
        "/health",
        "/healthz",
        "/readyz",
        "/login",
        "/register",
        "/api/auth/login",
        "/api/auth/register",
        "/api/webhooks",  # Webhooks use signature verification instead
        "/api/vault/shares",  # External shares use opaque tokens and verification codes
        "/api/integration-modules/xero/webhook",
        "/api/integration-modules/sms-gate/webhook",  # HMAC X-Signature instead
        # Outlook clients load the signature add-in from users' networks; the
        # signature API authenticates each call with a Microsoft access token.
        "/outlook-addin/",
        "/api/outlook-addin/",
        "/manifest.webmanifest",
        "/service-worker.js",
    ]
    
    app.add_middleware(
        IPWhitelistMiddleware,
        whitelist=whitelist_entries,
        protected_paths=protected_paths,
        exempt_paths=exempt_paths,
        enabled=True,
    )
    
    logger.info(
        "IP whitelist enabled",
        whitelist_count=len(whitelist_entries),
        protected_paths=protected_paths,
    )
elif settings.ip_whitelist_enabled:
    logger.warning(
        "IP whitelist enabled but no IP addresses configured. "
        "Set IP_WHITELIST in .env to enable IP-based access control."
    )

# Staff and configuration pages answer only to TRUSTED_IPS (all addresses when unset).
trusted_network_policy = TrustedNetworkPolicy(
    trusted_ips=settings.trusted_ips,
    extra_paths=settings.trusted_ip_extra_paths,
    exempt_paths=settings.trusted_ip_exempt_paths,
)
if trusted_network_policy.invalid_entries:
    log_error(
        "TRUSTED_IPS has invalid entries; they are ignored"
        + ("" if trusted_network_policy.networks else " and restricted pages are refused to every address"),
        invalid_entries=", ".join(trusted_network_policy.invalid_entries),
    )
if trusted_network_policy.configured:
    log_info(
        "Trusted network restriction enabled",
        trusted_networks=", ".join(str(network) for network in trusted_network_policy.networks),
        restricted_path_count=len(trusted_network_policy.restricted_paths),
    )


async def _render_untrusted_network_page(request: Request) -> Response:
    client_ip = trusted_network_client_ip(request) or "an unknown address"
    return await _render_error_page(
        request,
        status_code=status.HTTP_403_FORBIDDEN,
        title="Not available from this network",
        message=(
            "This page is only available from your organisation's trusted network. "
            f"Your connection reached the portal from {client_ip}. Connect from the "
            "office or VPN and try again, or ask an administrator to add this address "
            "to TRUSTED_IPS."
        ),
    )


app.add_middleware(
    TrustedNetworkMiddleware,
    policy=trusted_network_policy,
    html_renderer=_render_untrusted_network_page,
)

# Add security headers middleware
app.add_middleware(
    SecurityHeadersMiddleware,
    # Outlook loads the signature add-in's launch page in a frame hosted by
    # Microsoft, so frame-ancestors 'none' would stop the add-in running.
    exempt_paths=("/static", "/outlook-addin/"),
)

# Add request logging middleware
app.add_middleware(
    RequestLoggingMiddleware,
    exempt_paths=("/static", "/health", "/healthz", "/readyz", "/manifest.webmanifest", "/service-worker.js", "/api/users/me/preferences"),
)

# Configure endpoint-specific rate limits per security requirements
_rate_limit_redis = get_redis_client()
endpoint_limiter = EndpointRateLimiter(redis_client=_rate_limit_redis)

# Login: per-IP ceiling on the real login route (the router is mounted at
# /auth). The per-email counter in the login handler still applies on top.
endpoint_limiter.add_limit("/auth/login", "POST", limit=20, window_seconds=900)
endpoint_limiter.add_limit("/auth/register", "POST", limit=10, window_seconds=3600)
endpoint_limiter.add_limit(
    "/api/tray/ticket-form/fallback", "POST", limit=10, window_seconds=3600
)
endpoint_limiter.add_limit(
    "/api/outlook-addin/signature", "GET", limit=300, window_seconds=60
)
endpoint_limiter.add_limit("/public/book/", "GET", limit=120, window_seconds=600, prefix=True)
endpoint_limiter.add_limit("/public/book/", "POST", limit=20, window_seconds=3600, prefix=True)
# And per booking link, however many addresses use it (each booking change can email the customer).
endpoint_limiter.add_limit("/public/book/", "GET", limit=240, window_seconds=600, prefix=True,
                           key_func=path_segment_key("/public/book/"))
endpoint_limiter.add_limit("/public/book/", "POST", limit=20, window_seconds=3600, prefix=True,
                           key_func=path_segment_key("/public/book/"))
# Quote links: accepting emails a code and asking opens a ticket, so limit each link as well as each address.
endpoint_limiter.add_limit("/quotes/magic/", "GET", limit=120, window_seconds=600, prefix=True)
endpoint_limiter.add_limit("/quotes/magic/", "POST", limit=30, window_seconds=3600, prefix=True)
endpoint_limiter.add_limit("/quotes/magic/", "GET", limit=240, window_seconds=600, prefix=True,
                           key_func=path_segment_key("/quotes/magic/"))
endpoint_limiter.add_limit("/quotes/magic/", "POST", limit=30, window_seconds=3600, prefix=True,
                           key_func=path_segment_key("/quotes/magic/"))
# Access review links: one POST per list, so allow many. The service limits codes and tries per review.
endpoint_limiter.add_limit("/access-reviews/link/", "GET", limit=600, window_seconds=600, prefix=True)
endpoint_limiter.add_limit("/access-reviews/link/", "POST", limit=600, window_seconds=3600, prefix=True)
endpoint_limiter.add_limit("/auth/passkeys/authenticate/options", "POST", limit=5, window_seconds=300)
endpoint_limiter.add_limit("/auth/passkeys/authenticate/verify", "POST", limit=10, window_seconds=300)
endpoint_limiter.add_limit("/auth/passkeys/register/options", "POST", limit=10, window_seconds=300)
endpoint_limiter.add_limit("/auth/passkeys/register/verify", "POST", limit=10, window_seconds=300)
endpoint_limiter.add_limit("/auth/confirm/code", "POST", limit=20, window_seconds=300)
endpoint_limiter.add_limit("/auth/confirm/passkey/options", "POST", limit=20, window_seconds=300)
endpoint_limiter.add_limit("/auth/confirm/passkey/verify", "POST", limit=20, window_seconds=300)

# Password reset: 3 requests per hour per client IP
def _password_reset_key(request: Request) -> str:
    """Key reset requests on the validated client IP.

    The handler reads the email from the request body, so keying on any
    caller-supplied value (such as a query parameter) would let each request
    pick a fresh bucket.
    """
    ip = get_client_ip(request, default="anonymous") or "anonymous"
    return f"reset:{ip}"

endpoint_limiter.add_limit(
    "/api/auth/password/forgot",
    "POST",
    limit=3,
    window_seconds=3600,
    key_func=_password_reset_key,
)
endpoint_limiter.add_limit(
    "/auth/password/forgot",
    "POST",
    limit=3,
    window_seconds=3600,
    key_func=_password_reset_key,
)

# File upload: 10 files per hour per user
def _user_upload_key(request: Request) -> str:
    """Generate rate limit key based on validated client IP."""
    ip = get_client_ip(request, default="anonymous") or "anonymous"
    return f"upload:{ip}"

# Apply to common upload endpoints
upload_paths = [
    "/api/tickets/attachments",
    "/api/shop/products/image",
    "/api/business-continuity/attachments",
]
for path in upload_paths:
    endpoint_limiter.add_limit(
        path, "POST", limit=10, window_seconds=3600, key_func=_user_upload_key
    )

# General HTTP traffic: per authenticated browser session, with IP fallback for
# unauthenticated requests. Keying authenticated traffic by IP caused busy NATs,
# office networks, and reverse proxies to share a single bucket across many users.
# Only a session that actually validates earns its own bucket; otherwise a
# client could send a random cookie value on every request to dodge the limit.
async def _general_rate_limit_key(request: Request) -> str:
    if request.cookies.get(settings.session_cookie_name):
        try:
            session = await session_manager.load_session(request)
        except Exception:  # pragma: no cover - fall back to IP keying
            session = None
        if session is not None:
            return f"session:{session.id}"
    ip = get_client_ip(request, default="anonymous") or "anonymous"
    return f"ip:{ip}"


app.add_middleware(
    EndpointRateLimiterMiddleware,
    endpoint_limiter=endpoint_limiter,
    exempt_paths=(SWAGGER_UI_PATH, PROTECTED_OPENAPI_PATH, "/static"),
)

general_rate_limiter = SimpleRateLimiter(
    limit=settings.general_rate_limit,
    window_seconds=settings.general_rate_limit_window_seconds,
    redis_client=_rate_limit_redis,
    namespace="rate-limit:general",
)
app.add_middleware(
    CacheControlMiddleware,
    exempt_paths=("/static",),
    private_cache_paths=("/uploads/shop/",),
)

app.add_middleware(
    CSRFMiddleware,
    exempt_paths=(
        "/api/webhooks/smtp2go",
        "/api/webhooks/gitea",  # Signed with X-Gitea-Signature; no session.
        # Unsubscribe links authenticate with the recipient's unguessable
        # token and must accept RFC 8058 one-click POSTs from mail clients.
        "/marketing/unsubscribe/",
        # The public client onboarding form authenticates with the single-use
        # magic-link token in its URL; clients have no portal session.
        "/onboarding/",
        # The public satisfaction survey authenticates with the unguessable
        # token emailed to the ticket's requester; they have no portal session.
        "/csat/",
        "/api/integration-modules/uptimekuma/alerts",
        "/api/integration-modules/trello/webhook",
        "/api/integration-modules/xero/webhook",
        # SMS Gate phones authenticate with the HMAC X-Signature header.
        "/api/integration-modules/sms-gate/webhook",
        "/api/backup-status",
        "/api/tray/enrol",
        "/api/tray/popup-chat",
        "/api/tray/ticket-form",
        "/api/vault/shares/verify",
        "/api/vault/shares/reveal",
        # Public Wait For Webhook callbacks authenticate with an unguessable
        # webhook URL plus the per-step post key in the JSON payload, not a
        # browser session. Requiring CSRF here blocks legitimate automation.
        "/api/staff/workflow-webhooks",
    ),
)

# Registered after CSRF so rate limits are enforced before CSRF's session and database lookups run, throttling anonymous attackers first.
app.add_middleware(
    RateLimiterMiddleware,
    rate_limiter=general_rate_limiter,
    exempt_paths=(
        SWAGGER_UI_PATH,
        PROTECTED_OPENAPI_PATH,
        "/static",
        "/uploads",
        "/release-manifest.json",
        "/health",
        "/healthz",
        "/readyz",
    ),
    key_func=_general_rate_limit_key,
)

# Registered last so it runs before authentication, CSRF, rate limiting and
# database-backed handlers.  This also rejects new writes before worker drain.
app.add_middleware(
    MaintenanceMiddleware,
    page_path=str(Path(__file__).parent / "static" / "upgrade.html"),
)

# Registered outermost so authentication, body parsing, dependency validation,
# handler failures, and maintenance/rate-limit rejections are all observable.
app.add_middleware(IncomingWebhookMonitorMiddleware)

# Registered outside every other layer so it sees the final status of each
# request and can tell unknown paths (bot scanning) from real routes.
app.add_middleware(HoneypotMiddleware, enabled=settings.honeypot_enabled)

templates = Jinja2Templates(directory=str(templates_config.template_path))
templates.env.add_extension(StripIndentation)
templates.env.globals["ai_agent_name"] = get_agent_name
templates.env.globals["honeypot_link_path"] = (
    HIDDEN_LINK_TRAP_PATH if settings.honeypot_enabled else None
)
templates.env.globals["csp_nonce"] = TemplateNonce()
register_local_time_helpers(templates.env)


def _parse_tray_agent_version(value: str | None) -> tuple[int, int, int]:
    raw = (value or "").strip()
    if not raw:
        return (0, 0, 0)
    if raw.startswith(("v", "V")):
        raw = raw[1:]
    numeric = re.split(r"[-+]", raw, maxsplit=1)[0]
    parts = [part.strip() for part in numeric.split(".") if part.strip()]
    nums: list[int] = []
    for part in parts[:3]:
        nums.append(int(part) if part.isdigit() else 0)
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]


def _is_tray_agent_outdated(agent_version: str | None, latest_version: str | None) -> bool:
    if not (latest_version or "").strip():
        return False
    return _parse_tray_agent_version(agent_version) < _parse_tray_agent_version(latest_version)


def _static_url(path: str) -> str:
    """Generate cache-busted URL for static files.
    
    Appends version query string to force browsers (especially Edge) to fetch
    new versions when files change, preventing stale cached content.
    """
    asset_path = path.partition("?")[0]
    candidate = templates_config.static_path / asset_path.removeprefix("/static/")
    revision = _content_hash(candidate) if candidate.is_file() else _APP_VERSION
    if revision:
        separator = "&" if "?" in path else "?"
        return f"{path}{separator}v={revision}"
    return path


def _content_hash(path: Path) -> str:
    """Return a short content revision without relying on process version state."""

    return content_hash(path)


def _release_content_hashes() -> dict[str, str]:
    """Hash every released static file and template from current bytes."""

    files: dict[str, str] = {}
    for root in _RELEASE_HASH_ROOTS:
        if not root.is_dir():
            continue
        is_static_root = root == templates_config.static_path
        prefix = "/static/" if is_static_root else "template:"
        skip_dirs = _RELEASE_EXCLUDED_STATIC_DIRS if is_static_root else frozenset()
        for relative, file_path, signature in release_files(root, skip_dirs=skip_dirs):
            files[prefix + relative] = content_hash_for(file_path, signature)
    return files


_RELEASE_MANIFEST_SECONDS = 10.0


def _release_manifest() -> dict[str, Any]:
    """Build the public release contract from current bytes, including hot-deployed files.

    Anyone can fetch this (the service worker installs before sign-in), so it
    carries only what the browser clients read. The per-file hashes and the
    application version stay server-side: they named every template and let
    a visitor fingerprint the exact build.
    """

    policy: dict[str, Any] = {}
    try:
        loaded = json.loads(_RELEASE_POLICY_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            policy = loaded
    except (OSError, ValueError):
        # Missing/corrupt release policy: keep the default empty policy.
        pass
    compatibility = str(policy.get("compatibility", "soft")).lower()
    if compatibility not in {"none", "soft", "optional", "mandatory"}:
        compatibility = "soft"
    files = _release_content_hashes()
    identity = {"content": files, "policy": policy}
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
    precache_paths = [
        "/static/css/app.css", "/static/js/pwa.js", "/static/js/viewport.js",
        "/static/logo.svg", "/static/favicon.svg", "/static/upgrade.html",
    ]
    return {
        "release": digest,
        "compatibility": compatibility,
        "message": str(policy.get("message", "A new portal release is ready.")),
        "assets": {path: files.get(path, "") for path in precache_paths},
    }


# Add cache-busting helper to Jinja2 globals
templates.env.globals["static_url"] = _static_url


def _feature_pack_available(slug: str) -> bool:
    """Expose deployment feature-pack availability to server-rendered UI."""

    return get_component_availability().feature_pack_available(slug)


templates.env.globals["feature_pack_available"] = _feature_pack_available
# The sidebar applies this before its preferences request resolves, so first
# visits render grouped instead of flashing the flat server-rendered list.
templates.env.globals["sidebar_default_preferences"] = (
    sidebar_preferences_repo.build_default_sidebar_preferences
)


def _deployment_slot() -> str | None:
    """Return the canonical blue/green slot for this application process."""

    slot = settings.app_instance_id.strip().lower()
    return slot if slot in {"blue", "green"} else None


templates.env.globals["deployment_slot"] = _deployment_slot()

# Ensure document uploads remain web-accessible using the same paths as the
# previous portal stack.  Product images continue to live in the
# private ``/uploads`` directory which requires authentication before access.
_uploads_path = templates_config.static_path / "uploads"
_uploads_path.mkdir(parents=True, exist_ok=True)

_private_uploads_path = Path(__file__).resolve().parent.parent / "private_uploads"
_private_uploads_path.mkdir(parents=True, exist_ok=True)
with suppress(OSError):
    _private_uploads_path.chmod(0o700)


def _sanitize_upload_path(file_path: str) -> PurePosixPath:
    """Normalise an upload path and guard against traversal attacks."""

    if not file_path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    # Split rather than ``.replace`` so the value cannot be mistaken for a
    # ``pathlib.Path.replace`` (rename) call by static analysis.
    normalised = "/".join(str(file_path).split("\\"))
    if normalised.startswith("/"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    sanitized_parts: list[str] = []
    for segment in normalised.split("/"):
        if segment in {"", "."}:
            continue
        if segment == "..":
            if sanitized_parts:
                sanitized_parts.pop()
            continue
        sanitized_parts.append(segment)
    if not sanitized_parts:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    return PurePosixPath(*sanitized_parts)


def _resolve_private_upload(file_path: str | PurePosixPath) -> Path:
    """Resolve ``/uploads`` paths to the secured private uploads directory.

    Supports legacy nested directory structures while preventing path traversal
    outside the uploads root.
    """

    sanitized_path = _sanitize_upload_path(file_path) if isinstance(file_path, str) else file_path

    candidate = (_private_uploads_path.joinpath(*sanitized_path.parts)).resolve()
    uploads_root = _private_uploads_path.resolve()

    try:
        candidate.relative_to(uploads_root)
    except ValueError as exc:  # pragma: no cover - defensive guard
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found") from exc

    if not candidate.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    return candidate


_ROBOTS_TXT = "User-agent: *\nDisallow: /\n"


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots_txt() -> PlainTextResponse:
    """Ask crawlers to stay out of the whole private portal."""

    return PlainTextResponse(_ROBOTS_TXT, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/manifest.webmanifest", include_in_schema=False)
async def pwa_manifest() -> JSONResponse:
    """Expose the Progressive Web App manifest for installable clients."""

    manifest = {
        "name": settings.app_name,
        "short_name": settings.app_name[:30],
        "id": "/",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui"],
        "background_color": PWA_BACKGROUND_COLOR,
        "theme_color": PWA_THEME_COLOR,
        "description": f"{settings.app_name} portal with offline support.",
        "lang": "en",
        "dir": "ltr",
        "icons": _PWA_ICON_SOURCES,
        "shortcuts": [
            {
                "name": "Dashboard",
                "url": "/",
                "icons": [_PWA_ICON_SOURCES[0]],
            }
        ],
        "categories": ["productivity", "business"],
    }
    response = JSONResponse(manifest, media_type="application/manifest+json")
    response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


_release_manifest_cache: tuple[float, dict[str, Any]] | None = None


async def _current_release_manifest() -> dict[str, Any]:
    """Return the release manifest, checking the files at most every few seconds.

    Every open tab polls it, and each check looks at every static file.
    """
    global _release_manifest_cache
    now = monotonic()
    if _release_manifest_cache is None or now >= _release_manifest_cache[0]:
        manifest = await run_in_threadpool(_release_manifest)
        _release_manifest_cache = (now + _RELEASE_MANIFEST_SECONDS, manifest)
    return _release_manifest_cache[1]


@app.get("/release-manifest.json", include_in_schema=False)
async def release_manifest() -> JSONResponse:
    """Publish content revisions and the browser compatibility policy."""

    return JSONResponse(
        await _current_release_manifest(),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/service-worker.js", include_in_schema=False)
async def pwa_service_worker() -> Response:
    """Serve the static service worker with strict caching headers."""

    if not _PWA_SERVICE_WORKER_PATH.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    source = _PWA_SERVICE_WORKER_PATH.read_text(encoding="utf-8")
    manifest = await run_in_threadpool(_release_manifest)
    source = source.replace("__RELEASE_REVISION__", manifest["release"])
    response = PlainTextResponse(source, media_type="application/javascript")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Service-Worker-Allowed"] = "/"
    return response


class _DownloadOnlyStaticFiles(StaticFiles):
    """Serve user-uploaded files as inert downloads.

    Files under ``static/uploads`` were uploaded by users (legacy port
    documents, legacy ticket attachments), so they must never be rendered by
    the browser as HTML/SVG/XML/script on the portal origin.

    Legacy ticket attachments (``static/uploads/tickets``) are never served
    here: they are only reachable through the access-controlled ticket
    attachment endpoints (which fall back to the legacy folder until
    ``manage.py migrate-legacy-ticket-attachments`` has moved them).
    """

    _BLOCKED_TOP_LEVEL_DIRS = frozenset({"tickets"})

    def get_path(self, scope) -> str:
        path = super().get_path(scope)
        parts = Path(path).parts
        if parts and parts[0].lower() in self._BLOCKED_TOP_LEVEL_DIRS:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        return path

    def file_response(self, full_path, stat_result, scope, status_code: int = 200) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        if response.status_code != status.HTTP_304_NOT_MODIFIED:
            response.headers["Content-Type"] = "application/octet-stream"
            response.headers["Content-Disposition"] = "attachment"
        return response


# Must be mounted before ``/static`` so user uploads never reach the generic
# static handler, which serves files inline with a guessed media type.
app.mount("/static/uploads", _DownloadOnlyStaticFiles(directory=str(_uploads_path)), name="static-uploads")
# Blue/green releases link static/tray to shared storage outside the release.
# The generic handler refuses files whose real path leaves its directory, so
# the cached tray installers need their own mount rooted at the link.
app.mount(
    "/static/tray",
    StaticFiles(directory=str(templates_config.static_path / "tray"), check_dir=False),
    name="static-tray",
)
app.mount("/static", CompressedStaticFiles(directory=str(templates_config.static_path)), name="static")


class _CoreComponentAvailabilityGuard:
    """Return 404 for routes owned by a deployment-disabled core component."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not get_component_availability().path_available(
            Request(scope).url.path
        ):
            response = JSONResponse({"detail": "Not Found"}, status_code=status.HTTP_404_NOT_FOUND)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class _ReleaseCacheHeaders:
    """Keep documents/release metadata fresh and fingerprinted assets immutable."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path

        async def send_with_cache_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if path.startswith("/static/"):
                    if request.query_params.get("v"):
                        headers["Cache-Control"] = "public, max-age=31536000, immutable"
                    else:
                        headers.setdefault("Cache-Control", "public, max-age=300, must-revalidate")
                elif headers.get("content-type", "").startswith("text/html"):
                    # A page that asked not to be stored at all keeps that.
                    if "no-store" not in headers.get("cache-control", ""):
                        headers["Cache-Control"] = "no-cache, must-revalidate"
            await send(message)

        await self.app(scope, receive, send_with_cache_headers)


# Pure ASGI middleware (not ``@app.middleware``): each BaseHTTPMiddleware
# layer added a task group and memory streams to every request.
app.add_middleware(RequestCacheMiddleware)
app.add_middleware(_CoreComponentAvailabilityGuard)
app.add_middleware(_ReleaseCacheHeaders)


# How often an open refresh socket checks that its session is still valid.
_REFRESH_RECHECK_SECONDS = 60.0


async def _refresh_socket_access(user_id: int) -> ConnectionAccess | None:
    """Return what a user may receive over the socket, or ``None`` for nothing."""
    user = await user_repo.get_user_by_id(user_id)
    if not user or not is_user_active(user):
        return None
    if not await auth_repo.user_has_totp_authenticator(user_id):
        return None
    is_privileged = bool(user.get("is_super_admin")) or await _is_helpdesk_technician(user)
    return ConnectionAccess(user_id=user_id, is_privileged=is_privileged)


async def _refresh_session_is_live(session_id: int) -> bool:
    """Check a session without extending it, so an idle open tab still times out."""
    record = await auth_repo.get_session_by_id(session_id)
    if not record or int(record.get("is_active") or 0) != 1:
        return False
    expires_at = ensure_datetime(record.get("expires_at"))
    return expires_at is None or expires_at > datetime.utcnow()


@app.websocket("/ws/refresh")
async def refresh_updates(websocket: WebSocket) -> None:
    """Maintain a websocket connection for realtime refresh notifications.

    The handshake must carry a valid portal session cookie and, when the
    browser sends an ``Origin`` header, it must match the request host or the
    configured portal URL (cross-site websocket hijacking protection).  The
    authenticated identity is attached to the connection so chat events are
    only delivered to users who can access the room.

    The connection is checked again every minute and closed once the session
    has ended, the account is deactivated or its role has changed.
    """

    from app.security.websocket_origin import origin_allowed

    if not origin_allowed(websocket, settings):
        await websocket.close(code=4403)
        return

    try:
        session = await session_manager.load_session(websocket)  # type: ignore[arg-type]
    except Exception as exc:  # pragma: no cover - defensive guard for DB failures
        log_error("Failed to load session for refresh websocket", error=str(exc))
        session = None
    access = await _refresh_socket_access(int(session.user_id)) if session else None
    if not session or not access:
        await websocket.close(code=4401)
        return

    async def consume_messages() -> None:
        # Keep reading so we detect client disconnects promptly.
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            return

    await refresh_notifier.connect(websocket, access=access)
    reader = asyncio.create_task(consume_messages())
    try:
        while True:
            done, _ = await asyncio.wait({reader}, timeout=_REFRESH_RECHECK_SECONDS)
            if done:
                await reader
                return
            try:
                still_allowed = (
                    await _refresh_session_is_live(session.id)
                    and await _refresh_socket_access(access.user_id) == access
                )
            except Exception as exc:
                # A database hiccup must not disconnect everyone at once.
                log_error("Failed to recheck refresh websocket session", error=str(exc))
                continue
            if not still_allowed:
                await websocket.close(code=4401)
                return
    finally:
        reader.cancel()
        await refresh_notifier.disconnect(websocket)


@app.websocket("/ws/tray/{device_uid}")
async def tray_device_socket(websocket: WebSocket, device_uid: str) -> None:
    """Persistent connection used by the tray client.

    The handshake authenticates with a bearer auth_token supplied via the
    ``Authorization`` header or the ``X-Tray-Token`` header.  A ``?token=``
    query parameter is deliberately not accepted: the tray client always
    sends a header, and query strings end up in proxy and access logs.
    Messages are JSON; the protocol is documented in ``docs/tray_app.md``.
    """

    from app.repositories import tray as tray_repo
    from app.services import tray as tray_service

    token = websocket.headers.get("X-Tray-Token") or ""
    if not token:
        auth_header = websocket.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header.split(" ", 1)[1].strip()
    if not token:
        await websocket.close(code=4401)
        return

    token_hash = tray_service.hash_token(token)
    device = await tray_repo.get_device_by_auth_hash(token_hash)
    if not device or device.get("device_uid") != device_uid or device.get("status") != "active":
        await websocket.close(code=4401)
        return

    if not device.get("asset_id"):
        await tray_service.provision_device_for_checkin(device)
    await websocket.accept()
    from app.services import tray_device_key

    if not await tray_device_key.prove_possession(websocket, device):
        log_warning("Tray WebSocket refused: device key challenge failed", device_uid=device_uid)
        await websocket.close(code=4401)
        return
    tray_service.register_connection(device_uid, websocket)
    await tray_service.mark_websocket_alive(device)
    # The device may hold a menu cached before a config change or a server
    # update (e.g. new platform filtering); have it re-fetch on every connect.
    await tray_service.send_to_device(device_uid, dict(tray_service.CONFIG_CHANGED_MESSAGE))
    if _feature_pack_available("rmm"):
        # Companies that deploy the RMM agent automatically get it queued
        # here; the drain below delivers it.
        from app.services import rmm_agent_deploy

        try:
            await rmm_agent_deploy.auto_deploy_device(device)
        except Exception as exc:  # noqa: BLE001 - never block the tray connection
            log_warning("Automatic RMM agent install failed", device_uid=device_uid, error=str(exc))
    await tray_service.deliver_queued_commands(device)
    # Commands issued from a worker that does not hold this socket stay
    # ``queued``; re-drain periodically (piggy-backing on the device's
    # keep-alive pongs) so they are delivered without waiting for a reconnect.
    loop = asyncio.get_running_loop()
    last_drain = loop.time()
    try:
        while True:
            try:
                message = await websocket.receive_json()
            except (WebSocketDisconnect, RuntimeError):
                break
            except Exception:  # pragma: no cover - malformed payload
                continue
            now = loop.time()
            if now - last_drain >= tray_service.QUEUED_COMMAND_DRAIN_INTERVAL_SECONDS:
                last_drain = now
                current = await tray_repo.get_device_by_id(int(device["id"]))
                if not tray_service.connection_still_valid(current, token_hash):
                    await websocket.close(code=4401)
                    break
                await tray_service.mark_websocket_alive(device)
                try:
                    await tray_service.deliver_queued_commands(device)
                except Exception as exc:  # pragma: no cover - defensive
                    log_warning(
                        "Tray queued command drain failed",
                        device_uid=device_uid,
                        error=str(exc),
                    )
            msg_type = message.get("type") if isinstance(message, dict) else None
            if msg_type == "pong":
                continue
            if msg_type == "heartbeat":
                await tray_repo.update_device_heartbeat(
                    int(device["id"]),
                    console_user=message.get("console_user"),
                    last_ip=(websocket.client.host if websocket.client else None),
                    agent_version=message.get("agent_version"),
                )
                continue
            # Other inbound message types (chat_message, env_snapshot, etc.)
            # are handled by feature-specific services in follow-up phases.
    finally:
        tray_service.unregister_connection(device_uid, websocket)


async def _bridge_live_socket(
    websocket: WebSocket, session_id: int, *, send_direction: str, receive_direction: str,
    on_activity=None,
    authenticate=None,
) -> None:
    """Relay JSON frames between one live tools socket and its peer.

    Frames the client sends are forwarded in ``send_direction``; frames
    arriving in ``receive_direction`` are written back to the client. The two
    directions run concurrently until either side closes.
    """

    from app.services.rmm_live import Relay

    relay = Relay(session_id)
    await websocket.accept()
    # Nothing is relayed until the peer has proved who it is.
    if authenticate is not None and not await authenticate(websocket):
        log_warning("Live tools socket refused: key challenge failed", session_id=session_id)
        await websocket.close(code=4401)
        return

    async def pump_out() -> None:
        async def deliver(payload: str) -> bool:
            try:
                await websocket.send_text(payload)
            except Exception:  # noqa: BLE001 - client gone
                return False
            return True

        await relay.receive(receive_direction, deliver)

    outbound = asyncio.ensure_future(pump_out())
    try:
        while True:
            try:
                message = await websocket.receive_text()
            except (WebSocketDisconnect, RuntimeError):
                break
            if len(message) > 1_200_000:
                continue
            await relay.send(send_direction, message)
            if on_activity is not None:
                await on_activity()
    finally:
        outbound.cancel()
        # Wait for the cancelled pump task to unwind; gather swallows its
        # CancelledError (and any other) rather than raising from the finally.
        await asyncio.gather(outbound, return_exceptions=True)


@app.websocket("/ws/rmm/agent/live/{session_id:int}")
async def rmm_live_agent_socket(websocket: WebSocket, session_id: int) -> None:
    """The RMM agent's side of a live tools session (bearer token auth)."""

    from app.repositories import rmm_live as live_repo
    from app.security.websocket_origin import bearer_token
    from app.services import rmm_live, rmm_scripts

    agent = await rmm_scripts.authenticate_agent(bearer_token(websocket))
    if not agent:
        await websocket.close(code=4401)
        return
    session = await rmm_live.authorize_agent_session(session_id, agent)
    if not session:
        await websocket.close(code=4404)
        return
    from app.services import rmm_agent_key

    async def prove(socket: WebSocket) -> bool:
        if not await rmm_agent_key.prove_live_session(socket, agent, session_id):
            return False
        await live_repo.mark_agent_connected(session_id)
        return True

    try:
        await _bridge_live_socket(
            websocket, session_id, send_direction="to_browser", receive_direction="to_agent",
            authenticate=prove,
        )
    finally:
        await live_repo.mark_agent_disconnected(session_id)


@app.websocket("/ws/rmm/live/{session_id:int}")
async def rmm_live_browser_socket(websocket: WebSocket, session_id: int) -> None:
    """The technician's browser side of a live tools session.

    Authenticated by the one-time token issued when the session was started
    (query string, as a browser WebSocket cannot set Authorization headers),
    plus the usual cross-site Origin check. The token is used up on connect.
    """

    from app.security.websocket_origin import origin_allowed
    from app.repositories import rmm_live as live_repo
    from app.services import rmm_live

    if not origin_allowed(websocket, settings):
        await websocket.close(code=4403)
        return
    token = (websocket.query_params.get("token") or "").strip()
    # The token works once: it is used up here, so a copy in a proxy or
    # access log, or a second socket, cannot join the session.
    session = await rmm_live.claim_browser(session_id, token)
    if not session:
        await websocket.close(code=4401)
        return

    async def touch() -> None:
        await live_repo.touch(session_id)

    try:
        await _bridge_live_socket(
            websocket, session_id, send_direction="to_agent", receive_direction="to_browser", on_activity=touch,
        )
    finally:
        # Nothing can rejoin with the used token, so end the session (and the
        # device's shell) as soon as the technician's socket goes away.
        await rmm_live.close_session(session_id, "browser disconnected")


# MCP WebSocket endpoint (only enabled if MCP_ENABLED is true)
if settings.mcp_enabled:
    from app.mcp_server import handle_mcp_connection

    @app.websocket("/mcp/ws")
    async def mcp_websocket_endpoint(websocket: WebSocket) -> None:
        """Model Context Protocol WebSocket endpoint for authorized agent access."""
        await handle_mcp_connection(websocket)


@app.get(PROTECTED_OPENAPI_PATH, include_in_schema=False)
async def authenticated_openapi_schema(request: Request) -> JSONResponse:
    """Return the OpenAPI schema to super admins and helpdesk technicians only.

    The schema enumerates every internal and administrative endpoint, so it is
    not exposed to customer accounts.
    """

    user, redirect = await _require_authenticated_user(request)
    if redirect or not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    if not await _is_helpdesk_technician(user, request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API documentation access denied")
    return JSONResponse(app.openapi())


@app.get(SWAGGER_UI_PATH, include_in_schema=False)
async def authenticated_swagger_ui(request: Request) -> Response:
    """Render the Swagger UI for super admins and helpdesk technicians."""

    session = await session_manager.load_session(request)
    if not session:
        next_target = quote(SWAGGER_UI_PATH, safe="/")
        login_url = f"/login?next={next_target}"
        redirect = RedirectResponse(url=login_url, status_code=status.HTTP_303_SEE_OTHER)
        return redirect

    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    if not await _is_helpdesk_technician(user, request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="API documentation access denied")

    page = get_swagger_ui_html(
        openapi_url=PROTECTED_OPENAPI_PATH,
        title=f"{settings.app_name} API Docs",
        oauth2_redirect_url=None,
        swagger_js_url="/static/js/swagger-ui-bundle.js",
        swagger_css_url="/static/css/swagger-ui.css",
        swagger_favicon_url="/static/favicon.svg",
    )
    # FastAPI writes this page itself, so its inline script is marked here.
    html = page.body.decode("utf-8").replace("<script>", f'<script nonce="{get_nonce()}">')
    return HTMLResponse(html)


@app.get("/credential-share", response_class=HTMLResponse, include_in_schema=False)
async def credential_share_page(request: Request):
    """Public shell; the share token is read only from the URL fragment by the browser."""
    response = templates.TemplateResponse(request, "credential_share.html", {})
    response.headers.update({
        "Cache-Control": "no-store, private, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-Robots-Tag": "noindex, nofollow, noarchive, nosnippet",
        "Referrer-Policy": "no-referrer",
    })
    return response


app.include_router(auth.router)
app.include_router(identity_confirmation.router)
app.include_router(dashboard_api.router)
app.include_router(agent.router)
app.include_router(ai_quality_routes.router)
app.include_router(users.router)
app.include_router(click_to_call_api.router)
app.include_router(call_recordings_api.router)
app.include_router(companies.router)
app.include_router(company_sso_api.router)
app.include_router(feedback.router)
app.include_router(documentation.router)
app.include_router(essential8_api.router)
app.include_router(smb1001_api.router)
app.include_router(compliance_checks_api.router)
app.include_router(licenses_api.router)
app.include_router(forms_api.router)
app.include_router(knowledge_base_api.router)
app.include_router(bc_plans_api.router)
app.include_router(bc5.router)
app.include_router(bc11.router)
app.include_router(bcp.router)
app.include_router(roles.router)
app.include_router(memberships.router)
app.include_router(m365_api.router)
app.include_router(message_templates_api.router)
app.include_router(ports.router)
app.include_router(notifications.router)
app.include_router(orders_api.router)
app.include_router(quotes_api.router)
app.include_router(staff_api.router)
app.include_router(invoices_api.router)
app.include_router(issues_api.router)
app.include_router(subscriptions_api.router)
app.include_router(audit_logs.router)
app.include_router(api_keys.router)
app.include_router(vault_api.router)
app.include_router(scheduler_api.router)
# Before tickets_api, whose /{ticket_id} would catch its address.
app.include_router(email_blocklist_api.router)
app.include_router(tickets_api.router)
app.include_router(email_tracking_api.router)
app.include_router(automations_api.router)
app.include_router(modules_api.router)
app.include_router(unifi_talk_api.router)
app.include_router(unifi_talk_api.admin_router)
app.include_router(unifi_talk_contacts_routes.router)
# Page routers in app/api/routes use the portal's page helpers through
# app.state rather than importing this module, which would be an import cycle.
app.state.portal_pages = sys.modules[__name__]
app.include_router(system.router)
app.include_router(service_status_api.router)
app.include_router(backup_jobs_api.router)
app.include_router(asset_custom_fields.router)
app.include_router(ticket_custom_fields_api.router)
app.include_router(tag_exclusions.router)
app.include_router(cpu_release_dates_api.router)
app.include_router(tag_synonyms.router)
app.include_router(chat_api.router)
app.include_router(tray_api.router)
app.include_router(tray_deployment_api.router)
app.include_router(wol_api.router)
app.include_router(defender_api.router)
app.include_router(features_api.router)
app.include_router(portal_search_api.router)
app.include_router(plugins_api.router)

# Initialise the feature pack registry.  Packs are loaded lazily on
# startup (see ``on_startup`` below).  The registry remains empty until
# packs are migrated into ``app/features/`` in follow-up PRs.
feature_registry = init_registry(app)

HELPDESK_PERMISSION_KEY = tickets_service.HELPDESK_PERMISSION_KEY
ISSUE_TRACKER_PERMISSION_KEY = issues_service.ISSUE_TRACKER_PERMISSION_KEY
MARKETING_PERMISSION_KEY = "marketing.access"

# Search configuration
_PHONE_SEARCH_LIMIT = 100


TOTP_ENROLLMENT_PAGE_PATH = "/security/2fa"
TOTP_ENROLLMENT_ALLOWED_PAGE_PATHS = frozenset(
    {
        TOTP_ENROLLMENT_PAGE_PATH,
    }
)


async def _user_requires_totp_enrollment(user: Mapping[str, Any]) -> bool:
    user_id = user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        return True
    return not await auth_repo.user_has_totp_authenticator(user_id_int)


def _safe_next_path(value: str | None) -> str | None:
    """Return ``value`` if it is a safe same-origin path for post-login redirects."""

    if not value:
        return None

    candidate = value.strip()
    if not candidate:
        return None

    if _has_invalid_percent_encoding(candidate):
        return None
    try:
        normalized = unquote_to_bytes(candidate).decode("utf-8").replace("\\", "/")
    except UnicodeDecodeError:
        return None

    if not normalized.startswith("/") or normalized.startswith("//"):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized):
        return None
    parts = urlsplit(normalized)
    if parts.scheme or parts.netloc:
        return None
    if normalized == "/login" or normalized.startswith(("/login?", "/logout")):
        return None
    return normalized


def _login_redirect(request: Request) -> RedirectResponse:
    """Redirect to the login page, remembering the requested page for GET requests."""

    login_url = "/login"
    if request.method == "GET":
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        next_path = _safe_next_path(target)
        if next_path and next_path != "/":
            login_url = f"/login?next={quote(next_path, safe='')}"
    return RedirectResponse(url=login_url, status_code=status.HTTP_303_SEE_OTHER)


async def _require_authenticated_user(request: Request) -> tuple[dict[str, Any] | None, RedirectResponse | None]:
    session = await session_manager.load_session(request)
    if not session:
        return None, _login_redirect(request)
    user = await user_repo.get_user_by_id(session.user_id)
    if not user:
        return None, _login_redirect(request)
    if not is_user_active(user):
        await session_manager.revoke_session(session)
        return None, RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if (
        request.url.path not in TOTP_ENROLLMENT_ALLOWED_PAGE_PATHS
        and await _user_requires_totp_enrollment(user)
    ):
        return None, RedirectResponse(url=TOTP_ENROLLMENT_PAGE_PATH, status_code=status.HTTP_303_SEE_OTHER)
    if (
        request.url.path not in TOTP_ENROLLMENT_ALLOWED_PAGE_PATHS
        and not admin_sign_in.is_exempt_path(request.url.path)
        and await admin_sign_in.must_add_passkey(user, session)
    ):
        return None, RedirectResponse(
            url=admin_sign_in.PASSKEY_PAGE_PATH, status_code=status.HTTP_303_SEE_OTHER
        )
    active_company_id = session.active_company_id
    if active_company_id is None:
        active_company_id = await _resolve_initial_company_id(user)
        if active_company_id is not None:
            await session_manager.set_active_company(session, active_company_id)
    if active_company_id is not None:
        user["company_id"] = active_company_id
    request.state.active_company_id = active_company_id
    return await role_switching.apply_selected_role(request, user, session), None


async def _require_super_admin_page(request: Request) -> tuple[dict[str, Any] | None, RedirectResponse | None]:
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return None, redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    return user, None


async def _is_helpdesk_technician(user: Mapping[str, Any], request: Request | None = None) -> bool:
    if user.get("is_super_admin"):
        if request is not None:
            request.state.is_helpdesk_technician = True
        return True
    if request is not None:
        cached = getattr(request.state, "is_helpdesk_technician", None)
        if cached is not None:
            return bool(cached)
    user_id = user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        result = False
    else:
        try:
            result = await membership_repo.user_has_permission_in_any_company(
                user_id_int, HELPDESK_PERMISSION_KEY
            )
            if not result:
                result = await membership_repo.user_has_permission_in_any_company(
                    user_id_int, "helpdesk.technician"
                )
        except Exception as exc:  # pragma: no cover - defensive fallback for tests without DB
            log_error("Failed to determine helpdesk technician role", error=str(exc))
            result = False
    if request is not None:
        request.state.is_helpdesk_technician = bool(result)
    return bool(result)


async def _has_admin_technician_access(user: Mapping[str, Any], request: Request | None = None) -> bool:
    """Return whether the user may access technician-only admin ticket pages.

    ``menu.tickets`` write access allows a company user to see all tickets for
    their company in the portal, so it must not be used as the gate for
    ``/admin/tickets``. The admin ticket workspace
    is reserved for super administrators and roles with the explicit
    ``menu.admin.technician``/``company.switch_all`` technician switch access.
    """
    if user.get("is_super_admin"):
        if request is not None:
            request.state.has_admin_technician_access = True
        return True
    if request is not None:
        cached = getattr(request.state, "has_admin_technician_access", None)
        if cached is not None:
            return bool(cached)
    user_id = user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        result = False
    else:
        try:
            result = await membership_repo.user_has_permission_in_any_company(
                user_id_int, "company.switch_all"
            )
        except Exception as exc:  # pragma: no cover - defensive fallback for tests without DB
            log_error("Failed to determine admin technician access", error=str(exc))
            result = False
    if request is not None:
        request.state.has_admin_technician_access = bool(result)
    return bool(result)


async def _has_issue_tracker_access(user: Mapping[str, Any], request: Request | None = None) -> bool:
    if user.get("is_super_admin"):
        if request is not None:
            request.state.has_issue_tracker_access = True
        return True
    if request is not None:
        cached = getattr(request.state, "has_issue_tracker_access", None)
        if cached is not None:
            return bool(cached)
    user_id = user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        result = False
    else:
        try:
            result = await membership_repo.user_has_permission_in_any_company(
                user_id_int, ISSUE_TRACKER_PERMISSION_KEY
            )
        except Exception as exc:  # pragma: no cover - defensive fallback for tests without DB
            log_error("Failed to determine issue tracker access", error=str(exc))
            result = False
        if not result:
            try:
                assignments = await user_company_repo.list_companies_for_user(user_id_int)
            except Exception as exc:  # pragma: no cover - defensive fallback for tests without DB
                log_error(
                    "Failed to evaluate direct issue tracker access",
                    error=str(exc),
                )
                assignments = []
            result = any(bool(assignment.get("can_manage_issues")) for assignment in assignments)
    if request is not None:
        request.state.has_issue_tracker_access = bool(result)
    return bool(result)


async def _has_marketing_access(user: Mapping[str, Any], request: Request | None = None) -> bool:
    if user.get("is_super_admin"):
        if request is not None:
            request.state.has_marketing_access = True
        return True
    if request is not None:
        cached = getattr(request.state, "has_marketing_access", None)
        if cached is not None:
            return bool(cached)
    user_id = user.get("id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        result = False
    else:
        try:
            result = await membership_repo.user_has_permission_in_any_company(
                user_id_int, MARKETING_PERMISSION_KEY
            )
        except Exception as exc:  # pragma: no cover - defensive fallback for tests without DB
            log_error("Failed to determine marketing access", error=str(exc))
            result = False
    if request is not None:
        request.state.has_marketing_access = bool(result)
    return bool(result)


async def _can_edit_bcp(user: Mapping[str, Any], company_id: int | None) -> bool:
    """Return whether the user may edit this company's continuity plans."""
    if user.get("is_super_admin"):
        return True
    user_id = user.get("id")
    if not user_id or company_id is None:
        return False
    try:
        return await membership_repo.user_has_company_permission(int(user_id), int(company_id), "bcp:edit")
    except Exception as exc:  # pragma: no cover - defensive fallback
        log_error("Failed to check BCP edit permissions", error=str(exc))
        return False


async def _require_helpdesk_page(request: Request) -> tuple[dict[str, Any] | None, RedirectResponse | None]:
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return None, redirect
    if not await _has_admin_technician_access(user, request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied",
        )
    return user, None


async def _require_issue_tracker_access(
    request: Request,
) -> tuple[dict[str, Any] | None, RedirectResponse | None]:
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return None, redirect
    has_access = await _has_issue_tracker_access(user, request)
    if not has_access:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Issue tracker access required",
        )
    return user, None


async def _require_administration_access(
    request: Request,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, RedirectResponse | None]:
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return None, None, redirect

    membership = getattr(request.state, "active_membership", None)
    if membership is None:
        active_company_id = getattr(request.state, "active_company_id", None)
        if active_company_id is not None:
            try:
                membership = await user_company_repo.get_user_company(user["id"], int(active_company_id))
            except Exception:  # pragma: no cover - defensive protection against membership lookup failures
                membership = None
            request.state.active_membership = membership

    is_company_admin = bool(membership and membership.get("is_admin"))
    if not (user.get("is_super_admin") or is_company_admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access required")

    return user, membership, None


_UPLOAD_INLINE_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _classify_private_upload(sanitized_path: PurePosixPath) -> tuple[bool, bool] | None:
    """Return ``(allowed_public, is_inline_image)`` for an ``/uploads`` path.

    Only directories the portal actually links through ``/uploads`` are
    served: product images (``shop/``), knowledge base inline images
    (``knowledge-base/<file>``) and legacy top-level raster images.  Other
    private stores (ticket attachments, KB attachments, Essential 8 and
    SMB1001 evidence, asset photos, report covers, ...) have dedicated,
    per-company access-controlled
    download endpoints and are never exposed here.  ``None`` means "not found".
    """

    parts = sanitized_path.parts
    is_image = sanitized_path.suffix.lower() in _UPLOAD_INLINE_IMAGE_TYPES
    if len(parts) == 1:
        return (False, True) if is_image else None
    if len(parts) == 2 and parts[0] == "shop":
        return (False, True) if is_image else None
    if len(parts) == 2 and parts[0] == "knowledge-base":
        return (True, True) if is_image else None
    if len(parts) == 4 and parts[0] == "m365-signatures":
        # m365-signatures/<uuid>/files/<image>
        return (False, True) if is_image else None
    return None


async def _require_shop_image_access(
    user: dict[str, Any] | None, request: Request, sanitized_path: PurePosixPath
) -> None:
    """Scope product images to users whose company can access the shop.

    Product images live in a shared directory keyed by random names, so the
    directory alone cannot enforce company boundaries.  A product image is
    only served when the requesting user holds the ``can_access_shop``
    membership permission and their company has not excluded every product
    that references the image.
    """
    if not user or user.get("is_super_admin"):
        return
    try:
        user_id = int(user["id"])
        company_id = int(user.get("company_id"))
    except (KeyError, TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
        ) from None
    membership = await _get_effective_company_membership(request, user_id, company_id)
    if not (membership and membership.get("can_access_shop")):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
        )
    image_path = f"/uploads/shop/{sanitized_path.parts[1]}"
    product_ids = await shop_repo.get_product_ids_by_image_url(image_path)
    if not product_ids:
        # Orphaned images (e.g. a stock-feed import still in flight) keep
        # the permission-only behaviour above.
        return
    excluded = await shop_repo.get_excluded_product_ids(company_id, product_ids)
    if excluded and set(excluded).issuperset(product_ids):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
        )


@app.get("/uploads/{file_path:path}", response_class=FileResponse, include_in_schema=False)
async def serve_private_upload(file_path: str, request: Request, size: str | None = None):
    """Serve product images stored in the legacy private uploads directory.

    ``size=thumb`` serves a small copy of a shop product image.
    """

    sanitized_path = _sanitize_upload_path(file_path)
    classification = _classify_private_upload(sanitized_path)
    if classification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    is_public_kb_image, is_inline_image = classification

    if not is_public_kb_image:
        user, redirect = await _require_authenticated_user(request)
        if redirect:
            return redirect
        if sanitized_path.parts[:1] == ("shop",):
            await _require_shop_image_access(user, request, sanitized_path)

    resolved_path = _resolve_private_upload(sanitized_path)
    headers = {
        "Cache-Control": "public, max-age=86400" if is_public_kb_image else "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }
    if size == "thumb" and sanitized_path.parts[0] == "shop":
        resolved_path = await product_images.thumbnail(resolved_path, _private_uploads_path)
    if is_inline_image:
        media_type = _UPLOAD_INLINE_IMAGE_TYPES[resolved_path.suffix.lower()]
        return FileResponse(resolved_path, media_type=media_type, headers=headers)
    # Anything that is not a known raster image is forced to download so it
    # can never be rendered as active content on the portal origin.
    return FileResponse(
        resolved_path,
        media_type="application/octet-stream",
        filename=resolved_path.name,
        content_disposition_type="attachment",
        headers=headers,
    )


def _to_iso(dt: Any) -> str | None:
    if not dt:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.isoformat()
    return str(dt)


def _serialise_for_json(value: Any) -> Any:
    if isinstance(value, datetime):
        return _to_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    if isinstance(value, Decimal):
        if value == value.to_integral():
            return int(value)
        return float(value)
    if isinstance(value, Mapping):
        return {key: _serialise_for_json(item) for key, item in value.items()}
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray)):
        return [_serialise_for_json(item) for item in value]
    return value


_NOTIFICATION_METADATA_HIDDEN_KEYS: frozenset[str] = frozenset({"staff_id"})


def _prepare_notification_metadata(metadata: Any) -> list[dict[str, str]]:
    if metadata is None:
        return []

    serialised = _serialise_for_json(metadata)

    if isinstance(serialised, Mapping):
        items: list[dict[str, str]] = []
        for key in sorted(serialised.keys(), key=str):
            if str(key) in _NOTIFICATION_METADATA_HIDDEN_KEYS:
                continue
            value = serialised[key]
            if isinstance(value, Mapping) or (
                isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray))
            ):
                value_text = json.dumps(value, ensure_ascii=False)
            else:
                value_text = "" if value is None else str(value)
            items.append({"key": str(key), "value": value_text})
        return items

    if isinstance(serialised, Iterable) and not isinstance(serialised, (str, bytes, bytearray)):
        value_text = json.dumps(serialised, ensure_ascii=False)
        return [{"key": "items", "value": value_text}]

    return [{"key": "value", "value": "" if serialised is None else str(serialised)}]


def _serialise_mapping(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: _serialise_for_json(value) for key, value in record.items()}


def _parse_input_date(value: str | None) -> date | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_input_datetime(value: str | None, *, assume_midnight: bool = False) -> datetime | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        formats = ["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"]
        for fmt in formats:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if assume_midnight and "T" not in text and " " not in text:
        parsed = datetime.combine(parsed.date(), time.min)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return parsed


def _resolve_timezone(value: str | None) -> tuple[ZoneInfo | None, str | None]:
    zone_name = str(value or "").strip()
    if not zone_name:
        return None, None
    try:
        return ZoneInfo(zone_name), zone_name
    except ZoneInfoNotFoundError:
        return None, None


def _raw_value_includes_time(value: str | None) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    return bool(re.search(r"\d{1,2}:\d{2}", text))


def _parse_local_datetime_to_utc(
    value: str | None,
    *,
    timezone_name: str | None = None,
    assume_midnight: bool = False,
) -> datetime | None:
    parsed = _parse_input_datetime(value, assume_midnight=assume_midnight)
    if parsed is None:
        return None
    if _raw_value_has_utc_offset(value):
        return parsed
    local_zone, _normalized_timezone = _resolve_timezone(timezone_name)
    if local_zone is None:
        return parsed
    # _parse_input_datetime labels a naive value as UTC without shifting it,
    # so the wall-clock time is intact and belongs to the requester's zone.
    return (
        parsed.replace(tzinfo=None)
        .replace(tzinfo=local_zone)
        .astimezone(timezone.utc)
    )


def _raw_value_has_utc_offset(value: str | None) -> bool:
    try:
        return datetime.fromisoformat(str(value or "").strip()).tzinfo is not None
    except ValueError:
        return False


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    return text in {"1", "true", "t", "yes", "y", "on"}


def _parse_int_in_range(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return default
    if parsed < minimum:
        return minimum
    if parsed > maximum:
        return maximum
    return parsed


def _validate_subscription_commitment_and_payment(
    subscription_category_id: int | None,
    commitment_type: str | None,
    payment_frequency: str | None,
) -> tuple[str | None, str | None]:
    """Validate subscription commitment type and payment frequency.
    
    Returns:
        Tuple of (commitment_value, payment_frequency_value)
        
    Raises:
        HTTPException: If validation fails
    """
    if not subscription_category_id:
        return None, None
        
    if not commitment_type or commitment_type not in ("monthly", "annual"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Commitment type must be 'monthly' or 'annual' for subscription products"
        )
    
    if not payment_frequency or payment_frequency not in ("monthly", "annual"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payment frequency must be 'monthly' or 'annual' for subscription products"
        )
    
    # Validate business rule: Monthly commitment can only have monthly payment
    if commitment_type == "monthly" and payment_frequency != "monthly":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Monthly commitment can only have monthly payment"
        )
    
    return commitment_type, payment_frequency


def _parse_staff_selection(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered.startswith("staff:"):
        candidate = text.split(":", 1)[1].strip()
    elif lowered.startswith("s-"):
        candidate = text[2:].strip()
    else:
        return None
    try:
        return int(candidate)
    except ValueError:
        return None


def _request_prefers_json(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in accept:
        return True
    requested_with = (request.headers.get("x-requested-with") or "").lower()
    if requested_with == "xmlhttprequest":
        return True
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        return True
    return False


def _request_accepts_html(request: Request) -> bool:
    if _request_prefers_json(request):
        return False
    accept = (request.headers.get("accept") or "*").lower()
    if "text/html" in accept or "application/xhtml+xml" in accept:
        return True
    return "*/*" in accept or accept == "*"


def _is_browser_page_request(request: Request) -> bool:
    """True when a person is waiting for a page, not a script or API client."""

    if _request_prefers_json(request) or request.url.path.startswith(("/api/", "/static/")):
        return False
    return "text/html" in (request.headers.get("accept") or "").lower()


def _get_status_phrase(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Error"


def _get_request_id(request: Request) -> str | None:
    request_id = getattr(request.state, "request_id", None)
    if isinstance(request_id, str) and request_id.strip():
        return request_id
    header_request_id = request.headers.get("x-request-id")
    if header_request_id and header_request_id.strip():
        return header_request_id.strip()
    return None


def _error_payload(*, detail: str, request_id: str | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"detail": detail}
    if request_id:
        payload["request_id"] = request_id
        payload["error_reference"] = request_id
    return payload


def _apply_request_id_header(response: Response, request_id: str | None) -> Response:
    if request_id:
        response.headers["X-Request-ID"] = request_id
    return response


def _format_error_detail(detail: Any) -> str | None:
    if detail is None:
        return None
    if isinstance(detail, str):
        return detail
    try:
        return json.dumps(detail, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(detail)


def _generate_error_reference() -> str:
    return uuid4().hex[:12]


def _get_safe_error_path(request: Request) -> str:
    path = request.url.path.strip()
    return path or "/"


def _should_show_error_detail(*, request: Request, user: dict[str, Any] | None) -> bool:
    if bool(getattr(request.app, "debug", False)):
        return True
    if settings.environment.strip().lower() != "production":
        return True
    return bool(user and user.get("is_super_admin"))


async def _render_error_page(
    request: Request,
    *,
    status_code: int,
    title: str | None = None,
    message: str,
    detail: str | None = None,
    error_reference: str | None = None,
) -> HTMLResponse:
    status_message = _get_status_phrase(status_code)
    document_title = title or f"{status_code} {status_message}"
    request_id = _get_request_id(request)
    resolved_error_reference = error_reference or _generate_error_reference()
    try:
        user, _ = await _get_optional_user(request)
    except Exception as exc:  # pragma: no cover - defensive fallback
        log_error(
            "Failed to load user context for error page",
            error=str(exc),
            request_id=request_id,
            error_reference=resolved_error_reference,
            request_path=_get_safe_error_path(request),
        )
        user = None
    show_error_detail = _should_show_error_detail(request=request, user=user)
    context = await _build_portal_context(
        request,
        user,
        extra={
            "title": document_title,
            "error_title": title or status_message,
            "error_message": message,
            "error_status_code": status_code,
            "error_status_message": status_message,
            "error_detail": detail if show_error_detail else None,
            "show_error_detail": show_error_detail,
            "error_path": _get_safe_error_path(request),
            "request_id": request_id,
            "error_reference": resolved_error_reference,
        },
    )
    return templates.TemplateResponse(
        context["request"],
        "errors/error.html",
        context,
        status_code=status_code,
    )


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(request: Request, exc: RequestValidationError):
    path = request.url.path
    request_id = _get_request_id(request)
    errors = exc.errors()
    if path == "/api/tray/admin/deployment-links" or re.fullmatch(r"/api/tray/build-agent/jobs/\d+/complete", path):
        # Provisioning requests contain bootstrap credentials. Never reflect
        # submitted values (including a whole nested model) in validation errors.
        errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in errors]
        for error in errors:
            if error["type"] == "union_tag_invalid":
                error["msg"] = "Choose a supported directory join mode."
    if path.startswith("/api/integration-modules/"):
        logger.warning(
            "Webhook payload validation failed",
            request_id=request_id,
            path=path,
            errors=exc.errors(),
            content_type=request.headers.get("content-type"),
            user_agent=request.headers.get("user-agent"),
        )
    if _is_browser_page_request(request):
        opening_page = request.method in {"GET", "HEAD"}
        response = await _render_error_page(
            request,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            title="That link doesn't look right" if opening_page else "Some details need another look",
            message=(
                "Part of the address is missing or mistyped. Check the link, or use the navigation menu to continue."
                if opening_page
                else "We couldn't save that because some details were missing or not in the expected format. "
                "Go back, check the form and try again."
            ),
            detail=_format_error_detail(
                [{key: error.get(key) for key in ("loc", "msg", "type")} for error in errors]
            ),
        )
        return _apply_request_id_header(response, request_id)
    response = JSONResponse(
        content=jsonable_encoder({"detail": errors}),
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )
    return _apply_request_id_header(response, request_id)


@app.exception_handler(StarletteHTTPException)
async def handle_routing_exception(request: Request, exc: StarletteHTTPException):
    """Unknown addresses and unsupported methods raised by the router itself."""

    if _is_browser_page_request(request):
        return await handle_http_exception(request, exc)
    response = await http_exception_handler(request, exc)
    return _apply_request_id_header(response, _get_request_id(request))


@app.exception_handler(HTTPException)
async def handle_http_exception(request: Request, exc: StarletteHTTPException):
    request_id = _get_request_id(request)
    security_alerts.note_refusal(request, exc.status_code, company_id=getattr(exc, "company_id", None))
    error_reference = _generate_error_reference()
    if _request_prefers_json(request) or not _request_accepts_html(request):
        if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
            response = JSONResponse(
                _error_payload(detail="Internal server error", request_id=request_id),
                status_code=exc.status_code,
            )
            if exc.headers:
                for header, value in exc.headers.items():
                    response.headers[header] = value
            return _apply_request_id_header(response, request_id)
        response = await http_exception_handler(request, exc)
        return _apply_request_id_header(response, request_id)
    detail_text = _format_error_detail(exc.detail)
    friendly_titles = {
        status.HTTP_404_NOT_FOUND: "Page not found",
        status.HTTP_403_FORBIDDEN: "Access denied",
        status.HTTP_401_UNAUTHORIZED: "Sign in required",
    }
    friendly_messages = {
        status.HTTP_404_NOT_FOUND: "We couldn't find the page you were looking for. Use the navigation menu to continue.",
        status.HTTP_403_FORBIDDEN: "You don't have permission to view this page. Choose another destination from the menu.",
        status.HTTP_401_UNAUTHORIZED: "Please sign in to continue. You can return to the dashboard to start again.",
    }
    message = friendly_messages.get(exc.status_code) or detail_text or _get_status_phrase(exc.status_code)
    detail_for_template = None
    if detail_text and detail_text != message:
        detail_for_template = detail_text
    log_info(
        "Rendering HTTP error page",
        status_code=exc.status_code,
        request_id=request_id,
        error_reference=error_reference,
        request_path=_get_safe_error_path(request),
    )
    response = await _render_error_page(
        request,
        status_code=exc.status_code,
        title=friendly_titles.get(exc.status_code),
        message=message,
        detail=detail_for_template,
        error_reference=error_reference,
    )
    if exc.headers:
        for header, value in exc.headers.items():
            response.headers[header] = value
    return _apply_request_id_header(response, request_id)


@app.exception_handler(action_confirmation.ConfirmationRequired)
async def handle_confirmation_required(request: Request, exc: action_confirmation.ConfirmationRequired):
    """Send a form posted without JavaScript to the page that asks for a code."""
    if not _is_browser_page_request(request):
        return await handle_http_exception(request, exc)
    came_from = urlsplit(request.headers.get("referer") or "")
    next_path = "/"
    if came_from.netloc == request.url.netloc:
        next_path = _safe_next_path(came_from.path + (f"?{came_from.query}" if came_from.query else "")) or "/"
    return RedirectResponse(
        url=f"{action_confirmation.CONFIRMATION_PAGE_PATH}?next={quote(next_path, safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
        headers=exc.headers,
    )


@app.exception_handler(DatabaseTimeoutError)
async def handle_database_timeout(request: Request, exc: DatabaseTimeoutError):
    """Report temporary database overload without doing more database work."""
    request_id = _get_request_id(request)
    log_warning(
        "Database temporarily unavailable",
        event="database.unavailable",
        request_id=request_id,
        path=_get_safe_error_path(request),
        error_type=type(exc).__name__,
    )
    detail = "Service temporarily unavailable. Please try again shortly."
    headers = {"Retry-After": "5", "Cache-Control": "no-store"}
    # Error-page context loads the signed-in user and navigation from the
    # database, which would queue another request on an already exhausted pool.
    if request.url.path.startswith("/api/") or _request_prefers_json(request):
        response = JSONResponse(
            _error_payload(detail=detail, request_id=request_id),
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers=headers,
        )
    else:
        response = PlainTextResponse(
            detail,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers=headers,
        )
    return _apply_request_id_header(response, request_id)


@app.exception_handler(Exception)
async def handle_unexpected_exception(request: Request, exc: Exception):  # pragma: no cover - defensive
    # User middleware runs outside Starlette's typed exception handlers.
    if isinstance(exc, DatabaseTimeoutError):
        return await handle_database_timeout(request, exc)
    request_id = _get_request_id(request)
    error_reference = _generate_error_reference()
    log_error(
        "Unhandled application error",
        exc=exc,
        event="app.unhandled_exception",
        request_id=request_id,
        error_reference=error_reference,
        path=_get_safe_error_path(request),
    )
    if _request_prefers_json(request):
        response = JSONResponse(
            _error_payload(detail="Internal server error", request_id=request_id),
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
        return _apply_request_id_header(response, request_id)
    if not _request_accepts_html(request):
        response = PlainTextResponse("Internal Server Error", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return _apply_request_id_header(response, request_id)
    response = await _render_error_page(
        request,
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        title="Something went wrong",
        message="We ran into a problem while loading this page. Try again, or pick another destination from the menu.",
        detail=_format_error_detail(exc),
        error_reference=error_reference,
    )
    return _apply_request_id_header(response, request_id)


async def _resolve_initial_company_id(user: dict[str, Any]) -> int | None:
    return await company_access.first_accessible_company_id(user)




_build_menu_access_map = build_menu_access_map


def _menu_can(menu_access: dict[str, Any] | None, key: str, *, write: bool = False) -> bool:
    return menu_has_access(menu_access, key, write=write)


async def _has_menu_page_access(request: Request, user: Mapping[str, Any], key: str, *, write: bool = False) -> bool:
    """Return whether the authenticated user has explicit access to a menu-owned page.

    Super administrators keep unrestricted access. Other users must have the
    requested menu permission on their active company membership; baseline
    authenticated menu items are intentionally not elevated here.
    """
    if user.get("is_super_admin"):
        return True

    membership = getattr(request.state, "active_membership", None)
    active_company_id = getattr(request.state, "active_company_id", None) or user.get("company_id")
    if membership is None and active_company_id is not None:
        try:
            membership = await user_company_repo.get_user_company(int(user["id"]), int(active_company_id))
        except (TypeError, ValueError):
            membership = None
        except Exception as exc:  # pragma: no cover - defensive fallback for tests without DB
            log_error("Failed to load active membership for menu access", error=str(exc))
            membership = None
        if membership is not None:
            request.state.active_membership = membership

    membership_data = membership or {}
    is_helpdesk_technician = await _is_helpdesk_technician(user, request)
    has_issue_tracker_access = await _has_issue_tracker_access(user, request)
    has_marketing_access = await _has_marketing_access(user, request)
    menu_access = _build_menu_access_map(
        is_super_admin=False,
        membership_data=membership_data,
        is_helpdesk_technician=is_helpdesk_technician,
        has_issue_tracker_access=has_issue_tracker_access,
        has_marketing_access=has_marketing_access,
    )
    return _menu_can(menu_access, key, write=write)


async def _require_menu_page_access(
    request: Request,
    key: str,
    *,
    write: bool = False,
    detail: str = "Page access permission required",
) -> tuple[dict[str, Any] | None, RedirectResponse | None]:
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return None, redirect
    if not await _has_menu_page_access(request, user, key, write=write):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    return user, None

def _membership_menu_can(user: dict[str, Any], membership: dict[str, Any] | None, key: str, *, write: bool = False) -> bool:
    return membership_menu_can(user, membership, key, write=write)


async def _get_effective_company_membership(
    request: Request, user_id: int, company_id: int
) -> dict[str, Any] | None:
    """Load membership data without discarding an active role simulation.

    Super admins do not normally need a persisted company membership.  While
    viewing as a role, page loaders must therefore use the virtual membership
    installed by :func:`role_switching.apply_selected_role` rather than the
    (usually absent) database row.
    """

    membership = await user_company_repo.get_user_company(user_id, company_id)
    return role_switching.effective_membership(request, membership)


def _build_module_lookup(module_list: list[Any]) -> dict[str, dict[str, Any]]:
    """Index valid module records without trusting database JSON shapes."""
    return {
        slug: module
        for module in module_list
        if isinstance(module, dict)
        and isinstance((slug := module.get("slug")), str)
        and slug
    }


async def _build_base_context(
    request: Request,
    user: dict[str, Any],
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    session = await session_manager.load_session(request)
    impersonator_user = None
    impersonation_started_at = None
    is_impersonating = False
    if session and session.impersonator_user_id is not None:
        is_impersonating = True
        impersonation_started_at = session.impersonation_started_at
        cached_impersonator = getattr(request.state, "impersonator_profile", None)
        if cached_impersonator and int(cached_impersonator.get("id", 0)) == session.impersonator_user_id:
            impersonator_user = cached_impersonator
        else:
            try:
                impersonator_user = await user_repo.get_user_by_id(session.impersonator_user_id)
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Failed to load impersonator user context", error=str(exc))
                impersonator_user = None
            else:
                request.state.impersonator_profile = impersonator_user
    available_companies = getattr(request.state, "available_companies", None)
    if available_companies is None:
        access_user = user
        if getattr(request.state, "role_switcher_allowed", False):
            access_user = {**user, "is_super_admin": True}
        available_companies = await company_access.list_accessible_companies(access_user)
        request.state.available_companies = available_companies
    active_company_id = getattr(request.state, "active_company_id", None)
    if active_company_id is None and session:
        active_company_id = session.active_company_id
        request.state.active_company_id = active_company_id
    active_company = None
    for company in available_companies:
        if company.get("company_id") == active_company_id:
            active_company = company
            break
    membership = None
    if active_company_id is not None:
        membership = await user_company_repo.get_user_company(user["id"], int(active_company_id))
        membership = role_switching.effective_membership(request, membership)
        request.state.active_membership = membership

    membership_data = membership or {}
    is_super_admin = bool(user.get("is_super_admin"))
    staff_permission_level = int(membership_data.get("staff_permission") or 0)
    is_helpdesk_technician = await _is_helpdesk_technician(user, request)
    has_admin_technician_access = await _has_admin_technician_access(user, request)
    has_issue_tracker_access = await _has_issue_tracker_access(user, request)
    has_marketing_access = await _has_marketing_access(user, request)
    menu_access = _build_menu_access_map(
        is_super_admin=is_super_admin,
        membership_data=membership_data,
        is_helpdesk_technician=is_helpdesk_technician,
        has_issue_tracker_access=has_issue_tracker_access,
        has_marketing_access=has_marketing_access,
    )

    def _has_permission(flag: str) -> bool:
        return bool(membership_data.get(flag))
    
    # Check BCP permissions - use new continuity.access permission system
    can_view_bcp = is_super_admin or _has_permission("can_view_bcp")
    can_edit_bcp = await _can_edit_bcp(user, active_company_id)

    permission_flags = {
        "can_access_shop": _menu_can(menu_access, "menu.shop"),
        "can_access_cart": _menu_can(menu_access, "menu.shop", write=True),
        "can_access_orders": _menu_can(menu_access, "menu.orders") or is_super_admin or _has_permission("can_access_orders"),
        "can_access_quotes": _menu_can(menu_access, "menu.quotes") or is_super_admin or _has_permission("can_access_quotes"),
        "can_access_forms": _menu_can(menu_access, "menu.forms") or is_super_admin or _has_permission("can_access_forms"),
        "can_manage_assets": _menu_can(menu_access, "menu.assets", write=True) or is_super_admin or _has_permission("can_manage_assets"),
        "can_manage_licenses": _menu_can(menu_access, "menu.m365.licenses", write=True) or is_super_admin or _has_permission("can_manage_licenses"),
        "can_manage_invoices": _menu_can(menu_access, "menu.invoices") or is_super_admin or _has_permission("can_manage_invoices"),
        "can_manage_staff": (
            is_super_admin
            or (
                _menu_can(menu_access, "menu.staff")
                and (_has_permission("can_manage_staff") or staff_permission_level > 0)
            )
        ),
        "can_manage_issues": _menu_can(menu_access, "menu.issues", write=True) or has_issue_tracker_access,
        "can_view_compliance": _menu_can(menu_access, "menu.compliance") or is_super_admin or _has_permission("can_view_compliance"),
        "can_view_bcp": _menu_can(menu_access, "menu.continuity") or can_view_bcp,
        "can_edit_bcp": can_edit_bcp,
        "can_view_m365_best_practices": _menu_can(menu_access, "menu.m365.best_practices") or is_super_admin or _has_permission("can_view_m365_best_practices"),
        "can_view_compliance_checks": _menu_can(menu_access, "menu.compliance_checks") or is_super_admin or _has_permission("can_view_compliance_checks"),
        "can_manage_compliance_checks": _menu_can(menu_access, "menu.compliance_checks.library", write=True) or is_super_admin or _has_permission("can_manage_compliance_checks"),
        "can_view_m365_user_mailboxes": _menu_can(menu_access, "menu.m365.user_mailboxes") or is_super_admin or _has_permission("can_view_m365_user_mailboxes"),
        "can_view_m365_shared_mailboxes": _menu_can(menu_access, "menu.m365.shared_mailboxes") or is_super_admin or _has_permission("can_view_m365_shared_mailboxes"),
        "can_access_m365_signatures": _menu_can(menu_access, "menu.m365.signatures") or is_super_admin,
        "can_access_m365_spam_purge": _menu_can(menu_access, "menu.m365.spam_purge", write=True),
        "can_access_m365_group_cleanup": _menu_can(menu_access, "menu.m365.group_cleanup") or is_super_admin,
        "can_access_chat": _menu_can(menu_access, "menu.chat") or is_super_admin or _has_permission("can_access_chat"),
        "can_access_marketing": _menu_can(menu_access, "menu.marketing") or has_marketing_access,
        "can_manage_subscriptions": _menu_can(menu_access, "menu.subscriptions", write=True),
        "can_access_reports": _menu_can(menu_access, "menu.reports"),
        "can_access_reporting": _menu_can(menu_access, "menu.reporting"),
        "can_access_admin_company": _menu_can(menu_access, "menu.admin.company"),
        "menu_access": menu_access,
        "menu_permission_catalogue": catalogue_for_api(),
    }

    module_lookup = getattr(request.state, "module_lookup", None)
    if module_lookup is None:
        try:
            module_list = await modules_service.list_modules()
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Failed to load integration modules for context", error=str(exc))
            module_list = []
        module_lookup = _build_module_lookup(module_list)
        request.state.module_lookup = module_lookup
    
    role_switcher_allowed = bool(getattr(request.state, "role_switcher_allowed", False))
    role_switcher_roles: list[dict[str, Any]] = []
    if role_switcher_allowed:
        role_switcher_roles = sorted(await role_repo.list_roles(), key=lambda item: str(item.get("name") or "").casefold())
    selected_role = getattr(request.state, "selected_role", None)

    context: dict[str, Any] = {
        "request": request,
        "app_name": settings.app_name,
        "current_year": datetime.utcnow().year,
        "user": user,
        "current_user": user,
        "available_companies": available_companies,
        "active_company": active_company,
        "active_company_id": active_company_id,
        "active_membership": membership,
        "csrf_token": session.csrf_token if session else None,
        "staff_permission": staff_permission_level,
        "is_super_admin": is_super_admin,
        "role_switcher_allowed": role_switcher_allowed,
        "role_switcher_roles": role_switcher_roles,
        "selected_role_id": selected_role.get("id") if selected_role else None,
        "selected_role": selected_role,
        "is_helpdesk_technician": is_helpdesk_technician,
        "has_admin_technician_access": has_admin_technician_access,
        "is_company_admin": is_super_admin or _menu_can(menu_access, "menu.admin.company"),
        "integration_modules": module_lookup,
        # Normalised, read-only-by-convention feature map for templates.  Keep
        # integration_modules above for callers which need module metadata.
        "module_enabled": {
            slug: bool(module.get("enabled"))
            for slug, module in (module_lookup or {}).items()
        },
        "enabled_module_slugs": frozenset(
            slug
            for slug, module in (module_lookup or {}).items()
            if bool(module.get("enabled"))
        ),
        "syncro_module_enabled": bool((module_lookup or {}).get("syncro", {}).get("enabled")),
        "enable_auto_refresh": bool(settings.enable_auto_refresh),
        "matrix_chat_enabled": settings.matrix_enabled,
        "is_impersonating": is_impersonating,
        "trusted_network": is_trusted_network(request),
        "impersonator_user": impersonator_user,
        "impersonation_started_at": impersonation_started_at,
        "has_issue_tracker_access": has_issue_tracker_access,
        "can_access_tickets": _menu_can(menu_access, "menu.tickets"),
        "can_access_all_tickets": _menu_can(menu_access, "menu.tickets", write=True),
    }
    context.update(permission_flags)

    # Policy re-acceptance: show a banner when the user's accepted version
    # does not match the current LEGAL_POLICIES_UPDATED constant.
    context["policies_update_pending"] = user.get("policies_accepted_version") != LEGAL_POLICIES_UPDATED
    context["legal_policies_updated"] = LEGAL_POLICIES_UPDATED
    context["legal_policies_change_summary"] = LEGAL_POLICIES_CHANGE_SUMMARY

    if extra:
        context.update(extra)

    if "suggest_passkey" not in context:
        try:
            context["suggest_passkey"] = await admin_sign_in.suggest_passkey(user, session)
        except Exception as exc:  # pragma: no cover - a reminder must never break a page
            log_error("Failed to check for a passkey", error=str(exc))

    cart_summary = {"item_count": 0, "total_quantity": 0, "subtotal": Decimal("0")}
    if session:
        try:
            cart_summary = await cart_repo.summarise_cart(session.id)
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Failed to summarise cart", error=str(exc))
    context["cart_summary"] = cart_summary
    if "notification_unread_count" not in context:
        unread_count = 0
        user_id = user.get("id")
        if user_id is not None:
            try:
                unread_count = await notifications_repo.count_notifications(
                    user_id=int(user_id),
                    read_state="unread",
                )
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Failed to count unread notifications", error=str(exc))
        context["notification_unread_count"] = unread_count
    if "chat_open_count" not in context:
        open_chat_count = 0
        user_id = user.get("id")
        can_view_chat = (
            is_super_admin
            or is_helpdesk_technician
            or permission_flags["can_access_chat"]
        )
        if settings.matrix_enabled and can_view_chat and user_id is not None:
            try:
                if is_super_admin or is_helpdesk_technician:
                    open_chat_count = await chat_repo.count_rooms(status="open")
                else:
                    company_id = user.get("company_id") or active_company_id
                    open_chat_count = await chat_repo.count_rooms(
                        user_id=int(user_id),
                        company_id=int(company_id) if company_id is not None else None,
                        status="open",
                    )
            except Exception as exc:  # pragma: no cover - defensive logging
                log_error("Failed to count open chats", error=str(exc))
        context["chat_open_count"] = open_chat_count
    if "defender_detection_count" not in context:
        detection_count = 0
        if active_company_id is not None and (is_super_admin or _menu_can(menu_access, "menu.defender")):
            try:
                detection_count = await defender_repo.active_detection_count(int(active_company_id))
            except Exception as exc:  # pragma: no cover - defensive fallback
                log_error("Failed to count active Defender detections", error=str(exc))
        context["defender_detection_count"] = detection_count
    return context


async def _build_public_context(
    request: Request,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "request": request,
        "app_name": settings.app_name,
        "current_year": datetime.utcnow().year,
        "user": None,
        "current_user": None,
        "available_companies": [],
        "active_company": None,
        "active_company_id": None,
        "active_membership": None,
        "csrf_token": None,
        "staff_permission": 0,
        "is_super_admin": False,
        "is_helpdesk_technician": False,
        "is_company_admin": False,
        "can_access_shop": False,
        "can_access_cart": False,
        "can_access_orders": False,
        "can_access_quotes": False,
        "can_access_forms": False,
        "can_manage_assets": False,
        "can_manage_licenses": False,
        "can_manage_invoices": False,
        "can_manage_staff": False,
        "can_view_compliance": False,
        "can_view_m365_best_practices": False,
        "can_view_compliance_checks": False,
        "can_manage_compliance_checks": False,
        "can_view_m365_user_mailboxes": False,
        "can_view_m365_shared_mailboxes": False,
        "can_access_chat": False,
        "can_access_marketing": False,
        "cart_summary": {"item_count": 0, "total_quantity": 0, "subtotal": Decimal("0")},
        "notification_unread_count": 0,
        "chat_open_count": 0,
        "defender_detection_count": 0,
        "enable_auto_refresh": bool(settings.enable_auto_refresh),
        "matrix_chat_enabled": settings.matrix_enabled,
        "integration_modules": {},
        "module_enabled": {},
        "enabled_module_slugs": frozenset(),
        "trusted_network": is_trusted_network(request),
    }
    if extra:
        context.update(extra)
    return context


async def _build_portal_context(
    request: Request,
    user: dict[str, Any] | None,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if user:
        return await _build_base_context(request, user, extra=extra)
    return await _build_public_context(request, extra=extra)


async def _get_optional_user(
    request: Request,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    session = await session_manager.load_session(request)
    if not session:
        return None, None
    request.state.session = session
    user = await user_repo.get_user_by_id(session.user_id)
    if not user:
        return None, None
    if not is_user_active(user):
        await session_manager.revoke_session(session)
        return None, None
    if await _user_requires_totp_enrollment(user) or await admin_sign_in.must_add_passkey(user, session):
        return None, None
    user = await role_switching.apply_selected_role(request, user, session)
    request.state.active_company_id = session.active_company_id
    membership = None
    if session.active_company_id is not None:
        try:
            membership = await user_company_repo.get_user_company(user["id"], int(session.active_company_id))
        except Exception:  # pragma: no cover - defensive
            membership = None
        membership = role_switching.effective_membership(request, membership)
        if membership is not None:
            request.state.active_membership = membership
    return user, membership


async def _build_consolidated_overview(
    request: Request, user: dict[str, Any]
) -> dict[str, Any]:
    """Build the home-page dashboard payload.

    Delegates to :func:`app.services.dashboard.build_dashboard`. The wrapper
    is kept so other tests/code monkey-patching this name keep working.
    """
    return await dashboard_service.build_dashboard(request, user)


async def _render_template(
    template_name: str,
    request: Request,
    user: dict[str, Any],
    *,
    extra: dict[str, Any] | None = None,
):
    from app.security.flash import clear_flash, pop_flash

    context = await _build_base_context(request, user, extra=extra)
    if context.get("page_flash") is None:
        context["page_flash"] = _derive_page_flash(context, template_name=template_name)
    # Fall back to flash cookie when no context-derived flash is present.
    if context.get("page_flash") is None:
        context["page_flash"] = pop_flash(request)
    response = templates.TemplateResponse(context["request"], template_name, context)
    # Always clear the flash cookie so it is consumed exactly once.
    clear_flash(response)
    return response


async def _render_custom_form_page(
    template_name: str,
    request: Request,
    user: dict[str, Any],
    *,
    extra: dict[str, Any] | None = None,
) -> Response:
    return await _render_template(template_name, request, user, extra=extra)


forms_api.configure_rendering(_render_custom_form_page, templates.TemplateResponse)


@app.get("/shared-credentials", response_class=HTMLResponse)
async def shared_credentials_page(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    if getattr(request.state, "active_company_id", None) is None:
        raise HTTPException(status_code=403, detail="Select a company to view shared credentials")
    if not await credential_feature_repo.is_enabled(int(request.state.active_company_id)):
        raise HTTPException(status_code=404, detail="Credential vault unavailable")
    return await _render_template(
        "shared_credentials.html", request, user, extra={"title": "Shared credentials"}
    )


bcp.configure_page_rendering(
    build_base_context=_build_base_context,
    templates=templates,
)


_PORTAL_STATUS_BADGE_MAP: dict[str, str] = {
    "open": "badge--warning",
    "in_progress": "badge--warning",
    "pending": "badge--warning",
    "resolved": "badge--success",
    "closed": "badge--muted",
}


async def _load_license_context(
    request: Request,
    *,
    require_manage: bool = True,
    require_order: bool = False,
):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return user, None, None, None, redirect
    is_super_admin = bool(user.get("is_super_admin"))
    company_id_raw = user.get("company_id")
    if company_id_raw is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No company associated with the current user",
        )
    try:
        company_id = int(company_id_raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid company identifier")
    membership = await _get_effective_company_membership(request, user["id"], company_id)
    can_manage = bool(membership and membership.get("can_manage_licenses"))
    can_order = bool(membership and membership.get("can_order_licenses"))
    can_view_licenses = _membership_menu_can(user, membership, "menu.m365.licenses")
    can_write_licenses = _membership_menu_can(user, membership, "menu.m365.licenses", write=True)
    if require_manage and not (is_super_admin or can_manage or can_view_licenses):
        return (
            user,
            membership,
            None,
            company_id,
            RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER),
        )
    if require_order and not (is_super_admin or can_order or can_write_licenses):
        return (
            user,
            membership,
            None,
            company_id,
            RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER),
        )
    company = await company_repo.get_company_by_id(company_id)
    return user, membership, company, company_id, None


async def _send_license_webhook(
    *,
    action: str,
    company_id: int,
    license_id: int,
    quantity: int,
) -> None:
    if not settings.licenses_webhook_url or not settings.licenses_webhook_api_key:
        return
    payload = {
        "companyId": company_id,
        "licenseId": license_id,
        "quantity": quantity,
        "action": action,
    }
    headers = {
        "x-api-key": settings.licenses_webhook_api_key,
        "Content-Type": "application/json",
    }
    try:
        await webhook_monitor.enqueue_event(
            name="license-change",
            target_url=str(settings.licenses_webhook_url),
            payload=payload,
            headers=headers,
            max_attempts=5,
            backoff_seconds=300,
            attempt_immediately=True,
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to enqueue license webhook", error=str(exc))


async def _load_company_section_context(
    request: Request,
    *,
    permission_field: str,
    allow_super_admin_without_company: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, int | None, RedirectResponse | None]:
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return user, None, None, None, redirect

    is_super_admin = bool(user and user.get("is_super_admin"))
    company_id_raw = user.get("company_id") if user else None
    if company_id_raw is None:
        if is_super_admin and allow_super_admin_without_company:
            return user, None, None, None, None
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No company associated with the current user",
        )
    try:
        company_id = int(company_id_raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid company identifier") from exc

    membership = await _get_effective_company_membership(request, user["id"], company_id)
    if permission_field in COMMERCE_PERMISSION_FIELDS:
        has_permission = commerce_scope(user, membership, COMMERCE_PERMISSION_FIELDS[permission_field]) != "none"
    else:
        has_permission = bool(membership and membership.get(permission_field))
    if permission_field in {"can_access_shop", "can_access_cart"}:
        has_permission = _membership_menu_can(
            user, membership, "menu.shop", write=permission_field == "can_access_cart"
        )
    if not (is_super_admin or has_permission):
        return (
            user,
            membership,
            None,
            company_id,
            RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER),
        )

    company = await company_repo.get_company_by_id(company_id)
    return user, membership, company, company_id, None


def _companies_redirect(
    *,
    company_id: int | None = None,
    success: str | None = None,
    error: str | None = None,
    extra: dict[str, str] | None = None,
) -> RedirectResponse:
    params: dict[str, str] = {}
    if company_id is not None:
        params["company_id"] = str(company_id)
    if extra:
        for key, value in extra.items():
            if value is None:
                continue
            params[key] = value
    query = urlencode(params)
    url = "/admin/companies"
    if query:
        url = f"{url}?{query}"
    response = RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)
    if success:
        set_flash(response, success.strip()[:200], "success")
    elif error:
        set_flash(response, error.strip()[:200], "error")
    return response


def _company_edit_redirect(
    *,
    company_id: int,
    success: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    url = f"/admin/companies/{company_id}/edit"
    response = RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)
    if success:
        set_flash(response, success.strip()[:200], "success")
    elif error:
        set_flash(response, error.strip()[:200], "error")
    return response





def _sanitize_message(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:200]


def _page_flash(message: str | None, variant: str = "info") -> dict[str, str] | None:
    """Return a normalized toast payload for page-level flash messaging."""
    text = _sanitize_message(message)
    if text is None:
        return None
    normalized_variant = str(variant or "info").strip().lower()
    if normalized_variant not in {"info", "success", "warning", "error"}:
        normalized_variant = "info"
    return {"message": text, "variant": normalized_variant}


def _derive_page_flash(
    context: Mapping[str, Any],
    *,
    template_name: str | None = None,
) -> dict[str, str] | None:
    """Infer a single flash payload from known context keys by precedence."""
    for key, variant in (
        ("error_message", "error"),
        ("cart_error", "error"),
        ("reply_error", "error"),
        ("success_message", "success"),
        ("cart_message", "success"),
        ("status_message", "info"),
        ("order_message", "info"),
    ):
        flash = _page_flash(context.get(key), variant)
        if flash:
            return flash

    errors = context.get("errors")
    if isinstance(errors, Sequence) and not isinstance(errors, (str, bytes, bytearray)):
        collected: list[str] = []
        for entry in errors:
            message = _sanitize_message(str(entry) if entry is not None else None)
            if message:
                collected.append(message)
        if collected:
            flash = _page_flash("; ".join(collected), "error")
            if flash:
                return flash

    return None


def _sanitize_local_redirect_target(
    candidate: str | None,
    *,
    fallback: str,
    allowed_prefixes: Sequence[str] | None = None,
) -> str:
    """Return a safe local redirect target, or fallback when invalid."""
    if not isinstance(candidate, str):
        return fallback

    target = candidate.strip()
    if not target:
        return fallback

    if _has_invalid_percent_encoding(target):
        return fallback
    try:
        normalized = unquote_to_bytes(target).decode("utf-8").replace("\\", "/")
    except UnicodeDecodeError:
        return fallback

    parsed = URL(normalized)
    if parsed.scheme or parsed.netloc:
        return fallback

    if not normalized.startswith("/") or normalized.startswith("//"):
        return fallback

    if any(ord(char) < 32 or ord(char) == 127 for char in normalized):
        return fallback

    if allowed_prefixes and not any(normalized.startswith(prefix) for prefix in allowed_prefixes):
        return fallback

    return normalized


def _has_invalid_percent_encoding(value: str) -> bool:
    """Return True when ``value`` contains malformed percent escapes."""
    length = len(value)
    index = 0
    while index < length:
        if value[index] == "%":
            if index + 2 >= length:
                return True
            if value[index + 1] not in "0123456789ABCDEFabcdef":
                return True
            if value[index + 2] not in "0123456789ABCDEFabcdef":
                return True
            index += 3
            continue
        index += 1
    return False




async def _render_impersonation_dashboard(
    request: Request,
    user: dict[str, Any],
    *,
    error_message: str | None = None,
    success_message: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    try:
        candidates = await impersonation_service.list_impersonatable_users()
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to enumerate impersonation candidates", error=str(exc))
        candidates = []
        if error_message is None:
            error_message = "Unable to load impersonation candidates."
        status_code = status.HTTP_500_INTERNAL_SERVER_ERROR

    context = await _build_base_context(
        request,
        user,
        extra={
            "title": "User impersonation",
            "impersonation_candidates": candidates,
            "impersonation_error": error_message,
            "impersonation_success": success_message,
        },
    )
    return templates.TemplateResponse(
        context["request"],
        "admin/impersonation.html",
        context,
        status_code=status_code,
    )




@app.on_event("startup")
async def on_startup() -> None:
    # Startup must not depend on GitHub or other external services. The system
    # update command performs a remote Git query and tray downloads can take
    # minutes; awaiting either here prevents Uvicorn from completing lifespan
    # startup and causes systemd's Type=notify unit to remain "activating".
    # Both operations remain available through their scheduled/admin actions.
    log_info("Application startup phase", phase="database_connect")
    await db.connect_when_available()
    log_info("Application startup phase complete", phase="database_connect")
    # The RMM event log database is optional and separate; connect() creates
    # missing tables and never raises, so a bad EVENT_LOG_DB_* setting only
    # switches event log collection off.
    await event_log_db.connect()
    # The RMM stats database works the same way (STATS_DB_*); without it
    # checks still run but no history is kept.
    await stats_db.connect()
    # Production schema changes are an explicit deployment phase.  Keeping this
    # behind an opt-in is useful for isolated developer/test databases without
    # allowing every production worker to race the deploy coordinator.
    if settings.migration_bootstrap_on_start:
        if settings.environment.strip().lower() == "production":
            raise RuntimeError("MIGRATION_BOOTSTRAP_ON_START is not permitted in production")
        await db.run_migrations()
    async def _bootstrap_default_bcp_template() -> None:
        from app.services.bcp_template import bootstrap_default_template

        await bootstrap_default_template()

    async def _migrate_sync_m365_data_tasks() -> None:
        """For companies that only have legacy sync_m365_data tasks, create the three
        split tasks (sync_m365_licenses, sync_m365_contacts, sync_m365_mailboxes) at
        staggered times and deactivate the old task to avoid gateway timeouts."""
        legacy_commands = {"sync_m365_data", "sync_o365"}
        all_tasks = await scheduled_tasks_repo.list_tasks(include_inactive=False)
        # Group tasks by company_id
        from collections import defaultdict
        by_company: dict[int, list[dict]] = defaultdict(list)
        for t in all_tasks:
            cid = t.get("company_id")
            if cid is not None:
                by_company[int(cid)].append(t)
        migrated = 0
        for company_id, company_tasks in by_company.items():
            commands_for_company = {t["command"] for t in company_tasks}
            has_legacy = bool(legacy_commands & commands_for_company)
            if not has_legacy:
                continue
            # Find an existing company name from the legacy task name if possible
            legacy_task = next(
                (t for t in company_tasks if t.get("command") in legacy_commands), None
            )
            task_name_prefix = ""
            if legacy_task:
                raw_name: str = legacy_task.get("name") or ""
                for suffix in (" - Sync Microsoft 365 data", " - Sync O365", " - Sync M365"):
                    if raw_name.endswith(suffix):
                        task_name_prefix = raw_name[: -len(suffix)]
                        break
            for command, label_suffix in (
                ("sync_m365_licenses", "Sync Microsoft 365 licenses"),
                ("sync_m365_contacts", "Sync Microsoft 365 contacts"),
                ("sync_m365_mailboxes", "Sync Microsoft 365 mailboxes"),
            ):
                if command not in commands_for_company:
                    label = (
                        f"{task_name_prefix} - {label_suffix}"
                        if task_name_prefix
                        else label_suffix
                    )
                    await scheduled_tasks_repo.create_task(
                        name=label,
                        command=command,
                        cron=_random_daily_cron(),
                        company_id=company_id,
                        active=True,
                    )
            # Deactivate the legacy task so data is no longer synced twice
            for t in company_tasks:
                if t.get("command") in legacy_commands:
                    await scheduled_tasks_repo.set_task_active(t["id"], False)
            migrated += 1
            log_info(
                "Migrated legacy sync_m365_data task to split tasks",
                company_id=company_id,
            )
        if migrated:
            log_info("sync_m365_data migration complete", companies_migrated=migrated)

    async def _migrate_and_backfill_m365_sync_tasks() -> None:
        # Sequential so the backfill sees the split tasks the migration made.
        await _migrate_sync_m365_data_tasks()
        await m365_sync_schedule_service.backfill_sync_tasks()

    async def _seed_demo_data_once() -> None:
        from app.services import demo_seeding as demo_seeding_service

        result = await demo_seeding_service.seed_demo_data()
        if result.get("skipped"):
            log_info("Demo data already seeded – skipping startup seed")
        else:
            log_info("Demo data seeded on startup", **{k: v for k, v in result.items() if k != "skipped"})

    from app.services import tray as tray_service

    startup_tasks = [
        ("reconcile_tray_device_assets", tray_service.reconcile_device_assets()),
        ("sync_change_log_sources", change_log_service.sync_change_log_sources()),
        ("ensure_default_modules", modules_service.ensure_default_modules()),
        ("refresh_all_schedules", automations_service.refresh_all_schedules()),
        ("bootstrap_default_bcp_template", _bootstrap_default_bcp_template()),
        ("migrate_sync_m365_data_tasks", _migrate_and_backfill_m365_sync_tasks()),
        ("seed_demo_data_once", _seed_demo_data_once()),
    ]

    log_info("Application startup phase", phase="local_bootstrap_tasks")
    results = await asyncio.gather(
        *(task for _, task in startup_tasks), return_exceptions=True
    )

    for (name, _), result in zip(startup_tasks, results):
        if isinstance(result, Exception):
            if name == "bootstrap_default_bcp_template":
                log_error(
                    "Failed to bootstrap default BCP template", error=str(result)
                )
            else:
                log_error(
                    "Startup task failed", task=name, error=str(result)
                )
        elif name == "bootstrap_default_bcp_template":
            log_info("BCP default template bootstrapped")
    log_info("Application startup phase complete", phase="local_bootstrap_tasks")

    # Re-apply recorded anonymisations before serving, so a restored database
    # backup never brings an anonymised account back.
    log_info("Application startup phase", phase="erasure_ledger")
    try:
        from app.services import erasure_ledger

        await erasure_ledger.reconcile(reason="startup")
    except Exception as exc:
        # The scheduled check retries; a failure here must not stop startup.
        log_error("Erasure ledger check failed at startup", error=type(exc).__name__)
    log_info("Application startup phase complete", phase="erasure_ledger")

    from app.services import transcript_redaction_backfill, transcript_redaction_learning

    try:
        # Install technician-taught rules before anything is redacted.
        await transcript_redaction_learning.load_rules()
    except Exception as exc:
        log_error("Unable to load learned transcript redaction rules", error=type(exc).__name__)

    async def _redact_existing_transcriptions() -> None:
        try:
            await transcript_redaction_backfill.redact_existing_transcriptions()
        except Exception as exc:
            # Retried on the next start; a failure here must not stop the app.
            log_error("Transcript redaction backfill failed", error=type(exc).__name__)

    global _transcript_redaction_task
    _transcript_redaction_task = asyncio.create_task(
        _redact_existing_transcriptions(), name="transcript-redaction-backfill"
    )
    global _learned_redaction_refresh_task
    _learned_redaction_refresh_task = asyncio.create_task(
        transcript_redaction_learning.refresh_loop(), name="learned-transcript-redaction-refresh"
    )

    if settings.matrix_enabled:
        from app.services import matrix_sync, matrix_ai_waiting_assistant
        import asyncio as _asyncio
        global _matrix_sync_task
        _matrix_sync_task = _asyncio.create_task(matrix_sync.run_sync_loop(), name="matrix-sync")
        _asyncio.create_task(matrix_ai_waiting_assistant.run_worker_loop())

    # Load every built-in feature pack discovered under ``app/features/``.
    pack_slugs = [
        slug.strip()
        for slug in (getattr(settings, "feature_packs", "") or "").split(",")
        if slug.strip()
    ]
    from app.services.component_availability import configure_component_availability

    from app.core.features import discover_builtin_feature_pack_slugs

    availability = configure_component_availability(
        disabled_feature_packs=settings.disabled_feature_packs,
        disabled_modules=settings.disabled_modules,
        known_feature_packs=discover_builtin_feature_pack_slugs(),
        known_modules=(module["slug"] for module in modules_service.DEFAULT_MODULES),
    )
    pack_slugs = [slug for slug in pack_slugs if availability.feature_pack_available(slug)]
    from app.core.module_capabilities import validate_capability_registry

    capability_errors = validate_capability_registry(
        modules_service.DEFAULT_MODULES, configured_feature_packs=pack_slugs
    )
    if capability_errors:
        for error in capability_errors:
            log_error("Module capability validation failed", error=error)
        raise RuntimeError("Invalid module capability registry: " + "; ".join(capability_errors))

    # Relationship workers are part of the RAG feature pack; a disabled pack
    # means no worker is started at all.
    global _rag_relationship_stop, _rag_relationship_tasks
    _rag_relationship_stop = asyncio.Event()
    _rag_relationship_tasks = []
    if (
        settings.enable_background_relationships
        and settings.rag_relationship_workers > 0
        and availability.feature_pack_available("rag_index")
    ):
        for _ in range(settings.rag_relationship_workers):
            _rag_relationship_tasks.append(asyncio.create_task(rag_relationship_service.relationship_worker(_rag_relationship_stop)))

    await scheduler_service.start()
    async def _mailbox_sync_job(job: dict[str, Any]) -> dict[str, Any]:
        count = await m365_service.sync_mailboxes(int(job["company_id"]))
        return {"mailboxes_synced": count}

    async def _group_cleanup_scan_job(job: dict[str, Any]) -> dict[str, Any]:
        result = await m365_group_cleanup_service.scan(int(job["company_id"]))
        return {"groups": len(result["groups"]), "removable_people": result["removable_people"]}

    m365_jobs_service.register("mailbox_sync", _mailbox_sync_job)
    m365_jobs_service.register("group_cleanup_scan", _group_cleanup_scan_job)
    m365_jobs_service.start_worker()
    modules_service.start_xero_token_keepalive()

    if pack_slugs:
        await feature_registry.load_many(pack_slugs)

    plugin_loader = init_plugin_loader(settings.plugin_dirs)
    await plugin_loader.load_all(feature_registry)

    # Optional dev-only auto-reload: when ``FEATURE_PACK_WATCH=true`` is
    # set we start a per-pack ``watchfiles`` watcher so editing any
    # file under ``app/features/<slug>/`` triggers a debounced reload
    # of just that pack.  Off by default in production.
    global _feature_pack_watcher
    _feature_pack_watcher = None
    if getattr(settings, "feature_pack_watch", False) and feature_registry.list():
        from app.core.feature_watcher import FeaturePackWatcher

        _feature_pack_watcher = FeaturePackWatcher(feature_registry)
        await _feature_pack_watcher.start()

    # Apply /etc/myportal.env edits to this worker without a restart; see
    # app/core/env_reload.py. MYPORTAL_ENV_RELOAD_SECONDS=0 turns it off.
    global _env_reloader
    _env_reloader = None
    env_reload_seconds = poll_seconds_from_env()
    if env_reload_seconds > 0:
        _env_reloader = EnvReloader(poll_seconds=env_reload_seconds)
        _env_reloader.start()

    global _app_ready
    _app_ready = True
    worker_readiness.mark_started()
    log_info("Application started", environment=settings.environment)


@app.on_event("shutdown")
async def on_shutdown() -> None:
    global _app_ready
    _app_ready = False
    await m365_jobs_service.stop_worker()
    if _transcript_redaction_task is not None and not _transcript_redaction_task.done():
        # The backfill is idempotent and resumes on the next start.
        _transcript_redaction_task.cancel()
        await asyncio.gather(_transcript_redaction_task, return_exceptions=True)
    if _learned_redaction_refresh_task is not None and not _learned_redaction_refresh_task.done():
        _learned_redaction_refresh_task.cancel()
        await asyncio.gather(_learned_redaction_refresh_task, return_exceptions=True)
    if settings.matrix_enabled:
        from app.services import matrix_sync, matrix_ai_waiting_assistant
        matrix_sync.stop_sync_loop()
        if _matrix_sync_task is not None:
            _matrix_sync_task.cancel()
            await asyncio.gather(_matrix_sync_task, return_exceptions=True)
        matrix_ai_waiting_assistant.stop_worker_loop()
    if globals().get("_rag_relationship_stop") is not None:
        _rag_relationship_stop.set()
    for task in globals().get("_rag_relationship_tasks", []) or []:
        task.cancel()
    if globals().get("_rag_relationship_tasks"):
        await asyncio.gather(*_rag_relationship_tasks, return_exceptions=True)
    if _feature_pack_watcher is not None:
        await _feature_pack_watcher.stop()
    if _env_reloader is not None:
        await _env_reloader.stop()
    await feature_registry.unload_all()
    await modules_service.stop_xero_token_keepalive()
    await scheduler_service.stop()
    await event_log_db.disconnect()
    await stats_db.disconnect()
    await db.disconnect()
    log_info("Application shutdown")


def _first_non_blank(keys: Iterable[str], *sources: Mapping[str, Any]) -> Any | None:
    for source in sources:
        if not source:
            continue
        for key in keys:
            if key not in source:
                continue
            value = source[key]
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return None


def _parse_multipart_fallback(text_body: str) -> dict[str, str]:
    """Parse rudimentary multipart form payloads when the content type is wrong."""

    boundary: str | None = None
    for line in text_body.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        if candidate.startswith("--") and "content-disposition" not in candidate.lower():
            boundary = candidate
            break

    if not boundary:
        return {}

    parts = text_body.split(boundary)
    parsed: dict[str, str] = {}

    for part in parts:
        chunk = part.strip()
        if not chunk or chunk == "--":
            continue
        if chunk.startswith("--") and not chunk.strip("-"):
            continue

        # Remove any leading CRLF left after splitting.
        while chunk.startswith("\r\n"):
            chunk = chunk[2:]

        headers_section, separator, value_section = chunk.partition("\r\n\r\n")
        if not separator:
            continue

        field_name: str | None = None
        for header_line in headers_section.splitlines():
            header = header_line.strip()
            if not header.lower().startswith("content-disposition"):
                continue
            for attribute in header.split(";"):
                attribute = attribute.strip()
                if attribute.lower().startswith("name="):
                    field_name = attribute.split("=", 1)[1].strip().strip('"')
                    break
            if field_name:
                break

        if not field_name:
            continue

        value = value_section.rstrip()
        if value.endswith("--"):
            value = value[:-2].rstrip()

        parsed[field_name] = value

    return parsed


async def _extract_switch_company_payload(request: Request) -> dict[str, Any]:
    raw_content_type = request.headers.get("content-type", "")
    content_type = raw_content_type.split(";", 1)[0].strip().lower()

    data: dict[str, Any] = {}

    if content_type == "application/json":
        try:
            payload = await request.json()
        except (json.JSONDecodeError, ValueError, RuntimeError, UnicodeDecodeError):
            payload = None
        if isinstance(payload, dict):
            return payload
        # Fall back to parsing the raw body below so mislabelled JSON requests
        # (for example, form submissions with an incorrect content type) are
        # still handled gracefully.

    should_attempt_form = content_type in {
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    }

    cached_form: FormData | None = getattr(request, "_form", None)
    form_data: FormData | None
    if cached_form is not None:
        form_data = cached_form
    elif should_attempt_form:
        try:
            form_data = await request.form()
        except Exception:  # pragma: no cover - fallback when Starlette cannot parse the body
            form_data = None
    else:
        form_data = None

    if form_data is not None:
        keys = list(form_data.keys())
        if keys:
            for key in keys:
                values = form_data.getlist(key)
                if values:
                    data[key] = values[0]
            return data

    body_bytes: bytes | None = getattr(request, "_body", None)

    if body_bytes is None:
        try:
            body_bytes = await request.body()
        except RuntimeError:
            body_bytes = getattr(request, "_body", None)

    if not body_bytes:
        return data

    charset = getattr(request, "charset", None) or "utf-8"
    try:
        text_body = body_bytes.decode(charset, errors="replace")
    except LookupError:  # pragma: no cover - unsupported encodings
        text_body = body_bytes.decode("utf-8", errors="replace")

    lower_body = text_body.lower()

    if "content-disposition:" in lower_body and "form-data" in lower_body:
        parsed = _parse_multipart_fallback(text_body)
        if parsed:
            for key, value in parsed.items():
                if key not in data:
                    data[key] = value
            if data:
                return data

    if "=" in text_body or "&" in text_body:
        for key, value in parse_qsl(text_body, keep_blank_values=True):
            if key not in data:
                data[key] = value

        if data:
            return data

    try:
        payload = json.loads(text_body)
    except (json.JSONDecodeError, ValueError):
        return data

    if isinstance(payload, dict):
        return payload

    return data


@app.get("/documentation-search", response_class=HTMLResponse)
async def documentation_search_page(request: Request):
    """Render the permission-scoped asset and knowledge-base search workspace."""
    user, redirect = await _require_menu_page_access(
        request, "menu.documentation_search", detail="Documentation search access required"
    )
    if redirect:
        return redirect
    return await _render_template(
        "documentation_search.html",
        request,
        user,
        extra={"title": "Documentation search"},
    )


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    overview = await _build_consolidated_overview(request, user)

    extra: dict[str, Any] = {
        "title": "Dashboard",
        "dashboard": overview,
        "dashboard_locked": await dashboard_api.dashboard_locked_for_request(
            user, request
        ),
    }
    if isinstance(overview, dict) and "unread_notifications" in overview:
        extra["notification_unread_count"] = overview.get("unread_notifications", 0)

    return await _render_template(
        "dashboard.html",
        request,
        user,
        extra=extra,
    )


@app.get("/licenses", response_class=HTMLResponse)
async def licenses_page(request: Request):
    user, membership, company, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    records = await license_repo.list_company_licenses(company_id)
    formatted: list[dict[str, Any]] = []
    for record in records:
        expiry_value = record.get("expiry_date")
        if isinstance(expiry_value, datetime):
            expiry_display = expiry_value.strftime("%Y-%m-%d")
        elif isinstance(expiry_value, date):
            expiry_display = expiry_value.strftime("%Y-%m-%d")
        elif expiry_value:
            expiry_display = str(expiry_value)
        else:
            expiry_display = ""
        formatted.append(record | {"expiry_display": expiry_display})
    is_super_admin = bool(user.get("is_super_admin"))
    can_order = bool(is_super_admin or (membership and membership.get("can_order_licenses")))
    can_manage = bool(is_super_admin or (membership and membership.get("can_manage_licenses")))
    credentials = await m365_repo.get_credentials(company_id)
    extra = {
        "title": "Licenses",
        "licenses": formatted,
        "company": company,
        "can_order_licenses": can_order,
        "can_manage_licenses": can_manage,
        "can_manage_sku_mappings": is_super_admin,
        "webhook_enabled": bool(settings.licenses_webhook_url and settings.licenses_webhook_api_key),
        "has_m365_credentials": bool(credentials),
    }
    return await _render_template("licenses/index.html", request, user, extra=extra)


@app.get("/licenses/sku-mappings", response_class=JSONResponse)
async def list_license_sku_mappings(request: Request):
    user, _membership, _company, _company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    mappings = await sku_friendly_repo.list_mappings()
    return JSONResponse({"items": mappings})


@app.post("/licenses/sku-mappings", response_class=JSONResponse)
async def upsert_license_sku_mapping(request: Request):
    user, _membership, _company, _company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    try:
        payload = await request.json()
    except Exception as exc:  # pragma: no cover - defensive parsing
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload") from exc
    sku = str(payload.get("sku") or "").strip().upper()
    friendly_name = str(payload.get("friendly_name") or "").strip()
    hidden = bool(payload.get("hidden"))
    if not sku:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="SKU is required")
    if not friendly_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Friendly name is required")
    mapping = await sku_friendly_repo.upsert_mapping(sku, friendly_name, hidden=hidden)
    return JSONResponse({"item": mapping, "success": True})


@app.delete("/licenses/sku-mappings/{sku}", response_class=JSONResponse)
async def delete_license_sku_mapping(request: Request, sku: str):
    user, _membership, _company, _company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    cleaned_sku = sku.strip().upper()
    if not cleaned_sku:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="SKU is required")
    await sku_friendly_repo.delete_mapping(cleaned_sku)
    return JSONResponse({"success": True})


# ---------------------------------------------------------------------------
# Company overview report
# ---------------------------------------------------------------------------
@app.get("/licenses/{license_id}/allocated", response_class=JSONResponse)
async def license_allocations(request: Request, license_id: int):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    record = await license_repo.get_license_by_id(license_id)
    if not record or int(record.get("company_id", 0)) != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="License not found")
    members = await license_repo.list_staff_for_license(license_id)
    return JSONResponse(members)


@app.post("/licenses/{license_id}/order", response_class=JSONResponse)
async def order_license(request: Request, license_id: int):
    user, membership, _, company_id, redirect = await _load_license_context(
        request,
        require_manage=False,
        require_order=True,
    )
    if redirect:
        return redirect
    record = await license_repo.get_license_by_id(license_id)
    if not record or int(record.get("company_id", 0)) != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="License not found")
    try:
        payload = await request.json()
    except Exception as exc:  # pragma: no cover - defensive parsing
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload") from exc
    quantity = int(payload.get("quantity", 0) or 0)
    if quantity <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Quantity must be greater than zero")
    await _send_license_webhook(
        action="order",
        company_id=company_id,
        license_id=license_id,
        quantity=quantity,
    )
    log_info(
        "License order submitted",
        company_id=company_id,
        license_id=license_id,
        quantity=quantity,
        user_id=user.get("id"),
    )
    return JSONResponse({"success": True})


@app.post("/licenses/{license_id}/remove", response_class=JSONResponse)
async def remove_license(request: Request, license_id: int):
    user, membership, _, company_id, redirect = await _load_license_context(
        request,
        require_manage=False,
        require_order=True,
    )
    if redirect:
        return redirect
    record = await license_repo.get_license_by_id(license_id)
    if not record or int(record.get("company_id", 0)) != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="License not found")
    try:
        payload = await request.json()
    except Exception as exc:  # pragma: no cover - defensive parsing
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload") from exc
    quantity = int(payload.get("quantity", 0) or 0)
    if quantity <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Quantity must be greater than zero")
    await _send_license_webhook(
        action="remove",
        company_id=company_id,
        license_id=license_id,
        quantity=quantity,
    )
    log_info(
        "License removal requested",
        company_id=company_id,
        license_id=license_id,
        quantity=quantity,
        user_id=user.get("id"),
    )
    return JSONResponse({"success": True})


@app.post("/switch-company", response_class=RedirectResponse)
async def switch_company(
    request: Request,
):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    session = await session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    body_data = await _extract_switch_company_payload(request)
    query_params = request.query_params

    company_id_raw = _first_non_blank(("companyId", "company_id"), body_data, query_params)
    if company_id_raw is not None:
        try:
            company_id = int(company_id_raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid company identifier")
    else:
        company_id = None

    if company_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="companyId is required")

    return_url_raw = _first_non_blank(("returnUrl", "return_url"), body_data, query_params)
    return_url: str | None = return_url_raw if isinstance(return_url_raw, str) else None

    access_user = user
    if getattr(request.state, "role_switcher_allowed", False):
        access_user = {**user, "is_super_admin": True}
    companies = await company_access.list_accessible_companies(access_user)
    request.state.available_companies = companies

    if any(company.get("company_id") == company_id for company in companies):
        await session_manager.set_active_company(session, company_id)
        user["company_id"] = company_id
        request.state.active_company_id = company_id
    else:
        security_alerts.note_refusal(request, status.HTTP_403_FORBIDDEN, company_id=company_id)

    destination = _sanitize_local_redirect_target(return_url, fallback="/")

    return RedirectResponse(url=destination, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/switch-role", response_class=RedirectResponse)
async def switch_role(request: Request):
    """Select an effective role for the current Super Admin session."""

    session = await session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    actor = await user_repo.get_user_by_id(session.user_id)
    if not actor or not actor.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")

    body_data = await _extract_switch_company_payload(request)
    role_id_raw = _first_non_blank(("roleId", "role_id"), body_data, request.query_params)
    role_id: int | None = None
    if role_id_raw not in (None, "", "super_admin"):
        try:
            role_id = int(role_id_raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role identifier") from None
        if await role_repo.get_role_by_id(role_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found")

    await session_manager.set_selected_role(session, role_id)
    return_url_raw = _first_non_blank(("returnUrl", "return_url"), body_data, request.query_params)
    destination = _sanitize_local_redirect_target(
        return_url_raw if isinstance(return_url_raw, str) else None,
        fallback="/",
    )
    return RedirectResponse(url=destination, status_code=status.HTTP_303_SEE_OTHER)


def _m365_discovered_tenant(request: Request, company_id: int) -> dict[str, str] | None:
    """Return the tenant found by guided setup's sign-in, for confirmation.

    The signed ``m365_discovered`` token carries the tenant name, so it is only
    trusted when its signature is valid, it is recent and it was issued for
    this company.  A bare ``m365_discovered_tenant`` ID from an older redirect
    is still accepted, without a name.
    """
    token = request.query_params.get("m365_discovered")
    if token:
        try:
            data = discovered_tenant_serializer.loads(
                token, max_age=DISCOVERED_TENANT_MAX_AGE_SECONDS
            )
        except BadSignature:
            return None
        if not isinstance(data, dict) or data.get("company_id") != company_id:
            return None
        tenant_id = str(data.get("tenant_id") or "").strip()
        if not tenant_id:
            return None
        return {
            "tenant_id": tenant_id,
            "name": str(data.get("name") or "").strip(),
            "domain": str(data.get("domain") or "").strip(),
            "account": str(data.get("account") or "").strip(),
        }
    legacy_tenant_id = str(request.query_params.get("m365_discovered_tenant") or "").strip()
    if legacy_tenant_id:
        return {"tenant_id": legacy_tenant_id, "name": "", "domain": "", "account": ""}
    return None


@app.get("/m365", response_class=HTMLResponse)
async def m365_page(request: Request):
    user, membership, company, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not _membership_menu_can(user, membership, "menu.m365.configuration"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Office 365 configuration access required")
    credentials = await m365_service.get_credentials(company_id)
    active_connection = await m365_connection_repo.get_active(company_id)
    pending_connection = await m365_connection_repo.get_pending(company_id)
    permission_results = await m365_service.get_last_enterprise_app_permissions(company_id)
    connection_health = build_connection_health(
        credentials,
        active=active_connection,
        pending=pending_connection,
        permission_results=permission_results,
    )
    credential_view = None
    if credentials:
        expires = credentials.get("token_expires_at")
        if isinstance(expires, datetime):
            expires_display = expires.replace(tzinfo=timezone.utc).isoformat()
        elif expires:
            expires_display = str(expires)
        else:
            expires_display = None
        credential_view = {
            "tenant_id": credentials.get("tenant_id"),
            "client_id": credentials.get("client_id"),
            "token_expires_at": expires_display,
        }

    # Fetch per-company admin credentials for super admins
    admin_credential_view = None
    if user.get("is_super_admin"):
        admin_creds = await m365_service.get_company_admin_credentials(company_id)
        if admin_creds:
            admin_expires = admin_creds.get("client_secret_expires_at")
            if isinstance(admin_expires, datetime):
                admin_expires_display = admin_expires.replace(tzinfo=timezone.utc).isoformat()
            elif admin_expires:
                admin_expires_display = str(admin_expires)
            else:
                admin_expires_display = None
            admin_credential_view = {
                "client_id": admin_creds.get("client_id"),
                "tenant_id": admin_creds.get("tenant_id"),
                "client_secret_expires_at": admin_expires_display,
            }

    extra = {
        "title": "M365",
        "company": company,
        "credential": credential_view,
        "admin_credential": admin_credential_view,
        "is_super_admin": bool(user.get("is_super_admin")),
        "has_credentials": bool(credentials),
        "connection_health": connection_health,
        "has_admin_credentials": bool(admin_credential_view),
        "admin_credentials_configured": bool(all(await _get_m365_admin_credentials(company_id))),
        "discovered_tenant": (
            _m365_discovered_tenant(request, company_id) if user.get("is_super_admin") else None
        ),
        # A stored delegated sign-in means an administrator granted consent.
        "consent_granted": bool((credentials or {}).get("refresh_token")),
    }
    return await _render_template("m365/index.html", request, user, extra=extra)


@app.get("/admin/companies/{company_id}/m365", response_class=RedirectResponse)
async def company_m365_connection_page(company_id: int, request: Request):
    """Canonical per-company entry point while preserving the established page."""
    user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    company = await company_repo.get_company_by_id(company_id)
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    session = await session_manager.load_session(request)
    if not session:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    await session_manager.set_active_company(session, company_id)
    return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/m365/benchmarks", response_class=RedirectResponse)
async def m365_benchmarks_redirect(request: Request):
    """Redirect the old CIS Benchmarks page to the merged Best Practices page."""
    return RedirectResponse(url="/m365/best-practices", status_code=status.HTTP_301_MOVED_PERMANENTLY)


@app.post("/m365/benchmarks/run", response_class=RedirectResponse)
async def run_m365_benchmarks(request: Request):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    try:
        await cis_benchmark_service.run_benchmarks(company_id)
        log_info("CIS benchmarks run", company_id=company_id, user_id=user.get("id"))
    except m365_service.M365Error as exc:
        return flash_redirect("/m365/best-practices", str(exc), "error")
    return flash_redirect("/m365/best-practices", "Benchmarks completed", "success")


@app.post("/m365/benchmarks/exclude", response_class=RedirectResponse)
async def exclude_benchmark_check(
    request: Request,
    check_id: str = Form(..., alias="checkId"),
    reason: str = Form("", alias="reason"),
):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    await cis_benchmark_service.add_exclusion(company_id, check_id, reason)
    return flash_redirect("/m365/best-practices", "Check excluded", "success")


@app.post("/m365/benchmarks/exclude/remove", response_class=RedirectResponse)
async def remove_benchmark_exclusion(
    request: Request,
    check_id: str = Form(..., alias="checkId"),
):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    await cis_benchmark_service.remove_exclusion(company_id, check_id)
    return flash_redirect("/m365/best-practices", "Exclusion removed", "success")


# ---------------------------------------------------------------------------
# Microsoft 365 Best Practices
# ---------------------------------------------------------------------------


async def _load_m365_best_practices_context(request: Request, *, super_admin_only: bool = False):
    """Load context for the M365 Best Practices pages.

    A user may view the page if they are a super admin or if their company
    membership grants ``can_view_m365_best_practices``.  Pass
    ``super_admin_only=True`` for endpoints that mutate global settings or
    trigger evaluations.
    """
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return user, None, None, None, redirect
    is_super_admin = bool(user.get("is_super_admin"))
    company_id_raw = user.get("company_id")
    if company_id_raw is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No company associated with the current user",
        )
    try:
        company_id = int(company_id_raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid company identifier") from exc
    membership = await _get_effective_company_membership(request, user["id"], company_id)
    can_view = bool(membership and membership.get("can_view_m365_best_practices"))
    if super_admin_only:
        if not is_super_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    elif not (is_super_admin or can_view):
        return (
            user,
            membership,
            None,
            company_id,
            RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER),
        )
    company = await company_repo.get_company_by_id(company_id)
    return user, membership, company, company_id, None


def _is_valid_m365_best_practice_check_id(check_id: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9_-]+", check_id))


def _can_edit_m365_best_practice_notes(user: dict[str, Any], membership: dict[str, Any] | None) -> bool:
    membership_role = str((membership or {}).get("role_name") or "").strip().lower()
    return bool(
        user.get("is_super_admin")
        or membership_role in {"owner", "administrator", "technician"}
    )


def _can_manage_m365_account_exclusions(user: dict, membership: dict | None) -> bool:
    return bool(
        user.get("is_super_admin")
        or (membership and membership.get("is_admin"))
    )


def _can_submit_m365_best_practice_tickets(user: Mapping[str, Any], company_id: Any) -> bool:
    """Return whether the current M365 best-practices viewer can request help.

    ``_load_m365_best_practices_context`` already restricts page access to the
    active company's super admins and members with M365 best-practices view
    access. Any user who can view a failed check may open a support ticket for
    that company, so this helper only verifies the identifiers required to
    submit the ticket.
    """
    if user.get("id") is None or company_id is None:
        return False
    try:
        return int(company_id) > 0
    except (TypeError, ValueError):
        return False


@app.get("/m365/best-practices", response_class=HTMLResponse)
async def m365_best_practices_page(request: Request):
    user, membership, company, company_id, redirect = await _load_m365_best_practices_context(request)
    if redirect:
        return redirect
    credentials = await m365_service.get_credentials(company_id)
    results = await m365_best_practices_service.get_last_results(company_id)
    secure_score = m365_best_practices_service.get_secure_score_summary(results)
    # Fetch the license-aware Secure Score guidance (current score, achievable
    # maximum, and ranked improvement activities).  This is defensive: the
    # service never raises, but we guard anyway so the page always renders.
    secure_score_guidance = None
    if credentials:
        try:
            secure_score_guidance = await m365_secure_score_service.get_secure_score_guidance(company_id)
        except Exception:  # pragma: no cover - defensive, service is already safe
            secure_score_guidance = None
    catalog = m365_best_practices_service.list_best_practices()
    enabled_ids = await m365_best_practices_service.get_enabled_check_ids(company_id)
    enabled_catalog = [bp for bp in catalog if bp["id"] in enabled_ids]
    excluded_ids = await m365_best_practices_service.get_company_exclusions(company_id)
    excluded_results = [
        {
            "check_id": bp["id"],
            "check_name": bp.get("name") or bp["id"],
            "description": bp.get("description", ""),
            "status": "excluded",
            "details": "Excluded for this company.",
            "run_at": None,
            "is_cis_benchmark": bool(bp.get("is_cis_benchmark")),
            "cis_group": bp.get("cis_group", ""),
            "risk_score": bp.get("risk_score", 0),
            "risk_severity": bp.get("risk_severity", "medium"),
        }
        for bp in enabled_catalog
        if bp["id"] in excluded_ids
    ]
    extra = {
        "title": "M365 Best Practices",
        "company": company,
        "results": [*results, *excluded_results],
        "secure_score": secure_score,
        "secure_score_guidance": secure_score_guidance,
        "catalog": enabled_catalog,
        "batch_scopes": m365_best_practices_service.get_batch_remediation_scopes(results),
        "has_credentials": bool(credentials),
        "is_super_admin": bool(user.get("is_super_admin")),
        "can_edit_notes": _can_edit_m365_best_practice_notes(user, membership),
        "can_manage_account_exclusions": _can_manage_m365_account_exclusions(user, membership),
        "can_submit_tickets": _can_submit_m365_best_practice_tickets(user, company_id),
    }
    return await _render_template("m365/best_practices.html", request, user, extra=extra)


@app.get("/m365/best-practices/history", response_class=HTMLResponse)
async def m365_best_practices_history_page(request: Request):
    """Display daily security posture snapshots for the current company."""
    user, membership, company, company_id, redirect = await _load_m365_best_practices_context(request)
    if redirect:
        return redirect
    history = await m365_best_practices_service.get_daily_history(company_id)
    extra = {
        "title": "M365 Best Practices Score History",
        "company": company,
        "history": history,
        "is_super_admin": bool(user.get("is_super_admin")),
    }
    return await _render_template(
        "m365/best_practices_history.html",
        request,
        user,
        extra=extra,
    )


@app.post("/m365/best-practices/run", response_class=RedirectResponse)
async def run_m365_best_practices(request: Request):
    user, membership, _, company_id, redirect = await _load_m365_best_practices_context(
        request, super_admin_only=True,
    )
    if redirect:
        return redirect

    user_id = user.get("id")
    previous_statuses: dict[str, str | None] = {}
    create_ticket_on_fail_ids = (
        await m365_best_practices_service.get_create_ticket_on_fail_check_ids()
    )
    if create_ticket_on_fail_ids:
        previous_results = await m365_best_practices_service.get_last_results(company_id)
        previous_statuses = {
            str(result.get("check_id")): (
                str(result.get("status")) if result.get("status") is not None else None
            )
            for result in previous_results
            if result.get("check_id")
        }
    reset_count = await m365_best_practices_service.reset_enabled_results_to_unknown(company_id)

    def _on_complete(_results: list[dict]) -> None:
        log_info(
            "M365 best practices run completed",
            company_id=company_id,
            user_id=user_id,
            check_count=len(_results),
        )

    def _on_error(exc: Exception) -> None:
        log_error(
            "M365 best practices run failed",
            company_id=company_id,
            user_id=user_id,
            error=str(exc),
        )

    background_tasks.queue_background_task(
        lambda: m365_best_practices_service.run_best_practices(
            company_id,
            previous_statuses=previous_statuses,
        ),
        description="m365-best-practices-run",
        on_complete=_on_complete,
        on_error=_on_error,
    )
    log_info(
        "M365 best practices run queued",
        company_id=company_id,
        user_id=user_id,
        reset_to_unknown_count=reset_count,
    )
    return flash_redirect(
        "/m365/best-practices",
        "Best practice evaluation started in the background",
        "success",
    )


@app.post("/m365/best-practices/check/{check_id}", response_class=RedirectResponse)
async def run_single_m365_best_practice_check(request: Request, check_id: str):
    """Run a single best-practice check for the current company."""
    user, membership, _, company_id, redirect = await _load_m365_best_practices_context(
        request, super_admin_only=True,
    )
    if redirect:
        return redirect
    if not _is_valid_m365_best_practice_check_id(check_id):
        return flash_redirect("/m365/best-practices", "Invalid best-practice check ID", "error")
    known_ids = {bp["id"] for bp in m365_best_practices_service.list_best_practices()}
    if check_id not in known_ids:
        return flash_redirect("/m365/best-practices", "Unknown best-practice check ID", "error")
    try:
        await m365_best_practices_service.run_single_check(
            company_id=company_id,
            check_id=check_id,
        )
        log_info(
            "M365 single best practice check run",
            company_id=company_id,
            check_id=check_id,
            user_id=user.get("id"),
        )
    except ValueError as exc:
        return flash_redirect("/m365/best-practices", str(exc), "error")
    except m365_service.M365Error as exc:
        return flash_redirect("/m365/best-practices", str(exc), "error")
    return flash_redirect("/m365/best-practices", "Check evaluated", "success")


@app.post("/m365/best-practices/exclude/{check_id}", response_class=RedirectResponse)
async def exclude_m365_best_practice_check(request: Request, check_id: str):
    """Exclude one best-practice check for the current company."""
    user, membership, _, company_id, redirect = await _load_m365_best_practices_context(
        request, super_admin_only=True,
    )
    if redirect:
        return redirect
    if not _is_valid_m365_best_practice_check_id(check_id):
        return flash_redirect("/m365/best-practices", "Invalid best-practice check ID", "error")
    known_ids = {bp["id"] for bp in m365_best_practices_service.list_best_practices()}
    if check_id not in known_ids:
        return flash_redirect("/m365/best-practices", "Unknown best-practice check ID", "error")

    excluded_ids = await m365_best_practices_service.get_company_exclusions(company_id)
    excluded_ids.add(check_id)
    await m365_best_practices_service.save_company_exclusions(company_id, excluded_ids)
    log_info(
        "M365 best practice excluded for company",
        company_id=company_id,
        check_id=check_id,
        user_id=user.get("id"),
    )
    return flash_redirect(
        "/m365/best-practices",
        "Best practice excluded for this company",
        "success",
    )


@app.post("/m365/best-practices/remediate/{check_id}", response_class=RedirectResponse)
async def remediate_m365_best_practice(request: Request, check_id: str):
    """Run automated remediation for a single best-practice check."""
    user, membership, _, company_id, redirect = await _load_m365_best_practices_context(
        request, super_admin_only=True,
    )
    if redirect:
        return redirect
    if not _is_valid_m365_best_practice_check_id(check_id):
        return flash_redirect("/m365/best-practices", "Invalid best-practice check ID", "error")
    # Validate that the check_id is a known best practice to prevent unintended operations
    known_ids = {bp["id"] for bp in m365_best_practices_service.list_best_practices()}
    if check_id not in known_ids:
        return flash_redirect("/m365/best-practices", "Unknown best-practice check ID", "error")
    result = await m365_best_practices_service.remediate_check(
        company_id=company_id,
        check_id=check_id,
    )
    # Re-evaluate even when remediation reports a failure: an operation may
    # have partially changed the tenant, and the stored check status should
    # always reflect the state observed after the attempt.
    try:
        await m365_best_practices_service.run_single_check(
            company_id=company_id,
            check_id=check_id,
            allow_auto_remediation=False,
        )
    except (ValueError, m365_service.M365Error) as exc:
        log_error(
            "M365 best practice post-remediation check failed",
            company_id=company_id,
            check_id=check_id,
            user_id=user.get("id"),
            error=str(exc),
        )
        return flash_redirect(
            "/m365/best-practices",
            f"{result.get('message', 'Remediation attempted')}; unable to refresh check: {exc}",
            "error",
        )
    log_info(
        "M365 best practice remediation triggered",
        company_id=company_id,
        check_id=check_id,
        user_id=user.get("id"),
        success=result.get("success"),
    )
    message = result.get("message", "Remediation attempted")
    if result.get("success"):
        return flash_redirect("/m365/best-practices", message, "success")
    return flash_redirect("/m365/best-practices", message, "error")


@app.post("/m365/best-practices/remediate-batch", response_class=RedirectResponse)
async def remediate_m365_best_practice_batch(request: Request):
    """Run automated remediation for all failed checks in one benchmark scope."""
    user, _membership, _, company_id, redirect = await _load_m365_best_practices_context(
        request, super_admin_only=True,
    )
    if redirect:
        return redirect
    form = await request.form()
    scope = str(form.get("scope") or "").strip()
    try:
        result = await m365_best_practices_service.remediate_failed_checks_batch(
            company_id=company_id,
            scope=scope,
        )
    except ValueError:
        return flash_redirect("/m365/best-practices", "Invalid remediation batch scope", "error")
    log_info(
        "M365 best practice batch remediation triggered",
        company_id=company_id,
        scope=scope,
        user_id=user.get("id"),
        total=result.get("total"),
        succeeded=result.get("succeeded"),
        failed=result.get("failed"),
    )
    variant = "success" if result.get("success") else "error"
    if result.get("total") == 0:
        variant = "info"
    return flash_redirect(
        "/m365/best-practices",
        result.get("message", "Batch remediation completed"),
        variant,
    )


@app.post("/m365/best-practices/ticket/{check_id}", response_class=RedirectResponse)
async def submit_m365_best_practice_ticket(request: Request, check_id: str):
    """Create a support ticket for one failed best-practice check."""
    user, _membership, company, company_id, redirect = await _load_m365_best_practices_context(
        request
    )
    if redirect:
        return redirect
    if not _is_valid_m365_best_practice_check_id(check_id):
        return flash_redirect("/m365/best-practices", "Invalid best-practice check ID", "error")
    if not _can_submit_m365_best_practice_tickets(user, company_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    if check_id not in {bp["id"] for bp in m365_best_practices_service.list_best_practices()}:
        return flash_redirect("/m365/best-practices", "Unknown best-practice check ID", "error")

    stored = await m365_best_practices_service.get_last_results(company_id)
    result = next((item for item in stored if item.get("check_id") == check_id), None)
    if result is None:
        return flash_redirect("/m365/best-practices", "This check has not been evaluated yet", "error")
    result_status = str(result.get("status") or "")
    # Manual support tickets are intentionally limited to stored failed checks.
    if result_status != m365_best_practices_service.STATUS_FAIL:
        return flash_redirect("/m365/best-practices", "Support tickets can only be created for failed checks", "error")

    external_reference = m365_best_practices_service.build_failure_ticket_external_reference(
        company_id, check_id
    )
    existing_ticket = await tickets_repo.find_open_ticket_by_external_reference(external_reference)
    if existing_ticket:
        ticket_id = existing_ticket.get("id")
        message = "An open support ticket already exists for this failed check."
        if ticket_id:
            message = f"An open support ticket already exists for this failed check (ticket #{ticket_id})."
        return flash_redirect("/m365/best-practices", message, "info")

    try:
        requester_id = int(user["id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied") from None
    if requester_id <= 0:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    requester_name = str(
        user.get("display_name")
        or user.get("full_name")
        or user.get("name")
        or user.get("username")
        or user.get("email")
        or "Portal user"
    ).strip()
    requester_email = str(user.get("email") or "").strip() or None
    company_name = str((company or {}).get("name") or f"Company {company_id}").strip()
    ticket = await tickets_service.create_ticket(
        subject=m365_best_practices_service.build_failure_ticket_subject(
            str(result.get("check_name") or check_id),
            regression_detected=bool(result.get("regression_detected")),
        ),
        description=m365_best_practices_service.build_failure_ticket_description(
            company_name=company_name,
            check_id=check_id,
            check_name=str(result.get("check_name") or check_id),
            details=str(result.get("details") or ""),
            run_at=result.get("run_at"),
            created_automatically=False,
            regression_detected=bool(result.get("regression_detected")),
            requester_name=requester_name,
            requester_email=requester_email,
        ),
        requester_id=requester_id,
        company_id=company_id,
        assigned_user_id=None,
        priority="normal",
        status=await tickets_service.resolve_status_or_default(None),
        category="Microsoft 365",
        module_slug="m365_admin",
        external_reference=external_reference,
        trigger_automations=True,
        initial_reply_author_id=requester_id,
        requester_email=requester_email,
    )
    ticket_id = ticket.get("id")
    message = "Support ticket submitted. A technician will review this failed M365 best-practice check."
    if ticket_id:
        message = (
            f"Support ticket #{ticket_id} submitted. A technician will review this failed "
            "M365 best-practice check."
        )
    log_info(
        "M365 best practice support ticket created manually",
        company_id=company_id,
        check_id=check_id,
        ticket_id=ticket_id,
        user_id=user.get("id"),
    )
    return flash_redirect("/m365/best-practices", message, "success")


@app.post("/m365/best-practices/account-exclusion/{check_id}", response_class=RedirectResponse)
async def set_m365_best_practice_account_exclusion(request: Request, check_id: str):
    """Exclude or restore one account finding for one company/check pair."""
    user, membership, _, company_id, redirect = await _load_m365_best_practices_context(
        request,
    )
    if redirect:
        return redirect
    if not _is_valid_m365_best_practice_check_id(check_id):
        return flash_redirect("/m365/best-practices", "Invalid best-practice check ID", "error")
    can_manage_account_exclusions = _can_manage_m365_account_exclusions(user, membership)
    if not can_manage_account_exclusions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Best-practices account exclusion permission required",
        )
    if check_id not in {bp["id"] for bp in m365_best_practices_service.list_best_practices()}:
        return flash_redirect("/m365/best-practices", "Unknown best-practice check ID", "error")
    form = await request.form()
    account_id = str(form.get("account_id") or "").strip()
    excluded = str(form.get("excluded") or "1") == "1"
    if not account_id or len(account_id) > 255:
        return flash_redirect("/m365/best-practices", "Invalid account identifier", "error")

    stored = await m365_best_practices_service.get_last_results(company_id)
    result = next((item for item in stored if item["check_id"] == check_id), None)
    account = next(
        (item for item in (result or {}).get("affected_accounts", []) if item.get("id") == account_id),
        None,
    )
    if account is None:
        return flash_redirect("/m365/best-practices", "Account is not listed by this check", "error")
    await m365_best_practices_service.set_account_exclusion(
        company_id=company_id,
        check_id=check_id,
        account_id=account_id,
        account_name=str(account.get("name") or account_id),
        excluded=excluded,
    )
    await m365_best_practices_service.run_single_check(
        company_id=company_id, check_id=check_id, allow_auto_remediation=False
    )
    log_info(
        "M365 best practice account exclusion updated",
        company_id=company_id, check_id=check_id, account_id=account_id,
        excluded=excluded, user_id=user.get("id"),
    )
    return flash_redirect(
        "/m365/best-practices",
        "Account excluded from this check" if excluded else "Account restored to this check",
        "success",
    )


@app.post("/m365/best-practices/note/{check_id}", response_class=RedirectResponse)
async def save_m365_best_practice_note(request: Request, check_id: str):
    """Save or clear the technician/admin note for one stored best-practice result."""
    user, membership, _, company_id, redirect = await _load_m365_best_practices_context(request)
    if redirect:
        return redirect
    if not _can_edit_m365_best_practice_notes(user, membership):
        return flash_redirect("/m365/best-practices", "You do not have permission to edit check notes", "error")
    if not _is_valid_m365_best_practice_check_id(check_id):
        return flash_redirect("/m365/best-practices", "Invalid best-practice check ID", "error")
    if check_id not in {bp["id"] for bp in m365_best_practices_service.list_best_practices()}:
        return flash_redirect("/m365/best-practices", "Unknown best-practice check ID", "error")
    form = await request.form()
    raw_notes = str(form.get("notes") or "")
    notes = raw_notes.strip()
    if len(notes) > 4000:
        return flash_redirect(
            "/m365/best-practices",
            "Check note must be 4000 characters or fewer",
            "error",
        )
    updated = await m365_best_practices_service.set_result_notes(
        company_id=company_id,
        check_id=check_id,
        notes=notes or None,
    )
    if not updated:
        return flash_redirect("/m365/best-practices", "Check result is not available yet", "error")
    log_info(
        "M365 best practice note updated",
        company_id=company_id,
        check_id=check_id,
        user_id=user.get("id"),
        cleared=not bool(notes),
    )
    return flash_redirect(
        "/m365/best-practices",
        "Check note saved" if notes else "Check note cleared",
        "success",
    )


@app.get("/m365/best-practices/settings", response_class=HTMLResponse)
async def m365_best_practices_settings_page(
    request: Request,
):
    user, membership, company, company_id, redirect = await _load_m365_best_practices_context(
        request, super_admin_only=True,
    )
    if redirect:
        return redirect
    catalog_with_settings = await m365_best_practices_service.list_settings_with_catalog(company_id)
    policy_groups = await m365_best_practices_service.list_policy_groups(company_id)
    extra = {
        "title": "M365 Best Practices Settings",
        "company": company,
        "catalog": catalog_with_settings,
        "policy_groups": policy_groups,
        "is_super_admin": True,
    }
    return await _render_template(
        "m365/best_practices_settings.html",
        request,
        user,
        extra=extra,
    )


@app.post("/m365/best-practices/settings", response_class=RedirectResponse)
async def save_m365_best_practices_settings(request: Request):
    user, membership, _, company_id, redirect = await _load_m365_best_practices_context(
        request, super_admin_only=True,
    )
    if redirect:
        return redirect
    form = await request.form()
    enabled_ids = {value for value in form.getlist("enabled")}
    auto_remediate_ids = {value for value in form.getlist("auto_remediate")}
    create_ticket_on_fail_ids = {value for value in form.getlist("create_ticket_on_fail")}
    excluded_ids = {value for value in form.getlist("excluded")}
    try:
        await m365_best_practices_service.set_enabled_checks(
            enabled_ids,
            auto_remediate_ids,
            create_ticket_on_fail_ids,
        )
    except m365_best_practices_service.PolicySelectionError as exc:
        log_info(
            "M365 best practice settings rejected",
            user_id=user.get("id"),
            reason=str(exc),
        )
        return flash_redirect(
            "/m365/best-practices/settings",
            str(exc),
            "error",
        )
    await m365_best_practices_service.save_company_exclusions(company_id, excluded_ids)
    policy_profiles = {
        key.removeprefix("policy_profile__"): str(value)
        for key, value in form.multi_items()
        if key.startswith("policy_profile__") and str(value)
    }
    await m365_best_practices_service.save_company_policy_profiles(company_id, policy_profiles)
    log_info(
        "M365 best practice settings updated",
        user_id=user.get("id"),
        enabled_count=len(enabled_ids),
        auto_remediate_count=len(auto_remediate_ids),
        create_ticket_on_fail_count=len(create_ticket_on_fail_ids),
        excluded_count=len(excluded_ids),
        policy_profile_overrides=policy_profiles,
    )
    return flash_redirect("/m365/best-practices/settings", "Settings saved", "success")


async def _load_m365_mailbox_context(request: Request, *, mailbox_permission: str):
    """Load context for M365 mailbox pages.

    A user may access the page if they are a super admin or have the specific
    mailbox capability. License administration never implies mailbox access.
    """
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return user, None, None, None, redirect
    is_super_admin = bool(user.get("is_super_admin"))
    company_id_raw = user.get("company_id")
    if company_id_raw is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No company associated with the current user",
        )
    try:
        company_id = int(company_id_raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid company identifier") from exc
    membership = await _get_effective_company_membership(request, user["id"], company_id)
    mailbox_menu_key = "menu.m365.user_mailboxes" if mailbox_permission == "can_view_m365_user_mailboxes" else "menu.m365.shared_mailboxes"
    can_access = bool(
        is_super_admin
        or (membership and membership.get(mailbox_permission))
        or _membership_menu_can(user, membership, mailbox_menu_key)
    )
    if not can_access:
        return (
            user,
            membership,
            None,
            company_id,
            RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER),
        )
    company = await company_repo.get_company_by_id(company_id)
    return user, membership, company, company_id, None


def _m365_mailbox_capabilities(user: dict[str, Any], membership: dict[str, Any] | None) -> dict[str, bool]:
    """Return the single capability decision used by mailbox UI and routes.

    License permissions deliberately do not participate: viewing or administering
    subscriptions is not authority to inspect or change Exchange mailboxes.
    """
    super_admin = bool(user.get("is_super_admin"))
    user_read = super_admin or bool(
        (membership and membership.get("can_view_m365_user_mailboxes"))
        or _membership_menu_can(user, membership, "menu.m365.user_mailboxes")
    )
    shared_read = super_admin or bool(
        (membership and membership.get("can_view_m365_shared_mailboxes"))
        or _membership_menu_can(user, membership, "menu.m365.shared_mailboxes")
    )
    return {
        "user_read": user_read,
        "shared_read": shared_read,
        "user_write": super_admin or _membership_menu_can(user, membership, "menu.m365.user_mailboxes", write=True),
        "shared_write": super_admin or _membership_menu_can(user, membership, "menu.m365.shared_mailboxes", write=True),
        "sync": super_admin,
        "destructive": super_admin,
    }


async def _load_m365_mailbox_api_context(request: Request):
    """Authenticate an API request without introducing a license-menu gate."""
    return await _load_license_context(request, require_manage=False)


def _require_mailbox_capability(capabilities: dict[str, bool], capability: str) -> None:
    if not capabilities.get(capability, False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Mailbox {capability.replace('_', ' ')} permission required",
        )


@app.get("/m365/mailboxes/users", response_class=HTMLResponse)
async def m365_user_mailboxes_page(request: Request):
    user, membership, company, company_id, redirect = await _load_m365_mailbox_context(
        request, mailbox_permission="can_view_m365_user_mailboxes"
    )
    if redirect:
        return redirect
    credentials = await m365_service.get_credentials(company_id)
    mailboxes = await m365_service.get_user_mailboxes(company_id)
    synced_at = await m365_repo.get_mailbox_synced_at(company_id)
    active_staff = await staff_repo.list_active_staff_for_offboarding(company_id)
    extra = {
        "title": "User Mailboxes",
        "company": company,
        "mailboxes": mailboxes,
        "synced_at": synced_at,
        "has_credentials": bool(credentials),
        "active_staff": active_staff,
        "mailbox_kind": "user",
        "mailbox_capabilities": _m365_mailbox_capabilities(user, membership),
    }
    return await _render_template("m365/user_mailboxes.html", request, user, extra=extra)


@app.get("/m365/mailboxes/shared", response_class=HTMLResponse)
async def m365_shared_mailboxes_page(request: Request):
    user, membership, company, company_id, redirect = await _load_m365_mailbox_context(
        request, mailbox_permission="can_view_m365_shared_mailboxes"
    )
    if redirect:
        return redirect
    credentials = await m365_service.get_credentials(company_id)
    mailboxes = await m365_service.get_shared_mailboxes(company_id)
    synced_at = await m365_repo.get_mailbox_synced_at(company_id)
    active_staff = await staff_repo.list_active_staff_for_offboarding(company_id)
    extra = {
        "title": "Shared Mailboxes",
        "company": company,
        "mailboxes": mailboxes,
        "synced_at": synced_at,
        "has_credentials": bool(credentials),
        "active_staff": active_staff,
        "mailbox_kind": "shared",
        "mailbox_capabilities": _m365_mailbox_capabilities(user, membership),
    }
    return await _render_template("m365/shared_mailboxes.html", request, user, extra=extra)


@app.post("/m365/mailboxes/sync", response_class=JSONResponse, tags=["Microsoft 365"])
async def sync_m365_mailboxes(request: Request):
    """Queue the sync_m365_data scheduled task for this company in the background.

    Returns 202 Accepted immediately so the browser never waits for the long-running
    sync and never hits a gateway timeout.
    """
    user, membership, _, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    _require_mailbox_capability(_m365_mailbox_capabilities(user, membership), "sync")
    job = await m365_jobs_service.enqueue(company_id, "mailbox_sync", "mailboxes")
    log_info("M365 mailbox sync queued", company_id=company_id, user_id=user.get("id"), job_id=job["id"])
    return JSONResponse({"job_id": job["id"], "status": job["status"]}, status_code=202)


@app.get("/m365/jobs/{job_id}", response_class=JSONResponse, tags=["Microsoft 365"])
async def get_m365_job_status(job_id: str, request: Request):
    """Return safe progress for a durable operation in the active tenant only."""
    user, membership, _, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    capabilities = _m365_mailbox_capabilities(user, membership)
    if not (capabilities["user_read"] or capabilities["shared_read"]):
        _require_mailbox_capability(capabilities, "user_read")
    job = await m365_jobs_service.get(job_id, company_id)
    if not job:
        raise HTTPException(status_code=404, detail="Operation not found")
    return {
        key: job.get(key)
        for key in ("id", "job_type", "resource_key", "status", "result", "safe_error", "created_at", "started_at", "heartbeat_at", "completed_at", "updated_at")
    }


@app.post("/m365/mailboxes/enable-archive", response_class=JSONResponse, tags=["Microsoft 365"])
async def enable_m365_user_archive(request: Request):
    """Enable in-place and auto-expanding archive for a user via Exchange Online PowerShell.

    Issues ``Enable-Mailbox -Identity <upn> -Archive`` followed by
    ``Enable-Mailbox -Identity <upn> -AutoExpandingArchive`` for the supplied
    UPN. The UPN must belong to a known user mailbox in this company; otherwise
    a 404 is returned. Requires mailbox write privileges.
    """
    user, membership, company, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    _require_mailbox_capability(_m365_mailbox_capabilities(user, membership), "user_write")

    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        body = {}
    upn = str((body or {}).get("upn") or "").strip()
    if not upn:
        return JSONResponse({"error": "A user principal name is required"}, status_code=400)

    user_mbs = await m365_service.get_user_mailboxes(company_id)
    matching = next((mb for mb in user_mbs if mb.get("user_principal_name") == upn), None)
    if matching is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mailbox not found")
    if matching.get("has_archive"):
        return JSONResponse({"enabled": True, "already_enabled": True})

    try:
        await m365_service.enable_user_archive(company_id, upn)
    except m365_service.M365Error:
        logger.exception("Failed to enable in-place archive for UPN %s", upn)
        return JSONResponse(
            {"error": "Unable to enable in-place and auto-expanding archive at this time."},
            status_code=503,
        )
    log_info("M365 in-place and auto-expanding archive enable requested", company_id=company_id, user_id=user.get("id"), upn=upn)
    return JSONResponse({"enabled": True})


@app.get("/m365/mailboxes/rules", response_class=JSONResponse, tags=["Microsoft 365"])
async def get_m365_mailbox_rules(request: Request, upn: str):
    """Return inbox rules for a known mailbox. Super admins only."""
    user, membership, company, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    _require_mailbox_capability(_m365_mailbox_capabilities(user, membership), "destructive")

    user_mbs = await m365_service.get_user_mailboxes(company_id)
    shared_mbs = await m365_service.get_shared_mailboxes(company_id)
    known_upns = {
        str(mb.get("user_principal_name") or "").strip().lower()
        for mb in user_mbs + shared_mbs
    }
    if str(upn or "").strip().lower() not in known_upns:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Mailbox not found"
        )

    try:
        rules = await m365_service.get_mailbox_rules(company_id, upn)
        return JSONResponse({"rules": rules})
    except m365_service.M365Error:
        logger.exception("Failed to get inbox rules for UPN %s", upn)
        return JSONResponse(
            {"error": "Unable to retrieve mailbox rules at this time."},
            status_code=503,
        )


@app.post("/m365/mailboxes/start-managed-folder-assistant", response_class=JSONResponse, tags=["Microsoft 365"])
async def start_m365_managed_folder_assistant(request: Request):
    """Start Managed Folder Assistant for a specific mailbox."""
    user, membership, company, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    _require_mailbox_capability(_m365_mailbox_capabilities(user, membership), "destructive")

    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        body = {}
    upn = str((body or {}).get("upn") or "").strip()
    if not upn:
        return JSONResponse({"error": "A user principal name is required"}, status_code=400)

    user_mbs = await m365_service.get_user_mailboxes(company_id)
    shared_mbs = await m365_service.get_shared_mailboxes(company_id)
    known_upns = {str(mb.get("user_principal_name") or "").strip().lower() for mb in user_mbs + shared_mbs}
    if upn.lower() not in known_upns:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mailbox not found")

    try:
        await m365_service.start_managed_folder_assistant(company_id, upn)
    except m365_service.M365Error:
        logger.exception("Failed to start Managed Folder Assistant for UPN %s", upn)
        return JSONResponse(
            {"error": "Unable to start Managed Folder Assistant at this time."},
            status_code=503,
        )
    log_info("M365 managed folder assistant requested", company_id=company_id, user_id=user.get("id"), upn=upn)
    return JSONResponse({"started": True})


@app.post("/m365/mailboxes/start-managed-folder-assistant/all", response_class=JSONResponse, tags=["Microsoft 365"])
async def start_m365_managed_folder_assistant_all(request: Request):
    """Start Managed Folder Assistant for all mailboxes in the tenant."""
    user, membership, company, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    _require_mailbox_capability(_m365_mailbox_capabilities(user, membership), "destructive")

    try:
        result = await m365_service.start_managed_folder_assistant_all_mailboxes(company_id)
    except m365_service.M365Error:
        logger.exception("Failed to start Managed Folder Assistant for all mailboxes")
        return JSONResponse(
            {"error": "Unable to start Managed Folder Assistant for all mailboxes at this time."},
            status_code=503,
        )
    log_info(
        "M365 managed folder assistant all-mailbox run requested",
        company_id=company_id,
        user_id=user.get("id"),
        started=result.get("started", 0),
        failed=result.get("failed", 0),
    )
    return JSONResponse({
        "started": int(result.get("started") or 0),
        "failed": int(result.get("failed") or 0),
    })


@app.get("/m365/mailboxes/permissions", response_class=JSONResponse, tags=["Microsoft 365"])
async def get_m365_mailbox_permissions(request: Request, upn: str):
    """Return mailbox permission details for a given mailbox UPN.

    Returns a JSON object with ``can_access`` (mailboxes this identity can access
    via M365 group membership) and ``accessible_by`` (members of the M365 group
    backing this mailbox).
    """
    user, membership, company, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)

    # Validate the UPN belongs to a known mailbox for this company to prevent
    # arbitrary Graph API queries with user-supplied input.
    user_mbs = await m365_service.get_user_mailboxes(company_id)
    shared_mbs = await m365_service.get_shared_mailboxes(company_id)
    capabilities = _m365_mailbox_capabilities(user, membership)
    target_is_user = any(str(mb.get("user_principal_name") or "").lower() == upn.lower() for mb in user_mbs)
    _require_mailbox_capability(capabilities, "user_read" if target_is_user else "shared_read")
    # Use the stored UPN (not the request value) for the Graph lookup.
    known_upn = next(
        (mb["user_principal_name"] for mb in user_mbs + shared_mbs if mb["user_principal_name"] == upn),
        None,
    )
    if known_upn is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mailbox not found")

    try:
        permissions = await m365_service.get_mailbox_permissions(company_id, known_upn)
        return JSONResponse(permissions)
    except m365_service.M365Error:
        logger.exception("Failed to get mailbox permissions for UPN %s", upn)
        return JSONResponse(
            {"error": "Unable to retrieve mailbox permissions at this time."},
            status_code=503,
        )


def _find_known_user_mailbox(user_mbs: list[dict[str, Any]], upn: str) -> dict[str, Any] | None:
    wanted = str(upn or "").strip().lower()
    if not wanted:
        return None
    return next(
        (mb for mb in user_mbs if str(mb.get("user_principal_name") or "").strip().lower() == wanted),
        None,
    )


@app.get("/m365/mailboxes/access-profile", response_class=JSONResponse, tags=["Microsoft 365"])
async def get_m365_user_access_profile(request: Request, upn: str):
    """Return the groups and shared mailboxes a user mailbox has access to.

    ``groups`` lists direct group memberships (with ``kind``, ``copyable`` and
    a plain-language ``blocked_reason`` when the membership cannot be copied);
    ``mailboxes`` lists mailboxes the user holds FullAccess to. Requires
    user-mailbox read access; the UPN must be a known user mailbox.
    """
    user, membership, _, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    _require_mailbox_capability(_m365_mailbox_capabilities(user, membership), "user_read")
    mailbox = _find_known_user_mailbox(await m365_service.get_user_mailboxes(company_id), upn)
    if mailbox is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mailbox not found")
    try:
        profile = await m365_access_copy_service.get_access_profile(
            company_id, mailbox["user_principal_name"]
        )
    except m365_service.M365Error:
        logger.exception("Failed to load M365 access profile for UPN %s", upn)
        return JSONResponse(
            {"error": "Unable to load this user's groups and mailbox access at this time."},
            status_code=503,
        )
    return JSONResponse(profile)


@app.post("/m365/mailboxes/copy-access", response_class=JSONResponse, tags=["Microsoft 365"])
async def copy_m365_user_access(request: Request):
    """Copy selected group memberships and mailbox access from one user to another.

    Body: ``source_upn``, ``target_upn``, ``group_ids`` (list) and
    ``mailbox_emails`` (list). Both users must be known user mailboxes in the
    active company. Only access the source user currently holds is applied.
    Returns per-item results (``added``, ``already``, ``skipped``, ``failed``).
    Requires user-mailbox write access.
    """
    user, membership, _, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)
    _require_mailbox_capability(_m365_mailbox_capabilities(user, membership), "user_write")
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        body = {}
    if not isinstance(body, dict):
        body = {}

    def _string_list(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(item).strip() for item in value if isinstance(item, str) and item.strip()][:500]

    group_ids = _string_list(body.get("group_ids"))
    mailbox_emails = _string_list(body.get("mailbox_emails"))
    if not group_ids and not mailbox_emails:
        return JSONResponse({"error": "Select at least one group or mailbox to copy."}, status_code=400)

    user_mbs = await m365_service.get_user_mailboxes(company_id)
    source = _find_known_user_mailbox(user_mbs, str(body.get("source_upn") or ""))
    target = _find_known_user_mailbox(user_mbs, str(body.get("target_upn") or ""))
    if source is None or target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mailbox not found")
    if source["user_principal_name"].lower() == target["user_principal_name"].lower():
        return JSONResponse({"error": "Choose a different user to copy access to."}, status_code=400)

    try:
        result = await m365_access_copy_service.copy_access(
            company_id,
            source_upn=source["user_principal_name"],
            target_upn=target["user_principal_name"],
            group_ids=group_ids,
            mailbox_emails=mailbox_emails,
        )
    except m365_service.M365Error:
        logger.exception("Failed to copy M365 access from %s", source["user_principal_name"])
        return JSONResponse(
            {"error": "Unable to copy access at this time. Nothing further was changed."},
            status_code=503,
        )

    await audit_service.record(
        action="m365.mailbox.access_copied",
        request=request,
        user_id=int(user["id"]),
        entity_type="company",
        entity_id=company_id,
        after={
            "groups_added": [g["display_name"] for g in result["groups"] if g["status"] == "added"],
            "mailboxes_added": [m["email"] for m in result["mailboxes"] if m["status"] == "added"],
        },
        metadata={
            "source_upn": source["user_principal_name"],
            "target_upn": target["user_principal_name"],
            "summary": result["summary"],
        },
    )
    return JSONResponse(result)


@app.post("/m365/mailboxes/permissions/request", response_class=JSONResponse, tags=["Microsoft 365"])
async def request_m365_mailbox_permission_changes(request: Request):
    """Create a ticket requesting mailbox permission additions/removals."""
    user, membership, company, company_id, redirect = await _load_m365_mailbox_api_context(request)
    if redirect:
        return JSONResponse({"error": "Authentication required"}, status_code=401)

    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        body = {}

    mailbox_upn = str((body or {}).get("mailbox_upn") or "").strip()
    mailbox_display_name = str((body or {}).get("mailbox_display_name") or mailbox_upn).strip()
    notes = str((body or {}).get("notes") or "").strip()
    removals_raw = (body or {}).get("removals") or []
    additions_raw = (body or {}).get("additions") or []
    if not mailbox_upn:
        return JSONResponse({"error": "A mailbox is required."}, status_code=400)

    user_mbs = await m365_service.get_user_mailboxes(company_id)
    shared_mbs = await m365_service.get_shared_mailboxes(company_id)
    capabilities = _m365_mailbox_capabilities(user, membership)
    target_is_user = any(str(mb.get("user_principal_name") or "").strip().lower() == mailbox_upn.lower() for mb in user_mbs)
    _require_mailbox_capability(capabilities, "user_write" if target_is_user else "shared_write")
    known_upns = {str(mb.get("user_principal_name") or "").strip().lower() for mb in user_mbs + shared_mbs}
    if mailbox_upn.lower() not in known_upns:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Mailbox not found")

    def _clean_change_items(items: Any, *, value_key: str) -> list[dict[str, str]]:
        cleaned: list[dict[str, str]] = []
        if not isinstance(items, list):
            return cleaned
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            value = str(item.get(value_key) or item.get("upn") or item.get("email") or "").strip()
            label = str(item.get("label") or value).strip()
            if not value or value.lower() in seen:
                continue
            seen.add(value.lower())
            cleaned.append({value_key: value, "label": label or value})
        return cleaned

    removals = _clean_change_items(removals_raw, value_key="upn")
    additions = _clean_change_items(additions_raw, value_key="email")
    if not removals and not additions:
        return JSONResponse({"error": "Select at least one permission change."}, status_code=400)

    active_staff = await staff_repo.list_active_staff_for_offboarding(company_id)
    active_staff_emails = {str(staff.get("email") or "").strip().lower() for staff in active_staff}
    additions = [item for item in additions if item["email"].lower() in active_staff_emails]
    if additions_raw and not additions and not removals:
        return JSONResponse({"error": "Select at least one active staff member to add."}, status_code=400)

    removal_lines = "".join(f"<li>{escape(item['label'])}</li>" for item in removals) or "<li>None</li>"
    addition_lines = "".join(f"<li>{escape(item['label'])}</li>" for item in additions) or "<li>None</li>"
    requester_name = str(user.get("name") or user.get("email") or "Current user")
    description = (
        f"<p>{escape(requester_name)} requested mailbox permission changes for "
        f"<strong>{escape(mailbox_display_name)}</strong> ({escape(mailbox_upn)}).</p>"
        f"<h3>Request Removal for existing permissions</h3><ul>{removal_lines}</ul>"
        f"<h3>Add active staff members</h3><ul>{addition_lines}</ul>"
    )
    if notes:
        description += f"<h3>Notes</h3><p>{escape(notes)}</p>"

    requester_id = int(user["id"])
    ticket = await tickets_service.create_ticket(
        subject=f"Mailbox permission change request: {mailbox_display_name or mailbox_upn}",
        description=description,
        requester_id=requester_id,
        company_id=company_id,
        assigned_user_id=None,
        priority="normal",
        status=await tickets_service.resolve_status_or_default(None),
        category="Microsoft 365",
        module_slug="m365_admin",
        external_reference=f"m365-mailbox-permissions:{mailbox_upn}",
        trigger_automations=True,
        initial_reply_author_id=requester_id,
    )
    try:
        await tickets_repo.add_watcher(ticket["id"], requester_id)
    except Exception:
        logger.exception("Failed to add mailbox permission requester as ticket watcher")

    log_info(
        "M365 mailbox permission change ticket created",
        company_id=company_id,
        user_id=user.get("id"),
        mailbox_upn=mailbox_upn,
        ticket_id=ticket.get("id"),
        removals=len(removals),
        additions=len(additions),
    )
    return JSONResponse({"ticket_id": ticket.get("id"), "ticket_number": ticket.get("ticket_number")})


@app.post("/m365/checks/report-privacy", response_class=RedirectResponse)
async def check_m365_report_privacy(request: Request):
    """Check whether Microsoft 365 report privacy concealment is active for this tenant.

    Detects the *Display concealed user, group, and site names in all reports*
    setting.  When enabled, mailbox identifiers in reports are replaced with hex
    hashes, breaking mailbox sync.  Redirects back to ``/m365`` with a success or
    error message.
    """
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    try:
        concealed = await m365_service.check_report_privacy(company_id)
    except m365_service.M365Error as exc:
        return flash_redirect("/m365", str(exc), "error")
    if concealed:
        msg = (
            "Mailbox sync failed because Microsoft 365 reports are concealing mailbox identifiers. "
            "Disable the Microsoft 365 admin center privacy option "
            "'Display concealed user, group, and site names in all reports', "
            "then run mailbox sync again."
        )
        return flash_redirect("/m365", msg, "error")
    return flash_redirect("/m365", "Mailbox report privacy check passed – identifiers are not concealed", "success")


@app.post("/m365/permissions/verify")
async def verify_m365_permissions(request: Request):
    """Check (and optionally auto-grant) missing Graph API permissions for this company.

    Returns a JSON object with:
    - ``all_ok``  – True if all required permissions are present
    - ``missing`` – list of role IDs that are not yet granted
    - ``present`` – list of role IDs that are currently granted
    - ``updated`` – True if missing permissions were successfully auto-granted
    - ``error``   – human-readable message when the check or update failed
    """
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    try:
        result = await m365_service.verify_tenant_permissions(company_id)
    except m365_service.M365Error as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return JSONResponse(result)


@app.get("/m365/diagnostics", response_class=HTMLResponse)
async def m365_diagnostics_page(request: Request):
    """Display the enterprise app permission diagnostics page."""
    user, _, company, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)

    credentials = await m365_service.get_credentials(company_id)
    last_results = await m365_service.get_last_enterprise_app_permissions(company_id)
    active_connection = await m365_connection_repo.get_active(company_id)
    pending_connection = await m365_connection_repo.get_pending(company_id)
    connection_health = build_connection_health(
        credentials, active=active_connection, pending=pending_connection,
        permission_results=last_results,
    )
    purview_preflight = None
    required_access = None
    if credentials:
        try:
            purview_preflight = await m365_service.run_purview_preflight(company_id)
        except m365_service.M365Error as exc:
            purview_preflight = {"ready": False, "error": str(exc), "checks": []}
        try:
            required_access = await m365_service.diagnose_required_m365_access(company_id)
        except m365_service.M365Error as exc:
            required_access = {"all_ok": False, "error": str(exc), "resources": [], "directory_roles": []}
        if (required_access or {}).get("all_ok") and connection_health["state"] == "degraded":
            # The live check proves access was repaired, but the stored
            # permission results (which drive the health state here and the
            # companies table) predate the repair.  Refresh them now so the
            # company no longer reads as degraded or needing re-consent.
            try:
                last_results = await m365_service.check_enterprise_app_permissions(company_id)
            except m365_service.M365Error as exc:
                log_error(
                    "M365 permission re-check failed on diagnostics load",
                    company_id=company_id,
                    error=str(exc),
                )
            else:
                connection_health = build_connection_health(
                    credentials, active=active_connection, pending=pending_connection,
                    permission_results=last_results,
                )

    permission_status_counts = {"total": 0, "pass": 0, "fail": 0, "unavailable": 0}
    for resource in (required_access or {}).get("resources", []):
        for permission in resource.get("permissions", []):
            permission_status_counts["total"] += 1
            permission_status = permission.get("status")
            if permission_status in permission_status_counts:
                permission_status_counts[permission_status] += 1

    extra = {
        "title": "Office 365 Diagnostics",
        "company": company,
        "has_credentials": bool(credentials),
        "catalog": m365_service.ENTERPRISE_APP_CATALOG,
        "results": last_results,
        "purview_preflight": purview_preflight,
        "required_access": required_access,
        "permission_status_counts": permission_status_counts,
        "connection_health": connection_health,
        "is_super_admin": True,
    }
    return await _render_template("m365/diagnostics.html", request, user, extra=extra)


@app.post("/m365/diagnostics/check", response_class=RedirectResponse)
async def run_m365_diagnostics_check(request: Request):
    """Run the enterprise app permission check and store results."""
    user, _, __, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)
    # The diagnostics page recomputes the required-access inventory on load,
    # so only the stored enterprise-app results need refreshing here.
    try:
        await m365_service.check_enterprise_app_permissions(company_id)
    except m365_service.M365Error as exc:
        return flash_redirect("/m365/diagnostics", str(exc), "error")
    return flash_redirect("/m365/diagnostics", "Permission check completed", "success")


@app.post("/m365/diagnostics/repair", response_class=RedirectResponse)
async def repair_m365_permissions(request: Request):
    """Grant any missing enterprise app permissions and re-check results.

    Uses the stored delegated refresh token from the admin connect flow.
    If no token is available the admin is redirected to the connect flow
    (with ``return_to=diagnostics`` in state) so that the repair runs
    automatically after they re-authorise.
    """
    user, _, __, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)

    try:
        outcome = await m365_service.repair_enterprise_app_permissions(company_id)
    except m365_service.M365NoDelegatedTokenError:
        # No delegated token available – redirect to the connect flow so the
        # admin can re-authorise; the callback will automatically grant missing
        # permissions and then return to the diagnostics page.
        credentials = await m365_service.get_credentials(company_id)
        if credentials:
            return await _start_m365_connect_authorize(
                request,
                company_id=company_id,
                credentials=credentials,
                return_to="diagnostics",
            )
        return flash_redirect("/m365/diagnostics", "No credentials configured", "error")
    except m365_service.M365Error as exc:
        return flash_redirect("/m365/diagnostics", str(exc), "error")

    if not outcome.get("complete", True):
        msg = "Some permissions could not be repaired automatically. Review the failed items below."
        exchange_role_missing = any(
            permission.get("id") == m365_service._EXO_ADMIN_ROLE_CHECK_ID
            and permission.get("status") != "pass"
            for app_result in outcome.get("results") or []
            for permission in app_result.get("permissions") or []
        )
        if exchange_role_missing:
            msg += (
                " The Exchange Administrator role can only be assigned by a Microsoft admin with the"
                " Privileged Role Administrator or Global Administrator role: reconnect as that admin"
                " and repair again, or assign the role to the MyPortal app in Microsoft Entra under"
                " Roles and administrators."
            )
        return flash_redirect("/m365/diagnostics", msg, "warning")
    if outcome.get("granted") and outcome.get("purview_repaired"):
        msg = "Missing permissions and Purview configuration have been repaired successfully."
    elif outcome.get("granted"):
        msg = "Missing permissions have been granted successfully."
    elif outcome.get("purview_repaired"):
        msg = "Purview service-principal registration and role-group membership have been repaired successfully."
    else:
        msg = "No new permissions were needed – all permissions are already granted."

    return flash_redirect("/m365/diagnostics", msg, "success")


@app.post("/m365/credentials", response_class=RedirectResponse)
async def save_m365_credentials(
    request: Request,
    tenant_id: str = Form(..., alias="tenantId"),
    client_id: str = Form(..., alias="clientId"),
    client_secret: str = Form(..., alias="clientSecret"),
):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    await m365_service.upsert_credentials(
        company_id=company_id,
        tenant_id=tenant_id.strip(),
        client_id=client_id.strip(),
        client_secret=client_secret.strip(),
    )
    log_info("Microsoft 365 credentials updated", company_id=company_id, user_id=user.get("id"))
    return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/m365/credentials/delete", response_class=RedirectResponse)
async def delete_m365_credentials(request: Request):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    await m365_service.delete_credentials(company_id)
    log_info("Microsoft 365 credentials deleted", company_id=company_id, user_id=user.get("id"))
    return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/m365/admin-credentials", response_class=RedirectResponse)
async def save_m365_admin_credentials(
    request: Request,
    client_id: str = Form(..., alias="adminClientId"),
    client_secret: str = Form("", alias="adminClientSecret"),
    tenant_id: str = Form("", alias="adminTenantId"),
):
    """Save per-company M365 admin enterprise app credentials."""
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")

    # Only update if client_secret is provided (non-empty)
    # If empty, we might be updating other fields only
    existing = await m365_service.get_company_admin_credentials(company_id)
    if existing and not client_secret.strip():
        # Keep existing secret when none provided
        client_secret = existing.get("client_secret", "")

    if not client_id.strip() or not client_secret.strip():
        encoded = urlencode({"error": "Admin Client ID and Client Secret are required."})
        return RedirectResponse(url=f"/m365?{encoded}", status_code=status.HTTP_303_SEE_OTHER)

    await m365_service.upsert_company_admin_credentials(
        company_id=company_id,
        client_id=client_id.strip(),
        client_secret=client_secret.strip(),
        tenant_id=tenant_id.strip() if tenant_id.strip() else None,
    )
    log_info("M365 admin credentials updated", company_id=company_id, user_id=user.get("id"))
    encoded = urlencode({"success": "Admin credentials saved successfully."})
    return RedirectResponse(url=f"/m365?{encoded}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/m365/admin-credentials/delete", response_class=RedirectResponse)
async def delete_m365_admin_credentials(request: Request):
    """Delete per-company M365 admin enterprise app credentials."""
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    await m365_service.delete_company_admin_credentials(company_id)
    log_info("M365 admin credentials deleted", company_id=company_id, user_id=user.get("id"))
    return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)


_build_m365_redirect_uri = m365_service.build_m365_redirect_uri


@app.post("/m365/test", response_class=RedirectResponse)
async def test_m365_connectivity(request: Request):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin privileges required")
    try:
        result = await m365_service.test_connectivity(company_id)
    except m365_service.M365Error as exc:
        encoded = urlencode({"error": f"Microsoft 365 connectivity test failed: {exc}"})
        return RedirectResponse(url=f"/m365?{encoded}", status_code=status.HTTP_303_SEE_OTHER)

    org_name = result.get("organization_name")
    summary = "Microsoft 365 connectivity test succeeded"
    if org_name:
        summary = f"Microsoft 365 connectivity test succeeded for {org_name}"
    log_info(summary, company_id=company_id, user_id=user.get("id"))
    encoded = urlencode({"success": summary})
    return RedirectResponse(url=f"/m365?{encoded}", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/m365/connection/complete", response_class=RedirectResponse)
async def complete_m365_connection(request: Request):
    """Verify and activate the staged app created by guided tenant setup."""
    user, _, __, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin privileges required",
        )

    candidate = await m365_connection_repo.get_pending(company_id)
    if not candidate:
        return flash_redirect(
            "/m365",
            "There is no staged Microsoft 365 setup to complete. Start guided tenant setup first.",
            "error",
        )
    try:
        verified = await m365_service.verify_connection_candidate(
            company_id, int(candidate["id"])
        )
        checks = (
            "verification_tenant",
            "verification_workload",
            "verification_renewal",
        )
        if not all(verified.get(check) for check in checks):
            reason = str(verified.get("verification_error") or "").strip()
            message = "Microsoft 365 verification did not pass all required checks."
            if reason:
                message += f" Microsoft reported: {reason}"
            return flash_redirect("/m365", message, "error")
        await m365_service.activate_connection_candidate(
            company_id, int(candidate["id"])
        )
    except (m365_service.M365Error, ValueError, RuntimeError) as exc:
        return flash_redirect(
            "/m365", f"Microsoft 365 setup could not be completed: {exc}", "error"
        )

    # Populate permission health immediately so a successful cutover can show
    # Connected without requiring a separate diagnostics visit.  Activation is
    # already durable at this point, so report a diagnostics problem accurately
    # rather than implying that the cutover itself failed.
    try:
        await m365_service.check_enterprise_app_permissions(company_id)
    except m365_service.M365Error as exc:
        log_error(
            "M365 permission check failed after candidate activation",
            company_id=company_id,
            error=str(exc),
        )
        return flash_redirect(
            "/m365/diagnostics",
            "The connection was verified and activated, but the final permission check needs attention: "
            f"{exc}",
            "warning",
        )

    log_info(
        "M365 staged connection verified and activated",
        company_id=company_id,
        user_id=user.get("id"),
    )
    return flash_redirect(
        "/m365",
        "Microsoft 365 setup is complete. Tenant access, workloads, renewal, and permissions were verified.",
        "success",
    )


@app.post("/m365/sync", response_class=JSONResponse)
async def sync_m365(request: Request):
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    try:
        await m365_service.sync_company_licenses(company_id)
    except m365_service.M365Error as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    mailboxes_synced = 0
    try:
        mailboxes_synced = await m365_service.sync_mailboxes(company_id)
    except Exception as exc:
        log_error(
            "Microsoft 365 mailbox sync failed after license sync",
            company_id=company_id,
            error=str(exc),
        )
    log_info("Microsoft 365 license sync triggered", company_id=company_id, user_id=user.get("id"))
    return JSONResponse({"success": True, "mailboxes_synced": mailboxes_synced})


async def _start_m365_connect_authorize(
    request: Request,
    *,
    company_id: int,
    credentials: Mapping[str, Any],
    return_to: str | None = None,
) -> RedirectResponse:
    """Redirect to Microsoft for the single connect/repair consent.

    The callback grants missing application permissions, assigns the
    directory roles MyPortal needs (including Compliance Administrator), and
    chains the eDiscovery and Security & Compliance consents only when they
    are still missing.  ``return_to="diagnostics"`` also re-checks
    permissions and repairs the Purview configuration afterwards.
    """
    redirect_uri = _build_m365_redirect_uri(request)
    state_payload: dict[str, Any] = {
        "company_id": company_id,
        "flow": "connect",
        "tenant_id": credentials["tenant_id"],
        "client_id": credentials["client_id"],
        "redirect_uri": redirect_uri,
    }
    if return_to == "diagnostics":
        state_payload["return_to"] = "diagnostics"
    state = await _new_m365_oauth_state(request, **state_payload)
    params = {
        "client_id": credentials["client_id"],
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": m365_service.CONNECT_SCOPE,
        "state": state,
        "prompt": "consent",
    }
    authorize_url = (
        f"https://login.microsoftonline.com/{credentials['tenant_id']}/oauth2/v2.0/authorize"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_303_SEE_OTHER)


@app.get("/m365/connect")
async def m365_connect(request: Request):
    """Grant Microsoft consent, or reconnect to repair access.

    This is the only interactive consent entry point.  Older links that pass
    ``setup=compliance_role`` still work: the Compliance Administrator role is
    now assigned by every connect.
    """
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    credentials = await m365_service.get_credentials(company_id)
    if not credentials:
        return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)
    return await _start_m365_connect_authorize(
        request,
        company_id=company_id,
        credentials=credentials,
        return_to=request.query_params.get("return_to"),
    )


@app.get("/m365/provision")
async def m365_provision(request: Request, tenant_id: str = Query(...)):
    """Start the admin-consent OAuth flow to auto-provision an enterprise app."""
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin privileges required",
        )
    tenant_id = tenant_id.strip()
    if not tenant_id:
        encoded = urlencode({"error": "Tenant ID is required to auto-provision."})
        return RedirectResponse(url=f"/m365?{encoded}", status_code=status.HTTP_303_SEE_OTHER)
    redirect_uri = _build_m365_redirect_uri(request)
    code_verifier, code_challenge = m365_service.generate_pkce_pair()
    oauth_client_id = await m365_service.get_effective_pkce_client_id_for_company(
        company_id, redirect_uri=redirect_uri
    )
    state = await _new_m365_oauth_state(
        request,
        company_id=company_id,
        tenant_id=tenant_id,
        flow="provision",
        code_verifier=code_verifier,
        client_id=oauth_client_id,
        redirect_uri=redirect_uri,
    )
    params = {
        "client_id": oauth_client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": m365_service.PROVISION_SCOPE,
        "state": state,
        "prompt": "consent",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        # domain_hint directs the admin to sign in to the correct customer
        # tenant without requiring the PKCE client to be registered in that
        # tenant (avoids AADSTS700016 for single-tenant partner apps).
        "domain_hint": tenant_id,
    }
    # Use the /organizations endpoint so that the PKCE public client does not
    # need to be registered or consented in every customer tenant.  The
    # domain_hint above steers the Global Admin to the correct tenant.
    authorize_url = (
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_303_SEE_OTHER)




async def _get_m365_admin_credentials(company_id: int | None = None) -> tuple[str | None, str | None]:
    """Return (client_id, client_secret) for the M365 admin app flow.

    Resolution order:
    1. Per-company admin credentials from company_m365_credentials (if company_id provided).
    2. Global ``m365-admin`` integration module settings.
    3. Environment variables ``M365_ADMIN_CLIENT_ID`` / ``M365_ADMIN_CLIENT_SECRET``.

    The ``client_secret`` is decrypted if it was stored as ciphertext;
    plaintext values (manually configured) are returned unchanged because
    :func:`decrypt_secret` is a no-op for non-ciphertext strings.
    """
    # 1. Per-company admin credentials (when company_id is provided)
    if company_id is not None:
        company_admin_creds = await m365_service.get_company_admin_credentials(company_id)
        if company_admin_creds:
            client_id = company_admin_creds.get("client_id")
            client_secret = company_admin_creds.get("client_secret")
            if client_id and client_secret:
                return client_id, client_secret

    # 2. Global module credentials
    try:
        module = await modules_service.get_module("m365-admin", redact=False)
    except RuntimeError:
        module = None
    if module:
        module_settings = module.get("settings") or {}
        client_id = str(module_settings.get("client_id") or "").strip() or None
        raw_secret = str(module_settings.get("client_secret") or "").strip() or None
        if client_id and raw_secret:
            client_secret = decrypt_secret(raw_secret)
            return client_id, client_secret

    # 3. Fall back to environment variables
    return settings.m365_admin_client_id or None, settings.m365_admin_client_secret or None


@app.get("/m365/discover")
async def m365_discover(request: Request):
    """Sign in as Global Admin to discover the tenant ID automatically."""
    user, membership, _, company_id, redirect = await _load_license_context(request)
    if redirect:
        return redirect
    if not user.get("is_super_admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin privileges required",
        )
    redirect_uri = _build_m365_redirect_uri(request)

    # Always use PKCE for the discover flow regardless of whether admin
    # credentials are configured.  The discover step only needs to extract
    # a tenant ID from the id_token - it requires no confidential-client
    # capabilities.  Using PKCE avoids AADSTS700025 ("Client is public so
    # neither client_assertion nor client_secret should be presented")
    # which occurs when the configured admin client_id belongs to a public
    # PKCE app rather than a confidential app.
    code_verifier, code_challenge = m365_service.generate_pkce_pair()
    oauth_client_id = await m365_service.get_effective_pkce_client_id_for_company(
        company_id, redirect_uri=redirect_uri
    )

    state_payload: dict = {
        "company_id": company_id,
        "flow": "discover",
        "code_verifier": code_verifier,
        "client_id": oauth_client_id,
        "redirect_uri": redirect_uri,
        # Also read the tenant's name so the admin can confirm it by name.
        "scope": m365_service.DISCOVER_TENANT_SCOPE,
    }

    state = await _new_m365_oauth_state(request, **state_payload)
    params: dict = {
        "client_id": oauth_client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": m365_service.DISCOVER_TENANT_SCOPE,
        "state": state,
        "prompt": "select_account",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }

    authorize_url = (
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_303_SEE_OTHER)




@app.get("/admin/csp/provision")
async def admin_csp_provision(request: Request):
    """Provision the CSP/Lighthouse admin app registration automatically.

    Redirects the super-admin to Microsoft's OAuth consent page.  The admin
    must sign in with an account that has ``Application.ReadWrite.All`` and
    ``AppRoleAssignment.ReadWrite.All`` permissions in their partner tenant.
    After consent, the callback creates a dedicated app registration in the
    partner tenant and stores the resulting credentials in the ``m365-admin``
    integration module so that subsequent CSP sign-in can use them.

    When no bootstrap credentials are configured the flow uses PKCE with the
    well-known Azure CLI public client so that the admin can log in without
    needing to pre-create an Azure app registration.
    """
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    redirect_uri = str(request.url_for("m365_callback"))

    # Prefer existing admin credentials, then an explicitly configured
    # bootstrap client, and finally fall back to PKCE with the well-known
    # Azure CLI public client so no manual credential setup is required.
    existing_client_id, existing_client_secret = await _get_m365_admin_credentials()
    bootstrap_client_id = str(settings.m365_bootstrap_client_id or "").strip()

    code_verifier: str | None = None
    oauth_client_secret: str | None = None
    if existing_client_id:
        oauth_client_id = existing_client_id
        oauth_client_secret = existing_client_secret
    elif bootstrap_client_id:
        oauth_client_id = bootstrap_client_id
        oauth_client_secret = str(settings.m365_bootstrap_client_secret or "").strip() or None
    else:
        # No credentials configured – use PKCE with a public client.
        # Persist the code_verifier server-side and send only an opaque
        # one-time handle in state so the verifier is never exposed in URLs.
        # Use M365_PKCE_CLIENT_ID if configured; otherwise fall back to the
        # Azure CLI public client (which may be blocked in some tenants).
        code_verifier, code_challenge = m365_service.generate_pkce_pair()
        oauth_client_id = m365_service.get_pkce_client_id()

    state_payload: dict = {
        "flow": "csp_admin_provision",
        "code_verifier": code_verifier,
        "client_id": oauth_client_id,
        "client_secret": oauth_client_secret,
        "redirect_uri": redirect_uri,
    }
    state = await _new_m365_oauth_state(request, **state_payload)
    params: dict = {
        "client_id": oauth_client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": m365_service.DISCOVER_SCOPE,
        "state": state,
        "prompt": "select_account",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }

    authorize_url = (
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_303_SEE_OTHER)


async def _best_effort_sync_m365_email_domains(company_id: int) -> None:
    """Fire-and-forget helper that syncs M365 tenant domains to the company's email domains list.

    Failures are logged but never propagate so that the OAuth callback redirect
    is not affected.
    """
    try:
        result = await m365_service.sync_email_domains(company_id)
        log_info(
            "M365 email domain sync triggered from callback",
            company_id=company_id,
            added=result.get("added"),
        )
    except Exception as exc:  # noqa: BLE001
        log_warning(
            "M365 email domain sync failed (best-effort)",
            company_id=company_id,
            error=str(exc),
        )


async def _start_scc_consent_authorize(
    request: Request,
    *,
    company_id: int,
    destination: str,
    chained_message: str | None = None,
    chained_variant: str = "success",
) -> RedirectResponse:
    """Build the Security & Compliance consent authorize redirect.

    AAD does not allow the EOP ``/.default`` scope in the same authorization
    request as the Graph scopes (AADSTS70011), so it is captured in its own
    round trip.  The refresh token returned for the combined consent history
    is cumulative: the administrator's earlier Graph consents stay usable.
    """
    credentials = await m365_service.get_credentials(company_id)
    if not credentials:
        return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)
    context: dict[str, Any] = {
        "company_id": company_id,
        "flow": "scc_consent",
        "tenant_id": credentials["tenant_id"],
        "client_id": credentials["client_id"],
        "redirect_uri": _build_m365_redirect_uri(request),
        "destination": destination,
    }
    if chained_message:
        context["chained_message"] = chained_message
        context["chained_variant"] = chained_variant
    state = await _new_m365_oauth_state(request, **context)
    params = {
        "client_id": credentials["client_id"],
        "response_type": "code",
        "redirect_uri": context["redirect_uri"],
        "response_mode": "query",
        "scope": m365_service.SCC_CONNECT_SCOPE,
        "state": state,
        "prompt": "consent",
    }
    authorize_url = (
        f"https://login.microsoftonline.com/{credentials['tenant_id']}/oauth2/v2.0/authorize"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_303_SEE_OTHER)


# Tenant-wide admin consents chained after the connect consent, in order.
# Each entry is (probe, admin-consent scope, success message).  A dynamic
# consent screen only grants admin-restricted delegated scopes when the
# administrator ticks "Consent on behalf of your organization", so every
# scope Spam Search & Purge needs is listed on the app registration by the
# connect callback and granted here through Microsoft's admin-consent page.
_ADMIN_CONSENT_STEPS: tuple[tuple[str, str, str], ...] = (
    (
        "_acquire_ediscovery_access_token",
        "https://graph.microsoft.com/.default",
        "eDiscovery access was granted for spam search and purge.",
    ),
    (
        "_acquire_ediscovery_download_token",
        f"{m365_service.PURVIEW_EDISCOVERY_APP_ID}/.default",
        "eDiscovery report download access was granted.",
    ),
)


async def _complete_connect_with_scc_consent(
    request: Request,
    *,
    company_id: int,
    destination: str,
    message: str | None = None,
    variant: str = "success",
    first_step: int = 0,
) -> Response:
    """Finish the connect flow, chaining the remaining consents.

    The stored refresh token is probed for each delegated scope in
    :data:`_ADMIN_CONSENT_STEPS`, starting at *first_step*.  The first probe
    that Entra refuses sends the administrator to Microsoft's admin-consent
    page for that resource, which grants it tenant-wide; the callback then
    resumes with the following step.  The Security & Compliance consent
    follows (see :func:`_continue_to_scc_consent`).
    """
    for index in range(first_step, len(_ADMIN_CONSENT_STEPS)):
        probe_name, _, _ = _ADMIN_CONSENT_STEPS[index]
        try:
            await getattr(m365_service, probe_name)(company_id)
        except m365_service.M365Error as exc:
            if getattr(exc.__cause__, "failure_kind", None) == "reauthentication_required":
                return await _start_ediscovery_admin_consent(
                    request,
                    company_id=company_id,
                    destination=destination,
                    chained_message=message,
                    chained_variant=variant,
                    step=index,
                )
            log_warning(
                "Delegated consent probe failed during connect; continuing",
                company_id=company_id,
                probe=probe_name,
                error=str(exc),
            )
    return await _continue_to_scc_consent(
        request, company_id=company_id, destination=destination, message=message, variant=variant,
    )


async def _start_ediscovery_admin_consent(
    request: Request,
    *,
    company_id: int,
    destination: str,
    chained_message: str | None = None,
    chained_variant: str = "success",
    step: int = 0,
) -> RedirectResponse:
    """Send the administrator to Microsoft's tenant-wide admin-consent page.

    ``/.default`` consents to every permission the app registration lists for
    that resource, including the delegated scopes the connect callback adds
    (:func:`m365_service.ensure_ediscovery_delegated_permission`).  This is
    the same grant as "Grant admin consent" in the Entra portal and needs no
    additional delegated scope on MyPortal's side.
    """
    credentials = await m365_service.get_credentials(company_id)
    if not credentials:
        return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)
    context: dict[str, Any] = {
        "company_id": company_id,
        "flow": "ediscovery_admin_consent",
        "consent_step": step,
        "tenant_id": credentials["tenant_id"],
        "client_id": credentials["client_id"],
        "redirect_uri": _build_m365_redirect_uri(request),
        "destination": destination,
    }
    if chained_message:
        context["chained_message"] = chained_message
        context["chained_variant"] = chained_variant
    state = await _new_m365_oauth_state(request, **context)
    params = {
        "client_id": credentials["client_id"],
        "scope": _ADMIN_CONSENT_STEPS[step][1],
        "redirect_uri": context["redirect_uri"],
        "state": state,
    }
    consent_url = (
        f"https://login.microsoftonline.com/{credentials['tenant_id']}/v2.0/adminconsent"
        f"?{urlencode(params)}"
    )
    return RedirectResponse(url=consent_url, status_code=status.HTTP_303_SEE_OTHER)


async def _continue_to_scc_consent(
    request: Request,
    *,
    company_id: int,
    destination: str,
    message: str | None = None,
    variant: str = "success",
) -> Response:
    """Chain the Security & Compliance consent when it is still missing.

    The stored refresh token is probed with the delegated SCC token exchange:
    when it already issues a Security & Compliance token the consent was
    captured in an earlier connect, so the flow completes normally with no
    extra consent screen.  Otherwise the administrator is sent through one
    additional (chained) consent screen.
    """
    try:
        await m365_service._acquire_scc_access_token(company_id)
    except m365_service.M365Error:
        return await _start_scc_consent_authorize(
            request,
            company_id=company_id,
            destination=destination,
            chained_message=message,
            chained_variant=variant,
        )
    if message:
        return flash_redirect(destination, message, variant)
    return RedirectResponse(url=destination, status_code=status.HTTP_303_SEE_OTHER)


@app.get("/m365/callback", name="m365_callback")
async def m365_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
    sso_envelope = _sso_state_envelope(request, state)
    if sso_envelope is not None:
        return await auth.complete_sso_callback(request, sso_envelope, code, error)
    # Unusable sign-in state must reach the logged SSO rejection. Valid
    # session-bound state still belongs to the administration flow.
    if request.cookies.get(auth.SSO_BINDING_COOKIE):
        envelope = _decode_m365_oauth_state(request, state) if state else None
        if not isinstance(envelope, dict) or "transaction_id" not in envelope:
            return await auth.complete_sso_callback(request, {}, code, error)
    # Consume first, including denied-consent responses: a callback transaction
    # is single-use regardless of whether Microsoft returned a code.
    state_data = await _consume_m365_oauth_state(request, state)
    if not state_data:
        log_warning(
            "Microsoft OAuth callback state rejected",
            state_present=bool(state),
            sign_in_binding_present=bool(request.cookies.get(auth.SSO_BINDING_COOKIE)),
        )
        return flash_redirect("/m365", "The Microsoft sign-in session expired or was already used.", "error")
    flow = str(state_data.get("flow") or "connect")
    company_id = int(state_data.get("company_id") or 0)
    error_redirect = "/admin/profile#integrations" if flow == "user_m365_contacts" else (
        "/admin/modules/m365-mail" if flow == "m365_mail_auth" else "/m365"
    )

    # Re-authorize the portal principal and resource at callback time.  Access
    # may have been revoked, the active company changed, or an account moved
    # while the Microsoft consent screen was open.
    current_user, auth_redirect = await _require_authenticated_user(request)
    if auth_redirect or not current_user:
        return flash_redirect(error_redirect, "The Microsoft sign-in session is no longer valid.", "error")
    if flow in {"discover", "provision", "csp_admin_provision", "m365_mail_auth"} and not current_user.get("is_super_admin"):
        return flash_redirect(error_redirect, "Microsoft 365 administration access was revoked.", "error")
    if company_id and not current_user.get("is_super_admin"):
        accessible = await company_access.list_accessible_companies(current_user)
        if company_id not in {int(item["id"]) for item in accessible}:
            return flash_redirect(error_redirect, "Access to this company was revoked.", "error")

    if error:
        message = request.query_params.get("error_description", error)
        if flow == "ediscovery_admin_consent":
            # The connection itself is unaffected; only the tenant-wide
            # eDiscovery grant is missing.  Flash messages are capped at 200
            # characters, so the AAD detail is bounded.
            aad_detail = " ".join(message.split())[:80]
            message = (
                "eDiscovery admin consent was not granted, so spam search "
                f"cannot run. Reconnect as a Global Administrator. AAD error: {aad_detail}"
            )
        if flow == "scc_consent":
            # A denied/expired Security & Compliance consent leaves the
            # company fully connected; only the second consent is missing.
            # Keep the AAD error code/description: the operator needs it to
            # tell a user denial (login_required) from a configuration
            # problem (AADSTS65001, AADSTS700021, ...) that retrying will
            # never fix.  Flash messages are capped at 200 characters, so
            # the base text is kept short and the detail is bounded.
            aad_detail = " ".join(message.split())[:92]
            if "AADSTS650057" in message:
                # The app registration does not list the Purview resource.
                # A full reconnect adds it (ensure_scc_delegated_permission).
                message = (
                    "Security & Compliance access was not captured: the "
                    "MyPortal app lacks the Purview permission (AADSTS650057). "
                    "Reconnect the company to add it, then consent."
                )
            else:
                # Reconnecting re-chains this consent whenever it is missing.
                message = (
                    "Security & Compliance access was not captured; the "
                    "connection is unaffected; reconnect to retry. "
                    f"AAD error: {aad_detail}"
                )
        if "AADSTS700016" in message:
            # Never mutate shared/global configuration from an error callback.
            # The verified transaction identifies the affected client so the
            # administrator can repair precisely that connection.
            message = (
                "Microsoft could not find the OAuth application (AADSTS700016). "
                "No settings were changed. Repair the affected company connection and try again."
            )
        return flash_redirect(error_redirect, message, "error")
    if flow == "ediscovery_admin_consent":
        # Microsoft's admin-consent endpoint returns no code, only
        # admin_consent=True and the consenting tenant.
        returned_tenant = str(request.query_params.get("tenant") or "").strip().lower()
        if (
            str(request.query_params.get("admin_consent") or "").lower() != "true"
            or (returned_tenant and returned_tenant != str(state_data.get("tenant_id") or "").lower())
        ):
            return flash_redirect("/m365", "Microsoft returned an invalid admin-consent response.", "error")
        destination = (
            state_data.get("destination")
            if state_data.get("destination") in {"/m365", "/m365/diagnostics"}
            else "/m365"
        )
        variant = (
            state_data.get("chained_variant")
            if state_data.get("chained_variant") in {"success", "warning"}
            else "success"
        )
        chained = str(state_data.get("chained_message") or "").strip()
        try:
            step = int(state_data.get("consent_step") or 0)
        except (TypeError, ValueError):
            step = 0
        step = min(max(step, 0), len(_ADMIN_CONSENT_STEPS) - 1)
        granted = _ADMIN_CONSENT_STEPS[step][2]
        log_info("Microsoft 365 eDiscovery admin consent granted", company_id=company_id, step=step)
        return await _complete_connect_with_scc_consent(
            request,
            company_id=company_id,
            destination=destination,
            message=f"{chained} {granted}" if chained else granted,
            variant=variant,
            first_step=step + 1,
        )

    if not code:
        return flash_redirect(error_redirect, "Microsoft returned an invalid response.", "error")

    if flow == "user_m365_contacts":
        current_user, auth_redirect = await _require_authenticated_user(request)
        if auth_redirect or not current_user or int(current_user["id"]) != int(state_data.get("user_id") or 0):
            return flash_redirect("/admin/profile#integrations", "The Microsoft sign-in session is not valid.", "error")
        await require_profile_technician_tools(request, current_user)
        verifier = str(state_data.get("code_verifier") or "")
        if not verifier:
            return flash_redirect("/admin/profile#integrations", "The Microsoft sign-in verifier is missing.", "error")
        redirect_uri = str(state_data.get("redirect_uri") or "")
        token_data = {
            "client_id": str(state_data.get("client_id") or ""),
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "code_verifier": verifier, "scope": user_m365_contacts_service.CONTACTS_SCOPE,
        }
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            token_response = await client.post(
                "https://login.microsoftonline.com/organizations/oauth2/v2.0/token", data=token_data
            )
        if token_response.status_code != 200:
            return flash_redirect("/admin/profile#integrations", "Microsoft 365 contact sign-in failed.", "error")
        payload = token_response.json()
        access_token, refresh_token = payload.get("access_token"), payload.get("refresh_token")
        if not access_token or not refresh_token:
            return flash_redirect("/admin/profile#integrations", "Microsoft did not grant offline contact access.", "error")
        # Graph access tokens are intended for Microsoft Graph and are not
        # guaranteed to be JWTs that this application can decode.  The ID
        # token, on the other hand, is issued to this client and is the stable
        # source for the signed-in tenant.  Keep the access-token fallback for
        # older responses which did not include an ID token.
        try:
            identity = await m365_service.validate_microsoft_id_token(
                str(payload.get("id_token") or ""), client_id=str(state_data.get("client_id") or "")
            )
            tenant_id = str(identity["tid"])
        except m365_service.M365Error:
            return flash_redirect(
                "/admin/profile#integrations", "Microsoft did not return a verified account identity.", "error"
            )
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=float(payload.get("expires_in") or 3600))
        await user_m365_contacts_service.store_tokens(
            int(current_user["id"]), tenant_id=tenant_id,
            account_email=str(identity.get("preferred_username") or identity.get("email") or "") or None,
            refresh_token=str(refresh_token), access_token=str(access_token), expires_at=expires_at,
            client_id=str(state_data.get("client_id") or ""),
            account_id=str(identity.get("oid") or identity.get("sub") or "") or None,
            scopes=str(payload.get("scope") or user_m365_contacts_service.CONTACTS_SCOPE),
            connection_version=int(state_data["connection_version"]) if state_data.get("connection_version") else None,
        )
        return flash_redirect("/admin/profile#integrations", "Outlook contacts connected.", "success")

    if flow == "m365_mail_auth":
        from app.features.m365_mail.oauth import handle_m365_mail_auth_callback as _pack_handler
        from app.services import m365_mail as m365_mail_service

        return await _pack_handler(
            request,
            state_data=state_data,
            code=code,
            company_id=company_id,
            m365_service=m365_service,
            m365_mail_service=m365_mail_service,
            http_client_class=httpx.AsyncClient,
            build_m365_redirect_uri=_build_m365_redirect_uri,
            log_error=log_error,
        )

    if flow == "discover":
        # ── Tenant-discovery flow ──────────────────────────────────────────
        # Exchange the auth code to get a token, then extract the tid claim.
        return_to_company_edit = state_data.get("return_to") == "company_edit"

        def _discover_error(msg: str) -> RedirectResponse:
            if return_to_company_edit:
                return _company_edit_redirect(company_id=company_id, error=msg)
            encoded = urlencode({"error": msg})
            return RedirectResponse(
                url=f"/m365?{encoded}", status_code=status.HTTP_303_SEE_OTHER
            )

        code_verifier = str(state_data.get("code_verifier") or "")
        if not code_verifier:
            return _discover_error("The sign-in verifier is missing or expired.")
        # Redeem the code for the scopes it was issued for: guided setup also
        # asks for User.Read to read the tenant name; other entry points don't.
        discover_scope = (
            m365_service.DISCOVER_TENANT_SCOPE
            if state_data.get("scope") == m365_service.DISCOVER_TENANT_SCOPE
            else m365_service.DISCOVER_SCOPE
        )
        token_endpoint = "https://login.microsoftonline.com/organizations/oauth2/v2.0/token"
        token_data = {
            "client_id": str(state_data.get("client_id") or ""),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": str(state_data.get("redirect_uri") or ""),
            "code_verifier": code_verifier,
            "scope": discover_scope,
        }
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            token_response = await client.post(token_endpoint, data=token_data)
        if token_response.status_code != 200:
            log_error(
                "Microsoft 365 discover token exchange failed",
                status=token_response.status_code,
                body=token_response.text,
            )
            # AADSTS700025 means the client_id used is a public client but
            # client_secret was presented.  This happens when the configured
            # admin credentials reference a public PKCE app instead of a
            # confidential app.  Provide an actionable error message.
            error_body = token_response.text or ""
            if "AADSTS700025" in error_body:
                return _discover_error(
                    "Tenant discovery failed: the configured admin client is a "
                    "public app and cannot use a client secret (AADSTS700025). "
                    "Please click 'Sign in as Global Admin' to retry using PKCE."
                )
            return _discover_error("Sign-in failed during tenant discovery.")

        token_payload = token_response.json()
        id_token = str(token_payload.get("id_token") or "")
        try:
            identity = await m365_service.validate_microsoft_id_token(
                id_token, client_id=str(state_data.get("client_id") or "")
            )
            discovered_tenant_id = str(identity["tid"])
        except m365_service.M365Error as exc:
            log_error(
                "Failed to extract tenant ID from token",
                company_id=company_id,
                error=str(exc),
            )
            return _discover_error(f"Could not determine Tenant ID: {exc}")

        log_info(
            "Tenant ID discovered via Global Admin sign-in",
            company_id=company_id,
            tenant_id=discovered_tenant_id,
        )

        # Redirect to the provision flow using the discovered tenant ID
        if return_to_company_edit:
            return RedirectResponse(
                url=f"/admin/companies/{company_id}/edit?"
                f"{urlencode({'m365_discovered_tenant': discovered_tenant_id})}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        tenant_profile = None
        graph_token = str(token_payload.get("access_token") or "")
        if discover_scope == m365_service.DISCOVER_TENANT_SCOPE and graph_token:
            tenant_profile = await m365_service.describe_signed_in_tenant(
                graph_token, discovered_tenant_id
            )
        discovered = discovered_tenant_serializer.dumps({
            "company_id": company_id,
            "tenant_id": discovered_tenant_id,
            "name": (tenant_profile or {}).get("name") or "",
            "domain": (tenant_profile or {}).get("domain") or "",
            "account": str(identity.get("preferred_username") or "")[:320],
        })
        return RedirectResponse(
            url=f"/m365?{urlencode({'m365_discovered': discovered})}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    if flow == "csp_admin_provision":
        # ── Auto-provision the CSP/Lighthouse admin app registration ──────
        # The admin signed in with PROVISION_SCOPE targeting /organizations,
        # so their token has Application.ReadWrite.All + AppRoleAssignment.ReadWrite.All
        # in their own partner tenant.  We use it to create a dedicated app
        # registration that will serve as the M365 admin OAuth client.
        redirect_uri = str(state_data.get("redirect_uri") or "")

        def _csp_provision_error(msg: str) -> RedirectResponse:
            encoded = urlencode({"error": msg})
            return RedirectResponse(
                url=f"/admin/csp/customers?{encoded}", status_code=status.HTTP_303_SEE_OTHER
            )

        # Determine the token exchange method.  When the flow was initiated
        # using PKCE (state contains a code_verifier), the exchange is done
        # with the public Azure CLI client – no client secret is required.
        # Otherwise fall back to the traditional secret-based exchange using
        # existing admin credentials or the M365_BOOTSTRAP_* env vars.
        code_verifier: str | None = state_data.get("code_verifier")
        token_endpoint = (
            "https://login.microsoftonline.com/organizations/oauth2/v2.0/token"
        )
        if code_verifier:
            token_data: dict = {
                "client_id": str(state_data.get("client_id") or ""),
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
                "scope": m365_service.PROVISION_SCOPE,
            }
        else:
            oauth_client_id = str(state_data.get("client_id") or "")
            oauth_client_secret = str(state_data.get("client_secret") or "")

            if not oauth_client_id or not oauth_client_secret:
                return _csp_provision_error(
                    "No client credentials available to complete provisioning. "
                    "Configure M365_BOOTSTRAP_CLIENT_ID / M365_BOOTSTRAP_CLIENT_SECRET or "
                    "enter credentials in the M365 Admin module."
                )

            token_data = {
                "client_id": oauth_client_id,
                "client_secret": oauth_client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "scope": m365_service.PROVISION_SCOPE,
            }
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            token_response = await client.post(token_endpoint, data=token_data)
        if token_response.status_code != 200:
            log_error(
                "CSP admin provision token exchange failed",
                status=token_response.status_code,
                body=token_response.text,
            )
            return _csp_provision_error("Authorization failed during CSP admin provisioning.")

        token_payload = token_response.json()
        access_token = token_payload.get("access_token", "")
        if not access_token:
            return _csp_provision_error("No access token received during CSP admin provisioning.")

        try:
            identity = await m365_service.validate_microsoft_id_token(
                str(token_payload.get("id_token") or ""), client_id=str(state_data.get("client_id") or "")
            )
            partner_tenant_id = str(identity["tid"])
        except m365_service.M365Error:
            return _csp_provision_error("Unable to verify the Microsoft account identity.")

        try:
            provision_result = await m365_service.provision_csp_admin_app_registration(
                access_token=access_token,
                tenant_id=partner_tenant_id,
                display_name="MyPortal CSP Admin",
                redirect_uri=redirect_uri,
            )
        except m365_service.M365Error as exc:
            log_error(
                "CSP admin app provisioning failed",
                tenant_id=partner_tenant_id,
                error=str(exc),
            )
            return _csp_provision_error(f"Provisioning failed: {exc}")

        await m365_service.update_admin_m365_credentials(
            client_id=provision_result["client_id"],
            client_secret=provision_result["client_secret"],
            tenant_id=provision_result["tenant_id"],
            app_object_id=provision_result.get("app_object_id"),
            client_secret_key_id=provision_result.get("client_secret_key_id"),
            client_secret_expires_at=provision_result.get("client_secret_expires_at"),
        )
        log_info(
            "M365 CSP admin app provisioned and credentials stored",
            tenant_id=partner_tenant_id,
            client_id=provision_result["client_id"],
        )
        encoded = urlencode({"success": "Microsoft 365 CSP admin app provisioned successfully. You can now sign in with your CSP account."})
        return RedirectResponse(
            url=f"/admin/csp/customers?{encoded}", status_code=status.HTTP_303_SEE_OTHER
        )

    if flow == "provision":
        # ── Auto-provision flow ────────────────────────────────────────────
        tenant_id = str(state_data.get("tenant_id", "")).strip()
        return_to_company_edit = state_data.get("return_to") == "company_edit"
        redirect_uri = str(state_data.get("redirect_uri") or "")

        def _provision_error(msg: str) -> RedirectResponse:
            if return_to_company_edit:
                return _company_edit_redirect(company_id=company_id, error=msg)
            encoded = urlencode({"error": msg})
            return RedirectResponse(
                url=f"/m365?{encoded}", status_code=status.HTTP_303_SEE_OTHER
            )

        if not tenant_id:
            return _provision_error("Missing tenant ID in provision state.")

        # Always use PKCE for the provision flow so the customer's Global Admin
        # can grant consent without requiring the CSP admin app to have a service
        # principal in the customer tenant (avoids AADSTS700016).
        code_verifier = str(state_data.get("code_verifier") or "")
        token_endpoint = (
            f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
        )
        if code_verifier:
            token_data = {
                "client_id": str(state_data.get("client_id") or ""),
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
                "scope": m365_service.PROVISION_SCOPE,
            }
        else:
            return _provision_error("The provisioning verifier is missing or expired.")
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            token_response = await client.post(token_endpoint, data=token_data)
        if token_response.status_code != 200:
            log_error(
                "Microsoft 365 provision token exchange failed",
                status=token_response.status_code,
                body=token_response.text,
            )
            return _provision_error("Authorization failed during provision flow.")

        token_payload = token_response.json()
        access_token = token_payload.get("access_token", "")
        if not access_token:
            return _provision_error("No access token received during provision.")

        # Resolve tenant from the returned token when possible. This protects
        # against mismatches where a Global Admin signs into a different tenant
        # than the tenant_id carried in OAuth state, which can otherwise leave
        # credentials stored against the wrong tenant and cause Graph failures.
        try:
            identity = await m365_service.validate_microsoft_id_token(
                str(token_payload.get("id_token") or ""), client_id=str(state_data.get("client_id") or "")
            )
            token_tenant_id = str(identity["tid"])
        except m365_service.M365Error:
            return _provision_error("Microsoft did not return a verified account identity.")

        effective_tenant_id = token_tenant_id.strip()
        if token_tenant_id and token_tenant_id != tenant_id:
            log_error(
                "M365 provision callback tenant mismatch; refusing candidate",
                company_id=company_id,
                requested_tenant_id=tenant_id,
                token_tenant_id=token_tenant_id,
            )
            return _provision_error(
                "The signed-in account belongs to a different tenant. "
                "The existing connection was not changed."
            )

        # Load company name for a descriptive app display name
        company_record = await company_repo.get_company_by_id(company_id)
        company_name = (company_record.get("name") or "").strip() if company_record else ""
        display_name = f"MyPortal – {company_name}" if company_name else "MyPortal Integration"

        try:
            pending_connection = await m365_service.get_pending_connection(
                company_id, effective_tenant_id
            )
            provision_result = await m365_service.provision_app_registration(
                access_token=access_token,
                display_name=display_name,
                redirect_uri=redirect_uri,
                app_object_id=(pending_connection or {}).get("app_object_id"),
                client_id=(pending_connection or {}).get("client_id"),
                service_principal_object_id=(pending_connection or {}).get(
                    "service_principal_object_id"
                ),
            )
        except m365_service.M365Error as exc:
            log_error(
                "M365 app provisioning failed",
                company_id=company_id,
                tenant_id=effective_tenant_id,
                error=str(exc),
            )
            return _provision_error(f"Provisioning failed: {exc}")

        candidate = await m365_service.stage_connection_candidate(
            company_id, effective_tenant_id, provision_result
        )
        log_info(
            "M365 enterprise app candidate staged; active connection unchanged",
            company_id=company_id,
            tenant_id=effective_tenant_id,
            client_id=provision_result["client_id"],
            connection_id=candidate["id"],
        )

        # Provisioning is intentionally complete at staging. PKCE configuration,
        # scheduled jobs and the compatibility credential row remain attached to
        # the active connection until a separate verified cutover.
        if return_to_company_edit:
            return _company_edit_redirect(
                company_id=company_id,
                success="Microsoft 365 replacement staged. Verify it before activation.",
            )
        return RedirectResponse(url="/m365", status_code=status.HTTP_303_SEE_OTHER)

    if flow == "scc_consent":
        # ── Security & Compliance consent step (second authorization) ──────
        # AAD does not allow the EOP /.default scope in the same request as
        # the Graph scopes (AADSTS70011), so it is captured in its own
        # round trip.  The refresh token returned here is cumulative: the
        # user's earlier Graph consents remain usable with it.
        credentials = await m365_service.get_credentials(company_id)
        if not credentials:
            return flash_redirect("/m365", "missing credentials", "error")
        token_endpoint = f"https://login.microsoftonline.com/{state_data['tenant_id']}/oauth2/v2.0/token"
        data = {
            "client_id": str(state_data.get("client_id") or ""),
            "client_secret": credentials.get("client_secret") or "",
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": str(state_data.get("redirect_uri") or ""),
            "scope": m365_service.SCC_CONNECT_SCOPE,
        }
        async with monitored_client(httpx.AsyncClient, timeout=30) as client:
            response = await client.post(token_endpoint, data=data)
        if response.status_code != 200:
            log_error(
                "Microsoft 365 Security & Compliance consent failed",
                status=response.status_code,
                body=response.text,
            )
            return flash_redirect(
                "/m365",
                "Security & Compliance consent could not be completed. Reconnect to retry.",
                "error",
            )
        payload = response.json()
        refresh_token = payload.get("refresh_token")
        try:
            identity = await m365_service.validate_microsoft_id_token(
                str(payload.get("id_token") or ""), client_id=str(state_data.get("client_id") or "")
            )
        except m365_service.M365Error:
            return flash_redirect("/m365", "Microsoft did not return a verified account identity.", "error")
        if str(identity.get("tid") or "") != str(state_data.get("tenant_id") or ""):
            return flash_redirect("/m365", "The signed-in Microsoft tenant did not match this connection.", "error")
        if refresh_token:
            # Persist the cumulative refresh token (rotated on this grant);
            # it now covers both the Graph scopes and the SCC scope.
            await m365_repo.update_tokens(
                company_id=company_id,
                refresh_token=encrypt_secret(refresh_token),
                access_token=None,
                token_expires_at=None,
            )
        destination = (
            state_data.get("destination")
            if state_data.get("destination") in {"/m365", "/m365/diagnostics"}
            else "/m365"
        )
        variant = (
            state_data.get("chained_variant")
            if state_data.get("chained_variant") in {"success", "warning"}
            else "success"
        )
        chained = str(state_data.get("chained_message") or "").strip()
        message = (
            chained + " Security & Compliance access was captured."
            if chained
            else "Security & Compliance access was captured."
        )
        log_info("Microsoft 365 Security & Compliance consent captured", company_id=company_id)
        return flash_redirect(destination, message, variant)

    # ── Standard connect/token-refresh flow ────────────────────────────────
    credentials = await m365_service.get_credentials(company_id)
    if not credentials:
        return flash_redirect("/m365", "missing credentials", "error")
    token_endpoint = f"https://login.microsoftonline.com/{state_data['tenant_id']}/oauth2/v2.0/token"
    redirect_uri = str(state_data.get("redirect_uri") or "")
    data = {
        "client_id": str(state_data.get("client_id") or ""),
        "client_secret": credentials.get("client_secret") or "",
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "scope": m365_service.CONNECT_SCOPE,
    }
    async with monitored_client(httpx.AsyncClient, timeout=30) as client:
        response = await client.post(token_endpoint, data=data)
    if response.status_code != 200:
        log_error(
            "Microsoft 365 authorization failed",
            status=response.status_code,
            body=response.text,
        )
        return flash_redirect("/m365", "authorization failed", "error")
    payload = response.json()
    refresh_token = payload.get("refresh_token")
    access_token = payload.get("access_token")
    try:
        identity = await m365_service.validate_microsoft_id_token(
            str(payload.get("id_token") or ""), client_id=str(state_data.get("client_id") or "")
        )
    except m365_service.M365Error:
        return flash_redirect("/m365", "Microsoft did not return a verified account identity.", "error")
    if str(identity.get("tid") or "") != str(state_data.get("tenant_id") or ""):
        return flash_redirect("/m365", "The signed-in Microsoft tenant did not match this connection.", "error")
    await m365_repo.update_tokens(
        company_id=company_id,
        refresh_token=encrypt_secret(refresh_token) if refresh_token else None,
        access_token=None,
        token_expires_at=None,
    )
    # One consent performs every delegated setup step, so guided setup,
    # reconnects and diagnostics repair all leave the tenant in the same
    # state.  Each step is best-effort: a failure is reported, never allowed
    # to undo the connection that was just authorised.
    grant_failures: list[str] = []
    compliance_role_error: str | None = None
    if access_token:
        # The chained Security & Compliance consent requests the Purview
        # ``/.default`` scope, which fails with AADSTS650057 unless the app
        # registration lists that resource.  Add it before the consent step.
        await m365_service.ensure_scc_delegated_permission(company_id, access_token)
        # Spam Search & Purge needs eDiscovery.ReadWrite.All granted
        # tenant-wide; listing it on the manifest lets the admin-consent step
        # in _complete_connect_with_scc_consent grant it.
        await m365_service.ensure_ediscovery_delegated_permission(company_id, access_token)
        await m365_service.ensure_ediscovery_download_permission(company_id, access_token)
        # List every baseline application permission on the app registration
        # so Entra shows it as configured and admin consent covers it.
        await m365_service.ensure_graph_app_roles_on_manifest(company_id, access_token)
        await m365_service.ensure_exchange_manage_as_app_on_manifest(company_id, access_token)
        # Grant newly-required application permissions and the Exchange and
        # Teams administrator roles so existing deployments pick them up.
        new_permissions_granted = await m365_service.try_grant_missing_permissions(
            company_id=company_id,
            access_token=access_token,
            failures=grant_failures,
        )
        if new_permissions_granted:
            log_info(
                "Granted missing M365 permissions via connect flow",
                company_id=company_id,
            )
        # The Purview diagnostics probes run app-only and need Compliance
        # Administrator (or Exchange Administrator) on the enterprise app.
        try:
            await m365_service.ensure_compliance_administrator_role(
                company_id=company_id,
                access_token=access_token,
            )
        except Exception as exc:  # noqa: BLE001 - must not block the connection
            compliance_role_error = (
                str(exc)
                if isinstance(exc, m365_service.M365Error)
                else "Compliance Administrator could not be assigned."
            )
            log_error(
                "Compliance Administrator assignment failed during connect",
                company_id=company_id,
                error=str(exc),
            )
    log_info("Microsoft 365 OAuth callback processed", company_id=company_id)
    await m365_sync_schedule_service.ensure_sync_tasks_and_refresh(company_id)
    asyncio.create_task(
        _best_effort_sync_m365_email_domains(company_id),
        name=f"sync_m365_email_domains_{company_id}",
    )
    problems: list[str] = []
    if grant_failures:
        problems.append(
            "These Microsoft Graph permissions could not be granted: "
            + "; ".join(grant_failures)[:1500]
            + ". Grant them in Entra (App registrations > API permissions > "
            "Grant admin consent) or reconnect as a Global Administrator."
        )
    if compliance_role_error:
        problems.append(compliance_role_error)
    if state_data.get("return_to") == "diagnostics":
        # Re-run all diagnostics and complete the Purview-native setup now that
        # delegated consent and the EOP role assignment are available.
        try:
            await m365_service.check_enterprise_app_permissions(company_id)
            await m365_service.run_purview_preflight(company_id, repair=True)
        except m365_service.M365Error as exc:
            log_error(
                "M365 diagnostics re-check failed after permission repair",
                company_id=company_id,
                error=str(exc),
            )
        return await _complete_connect_with_scc_consent(
            request,
            company_id=company_id,
            destination="/m365/diagnostics",
            message=(
                "Re-checked with warnings. " + " ".join(problems)
                if problems
                else "Permissions and Purview configuration repaired and re-checked"
            ),
            variant="warning" if problems else "success",
        )
    # Consent may have repaired permissions, so refresh the stored results that
    # drive connection health and the companies table's consent status.
    try:
        await m365_service.check_enterprise_app_permissions(company_id)
    except Exception as exc:  # noqa: BLE001 - must not block the connection
        log_error(
            "M365 permission re-check failed after consent",
            company_id=company_id,
            error=str(exc),
        )
    if problems:
        return await _complete_connect_with_scc_consent(
            request, company_id=company_id, destination="/m365",
            message="Connected with warnings. " + " ".join(problems),
            variant="warning",
        )
    return await _complete_connect_with_scc_consent(
        request, company_id=company_id, destination="/m365"
    )


@app.get("/search/", response_class=HTMLResponse)
async def search_by_phone_number(request: Request):
    """
    Search for tickets by requester's phone number.
    Example: /search/?phoneNumber=%2B61412345678
    """
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    
    # Get phone number from query parameter
    phone_number = request.query_params.get("phoneNumber", "").strip()
    
    if not phone_number:
        # No phone number provided, redirect to tickets page
        return RedirectResponse(url="/tickets", status_code=status.HTTP_303_SEE_OTHER)
    
    # Search for tickets by requester's phone number within the authenticated user's scope
    available_companies = await company_access.list_accessible_companies(user)
    available_company_ids: list[int] = []
    for entry in available_companies:
        company_id = entry.get("company_id")
        try:
            available_company_ids.append(int(company_id))
        except (TypeError, ValueError):
            continue

    active_company_id = getattr(request.state, "active_company_id", None)
    active_company_ids: list[int] = []
    if active_company_id is not None:
        try:
            active_company_ids = [int(active_company_id)]
        except (TypeError, ValueError):
            active_company_ids = []
    if not active_company_ids:
        active_company_ids = available_company_ids

    # Search for tickets by requester's phone number
    try:
        tickets = await tickets_repo.list_tickets_by_requester_phone(
            phone_number,
            limit=_PHONE_SEARCH_LIMIT,
            user_id=user.get("id"),
            company_ids=active_company_ids or None,
        )
    except Exception as exc:
        log_error(
            "Error searching tickets by phone number",
            exc=exc,
            event="tickets.phone_search_failed",
            request_id=_get_request_id(request),
            path=request.url.path,
            user_id=user.get("id"),
        )
        # On error, redirect to tickets page with error message
        return flash_redirect("/tickets", "Failed to search tickets by phone number", "error")
    
    if not tickets:
        # No tickets found, redirect to tickets page with a message
        return flash_redirect("/tickets", f"No tickets found for phone number {phone_number}", "error")
    
    if len(tickets) == 1:
        # Exactly one ticket found, redirect directly to it
        ticket_id = tickets[0].get("id")
        if ticket_id is None:
            # Handle case where ticket doesn't have an ID (defensive)
            return flash_redirect("/tickets", "Invalid ticket data received", "error")
        return RedirectResponse(
            url=f"/tickets/{ticket_id}",
            status_code=status.HTTP_303_SEE_OTHER
        )
    
    # Multiple tickets found, redirect to tickets page with search
    # We'll use the phone number as a search term
    search_param = quote(phone_number)
    return RedirectResponse(
        url=f"/tickets?q={search_param}",
        status_code=status.HTTP_303_SEE_OTHER
    )


@app.get("/admin/custom-forms/{form_id}/sharing/{link_id}/print", response_class=HTMLResponse, include_in_schema=False)
async def custom_form_share_link_print(form_id: int, link_id: int, request: Request):
    """Printable QR code sheet for one share link (lives here to avoid an import cycle)."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form, link = await forms_api._revealed_share_link(form_id, link_id, request, current_user)
    qr_png = forms_api._qr_png(link["url"])
    return templates.TemplateResponse(request, "admin/custom_form_share_print.html", {
        "request": request, "form": form, "link": link,
        "qr_data_uri": "data:image/png;base64," + base64.b64encode(qr_png).decode("ascii"),
    }, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.get("/admin/custom-forms", response_class=HTMLResponse)
async def custom_forms_admin_page(request: Request, form_id: int | None = None):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    all_forms = await forms_repo.list_forms()
    selected_form = None
    selected_fields: list[dict[str, Any]] = []
    access_user_ids: list[int] = []
    available_users: list[dict[str, Any]] = []
    submissions: list[dict[str, Any]] = []
    if form_id is not None:
        selected_form = await forms_repo.get_form(form_id)
        if selected_form:
            selected_fields = await forms_repo.list_fields(form_id)
            access_user_ids = await forms_repo.list_access_user_ids(form_id)
            field_lookup = {str(field["id"]): field for field in selected_fields}
            for submission in await forms_api.api_list_submissions(form_id, user=current_user):
                data = submission.get("data") or {}
                answers = []
                if isinstance(data, dict):
                    for key, value in data.items():
                        field = field_lookup.get(str(key), {"label": f"Field #{key}", "field_type": "text"})
                        answers.append({"label": field["label"], "value": custom_forms._display_value(field, value)})
                submissions.append({**submission, "answers": answers})
            for user in await user_repo.list_active_users_for_admin():
                name = " ".join(str(user.get(key) or "") for key in ("first_name", "last_name")).strip()
                email = str(user.get("email") or "")
                available_users.append({
                    "id": int(user["id"]),
                    "label": f"{name} ({email})" if name and email else name or email or f"User #{user['id']}",
                })
    return await _render_template(
        "admin/custom_forms.html",
        request,
        current_user,
        extra={
            "title": "Custom forms",
            "errors": [],
            "forms": all_forms,
            "selected_form": selected_form,
            "selected_fields": jsonable_encoder(selected_fields),
            "access_user_ids": access_user_ids,
            "available_users": available_users,
            "submissions": submissions,
            "access_user_labels": {user["id"]: user["label"] for user in available_users},
            "field_types": custom_forms.field_type_choices(),
            "field_type_labels": dict(custom_forms.FIELD_TYPES),
            "condition_meta": custom_forms.condition_builder_meta(),
            "condition_summaries": {
                field["id"]: custom_forms.condition_summary(field, selected_fields) for field in selected_fields
            },
        },
    )


@app.get("/forms", response_class=HTMLResponse)
async def forms_index_page(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    try:
        user_id = int(user["id"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="Access denied") from None
    is_super_admin = bool(user.get("is_super_admin"))
    visible_forms = await forms_repo.list_forms_for_user(user_id, is_super_admin=is_super_admin)
    return await _render_template(
        "forms/index.html", request, user, extra={"title": "Forms", "forms": visible_forms}
    )


@app.get("/forms/{slug}", response_class=HTMLResponse)
async def forms_view_page(request: Request, slug: str):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    try:
        user_id = int(user["id"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="Access denied") from None
    form = await forms_repo.get_form_by_slug(slug)
    if not form or not form.get("active"):
        raise HTTPException(status_code=404, detail="Form not found")
    if not await forms_repo.can_access_form(
        form["id"], user_id, is_super_admin=bool(user.get("is_super_admin"))
    ):
        raise HTTPException(status_code=403, detail="You do not have access to this form")
    from app.services import form_fill, ticket_form_help

    fields = await forms_repo.list_fields(form["id"])
    return await _render_template(
        "forms/submit.html",
        request,
        user,
        extra={
            "title": form.get("name") or "Form",
            "form": form,
            "fields": fields,
            "max_file_attachments": custom_forms.MAX_FILE_ATTACHMENTS,
            "form_fill_available": any(field["field_type"] in form_fill.FILLABLE for field in fields)
            and await ticket_form_help.is_available(user),
        },
    )


@app.head("/admin/service-status", response_class=HTMLResponse)
@app.get("/admin/service-status", response_class=HTMLResponse)
async def admin_service_status_page(request: Request):
    user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    services = await service_status_service.list_services(include_inactive=True)
    summary = service_status_service.summarise_services(services)
    companies = await company_repo.list_companies()
    service_id_param = request.query_params.get("serviceId")
    editing_service = None
    if service_id_param:
        try:
            editing_service = await service_status_service.get_service(int(service_id_param))
        except (TypeError, ValueError):
            editing_service = None
    status_lookup = {entry["value"]: entry for entry in service_status_service.STATUS_DEFINITIONS}
    company_lookup = {
        int(company["id"]): company.get("name")
        for company in companies
        if company.get("id") is not None
    }
    public_status_urls = {
        int(company["id"]): "/service-status/public/{}/{}".format(
            int(company["id"]),
            service_status_service.build_public_status_token(
                int(company["id"]),
                seed=service_status_service.public_status_token_seed(company),
            ),
        )
        for company in companies
        if company.get("id") is not None
    }
    return await _render_template(
        "admin/service_status.html",
        request,
        user,
        extra={
            "title": "Service status",
            "service_status_entries": services,
            "service_status_summary": summary,
            "service_status_definitions": service_status_service.STATUS_DEFINITIONS,
            "service_status_lookup": status_lookup,
            "company_options": companies,
            "service_status_company_lookup": company_lookup,
            "service_status_public_urls": public_status_urls,
            "service_status_editing": editing_service,
            "service_status_default": service_status_service.DEFAULT_STATUS,
        },
    )


def _extract_service_status_form(form: FormData) -> tuple[dict[str, Any], list[int]]:
    payload = {
        "name": form.get("name"),
        "description": form.get("description"),
        "status": form.get("status") or service_status_service.DEFAULT_STATUS,
        "status_message": form.get("status_message"),
        "display_order": form.get("display_order"),
        "is_active": bool(form.get("is_active")),
        # AI lookup fields
        "ai_lookup_enabled": bool(form.get("ai_lookup_enabled")),
        "ai_lookup_url": form.get("ai_lookup_url"),
        "ai_lookup_prompt": form.get("ai_lookup_prompt"),
        "ai_lookup_model_override": form.get("ai_lookup_model_override"),
        "ai_lookup_frequency_operational": form.get("ai_lookup_frequency_operational"),
        "ai_lookup_frequency_degraded": form.get("ai_lookup_frequency_degraded"),
        "ai_lookup_frequency_partial_outage": form.get("ai_lookup_frequency_partial_outage"),
        "ai_lookup_frequency_outage": form.get("ai_lookup_frequency_outage"),
        "ai_lookup_frequency_maintenance": form.get("ai_lookup_frequency_maintenance"),
    }
    # Handle tags - can be comma-separated string
    tags_input = form.get("tags")
    if tags_input:
        payload["tags"] = tags_input
    company_ids = form.getlist("companyIds") if hasattr(form, "getlist") else []
    return payload, company_ids


@app.post("/admin/service-status", response_class=HTMLResponse)
async def admin_create_service_status(request: Request):
    user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    payload, company_ids = _extract_service_status_form(form)
    try:
        await service_status_service.create_service(
            payload,
            company_ids=company_ids,
            updated_by=int(user.get("id")) if user.get("id") else None,
        )
    except ValueError as exc:
        return flash_redirect("/admin/service-status", str(exc), "error")
    return flash_redirect("/admin/service-status", "Service created.", "success")


@app.post("/admin/service-status/{service_id}", response_class=HTMLResponse)
async def admin_update_service_status(request: Request, service_id: int):
    user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    payload, company_ids = _extract_service_status_form(form)
    try:
        updated = await service_status_service.update_service(
            service_id,
            payload,
            company_ids=company_ids,
            updated_by=int(user.get("id")) if user.get("id") else None,
        )
    except ValueError as exc:
        return flash_redirect(f"/admin/service-status?serviceId={service_id}", str(exc), "error")
    if not updated:
        return flash_redirect("/admin/service-status", "Service not found.", "error")
    return flash_redirect("/admin/service-status", "Service updated.", "success")


@app.post("/admin/service-status/{service_id}/delete", response_class=HTMLResponse)
async def admin_delete_service_status(request: Request, service_id: int):
    user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    try:
        await service_status_service.delete_service(service_id)
    except Exception as exc:  # pragma: no cover - defensive
        return flash_redirect("/admin/service-status", str(exc), "error")
    return flash_redirect("/admin/service-status", "Service deleted.", "success")


@app.post("/admin/service-status/{service_id}/refresh-tags", response_class=HTMLResponse)
async def admin_refresh_service_tags(request: Request, service_id: int):
    user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    try:
        await service_status_service.refresh_service_tags(service_id)
    except ValueError as exc:
        return flash_redirect(f"/admin/service-status?serviceId={service_id}", str(exc), "error")
    except Exception:  # pragma: no cover - defensive
        return flash_redirect(f"/admin/service-status?serviceId={service_id}", "Failed to refresh tags.", "error")
    return flash_redirect(f"/admin/service-status?serviceId={service_id}", "Tags refreshed.", "success")


async def _admin_service_status_check_now_handler(request: Request, service_id: int):
    user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    try:
        result = await service_status_service.run_ai_lookup_for_service(service_id)
    except Exception as exc:
        log_error(
            "Service status AI lookup raised an unexpected error",
            service_id=service_id,
            error=str(exc),
        )
        return local_redirect(f"/admin/service-status?serviceId={service_id}")
    if result.get("error"):
        return flash_redirect(f"/admin/service-status?serviceId={service_id}", result["error"], "error")
    msg = "AI lookup completed."
    if result.get("changed"):
        msg = "AI lookup completed — status updated."
    return flash_redirect(f"/admin/service-status?serviceId={service_id}", msg, "success")


@app.post("/admin/service-status/{service_id}/check-now", response_class=HTMLResponse)
@app.post("/admin/service-status/{service_id}/check_now", response_class=HTMLResponse)
@app.post("/admin/service-status/check-now/{service_id}", response_class=HTMLResponse)
async def admin_service_status_check_now(request: Request, service_id: int):
    """
    Trigger an immediate AI lookup for a service.

    Multiple route aliases are kept for backward compatibility with earlier UI
    paths and bookmarked/admin-proxied URLs.
    """
    return await _admin_service_status_check_now_handler(request, service_id)


# ---------------------------------------------------------------------------
# Backup History admin pages
# ---------------------------------------------------------------------------
@app.get("/admin/profile", response_class=HTMLResponse)
async def admin_profile_page(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect

    membership = getattr(request.state, "active_membership", None)
    if membership is None:
        active_company_id = getattr(request.state, "active_company_id", None)
        if active_company_id is not None:
            try:
                membership = await user_company_repo.get_user_company(user["id"], int(active_company_id))
            except Exception:  # pragma: no cover - defensive protection against membership lookup failures
                membership = None
            request.state.active_membership = membership

    if not _membership_menu_can(user, membership, "menu.admin.profile"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Profile access required")

    try:
        devices = await auth_repo.get_totp_authenticators(user["id"])
    except Exception:  # pragma: no cover - defensive logging for profile rendering
        devices = []

    totp_devices: list[dict[str, Any]] = []
    for device in devices:
        identifier = device.get("id")
        if identifier is None:
            continue
        name = device.get("name") or "Authenticator"
        try:
            identifier = int(identifier)
        except (TypeError, ValueError):
            continue
        totp_devices.append({"id": identifier, "name": name})

    totp_devices.sort(key=lambda entry: entry["name"].lower())
    try:
        passkeys = await auth_repo.list_passkeys_for_user(int(user["id"]))
    except Exception:  # pragma: no cover - defensive logging for profile rendering
        passkeys = []
    profile_passkeys: list[dict[str, Any]] = []
    for passkey in passkeys:
        identifier = passkey.get("id")
        if identifier is None:
            continue
        try:
            identifier = int(identifier)
        except (TypeError, ValueError):
            continue
        created_at = passkey.get("created_at")
        last_used_at = passkey.get("last_used_at")
        profile_passkeys.append(
            {
                "id": identifier,
                "name": passkey.get("display_name") or "Passkey",
                "created_at": ensure_datetime(created_at).isoformat() if created_at else None,
                "last_used_at": ensure_datetime(last_used_at).isoformat() if last_used_at else None,
                "transports": passkeys_service.parse_transports(passkey.get("transports")),
                "credential_device_type": passkey.get("credential_device_type"),
                "credential_backed_up": bool(passkey.get("credential_backed_up")),
            }
        )
    profile_passkeys.sort(key=lambda entry: entry["name"].lower())
    show_technician_tools = _can_edit_profile_technician_tools(user, membership)
    m365_contacts_status = (
        await user_m365_contacts_service.status_for_user(int(user["id"]))
        if show_technician_tools else {}
    )
    from app.repositories import user_sso_identities as sso_identity_repo
    from app.services import sso_admin

    from app.services.mcp import access as mcp_access

    sso_identity = await sso_identity_repo.get_for_user(int(user["id"]))
    mcp_enabled = await _mcp_available()

    context = await _build_base_context(
        request,
        user,
        extra={
            "title": "My profile",
            "profile_membership": membership,
            "profile_show_technician_tools": show_technician_tools,
            "profile_totp_devices": totp_devices,
            "profile_passkeys": profile_passkeys,
            "profile_m365_contacts": m365_contacts_status,
            "profile_sso_identity": sso_identity,
            "profile_sso_last_login_iso": sso_admin.utc_iso(
                sso_identity.get("last_login_at") if sso_identity else None
            ),
            "profile_sso_last_login_display": sso_admin.utc_display(
                sso_identity.get("last_login_at") if sso_identity else None
            ),
            "profile_sso_must_stay_linked": bool(sso_identity)
            and await sso_admin.must_stay_linked(user),
            "profile_mcp_enabled": mcp_enabled,
            "profile_mcp_tokens": await mcp_access.list_for_user(int(user["id"])) if mcp_enabled else [],
            "profile_new_mcp_token": getattr(request.state, "profile_new_mcp_token", None),
            "profile_sales_opt_out": await _profile_sales_opt_out_status(user),
            "profile_anonymisation_request": await _profile_anonymisation_request(user),
            "profile_booking_native": await booking_links_service.native_enabled(),
            "profile_google_calendar": await _profile_google_calendar(user) if show_technician_tools else None,
        },
    )
    return templates.TemplateResponse(context["request"], "admin/profile.html", context)


async def _profile_google_calendar(user: Mapping[str, Any]) -> dict[str, Any] | None:
    """The Google Calendar card for technicians, once Google is set up (or they're still connected)."""
    from app.repositories import google_calendars as google_calendar_repo
    from app.services import google_calendar as google_calendar_service
    from app.services import scheduling as scheduling_service

    try:
        row = await google_calendar_repo.get(int(user["id"]))
        settings = await scheduling_service.load_settings()
        if not row and not settings.google_configured:
            return None
        technician_ids = {int(tech["id"]) for tech in await scheduling_service.list_technicians()}
        if int(user["id"]) not in technician_ids:
            return None
        return google_calendar_service.profile_state(row)
    except Exception as exc:  # noqa: BLE001 - the profile still renders
        log_error("Could not load Google Calendar status for the profile", error=str(exc))
        return None


async def _profile_sales_opt_out_status(user: Mapping[str, Any]) -> bool:
    """Return True if the user's email has a sales-category marketing opt-out."""
    try:
        from app.repositories import marketing_campaigns as campaign_repo
        from app.services import marketing_campaigns as campaign_service

        email = campaign_service.normalise_email(user.get("email"))
        if not email:
            return False
        opted_out = await campaign_repo.list_opted_out([email], campaign_service.CATEGORY_SALES)
        return bool(opted_out)
    except Exception:  # pragma: no cover - defensive: profile still renders
        return False


async def _profile_anonymisation_request(user: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the user's anonymisation request for the profile "danger zone",
    or ``None`` when they have not made one (so the request form is offered).
    Read failures degrade to ``None``."""
    try:
        from app.repositories import anonymisation as anonymisation_repo

        return await anonymisation_repo.get_request_for_user(int(user["id"]))
    except Exception:  # pragma: no cover - defensive: profile still renders
        return None


async def _mcp_available() -> bool:
    """Whether an MCP server that accepts personal tokens is switched on."""

    for slug in ("chatgpt-mcp", "ollama-mcp"):
        if (await modules_service.get_module(slug) or {}).get("enabled"):
            return True
    return False


@app.post("/admin/profile/mcp-tokens", response_class=HTMLResponse)
async def profile_mcp_token_create(request: Request):
    """Create a personal token for an AI assistant and show it once."""

    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    from app.services.mcp import access as mcp_access

    def refuse(message: str) -> RedirectResponse:
        return flash_redirect("/admin/profile#security", message, "error")

    session = getattr(request.state, "session", None)
    if getattr(session, "impersonator_user_id", None) is not None:
        return refuse("You can't create a token while acting as someone else.")
    if not await _mcp_available():
        return refuse("Connecting AI assistants is turned off.")
    form = await request.form()
    try:
        days = int(str(form.get("days") or ""))
    except ValueError:
        return refuse("Choose how long the token should last.")
    can_write = str(form.get("access") or "") == "write"
    try:
        token, record = await mcp_access.issue(
            int(user["id"]), str(form.get("name") or ""), can_write=can_write, days=days
        )
    except ValueError as exc:
        return refuse(str(exc))
    await audit_service.log_action(
        action="mcp_token.create", user_id=int(user["id"]), entity_type="mcp_access_token",
        entity_id=int(record["id"]), new_value={"name": record["name"], "can_write": can_write, "days": days},
        request=request,
    )
    # Rendered in this response, never put in a URL, because it can't be shown again.
    request.state.profile_new_mcp_token = token
    return await admin_profile_page(request)


@app.post("/admin/profile/mcp-tokens/{token_id}/delete")
async def profile_mcp_token_delete(request: Request, token_id: int):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    from app.services.mcp import access as mcp_access

    if not await mcp_access.revoke(int(user["id"]), token_id):
        return flash_redirect("/admin/profile#security", "That token no longer exists.", "error")
    await audit_service.log_action(
        action="mcp_token.delete", user_id=int(user["id"]), entity_type="mcp_access_token",
        entity_id=token_id, request=request,
    )
    return flash_redirect("/admin/profile#security", "Token removed. The assistant using it no longer has access.", "success")


@app.post("/admin/profile/marketing-opt-out")
async def profile_marketing_opt_out(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    form = await request.form()
    enabled = str(form.get("enabled") or "").strip().lower() not in {"", "0", "false", "off"}
    from app.repositories import marketing_campaigns as campaign_repo
    from app.services import marketing_campaigns as campaign_service

    email = campaign_service.normalise_email(user.get("email"))
    if not email:
        return flash_redirect("/admin/profile", "Could not determine your email address.", "error")
    if enabled:
        await campaign_repo.remove_opt_out(email, campaign_service.CATEGORY_SALES)
        return flash_redirect("/admin/profile#security", "You will now receive sales and marketing emails.", "success")
    await campaign_repo.add_opt_out(email, campaign_service.CATEGORY_SALES, None)
    return flash_redirect("/admin/profile#security", "You will no longer receive sales and marketing emails. Service updates will still be sent.", "success")


@app.post("/admin/profile/anonymisation")
async def profile_anonymisation_request(request: Request):
    """A user asks for their account to be anonymised (issue #4554)."""
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    from app.services import anonymisation as anonymisation_service

    form = await request.form()
    try:
        result = await anonymisation_service.create_request(
            user=user,
            reason=str(form.get("reason") or ""),
            confirm_email=str(form.get("confirm_email") or ""),
            acknowledged=str(form.get("acknowledge") or "").strip().lower() in {"1", "true", "on", "yes"},
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            request=request,
        )
    except anonymisation_service.AnonymisationError as exc:
        return flash_redirect("/admin/profile#security", "Your request wasn't submitted. " + str(exc), "error")
    if result.get("created"):
        return flash_redirect(
            "/admin/profile#security",
            "Your request has been submitted. We've emailed you a confirmation, and we'll email you again once it has been reviewed.",
            "success",
        )
    return flash_redirect(
        "/admin/profile#security",
        "You already have a request in progress. We'll email you once it has been reviewed.",
        "info",
    )


@app.get("/admin/anonymisation", response_class=HTMLResponse)
async def admin_anonymisation_list(request: Request):
    """List account anonymisation requests for a super admin."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import anonymisation as anonymisation_service

    status_filter = str(request.query_params.get("status") or "").strip().lower()
    if status_filter not in {"pending", "approved", "rejected", "completed"}:
        status_filter = ""
    anon_requests = await anonymisation_service.list_requests(status=status_filter or None, limit=200)
    try:
        from app.services import erasure_ledger

        ledger_status = await erasure_ledger.status()
    except Exception as exc:
        log_error("Erasure ledger status failed", error=type(exc).__name__)
        ledger_status = None
    context = await _build_base_context(
        request,
        current_user,
        extra={
            "title": "Account anonymisation",
            "current_path": "/admin/anonymisation",
            "anonymisation_request": None,
            "anonymisation_requests": anon_requests,
            "anonymisation_status_filter": status_filter,
            "erasure_ledger": ledger_status,
        },
    )
    return templates.TemplateResponse(context["request"], "admin/anonymisation.html", context)


@app.get("/admin/anonymisation/{request_id}", response_class=HTMLResponse)
async def admin_anonymisation_detail(request: Request, request_id: int):
    """Show a single account anonymisation request for a super admin."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import anonymisation as anonymisation_service

    anon_request = await anonymisation_service.get_request(request_id)
    if anon_request is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Anonymisation request not found")
    context = await _build_base_context(
        request,
        current_user,
        extra={
            "title": "Anonymisation request #" + str(request_id),
            "current_path": "/admin/anonymisation/" + str(request_id),
            "anonymisation_request": anon_request,
            "anonymisation_requests": [],
        },
    )
    return templates.TemplateResponse(context["request"], "admin/anonymisation.html", context)


@app.post("/admin/anonymisation/{request_id}/approve")
async def admin_anonymisation_approve(request: Request, request_id: int):
    """Approve a request and anonymise the account (irreversible)."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import anonymisation as anonymisation_service

    form = await request.form()
    detail_url = "/admin/anonymisation/" + str(request_id)
    try:
        result = await anonymisation_service.approve_request(
            request_id=request_id,
            actor_user=current_user,
            notes=str(form.get("notes") or ""),
            request=request,
        )
    except anonymisation_service.AnonymisationError as exc:
        return flash_redirect(detail_url, str(exc), "error")
    if not result.get("ledger_recorded"):
        return flash_redirect(detail_url, _ERASURE_LEDGER_WRITE_FAILED, "warning")
    return flash_redirect(detail_url, "The account has been anonymised.", "success")


_ERASURE_LEDGER_WRITE_FAILED = (
    "The account has been anonymised, but it couldn't be recorded in the erasure ledger, so restoring an "
    "older backup could bring it back. Check that the ledger file is writable (see Account anonymisation). "
    "It is recorded automatically once it is."
)


@app.post("/admin/anonymisation/ledger/check")
async def admin_erasure_ledger_check(request: Request):
    """Re-apply recorded anonymisations now, e.g. straight after a restore."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import erasure_ledger

    try:
        result = await erasure_ledger.reconcile(reason="admin")
    except Exception as exc:
        log_error("Erasure ledger check failed", error=type(exc).__name__)
        return flash_redirect("/admin/anonymisation", "The erasure ledger check failed. See the server log.", "error")
    message = (
        "Checked " + str(result.entries) + " anonymised account(s): re-applied " + str(result.reapplied)
        + ", " + str(result.needs_review) + " need a decision"
        + (", " + str(result.failed) + " failed" if result.failed else "") + "."
    )
    variant = "warning" if result.failed or result.needs_review or result.problems else "success"
    return flash_redirect("/admin/anonymisation", message, variant)


@app.post("/admin/anonymisation/ledger/{user_id}/reapply")
async def admin_erasure_ledger_reapply(request: Request, user_id: int):
    """Confirm a restored account is the anonymised person and anonymise it again."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import anonymisation as anonymisation_service
    from app.services import erasure_ledger

    try:
        await erasure_ledger.confirm_and_reapply(user_id, actor_user_id=int(current_user["id"]), request=request)
    except (LookupError, anonymisation_service.AnonymisationError) as exc:
        return flash_redirect("/admin/anonymisation", str(exc), "error")
    return flash_redirect("/admin/anonymisation", "The account has been anonymised again.", "success")


@app.post("/admin/anonymisation/ledger/{user_id}/clear")
async def admin_erasure_ledger_clear(request: Request, user_id: int):
    """Record that the account now holding an anonymised user's id is someone else."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import erasure_ledger

    try:
        await erasure_ledger.clear(user_id, actor_user_id=int(current_user["id"]), request=request)
    except LookupError as exc:
        return flash_redirect("/admin/anonymisation", str(exc), "error")
    return flash_redirect("/admin/anonymisation", "Recorded as a different person. The account is unchanged.", "success")


@app.post("/admin/anonymisation/{request_id}/reject")
async def admin_anonymisation_reject(request: Request, request_id: int):
    """Reject a pending request. The reason is emailed to the user."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import anonymisation as anonymisation_service

    form = await request.form()
    detail_url = "/admin/anonymisation/" + str(request_id)
    try:
        await anonymisation_service.reject_request(
            request_id=request_id,
            actor_user=current_user,
            reason=str(form.get("reason") or ""),
            request=request,
        )
    except anonymisation_service.AnonymisationError as exc:
        return flash_redirect(detail_url, str(exc), "error")
    return flash_redirect(detail_url, "The request has been rejected and the user has been emailed the reason.", "success")


@app.get("/admin/profile/m365-contacts/connect")
async def profile_m365_contacts_connect(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    await require_profile_technician_tools(request, user)
    redirect_uri = _build_m365_redirect_uri(request)
    verifier, challenge = m365_service.generate_pkce_pair()
    client_id = await m365_service.get_effective_pkce_client_id(redirect_uri=redirect_uri)
    state = await _new_m365_oauth_state(
        request, flow="user_m365_contacts", code_verifier=verifier,
        client_id=client_id, redirect_uri=redirect_uri,
    )
    params = {
        "client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri,
        "response_mode": "query", "scope": user_m365_contacts_service.CONTACTS_SCOPE,
        "state": state, "prompt": "select_account", "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return RedirectResponse(
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize?" + urlencode(params),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/admin/profile/ai-features")
async def profile_ai_features_update(request: Request):
    """No-JavaScript fallback for the profile "AI features" card."""

    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    form = await request.form()
    # A hidden "0" precedes the checkbox so an unticked box still submits.
    opt_out = any(
        str(value or "").strip().lower() in {"1", "true", "on", "yes"}
        for value in form.getlist("aiOptOut")
    )
    target = await user_repo.get_user_by_id(int(user["id"]))
    if not target:
        return flash_redirect("/admin/profile#privacy", "Your account could not be found.", "error")
    await _apply_user_ai_opt_out(request, user, target, opt_out=opt_out, source="profile")
    message = (
        "We won't use AI to process your requests."
        if opt_out
        else "AI features can process your requests again."
    )
    return flash_redirect("/admin/profile#privacy", message, "success")


@app.post("/admin/profile/microsoft-sign-in/unlink")
async def profile_microsoft_sign_in_unlink(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    from app.services import sso_admin

    try:
        deleted = await sso_admin.unlink_own_identity(user=user, request=request)
    except sso_admin.SsoAdminError as exc:
        return flash_redirect("/admin/profile#security", exc.message, "error")
    if deleted is None:
        return flash_redirect(
            "/admin/profile#security", "Your account is not linked to a Microsoft account.", "info"
        )
    return flash_redirect("/admin/profile#security", "Microsoft account unlinked.", "success")


@app.post("/admin/profile/m365-contacts/disconnect")
async def profile_m365_contacts_disconnect(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    await require_profile_technician_tools(request, user)
    from app.repositories import user_m365_contacts as user_contacts_repo
    await user_contacts_repo.delete_integration(int(user["id"]))
    return flash_redirect("/admin/profile#integrations", "Outlook contacts disconnected.", "success")


@app.api_route(
    "/api/profile/m365-contacts/phones",
    methods=["GET", "POST"],
    response_class=JSONResponse,
)
async def profile_m365_contact_phones(request: Request, name: str = Query(..., min_length=1, max_length=200)):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    await require_profile_technician_tools(request, user)
    try:
        phones = await user_m365_contacts_service.lookup_phones(int(user["id"]), name.strip())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return JSONResponse({"phones": phones})


@app.post("/api/tickets/{ticket_id}/requester/mobile", response_class=JSONResponse)
async def attach_ticket_requester_mobile(request: Request, ticket_id: int):
    _, redirect = await _require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket or ticket.get("requester_staff_id") is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket requester contact not found")

    payload = await request.json()
    phone = str(payload.get("phone") or "").strip() if isinstance(payload, dict) else ""
    normalized = re.sub(r"[^0-9+]", "", phone)
    if not re.fullmatch(r"\+?[0-9]{3,15}", normalized):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid phone number")

    staff_id = int(ticket["requester_staff_id"])
    if not await staff_repo.get_staff_by_id(staff_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket requester contact not found")
    await staff_repo.update_mobile_phone(staff_id, phone)
    return JSONResponse({"ok": True, "staff_id": staff_id, "mobile_phone": phone})


_TICKET_REQUESTER_PHONE_KINDS = ("mobile", "landline", "company")


@app.post("/api/tickets/{ticket_id}/requester/phone", response_class=JSONResponse)
async def add_ticket_requester_phone(request: Request, ticket_id: int):
    """Record a mobile, landline or company number for the ticket requester.

    Body: ``{"kind": "mobile" | "landline" | "company", "phone": "..."}``.
    Mobile and landline numbers are stored on the requester's staff record;
    a company number is stored on the ticket's linked company. Existing
    numbers are never overwritten from this dialog.
    """
    current_user, redirect = await _require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    try:
        payload = await request.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid request body")
    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in _TICKET_REQUESTER_PHONE_KINDS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Choose mobile, landline or company")
    phone = str(payload.get("phone") or "").strip()
    normalized = re.sub(r"[^0-9+]", "", phone)
    if len(phone) > 32 or not re.fullmatch(r"\+?[0-9]{3,15}", normalized):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Enter a valid phone number")

    if kind == "company":
        company_id = ticket.get("company_id")
        company = await company_repo.get_company_by_id(int(company_id)) if company_id is not None else None
        if not company:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link a company to the ticket first")
        if str(company.get("phone") or "").strip():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The company already has a phone number")
        await company_repo.update_company(int(company["id"]), phone=phone)
        await audit_service.record(
            action="ticket.requester.company_phone_added",
            request=request,
            user_id=int(current_user["id"]),
            entity_type="company",
            entity_id=int(company["id"]),
            before={"phone": None},
            after={"phone": phone},
            metadata={"ticket_id": ticket_id},
        )
        return JSONResponse({
            "ok": True, "kind": kind, "company_id": int(company["id"]), "phone": phone,
            "display": _format_ticket_requester_phone(phone),
        })

    if ticket.get("requester_staff_id") is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket requester contact not found")
    staff_id = int(ticket["requester_staff_id"])
    staff = await staff_repo.get_staff_by_id(staff_id)
    if not staff:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket requester contact not found")
    column = "mobile_phone" if kind == "mobile" else "landline_phone"
    if str(staff.get(column) or "").strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The requester already has a {kind} number",
        )
    if kind == "mobile":
        await staff_repo.update_mobile_phone(staff_id, phone)
    else:
        await staff_repo.update_landline_phone(staff_id, phone)
    await audit_service.record(
        action=f"ticket.requester.{kind}_phone_added",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="staff",
        entity_id=staff_id,
        before={column: None},
        after={column: phone},
        metadata={"ticket_id": ticket_id},
    )
    return JSONResponse({
        "ok": True, "kind": kind, "staff_id": staff_id, "phone": phone,
        "display": _format_ticket_requester_phone(phone),
    })


async def _ticket_requester_contact_details(ticket: Mapping[str, Any]) -> dict[str, Any] | None:
    """Collect the requester details MyPortal holds for an Outlook contact."""
    details: dict[str, Any] = {}
    staff_id = ticket.get("requester_staff_id")
    if staff_id is not None:
        staff = await staff_repo.get_staff_by_id(int(staff_id))
        if staff:
            details = {
                "first_name": staff.get("first_name"),
                "last_name": staff.get("last_name"),
                "email": staff.get("email"),
                "mobile_phone": staff.get("mobile_phone"),
                "landline_phone": staff.get("landline_phone"),
                "job_title": staff.get("job_title") or staff.get("position"),
            }
    if not details and ticket.get("requester_id") is not None:
        user = await user_repo.get_user_by_id(int(ticket["requester_id"]))
        if user:
            details = {
                "first_name": user.get("first_name"),
                "last_name": user.get("last_name"),
                "email": user.get("email"),
                "mobile_phone": user.get("mobile_phone"),
            }
    if not details:
        return None
    company_id = ticket.get("company_id")
    if company_id is not None:
        company = await company_repo.get_company_by_id(int(company_id))
        if company:
            details["company_name"] = company.get("name")
            details["company_phone"] = company.get("phone")
    return details


@app.post("/api/tickets/{ticket_id}/requester/outlook", response_class=JSONResponse)
async def send_ticket_requester_to_outlook(request: Request, ticket_id: int):
    """Create or update the ticket requester in the technician's Outlook contacts."""
    current_user, redirect = await _require_helpdesk_page(request)
    if redirect:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if not _feature_pack_available("outlook_contacts"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Outlook contacts are not available")
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    details = await _ticket_requester_contact_details(ticket)
    if not details:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket requester not found")
    try:
        result = await user_m365_contacts_service.upsert_contact(int(current_user["id"]), details)
    except user_m365_contacts_service.ReconnectRequired as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    verb = "updated in" if result["action"] == "updated" else "added to"
    return JSONResponse({
        "ok": True,
        "action": result["action"],
        "message": f"{result['display_name']} {verb} your Outlook contacts.",
    })


@app.get("/api/rag/relationships/metrics", response_class=JSONResponse)
async def rag_relationship_metrics(_: dict = Depends(require_super_admin)):
    from app.repositories import rag_relationships as rel_repo

    return JSONResponse(await rel_repo.metrics())


@app.get("/admin/rag", response_class=HTMLResponse)
async def admin_rag_page(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    return await _render_template(
        "admin/rag.html",
        request,
        current_user,
        extra={"title": "RAG Index"},
    )


@app.get("/admin/ai-quality", response_class=HTMLResponse)
async def admin_ai_quality_page(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import ai_quality as quality_repo
    from app.services import ai_outcomes, llm_usage

    now = datetime.now(timezone.utc)
    trends = await quality_repo.helpful_trend_by_feature(now=now)
    feature_groups = [
        {**group, "label": llm_usage.feature_label(group["feature"]), "trend": trends.get(group["feature"])}
        for group in await quality_repo.aggregate_by_feature()
    ]
    overview = await quality_repo.rating_overview(since=now - timedelta(days=30))
    overview["features_declining"] = sum(
        1 for trend in trends.values() if trend.get("trend") == "down"
    )
    learned_links = [{**link, "label": _learned_link_label(link)} for link in await quality_repo.learned_links()]
    from app.services import ai_text_learning

    learned_lessons = [
        {**lesson, "label": llm_usage.feature_label(lesson["feature"]),
         "guidance": ai_text_learning.guidance_for(lesson["feature"], lesson["reason"])}
        for lesson in await quality_repo.list_lessons()
    ]
    return await _render_template(
        "admin/ai_quality.html", request, current_user,
        extra={"title": "AI Quality", "feature_groups": feature_groups, "overview": overview,
               "outcomes": await ai_outcomes.summary(days=30),
               "learned_links": learned_links, "learned_lessons": learned_lessons},
    )


def _learned_link_label(link: Mapping[str, Any]) -> str:
    return str(link.get("title") or f"{link.get('target_type')} {link.get('target_id')}")


async def _set_link_learning(request: Request, *, ignored: bool) -> RedirectResponse:
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import ai_quality as quality_repo
    from app.services import ai_learning

    destination = "/admin/ai-quality#ai-quality-learned-links"
    form = await request.form()
    target_type = str(form.get("target_type") or "").strip()
    target_id = str(form.get("target_id") or "").strip()
    if not target_type or not target_id or len(target_type) > 40 or len(target_id) > 64:
        return flash_redirect(destination, "Choose an item to change.", "error")
    votes = await quality_repo.set_link_learning_ignored(target_type, target_id, ignored=ignored)
    ai_learning.invalidate_cache()
    try:
        # Stored links carry the learned score; re-check them so Undo brings hidden links back.
        await rag_relationship_repo.requeue_ticket_links_for_target(target_type, target_id)
    except Exception as exc:
        log_error("Failed to re-check links after changing AI link learning", target_type=target_type,
                  target_id=target_id, error=str(exc))
    await audit_service.record(
        action="ai_quality.link_learning." + ("ignore" if ignored else "restore"),
        request=request,
        user_id=int(current_user["id"]),
        entity_type="ai_link_target",
        metadata={"target_type": target_type, "target_id": target_id, "votes": votes},
    )
    links = {(link["target_type"], link["target_id"]): link for link in await quality_repo.learned_links()}
    label = _learned_link_label(links.get((target_type, target_id)) or {"target_type": target_type,
                                                                          "target_id": target_id})
    message = (f"MyPortal will stop using feedback on {label}." if ignored
               else f"MyPortal will use feedback on {label} again.")
    return flash_redirect(destination, message, "success")


async def _set_lesson_learning(request: Request, *, ignored: bool) -> RedirectResponse:
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import ai_quality as quality_repo

    destination = "/admin/ai-quality#ai-quality-learned-lessons"
    form = await request.form()
    feature = str(form.get("feature") or "").strip()
    reason = str(form.get("reason") or "").strip()
    if not feature or len(feature) > 40 or reason not in quality_repo.REASONS:
        return flash_redirect(destination, "Choose a lesson to change.", "error")
    await quality_repo.set_lesson_ignored(feature, reason, ignored=ignored)
    await audit_service.record(
        action="ai_quality.lesson." + ("ignore" if ignored else "restore"),
        request=request,
        user_id=int(current_user["id"]),
        entity_type="ai_lesson",
        metadata={"feature": feature, "reason": reason},
    )
    message = "MyPortal will stop using this lesson." if ignored else "MyPortal will use this lesson again."
    return flash_redirect(destination, message, "success")


@app.post("/admin/ai-quality/lessons/ignore", response_class=HTMLResponse)
async def admin_ai_quality_ignore_lesson(request: Request):
    """Undo a text lesson: stop adding its guidance to AI prompts."""
    return await _set_lesson_learning(request, ignored=True)


@app.post("/admin/ai-quality/lessons/restore", response_class=HTMLResponse)
async def admin_ai_quality_restore_lesson(request: Request):
    """Add a text lesson's guidance to AI prompts again."""
    return await _set_lesson_learning(request, ignored=False)


@app.post("/admin/ai-quality/links/ignore", response_class=HTMLResponse)
async def admin_ai_quality_ignore_link(request: Request):
    """Undo link learning: stop MyPortal using technicians' votes on one item."""
    return await _set_link_learning(request, ignored=True)


@app.post("/admin/ai-quality/links/restore", response_class=HTMLResponse)
async def admin_ai_quality_restore_link(request: Request):
    """Use technicians' votes on one item for link learning again."""
    return await _set_link_learning(request, ignored=False)


@app.get("/admin/llm-usage", response_class=HTMLResponse)
async def admin_llm_usage_page(
    request: Request,
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import llm_usage

    start_date, end_date = llm_usage.resolve_date_range(start, end)
    today = datetime.now(timezone.utc).date()
    presets = [
        {"label": label, "start": (today - timedelta(days=days - 1)).isoformat(), "end": today.isoformat()}
        for label, days in (("Last 7 days", 7), ("Last 30 days", 30), ("Last 90 days", 90))
    ]
    from app.services import llm_costs, llm_routing

    report = await llm_usage.build_report(start_date, end_date)
    ai_settings = await modules_service.ollama_runtime_settings()
    tiers = await llm_routing.tier_assignments([row["feature"] for row in report["features"]])
    return await _render_template(
        "admin/llm_usage.html", request, current_user,
        extra={
            "title": "LLM Usage",
            "report": report,
            "presets": presets,
            "routing": llm_routing.routing_summary(ai_settings),
            "tiers": tiers,
            "unrouted_notes": {
                row["feature"]: llm_routing.unrouted_note(row["feature"]) for row in report["features"]
            },
            "tier_options": [
                {"value": tier, "label": llm_routing.TIER_LABELS[tier]} for tier in llm_routing.TIERS
            ],
            "return_query": urlencode([
                (key, value) for key, value in request.query_params.multi_items() if key in {"start", "end"}
            ]),
            "budget": await llm_costs.budget_status(),
            "prices": await llm_costs.prices(),
            "edit_costs": request.query_params.get("edit") == "costs",
        },
    )


def _llm_usage_destination(return_query: str, anchor: str) -> str:
    """The LLM Usage page with the date range it was left on."""

    destination = "/admin/llm-usage"
    if return_query and len(return_query) <= 200 and all(
        char.isalnum() or char in "=&-_" for char in return_query
    ):
        destination += "?" + return_query
    return f"{destination}#{anchor}"


async def _save_llm_costs(request: Request, current_user: Mapping[str, Any], costs: LLMCostsUpdate) -> str | None:
    """Store the AI budget and model prices together; return an error message on failure."""

    from app.services import llm_costs

    user_id = int(current_user["id"])
    try:
        for price in costs.prices:
            llm_costs.check_price(price.model, price.input_per_million, price.output_per_million)
        await llm_costs.save_budget(
            monthly_limit=costs.monthly_limit, currency=costs.currency, alert_percent=costs.alert_percent,
            pause_background=costs.pause_background, user_id=user_id,
        )
        for price in costs.prices:
            await llm_costs.set_price(
                price.model, price.input_per_million, price.output_per_million, user_id=user_id
            )
    except ValueError as exc:
        return str(exc)
    await audit_service.record(
        action="llm_usage.costs.update",
        request=request,
        user_id=user_id,
        entity_type="llm_budget",
        entity_id=None,
        after=costs.model_dump(),
    )
    return None


@app.post("/admin/llm-usage/costs", response_class=HTMLResponse)
async def admin_llm_usage_set_costs(request: Request):
    """Save the monthly AI budget and the price of each model."""

    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    destination = _llm_usage_destination(str(form.get("return_query") or "").strip(), "llmu-costs-heading")

    def _amount(value: Any) -> float | None:
        text = str(value or "").strip().replace(",", "")
        return float(text) if text else None

    try:
        costs = LLMCostsUpdate(
            monthly_limit=_amount(form.get("monthly_limit")),
            currency=str(form.get("currency") or "USD").strip(),
            alert_percent=int(str(form.get("alert_percent") or "80").strip()),
            pause_background=bool(form.get("pause_background")),
            prices=[
                LLMModelPrice(
                    model=str(model).strip(), input_per_million=_amount(input_price),
                    output_per_million=_amount(output_price),
                )
                for model, input_price, output_price in zip(
                    form.getlist("price_model"), form.getlist("price_input"), form.getlist("price_output")
                )
                if str(model).strip()
            ],
        )
    except ValueError:
        return flash_redirect(destination, "Enter the budget and prices as numbers. Nothing was saved.", "error")
    error = await _save_llm_costs(request, current_user, costs)
    if error:
        return flash_redirect(destination, error, "error")
    return flash_redirect(destination, "AI budget and prices saved.", "success")


@app.get("/api/admin/llm-usage/costs", response_class=JSONResponse, tags=["LLM Usage"])
async def api_llm_usage_costs(_: dict = Depends(require_super_admin)):
    """Return the monthly AI budget, this month's spending and the price of each model."""

    from app.services import llm_costs

    return JSONResponse(jsonable_encoder({
        "budget": await llm_costs.budget_status(),
        "prices": [
            {"model": model, "input_per_million": price[0], "output_per_million": price[1]}
            for model, price in (await llm_costs.prices()).items()
        ],
    }))


@app.put("/api/admin/llm-usage/costs", response_class=JSONResponse, tags=["LLM Usage"])
async def api_llm_usage_set_costs(
    body: LLMCostsUpdate, request: Request, current_user: dict = Depends(require_super_admin)
):
    """Set the monthly AI budget and model prices. Models that are not listed keep their price."""

    error = await _save_llm_costs(request, current_user, body)
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    return await api_llm_usage_costs(current_user)


async def _apply_llm_tier(
    request: Request, current_user: Mapping[str, Any], feature: str, tier: str
) -> str | None:
    """Store a feature's model tier; return an error message on failure."""

    from app.services import llm_routing, llm_usage

    if feature not in llm_usage.FEATURES_BY_KEY:
        return "Choose a MyPortal function to change."
    previous = await llm_routing.tier_for(feature)
    try:
        await llm_routing.set_tier(feature, tier, user_id=int(current_user["id"]))
    except ValueError as exc:
        return str(exc)
    await audit_service.record(
        action="llm_usage.tier.update",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="llm_feature",
        entity_id=None,
        before={"feature": feature, "tier": previous},
        after={"feature": feature, "tier": tier},
    )
    return None


@app.post("/admin/llm-usage/tiers", response_class=HTMLResponse)
async def admin_llm_usage_set_tier(request: Request):
    """Choose which model tier one MyPortal function runs on."""

    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    feature = str(form.get("feature") or "").strip()
    tier = str(form.get("tier") or "").strip().lower()
    destination = _llm_usage_destination(str(form.get("return_query") or "").strip(), "llmu-features-heading")
    error = await _apply_llm_tier(request, current_user, feature, tier)
    if error:
        return flash_redirect(destination, error, "error")
    from app.services import llm_usage

    return flash_redirect(destination, f"{llm_usage.feature_label(feature)} model tier saved.", "success")


@app.get("/api/admin/llm-usage/tiers", response_class=JSONResponse, tags=["LLM Usage"])
async def api_llm_usage_tiers(_: dict = Depends(require_super_admin)):
    """List the model tier each MyPortal AI function runs on, and the configured tier models and fallback."""

    from app.services import llm_routing, llm_usage

    features = [feature.key for feature in llm_usage.FEATURES]
    return JSONResponse(jsonable_encoder({
        "routing": llm_routing.routing_summary(await modules_service.ollama_runtime_settings()),
        "tiers": await llm_routing.tier_assignments(features),
    }))


@app.put("/api/admin/llm-usage/tiers/{feature}", response_class=JSONResponse, tags=["LLM Usage"])
async def api_llm_usage_set_tier(
    feature: str,
    body: LLMFeatureTierUpdate,
    request: Request,
    current_user: dict = Depends(require_super_admin),
):
    """Choose the model tier (fast, standard, reasoning or image) one MyPortal AI function runs on."""

    from app.services import llm_routing

    error = await _apply_llm_tier(request, current_user, feature, body.tier.strip().lower())
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    assignments = await llm_routing.tier_assignments([feature])
    return JSONResponse({"feature": feature, **assignments[feature]})


@app.get("/api/admin/llm-usage", response_class=JSONResponse, tags=["LLM Usage"])
async def api_llm_usage(
    start: str | None = Query(default=None, description="Start date (YYYY-MM-DD, UTC, inclusive)"),
    end: str | None = Query(default=None, description="End date (YYYY-MM-DD, UTC, inclusive)"),
    _: dict = Depends(require_super_admin),
):
    """Return LLM request and token totals for a date range, broken down by MyPortal function, model and day."""

    from app.services import llm_usage

    start_date, end_date = llm_usage.resolve_date_range(start, end)
    return JSONResponse(jsonable_encoder(await llm_usage.build_report(start_date, end_date)))


@app.get("/admin/impersonation", response_class=HTMLResponse)
async def admin_impersonation_page(
    request: Request,
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    return await _render_impersonation_dashboard(
        request,
        current_user,
    )


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(
    request: Request,
    q: str = "",
    microsoft: str = "",
    ai: str = "",
    page: int = Query(default=1, ge=1),
    page_size: int = DEFAULT_PAGE_SIZE,
    sort: str = "name",
    order: str = "asc",
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import user_sso_identities as sso_identity_repo
    from app.services import sso_policy

    filters = {
        "search": q,
        "microsoft_linked": {"linked": True, "not-linked": False}.get(microsoft),
        "ai_opt_out": {"opted-out": True, "allowed": False}.get(ai),
    }
    listing = ListPage(
        "/admin/users",
        filters={
            "q": q,
            "microsoft": microsoft if filters["microsoft_linked"] is not None else None,
            "ai": ai if filters["ai_opt_out"] is not None else None,
        },
        sorts=user_repo.ACTIVE_USER_SORTS, sort=sort, order=order, default_sort="name",
        page=page, page_size=page_size,
        total=await user_repo.count_active_users_for_admin(**filters),
    )
    active_users = await user_repo.list_active_users_for_admin(**filters, **listing.window)
    identities = await sso_identity_repo.list_for_users([int(entry["id"]) for entry in active_users])
    for entry in active_users:
        identity = identities.get(int(entry["id"]))
        entry["sso_identity"] = identity
        entry["sso_can_unlink"] = bool(identity) and await sso_policy.can_manage_link(
            current_user, entry, entry.get("company_id"), set()
        )
    return await _render_template(
        "admin/users.html",
        request,
        current_user,
        extra={
            "title": "Users",
            "users": active_users,
            "user_filters": listing.filters,
            "user_paging": listing.paging,
            "user_sort": listing.sorting,
            "user_list_query": listing.query,
        },
    )


async def _users_list_url(request: Request) -> str:
    """Return the page of the user list that a row action was submitted from."""

    query = submitted_query(
        (await request.form()).get("list_query"),
        {"q", "microsoft", "ai", "page", "page_size", "sort", "order"},
    )
    # flash_redirect decodes the address once, so encode it once more here or a
    # search containing "&" would come back cut short.
    return "/admin/users" + ("?" + query.replace("%", "%25") if query else "")


@app.post("/admin/users/{user_id}/sso/unlink")
async def admin_user_sso_unlink(request: Request, user_id: int):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import sso_admin

    list_url = await _users_list_url(request)
    target = await user_repo.get_user_by_id(user_id)
    if not target:
        return flash_redirect(list_url, "User not found.", "error")
    try:
        deleted = await sso_admin.unlink_identity(
            actor=current_user,
            target_user_id=user_id,
            company_id=target.get("company_id"),
            managed_company_ids=set(),
            request=request,
        )
    except sso_admin.SsoAdminError as exc:
        return flash_redirect(list_url, exc.message, "error")
    if deleted is None:
        return flash_redirect(list_url, "That person has no Microsoft account linked.", "info")
    return flash_redirect(list_url, "Microsoft account unlinked.", "success")


@app.get("/admin/sessions", response_class=HTMLResponse)
async def admin_sessions_page(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    active_sessions = await access_activity_repo.list_active_user_sessions(limit=500)
    recent_connections = await access_activity_repo.list_recent_connection_activity(limit=1000)

    for session in active_sessions:
        session["created_at_iso"] = _to_iso(session.get("created_at"))
        session["last_seen_at_iso"] = _to_iso(session.get("last_seen_at"))
        session["expires_at_iso"] = _to_iso(session.get("expires_at"))

    for connection in recent_connections:
        connection["activity_at_iso"] = _to_iso(connection.get("activity_at"))

    return await _render_template(
        "admin/sessions.html",
        request,
        current_user,
        extra={
            "title": "Sessions",
            "active_sessions": active_sessions,
            "recent_connections": recent_connections,
        },
    )


@app.get("/admin/sessions/{session_id}", response_class=HTMLResponse)
async def admin_session_detail_page(request: Request, session_id: int):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    session_detail = await access_activity_repo.get_active_user_session(session_id)
    if not session_detail:
        return flash_redirect("/admin/sessions", "Session not found.", "error")
    session_detail["created_at_iso"] = _to_iso(session_detail.get("created_at"))
    session_detail["last_seen_at_iso"] = _to_iso(session_detail.get("last_seen_at"))
    session_detail["expires_at_iso"] = _to_iso(session_detail.get("expires_at"))
    correlated_audit_logs = await access_activity_repo.list_session_audit_activity(
        session_id,
        session=session_detail,
        limit=200,
    )
    for entry in correlated_audit_logs:
        entry["created_at_iso"] = _to_iso(entry.get("created_at"))
    return await _render_template(
        "admin/session_detail.html",
        request,
        current_user,
        extra={
            "title": "Session detail",
            "session_detail": session_detail,
            "correlated_audit_logs": correlated_audit_logs,
        },
    )


@app.post("/admin/sessions/{session_id}/revoke", response_class=HTMLResponse)
async def admin_session_revoke(request: Request, session_id: int):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    record = await auth_repo.get_session_by_id(session_id)
    if not record or int(record.get("is_active") or 0) != 1:
        return flash_redirect("/admin/sessions", "Active session not found.", "error")
    actor_session = getattr(request.state, "session", None)
    if actor_session is None:
        actor_session = await session_manager.load_session(request)
    if actor_session and int(actor_session.id) == session_id:
        return flash_redirect(
            f"/admin/sessions/{session_id}",
            "You cannot revoke your current session from this screen.",
            "error",
        )
    from app.services import audit as audit_service

    await auth_repo.deactivate_session(session_id)
    updated = dict(record)
    updated["is_active"] = 0
    await audit_service.record(
        action="auth.session.revoke",
        request=request,
        user_id=int(current_user["id"]),
        entity_type="user_session",
        entity_id=session_id,
        before=record,
        after=updated,
        metadata={"target_user_id": record.get("user_id")},
    )
    return flash_redirect(
        "/admin/sessions",
        "Session revoked.",
        "success",
    )


@app.get("/admin/benchmarking", response_class=HTMLResponse)
async def admin_benchmarking_page(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import benchmarking_dashboard as benchmarking_dashboard_service

    rows = await benchmarking_dashboard_service.build_cross_company_summary(limit=500)
    for row in rows:
        row["snapshot_date_iso"] = _to_iso(row.get("snapshot_date"))
    return await _render_template(
        "admin/benchmarking.html",
        request,
        current_user,
        extra={
            "title": "Benchmarking",
            "benchmark_rows": rows,
        },
    )


async def _apply_user_ai_opt_out(
    request: Request,
    actor: dict[str, Any],
    target: dict[str, Any],
    *,
    opt_out: bool,
    source: str,
) -> dict[str, Any] | None:
    """Save an AI opt-out change and record it in the audit log."""

    from app.services import ai_opt_out
    from app.services import audit as audit_service

    updated = await ai_opt_out.set_user_ai_opt_out(target, opt_out)
    if updated is None:
        return None
    await audit_service.record(
        action="user.ai_opt_out" if opt_out else "user.ai_opt_in",
        request=request,
        user_id=int(actor["id"]),
        entity_type="user",
        entity_id=int(target["id"]),
        before=ai_opt_out.audit_snapshot(target),
        after=ai_opt_out.audit_snapshot(updated),
        metadata={"changed_by_self": int(actor["id"]) == int(target["id"]), "source": source},
    )
    return updated


async def _admin_set_user_ai_opt_out(
    request: Request, current_user: dict[str, Any], user_id: int, list_url: str, *, opt_out: bool
) -> RedirectResponse:
    """Record an AI opt-out (or opt-in) a user asked for by email or phone."""

    target = await user_repo.get_user_by_id(user_id)
    if not target:
        return flash_redirect(list_url, "User not found.", "error")
    label = target.get("email") or "this user"
    updated = await _apply_user_ai_opt_out(
        request, current_user, target, opt_out=opt_out, source="admin_users"
    )
    if updated is None:
        state = "has already opted out of" if opt_out else "already allows"
        return flash_redirect(list_url, f"{label} {state} AI processing.", "info")
    if opt_out:
        return flash_redirect(list_url, f"AI processing is now turned off for {label}.", "success")
    return flash_redirect(list_url, f"AI processing is turned back on for {label}.", "success")


async def _admin_anonymise_user(
    request: Request, current_user: dict[str, Any], user_id: int, list_url: str
) -> RedirectResponse:
    """Anonymise an account for a request received by email or phone."""

    from app.services import anonymisation as anonymisation_service

    form = await request.form()
    if str(form.get("confirm") or "").strip().lower() not in {"1", "true", "on", "yes"}:
        return flash_redirect(list_url, "Tick the box to confirm the person asked for this.", "error")
    target = await user_repo.get_user_by_id(user_id)
    if target and target.get("is_super_admin") and await user_repo.count_active_super_admins() <= 1:
        return flash_redirect(list_url, "The last active super admin cannot be anonymised.", "error")
    try:
        result = await anonymisation_service.start_for_user(
            user_id=user_id,
            actor_user=current_user,
            notes=str(form.get("notes") or ""),
            request=request,
        )
    except anonymisation_service.AnonymisationError as exc:
        return flash_redirect(list_url, str(exc), "error")
    detail_url = "/admin/anonymisation/" + str(result["request_id"])
    if not result.get("ledger_recorded"):
        return flash_redirect(detail_url, _ERASURE_LEDGER_WRITE_FAILED, "warning")
    return flash_redirect(detail_url, "The account has been anonymised.", "success")


@app.post("/admin/users/{user_id}/{action}", response_class=HTMLResponse)
async def admin_users_action(request: Request, user_id: int, action: str):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    list_url = await _users_list_url(request)
    if action in {"ai-opt-out", "ai-opt-in"}:
        return await _admin_set_user_ai_opt_out(
            request, current_user, user_id, list_url, opt_out=action == "ai-opt-out"
        )
    if action == "anonymise":
        return await _admin_anonymise_user(request, current_user, user_id, list_url)
    if action not in {"deactivate", "delete"}:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown user action"
        )
    if int(current_user["id"]) == user_id:
        return flash_redirect(
            list_url,
            "You cannot deactivate or delete your own account.",
            "error",
        )

    target = await user_repo.get_user_by_id(user_id)
    if not target or not bool(target.get("is_active")):
        return flash_redirect(list_url, "Active user not found.", "error")
    if target.get("is_super_admin") and await user_repo.count_active_super_admins() <= 1:
        return flash_redirect(list_url, "The last active super admin cannot be removed.", "error")

    from app.services import audit as audit_service

    if action == "deactivate":
        updated = await user_repo.update_user(user_id, is_active=0)
        await auth_repo.deactivate_sessions_for_user(user_id)
        # An unused signup verification link would otherwise re-activate
        # the account.
        await auth_repo.invalidate_account_verification_tokens_for_user(user_id)
        await audit_service.record(
            action="user.deactivate",
            request=request,
            user_id=int(current_user["id"]),
            entity_type="user",
            entity_id=user_id,
            before=target,
            after=updated,
        )
        message = f"Deactivated {target.get('email') or 'user account'}."
    else:
        try:
            await user_repo.delete_user(user_id)
        except Exception as exc:
            log_error("Failed to delete user account", user_id=user_id, error=str(exc))
            return flash_redirect(
                list_url,
                "This user could not be deleted because related records still exist. Deactivate the account instead.",
                "error",
            )
        await audit_service.record(
            action="user.delete",
            request=request,
            user_id=int(current_user["id"]),
            entity_type="user",
            entity_id=user_id,
            before=target,
            after=None,
        )
        message = f"Deleted {target.get('email') or 'user account'}."
    return flash_redirect(list_url, message, "success")


@app.post("/admin/impersonation", response_class=HTMLResponse)
async def admin_impersonation_start(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    target_value = form.get("userId") or form.get("user_id")
    try:
        target_user_id = int(str(target_value))
    except (TypeError, ValueError):
        return await _render_impersonation_dashboard(
            request,
            current_user,
            error_message="Select a valid user to impersonate.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    actor_session = getattr(request.state, "session", None)
    if actor_session is None:
        actor_session = await session_manager.load_session(request)
    if actor_session is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    try:
        _, impersonated_session = await impersonation_service.start_impersonation(
            request=request,
            actor_user=current_user,
            actor_session=actor_session,
            target_user_id=target_user_id,
        )
    except impersonation_service.SelfImpersonationError:
        error_message = "You cannot impersonate your own account."
        status_code = status.HTTP_400_BAD_REQUEST
    except impersonation_service.AlreadyImpersonatingError:
        error_message = "An impersonation session is already active."
        status_code = status.HTTP_409_CONFLICT
    except impersonation_service.NotImpersonatableError as exc:
        error_message = str(exc)
        status_code = status.HTTP_403_FORBIDDEN
    else:
        response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
        session_manager.apply_session_cookies(response, impersonated_session)
        request.state.session = impersonated_session
        request.state.active_company_id = impersonated_session.active_company_id
        request.state.impersonator_user_id = impersonated_session.impersonator_user_id
        request.state.impersonator_session_id = impersonated_session.impersonator_session_id
        return response

    return await _render_impersonation_dashboard(
        request,
        current_user,
        error_message=_sanitize_message(error_message),
        status_code=status_code,
    )
















































@app.get("/admin/roles", response_class=HTMLResponse)
async def admin_roles(request: Request, company_id: int | None = Query(None), role_id: int | None = Query(None)):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    roles_list = await role_repo.list_roles()
    member_counts = await role_repo.count_members_by_role()
    roles_list = [{**role, "member_count": member_counts.get(int(role["id"]), 0)} for role in roles_list]
    companies = await company_repo.list_companies()
    overview: list[dict[str, Any]] = []
    overview_role = next((role for role in roles_list if int(role["id"]) == role_id), None) if role_id else None
    if company_id and overview_role:
        content_permissions = overview_role.get("permissions") or {}
        articles = await knowledge_base_service.list_articles_for_context(
            await knowledge_base_service.build_access_context(current_user), include_unpublished=True, include_permissions=True
        )
        article_roles = await customer_content_audience_repo.list_role_ids_for_records(
            company_id, "knowledge_base", [article["id"] for article in articles]
        )
        for article in articles:
            company_ids = article.get("allowed_company_ids") or article.get("company_admin_ids") or []
            if company_id in company_ids:
                granted = role_id in article_roles.get(int(article["id"]), [])
                overview.append({"type": "Article / runbook", "title": article["title"], "published": bool(article["is_published"]), "allowed": granted and content_permissions.get("content.knowledge_base") in {"read", "write"}})
        company_assets = await assets_repo.list_company_assets(company_id)
        asset_roles = await customer_content_audience_repo.list_role_ids_for_records(
            company_id, "asset", [asset["id"] for asset in company_assets]
        )
        for asset in company_assets:
            granted = role_id in asset_roles.get(int(asset["id"]), [])
            overview.append({"type": "Asset", "title": asset.get("name") or f"Asset {asset['id']}", "published": bool(asset.get("customer_visible")), "allowed": granted and content_permissions.get("content.assets") in {"read", "write"}})
    extra = {
        "title": "Role management",
        "roles": roles_list,
        "menu_permission_catalogue": catalogue_for_api(),
        "companies": companies,
        "overview_company_id": company_id,
        "overview_role_id": role_id,
        "published_content_overview": overview,
    }
    return await _render_template("admin/roles.html", request, current_user, extra=extra)


@app.get("/admin/cron-calendar", include_in_schema=False)
async def admin_cron_calendar_redirect():
    """The calendar is a view of the scheduled tasks page; keep old links working."""
    return RedirectResponse(
        url="/admin/scheduled-tasks/calendar", status_code=status.HTTP_301_MOVED_PERMANENTLY
    )


@app.get("/admin/scheduled-tasks/calendar", response_class=HTMLResponse)
async def admin_scheduled_tasks_calendar(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    extra = {"title": "Scheduled tasks calendar"}
    return await _render_template("admin/cron_calendar.html", request, current_user, extra=extra)


@app.get("/admin/automation", response_class=HTMLResponse)
async def admin_automation(request: Request, show_inactive: bool = Query(default=False)):
    return RedirectResponse(url="/admin/scheduled-tasks", status_code=status.HTTP_301_MOVED_PERMANENTLY)


@app.get("/admin/scheduled-tasks", response_class=HTMLResponse)
async def admin_scheduled_tasks(
    request: Request,
    show_inactive: bool = Query(default=False),
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    tasks = await scheduled_tasks_repo.list_tasks(include_inactive=show_inactive)
    all_tasks = (
        tasks if show_inactive else await scheduled_tasks_repo.list_tasks(include_inactive=True)
    )
    companies = await company_repo.list_companies()

    company_lookup: dict[int, str] = {}
    for company in companies:
        try:
            company_id = int(company.get("id")) if company.get("id") is not None else None
        except (TypeError, ValueError):
            company_id = None
        if company_id is None:
            continue
        company_lookup[company_id] = str(company.get("name") or f"Company #{company_id}")

    prepared_tasks: list[dict[str, Any]] = []
    missing_company_ids: set[int] = set()
    for task in tasks:
        serialised_task = _serialise_mapping(task)
        serialised_task["last_run_iso"] = _to_iso(task.get("last_run_at"))
        next_run = cron_calendar_service.calculate_next_run(
            task, timezone_name=settings.default_timezone
        )
        serialised_task["next_run_iso"] = _to_iso(next_run)
        command = str(task.get("command") or "")
        serialised_task["command_label"] = _scheduled_task_command_label(command) if command else "Task"
        serialised_task["command_group"] = _scheduled_task_command_group(command)
        raw_company_id = task.get("company_id")
        company_key: int | None = None
        if raw_company_id is not None:
            try:
                company_key = int(raw_company_id)
            except (TypeError, ValueError):
                company_key = None
        if company_key is None:
            serialised_task["company_name"] = "All companies"
            serialised_task["company_edit_url"] = None
        else:
            company_name = company_lookup.get(company_key)
            if not company_name:
                company_name = f"Company #{company_key}"
                missing_company_ids.add(company_key)
            serialised_task["company_name"] = company_name
            serialised_task["company_edit_url"] = f"/admin/companies/{company_key}/edit"
        prepared_tasks.append(serialised_task)

    try:
        all_modules = await modules_service.list_modules()
        disabled_module_slugs = {m["slug"] for m in all_modules if not m.get("enabled")}
    except Exception:  # pragma: no cover - defensive fallback
        disabled_module_slugs = set()
    disabled_commands_global: set[str] = set()
    for mod_slug, cmds in COMMANDS_BY_MODULE.items():
        if mod_slug in disabled_module_slugs:
            disabled_commands_global.update(cmds)

    available_commands = (
        "update_mac_vendors", "update_chocolatey_catalog", "sync_staff", "sync_m365_data", "sync_m365_licenses",
        "sync_m365_contacts", "sync_m365_mailboxes", "refresh_m365_consent_status",
        "sync_huntress", "lookup_asset_warranties", "lookup_cpu_release_dates", "sync_to_xero", "sync_to_xero_auto_send",
        "generate_invoice", "process_subscription_renewals",
        "unbill_time_entries", "send_price_change_notifications", "create_scheduled_ticket",
        "sync_recordings", "sync_unifi_talk_recordings", "sync_unifi_talk_contacts", "queue_transcriptions",
        "process_transcription", "update_tray_icon_installer", "rag_index_start",
        "rag_index_stop", "rag_matching_pause", "rag_matching_resume",
        "rag_cleanup_stale_matches",
        "refresh_website_checks", "refresh_dns_records",
    )
    command_options = [
        {
            "value": command,
            "label": _scheduled_task_command_label(command),
            "group": _scheduled_task_command_group(command),
        }
        for command in available_commands
    ]
    command_options = [o for o in command_options if o["value"] not in disabled_commands_global]
    existing_commands = {task.get("command") for task in tasks if task.get("command")}
    for command in sorted(existing_commands):
        if command and command not in {option["value"] for option in command_options} and command not in disabled_commands_global:
            command_options.append(
                {
                    "value": str(command),
                    "label": _scheduled_task_command_label(str(command)),
                    "group": _scheduled_task_command_group(str(command)),
                }
            )
    command_options.sort(key=lambda option: option["label"].casefold())

    company_options = [{"value": "", "label": "All companies"}]
    for cid, cname in sorted(company_lookup.items(), key=lambda item: item[1].lower()):
        company_options.append({"value": str(cid), "label": cname})
    for cid in sorted(missing_company_ids):
        company_options.append({"value": str(cid), "label": f"Company #{cid}"})

    bulk_company_options = [
        {"value": option["value"], "label": option["label"]}
        for option in company_options
        if option.get("value")
    ]

    extra = {
        "title": "Scheduled Tasks",
        "tasks": prepared_tasks,
        "show_inactive": show_inactive,
        "upgrade_status": system_state_service.get_upgrade_status(),
        "command_options": command_options,
        "company_options": company_options,
        "bulk_company_options": bulk_company_options,
        "schedule_timezone": settings.default_timezone or "UTC",
        "command_default_crons": scheduled_task_slots.command_default_crons(all_tasks),
    }
    return await _render_template("admin/scheduled_tasks.html", request, current_user, extra=extra)


@app.get("/admin/system-updates", response_class=HTMLResponse)
async def admin_system_updates(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    system_updates_service.expire_unclaimed_requests()
    await system_updates_service.fail_superseded_updates()
    updates = system_update_history.list_updates()
    refresh = request.query_params.get("refresh") == "1"
    update_check = await system_updates_service.check_for_update(refresh=refresh)
    pending_changes = await system_updates_service.list_changes(update_check, refresh=refresh)
    if not update_check.get("error"):  # GitHub is reachable: record past updates' changes
        await system_updates_service.backfill_changes(updates)
    status_counts = {
        "succeeded": sum(1 for update in updates if update.get("status") == "succeeded"),
        "failed": sum(1 for update in updates if update.get("status") == "failed"),
        "active": sum(1 for update in updates if update.get("status") in {"pending", "running"}),
    }
    # With nothing pending, the card shows what the last upgrade brought instead.
    last_update = system_updates_service.latest_succeeded_update(
        updates, str(update_check.get("deployment") or ""),
    )
    last_update_changes = None
    if last_update and not update_check.get("error") and not update_check.get("available"):
        last_update_changes = await system_updates_service.changes_for_update(last_update, updates)
    return await _render_template(
        "admin/system_updates.html", request, current_user,
        extra={
            "title": "System updates", "updates": updates,
            "update_check": update_check, "pending_changes": pending_changes,
            "status_counts": status_counts,
            "active_update": system_update_history.find_active(),
            "last_update": last_update, "last_update_changes": last_update_changes,
        },
    )


@app.post("/admin/system-updates/request", response_class=HTMLResponse)
async def admin_request_system_update(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    result = await system_updates_service.request_update()
    record = result["record"]
    if result["created"] and record:
        await audit_service.record(
            action="system.update.request", request=request,
            user_id=int(current_user["id"]), entity_type="system_update",
            metadata={"update_id": record["id"], "target": record.get("target_revision"),
                      "deployment": system_updates_service.deployment_type()},
        )
    if record:
        return flash_redirect(
            f"/admin/system-updates/{record['id']}", result["message"],
            "success" if result["created"] else "info",
        )
    return flash_redirect("/admin/system-updates", result["message"], "info")


@app.post("/admin/system-updates/{update_id}/cancel", response_class=HTMLResponse)
async def admin_cancel_system_update(request: Request, update_id: str):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    try:
        system_updates_service.cancel_request(update_id)
    except (KeyError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "System update not found."
        return flash_redirect(f"/admin/system-updates/{update_id}", message, "error")
    await audit_service.record(
        action="system.update.cancel", request=request,
        user_id=int(current_user["id"]), entity_type="system_update",
        metadata={"update_id": update_id},
    )
    return flash_redirect(f"/admin/system-updates/{update_id}", "Update request cancelled.", "success")


@app.get("/admin/system-updates/{update_id}", response_class=HTMLResponse)
async def admin_system_update_detail(request: Request, update_id: str):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    try:
        update = system_update_history.get(update_id)
    except (KeyError, ValueError):
        raise HTTPException(status_code=404, detail="System update not found")
    update_changes = await system_updates_service.changes_for_update(update)
    return await _render_template(
        "admin/system_update_detail.html", request, current_user,
        extra={
            "title": "System update result", "update": update, "update_changes": update_changes,
            "host_setup_hint": system_updates_service.host_setup_hint(),
            "target_url": system_updates_service.revision_url(str(update.get("target_revision") or "")),
        },
    )



@app.post("/admin/scheduled-tasks/bulk-create", response_class=HTMLResponse)
async def admin_bulk_create_scheduled_tasks(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    command = str(form.get("command") or "").strip()
    cron = str(form.get("cron") or "").strip()
    raw_company_ids = form.getlist("companyIds")
    description = str(form.get("description") or "").strip() or None

    if command == "create_scheduled_ticket":
        json_payload = str(form.get("jsonPayload") or "").strip()
        if not json_payload:
            return flash_redirect("/admin/scheduled-tasks", "JSON payload is required for scheduled ticket tasks.", "error")
        try:
            json.loads(json_payload)
        except json.JSONDecodeError:
            return flash_redirect("/admin/scheduled-tasks", "JSON payload is not valid JSON.", "error")
        description = json_payload

    if not command:
        return flash_redirect("/admin/scheduled-tasks", "Select a task option to bulk create.", "error")

    cron_fields = cron.split()
    start_minute: int | None = None
    start_hour: int | None = None
    if cron:
        try:
            validate_cron_expression(cron)
        except ValueError as exc:
            return flash_redirect(
                "/admin/scheduled-tasks", f"Invalid cron expression: {exc}.", "error"
            )
        try:
            start_minute = int(cron_fields[0])
            start_hour = int(cron_fields[1])
        except (TypeError, ValueError):
            return flash_redirect("/admin/scheduled-tasks", "Bulk create requires numeric minute and hour cron fields.", "error")
        if start_minute < 0 or start_minute > 59 or start_hour < 0 or start_hour > 23:
            return flash_redirect("/admin/scheduled-tasks", "Cron start time must be between 00:00 and 23:59 UTC.", "error")

    company_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_company_ids:
        try:
            company_id = int(str(raw).strip())
        except (TypeError, ValueError):
            continue
        if company_id <= 0 or company_id in seen:
            continue
        seen.add(company_id)
        company_ids.append(company_id)

    if not company_ids:
        return flash_redirect("/admin/scheduled-tasks", "Select at least one active company.", "error")

    companies = await company_repo.list_companies()
    active_company_lookup: dict[int, str] = {}
    for company in companies:
        try:
            cid = int(company.get("id")) if company.get("id") is not None else None
        except (TypeError, ValueError):
            cid = None
        if cid is not None:
            active_company_lookup[cid] = str(company.get("name") or f"Company #{cid}")

    invalid_company_ids = [cid for cid in company_ids if cid not in active_company_lookup]
    if invalid_company_ids:
        return flash_redirect("/admin/scheduled-tasks", "One or more selected companies are no longer active.", "error")

    try:
        max_retries = int(str(form.get("maxRetries") or "12").strip())
        retry_backoff_seconds = int(str(form.get("retryBackoffSeconds") or "300").strip())
    except (TypeError, ValueError):
        return flash_redirect("/admin/scheduled-tasks", "Retry settings must be numeric.", "error")
    if max_retries < 0:
        return flash_redirect("/admin/scheduled-tasks", "Max retries must be zero or a positive number.", "error")
    if retry_backoff_seconds < 30:
        return flash_redirect("/admin/scheduled-tasks", "Retry backoff must be at least 30 seconds.", "error")

    command_label = TASK_COMMAND_LABELS.get(command, command)
    active = form.get("active") is not None
    exclude_from_calendar = form.get("excludeFromCalendar") is not None
    created_count = 0
    month_end_crons: list[str] | None = None
    if command in scheduled_task_slots.SEQUENTIAL_COMMANDS:
        month_end_crons = scheduled_task_slots.allocate_month_end_crons(
            command,
            await scheduled_tasks_repo.list_tasks(include_inactive=True),
            len(company_ids),
            start_cron=cron or None,
        )
    for offset, company_id in enumerate(company_ids):
        if month_end_crons is not None:
            task_cron = month_end_crons[offset]
        elif start_hour is None or start_minute is None:
            task_cron = _random_daily_cron()
        else:
            fields = list(cron_fields)
            total_minutes = start_hour * 60 + start_minute + offset
            fields[0] = str(total_minutes % 60)
            fields[1] = str((total_minutes // 60) % 24)
            task_cron = " ".join(fields)
        company_name = active_company_lookup[company_id]
        await scheduled_tasks_repo.create_task(
            name=f"{company_name} — {command_label}",
            command=command,
            cron=task_cron,
            company_id=company_id,
            description=description,
            active=active,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            exclude_from_calendar=exclude_from_calendar,
        )
        created_count += 1

    if created_count:
        await scheduler_service.refresh()

    log_info(
        "Scheduled tasks bulk created",
        created_count=created_count,
        command=command,
        start_cron=cron,
        created_by=current_user.get("id") if current_user else None,
        company_ids=company_ids,
    )

    noun = "task" if created_count == 1 else "tasks"
    show_inactive_param = "1" if form.get("show_inactive") else ""
    base_url = "/admin/scheduled-tasks"
    redirect_url = f"{base_url}?show_inactive={show_inactive_param}" if show_inactive_param else base_url
    response = RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)
    if start_hour is None or start_minute is None:
        success_message = f"Created {created_count} scheduled {noun} at random daily times."
    else:
        success_message = f"Created {created_count} scheduled {noun} from {start_hour:02d}:{start_minute:02d} UTC."
    set_flash(response, success_message, "success")
    return response


@app.post("/admin/scheduled-tasks/bulk-delete", response_class=HTMLResponse)
async def admin_bulk_delete_scheduled_tasks(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    raw_ids = form.getlist("taskIds")
    task_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_ids:
        try:
            identifier = int(raw)
        except (TypeError, ValueError):
            continue
        if identifier <= 0 or identifier in seen:
            continue
        seen.add(identifier)
        task_ids.append(identifier)

    if not task_ids:
        return flash_redirect("/admin/scheduled-tasks", "Select at least one task to delete.", "error")

    try:
        deleted_count = await scheduled_tasks_repo.delete_tasks(task_ids)
        await scheduler_service.refresh()
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to bulk delete scheduled tasks",
            task_ids=task_ids,
            error=str(exc),
        )
        return flash_redirect("/admin/scheduled-tasks", "Unable to delete the selected tasks. Please try again.", "error")

    log_info(
        "Scheduled tasks bulk deleted",
        deleted_count=deleted_count,
        deleted_by=current_user.get("id") if current_user else None,
        task_ids=task_ids,
    )

    message_suffix = "task" if deleted_count == 1 else "tasks"
    redirect_message = f"Deleted {deleted_count} {message_suffix}."
    if deleted_count < len(task_ids):
        redirect_message = f"Deleted {deleted_count} {message_suffix}. Some selected tasks were not found."

    show_inactive_raw = form.get("show_inactive")
    show_inactive_param = "1" if show_inactive_raw else ""
    base_url = "/admin/scheduled-tasks"
    redirect_url = f"{base_url}?show_inactive={show_inactive_param}" if show_inactive_param else base_url
    response = RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)
    set_flash(response, redirect_message, "success")
    return response


@app.post("/admin/scheduled-tasks/bulk-rename", response_class=HTMLResponse)
async def admin_bulk_rename_scheduled_tasks(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    raw_ids = form.getlist("taskIds")
    task_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_ids:
        try:
            identifier = int(raw)
        except (TypeError, ValueError):
            continue
        if identifier <= 0 or identifier in seen:
            continue
        seen.add(identifier)
        task_ids.append(identifier)

    if not task_ids:
        return flash_redirect("/admin/scheduled-tasks", "Select at least one task to rename.", "error")

    companies = await company_repo.list_companies()
    company_lookup: dict[int, str] = {}
    for company in companies:
        try:
            cid = int(company.get("id")) if company.get("id") is not None else None
        except (TypeError, ValueError):
            cid = None
        if cid is None:
            continue
        company_lookup[cid] = str(company.get("name") or f"Company #{cid}")

    renamed_count = 0
    for task_id in task_ids:
        task = await scheduled_tasks_repo.get_task(task_id)
        if not task:
            continue
        raw_company_id = task.get("company_id")
        company_key: int | None = None
        if raw_company_id is not None:
            try:
                company_key = int(raw_company_id)
            except (TypeError, ValueError):
                company_key = None
        if company_key is None:
            company_label = "All companies"
        else:
            company_label = company_lookup.get(company_key, f"Company #{company_key}")

        command = str(task.get("command") or "")
        command_label = TASK_COMMAND_LABELS.get(command, command)

        new_name = f"{company_label} \u2014 {command_label}"
        await scheduled_tasks_repo.rename_task(task_id, new_name)
        renamed_count += 1

    log_info(
        "Scheduled tasks bulk renamed",
        renamed_count=renamed_count,
        renamed_by=current_user.get("id") if current_user else None,
        task_ids=task_ids,
    )

    message_suffix = "task" if renamed_count == 1 else "tasks"
    redirect_message = f"Renamed {renamed_count} {message_suffix}."

    show_inactive_raw = form.get("show_inactive")
    show_inactive_param = "1" if show_inactive_raw else ""
    base_url = "/admin/scheduled-tasks"
    redirect_url = f"{base_url}?show_inactive={show_inactive_param}" if show_inactive_param else base_url
    response = RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)
    set_flash(response, redirect_message, "success")
    return response


@app.post("/admin/scheduled-tasks/bulk-redistribute", response_class=HTMLResponse)
async def admin_bulk_redistribute_scheduled_tasks(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    form = await request.form()
    raw_ids = form.getlist("taskIds")
    task_ids: list[int] = []
    seen: set[int] = set()
    for raw in raw_ids:
        try:
            identifier = int(raw)
        except (TypeError, ValueError):
            continue
        if identifier <= 0 or identifier in seen:
            continue
        seen.add(identifier)
        task_ids.append(identifier)

    if not task_ids:
        return flash_redirect("/admin/scheduled-tasks", "Select at least one task to redistribute.", "error")

    try:
        hour = int(str(form.get("redistributeHour") or "").strip())
    except (TypeError, ValueError):
        return flash_redirect("/admin/scheduled-tasks", "Enter an hour between 0 and 23.", "error")

    if hour < 0 or hour > 23:
        return flash_redirect("/admin/scheduled-tasks", "Enter an hour between 0 and 23.", "error")

    try:
        minute_offset = int(str(form.get("redistributeOffset") or "0").strip())
    except (TypeError, ValueError):
        return flash_redirect("/admin/scheduled-tasks", "Enter a starting minute offset between 0 and 59.", "error")

    if minute_offset < 0 or minute_offset > 59:
        return flash_redirect("/admin/scheduled-tasks", "Enter a starting minute offset between 0 and 59.", "error")

    redistributed_count = 0
    for offset, task_id in enumerate(task_ids):
        task = await scheduled_tasks_repo.get_task(task_id)
        if not task:
            continue
        fields = str(task.get("cron") or "").split()
        if len(fields) < 5:
            log_warning(
                "Skipped scheduled task cron redistribution due to invalid cron",
                task_id=task_id,
                cron=task.get("cron"),
            )
            continue
        total_minutes = minute_offset + offset
        scheduled_hour = (hour + (total_minutes // 60)) % 24
        scheduled_minute = total_minutes % 60
        fields[0] = str(scheduled_minute)
        fields[1] = str(scheduled_hour)
        await scheduled_tasks_repo.update_task_cron(task_id, " ".join(fields))
        redistributed_count += 1

    if redistributed_count:
        await scheduler_service.refresh()

    log_info(
        "Scheduled tasks bulk redistributed",
        redistributed_count=redistributed_count,
        redistribute_hour=hour,
        redistribute_offset=minute_offset,
        redistributed_by=current_user.get("id") if current_user else None,
        task_ids=task_ids,
    )

    message_suffix = "task" if redistributed_count == 1 else "tasks"
    redirect_message = f"Redistributed {redistributed_count} {message_suffix} to run from {hour:02d}:{minute_offset:02d} UTC."
    if redistributed_count < len(task_ids):
        redirect_message = f"{redirect_message} Some selected tasks were not found or had invalid cron expressions."

    show_inactive_raw = form.get("show_inactive")
    show_inactive_param = "1" if show_inactive_raw else ""
    base_url = "/admin/scheduled-tasks"
    redirect_url = f"{base_url}?show_inactive={show_inactive_param}" if show_inactive_param else base_url
    response = RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)
    set_flash(response, redirect_message, "success")
    return response

# ---------------------------------------------------------------------------


def _tray_workspace_redirect(
    request: Request, section: str, rename: dict[str, str] | None = None
) -> RedirectResponse:
    """Send an old tray admin page URL to its section of the tray workspace."""
    params = [((rename or {}).get(key, key), value) for key, value in request.query_params.multi_items()]
    query = urlencode(params)
    return RedirectResponse(
        url="/admin/tray" + (f"?{query}" if query else "") + f"#{section}",
        status_code=303,
    )


async def _tray_devices_context(
    current_user: dict, search: str | None = None, status: str | None = None
) -> dict[str, Any]:
    from app.repositories import tray as tray_repo
    from app.services import tray_installer as tray_installer_service
    from app.services import tray_update_rollout as tray_update_rollout_service

    devices = await tray_repo.list_devices_with_company(status=(status or None))
    if search:
        needle = search.strip().lower()
        devices = [
            d for d in devices
            if needle in str(d.get("hostname") or "").lower()
            or needle in str(d.get("device_uid") or "").lower()
            or needle in str(d.get("console_user") or "").lower()
            or needle in str(d.get("company_name") or "").lower()
        ]
    tray_release = tray_installer_service.get_cached_latest_release_info()
    latest_tray_version = tray_release.get("version") if isinstance(tray_release, dict) else None
    outdated_device_count = sum(
        1
        for device in devices
        if device.get("status") != "revoked"
        and _is_tray_agent_outdated(device.get("agent_version"), latest_tray_version)
    )
    return {
        "devices": devices,
        "filters": {"search": search or "", "status": status or ""},
        "matrix_enabled": settings.matrix_enabled,
        "tray_release": tray_release,
        "outdated_device_count": outdated_device_count,
        "update_rollout": tray_update_rollout_service.rollout_status(),
    }


@app.get("/admin/tray", response_class=HTMLResponse)
async def admin_tray_workspace_page(
    request: Request,
    search: str | None = None,
    status: str | None = None,
    new_token: str | None = None,
    show_revoked_tokens: bool = False,
    show_revoked_links: bool = False,
):
    """Tray settings workspace: every tray admin area as a section of one page."""
    current_user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    is_super_admin = bool(current_user.get("is_super_admin"))
    if not (is_super_admin or current_user.get("is_helpdesk_technician")):
        return RedirectResponse(url="/", status_code=303)

    tray: dict[str, Any] = {"devices": await _tray_devices_context(current_user, search, status)}
    if is_super_admin:
        (
            tray["tokens"],
            tray["links"],
            tray["configurations"],
            tray["questions"],
            tray["versions"],
            tray["diagnostics"],
            tray["branding"],
        ) = await asyncio.gather(
            _tray_install_tokens_context(request, new_token=new_token, show_revoked=show_revoked_tokens),
            _tray_deployment_links_context(request, show_revoked=show_revoked_links),
            _tray_configurations_context(),
            _tray_ticket_questions_context(request),
            _tray_versions_context(request),
            _tray_diagnostics_context(),
            _tray_branding_context(),
        )
    extra = {"title": "Tray settings", "tray": tray}
    return await _render_template("admin/tray/index.html", request, current_user, extra=extra)


@app.get("/admin/tray/devices", response_class=HTMLResponse)
async def admin_tray_devices_page(request: Request):
    return _tray_workspace_redirect(request, "devices")


@app.post("/admin/tray/devices/{device_id}/update", response_class=HTMLResponse)
async def admin_tray_update_device(device_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo
    from app.services import tray as tray_service

    device = await tray_repo.get_device_by_id(device_id)
    if not device:
        return flash_redirect("/admin/tray#devices", "Tray device not found.", "error")
    if device.get("status") == "revoked":
        return flash_redirect(
            "/admin/tray#devices",
            "Revoked tray devices cannot receive update commands.",
            "error",
        )

    command_id, delivered = await tray_service.dispatch_update_command(
        device,
        initiated_by_user_id=current_user.get("id") if current_user else None,
    )
    if command_id is None:
        return flash_redirect(
            "/admin/tray#devices",
            "An update is already queued for this tray device; it is sent when the device reconnects.",
            "info",
        )
    if delivered:
        message = "Update sent to the tray device. It installs the latest release if it is out of date."
    else:
        message = "The tray device is offline. The update is queued and sent when it reconnects."
    return flash_redirect("/admin/tray#devices", message, "success")


@app.post("/admin/tray/devices/bulk-update-outdated", response_class=HTMLResponse)
async def admin_tray_bulk_update_outdated_devices(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo
    from app.services import tray as tray_service
    from app.services import tray_installer as tray_installer_service
    from app.services import tray_update_rollout as tray_update_rollout_service

    tray_release = tray_installer_service.get_cached_latest_release_info()
    latest_tray_version = tray_release.get("version") if isinstance(tray_release, dict) else None
    if not latest_tray_version:
        return flash_redirect(
            "/admin/tray#devices",
            "The latest tray app release is not loaded, so outdated devices cannot be determined.",
            "error",
        )

    devices = await tray_repo.list_devices()
    outdated_devices = [
        device
        for device in devices
        if device.get("status") != "revoked"
        and _is_tray_agent_outdated(device.get("agent_version"), latest_tray_version)
    ]
    if not outdated_devices:
        return flash_redirect(
            "/admin/tray#devices",
            "No tray devices are outdated.",
            "info",
        )

    started = tray_update_rollout_service.start_rollout(
        outdated_devices,
        target_version=latest_tray_version,
        initiated_by_user_id=current_user.get("id") if current_user else None,
        is_outdated=_is_tray_agent_outdated,
    )
    if not started:
        return flash_redirect(
            "/admin/tray#devices",
            "An update rollout is already running. Devices are being updated one at a time.",
            "info",
        )
    count = len(outdated_devices)
    return flash_redirect(
        "/admin/tray#devices",
        f"Updating {count} outdated tray device(s) one at a time. Each device finishes "
        "before the next one starts; offline devices update when they reconnect.",
        "success",
    )


@app.post("/admin/tray/devices/{device_id}/revoke", response_class=HTMLResponse)
async def admin_tray_revoke_device(device_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import tray as tray_service

    await tray_service.revoke_device(device_id)
    return RedirectResponse(url="/admin/tray#devices", status_code=303)


@app.post("/admin/tray/devices/{device_id}/reset-key", response_class=HTMLResponse)
async def admin_tray_reset_device_key(device_id: int, request: Request):
    """Forget a device's registered key, so it can register a new one. Use it
    when a reinstall replaced the key but kept the device's token."""
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo
    from app.services import tray as tray_service

    device = await tray_repo.get_device_by_id(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Tray device not found")
    await tray_repo.set_device_public_key(device_id, None)
    # Close the live connection so it reconnects and registers its key.
    await tray_service.close_device_connection(str(device.get("device_uid") or ""))
    await audit_service.log_action(
        action="tray_device_key_reset",
        entity_type="tray_device",
        entity_id=device_id,
        user_id=int(current_user["id"]),
        request=request,
    )
    return flash_redirect(
        "/admin/tray#devices",
        "Device key reset. The device registers its current key the next time it connects.",
        "success",
    )


@app.post("/admin/tray/devices/{device_id}/reactivate", response_class=HTMLResponse)
async def admin_tray_reactivate_device(device_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    device = await tray_repo.get_device_by_id(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Tray device not found")
    if device.get("status") != "revoked":
        raise HTTPException(
            status_code=400,
            detail="Cannot reactivate device: device is not in revoked state",
        )
    await tray_repo.reactivate_device(device_id)
    return RedirectResponse(url="/admin/tray#devices", status_code=303)


@app.post("/admin/tray/devices/{device_id}/delete", response_class=HTMLResponse)
async def admin_tray_delete_device(device_id: int, request: Request):
    _current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    device = await tray_repo.get_device_by_id(device_id)
    if not device:
        return flash_redirect("/admin/tray#devices", "Tray device not found.", "error")
    if device.get("status") != "revoked":
        return flash_redirect(
            "/admin/tray#devices",
            "Only revoked tray devices can be deleted.",
            "error",
        )
    await tray_repo.delete_device(device_id)
    return flash_redirect(
        "/admin/tray#devices",
        "Deleted revoked tray device.",
        "success",
    )


@app.post("/admin/tray/devices/bulk-delete-revoked", response_class=HTMLResponse)
async def admin_tray_bulk_delete_revoked_devices(request: Request):
    _current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    deleted_count = await tray_repo.delete_revoked_devices()
    if deleted_count <= 0:
        return flash_redirect("/admin/tray#devices", "No revoked tray devices to delete.", "info")
    suffix = "device" if deleted_count == 1 else "devices"
    return flash_redirect(
        "/admin/tray#devices",
        f"Deleted {deleted_count} revoked tray {suffix}.",
        "success",
    )


async def _tray_install_tokens_context(
    request: Request, *, new_token: str | None = None, show_revoked: bool = False
) -> dict[str, Any]:
    from app.repositories import tray as tray_repo
    from app.repositories import companies as companies_repo
    from app.services import tray as tray_service

    tokens = await tray_repo.list_install_tokens()
    for token in tokens:
        token["expires_at_iso"] = _to_iso(token.get("expires_at"))
    hidden_revoked_count = 0
    if not show_revoked:
        hidden_revoked_count = sum(1 for token in tokens if token.get("revoked_at"))
        tokens = [token for token in tokens if not token.get("revoked_at")]
    companies = await companies_repo.list_companies(include_archived=False)
    portal_url = (
        str(settings.portal_url).rstrip("/")
        if settings.portal_url
        else str(request.base_url.replace(scheme="https")).rstrip("/")
    )
    return {
        "tokens": tokens,
        "show_revoked": show_revoked,
        "hidden_revoked_count": hidden_revoked_count,
        "companies": companies,
        "new_token": new_token,
        "now_iso": datetime.now(timezone.utc).isoformat(),
        "portal_url": portal_url,
        "trmm_token_field_name": tray_service.trmm_client_token_field_name(),
        "trmm_enabled": await asset_presence.module_enabled("tacticalrmm"),
    }


@app.get("/admin/tray/install-tokens", response_class=HTMLResponse)
async def admin_tray_install_tokens_page(request: Request):
    return _tray_workspace_redirect(request, "install-tokens", {"show_revoked": "show_revoked_tokens"})


@app.post("/admin/tray/install-tokens", response_class=HTMLResponse)
async def admin_tray_create_install_token(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    label = (str(form.get("label", "")).strip() or "Untitled token")[:150]
    company_raw = str(form.get("company_id", "")).strip()
    company_id = int(company_raw) if company_raw.isdigit() else None

    from app.repositories import tray as tray_repo
    from app.services import tray as tray_service

    raw_token = tray_service.generate_install_token()
    await tray_repo.create_install_token(
        label=label,
        company_id=company_id,
        token_hash=tray_service.hash_token(raw_token),
        token_prefix=tray_service.token_prefix(raw_token),
        created_by_user_id=int(current_user["id"]),
    )
    # Redirect with the raw token in the query string so the admin sees it once.
    # The token cannot be reconstructed later — only the prefix is displayed.
    return RedirectResponse(
        url=f"/admin/tray?new_token={raw_token}#install-tokens", status_code=303
    )


async def _tray_deployment_links_context(
    request: Request, *, show_revoked: bool = False
) -> dict[str, Any]:
    from app.repositories import tray as tray_repo
    from app.repositories import companies as companies_repo
    from app.services import tray_deployment as tray_deployment_service
    from app.services import tray_deployment_builds

    portal_url = tray_deployment_service.resolve_portal_url(request)
    rows = await tray_repo.list_deployment_links()
    links = [await tray_deployment_service.serialise_link(row, portal_url) for row in rows]
    # One active URL per company: hide companies that already have one.
    linked_company_ids = {link["company_id"] for link in links if link["status"] == "active"}
    hidden_revoked_count = 0
    if not show_revoked:
        hidden_revoked_count = sum(1 for link in links if link["status"] != "active")
        links = [link for link in links if link["status"] == "active"]
    builds = await tray_deployment_builds.latest_build_by_link()
    for link in links:
        link["build"] = builds.get(link["id"])
    companies = [
        company
        for company in await companies_repo.list_companies(include_archived=False)
        if int(company["id"]) not in linked_company_ids
    ]
    return {
        "links": links,
        "companies": companies,
        "show_revoked": show_revoked,
        "hidden_revoked_count": hidden_revoked_count,
        "release_tag": tray_deployment_builds.current_release_tag(),
        "macos_available": tray_deployment_service.installer_path("macos") is not None,
        "linux_available": tray_deployment_service.installer_path("linux") is not None,
        "expiry_choices": tray_deployment_service.EXPIRY_CHOICES,
        "default_expiry": tray_deployment_service.DEFAULT_EXPIRY_DAYS,
    }


@app.get("/admin/tray/deployment-links", response_class=HTMLResponse)
async def admin_tray_deployment_links_page(request: Request):
    return _tray_workspace_redirect(request, "deployment-urls", {"show_revoked": "show_revoked_links"})


@app.post("/admin/tray/deployment-links", response_class=HTMLResponse)
async def admin_tray_create_deployment_link(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    company_raw = str(form.get("company_id", "")).strip()
    if not company_raw.isdigit():
        return flash_redirect(
            "/admin/tray#deployment-urls", "Choose a company for the deployment URL.", "error"
        )
    label = str(form.get("label", "")).strip()[:150] or None
    expiry_raw = str(form.get("expires_in_days", "")).strip()

    from app.services import tray_deployment as tray_deployment_service

    try:
        record, _slug = await tray_deployment_service.create_deployment_link(
            company_id=int(company_raw),
            label=label,
            created_by_user_id=int(current_user["id"]),
            expires_in_days=(
                int(expiry_raw)
                if expiry_raw.isdigit()
                else tray_deployment_service.DEFAULT_EXPIRY_DAYS
            ),
            provisioning=tray_deployment_service.provisioning_from_form(form),
        )
    except ValueError as exc:
        return flash_redirect("/admin/tray#deployment-urls", str(exc), "error")
    await audit_service.log_action(
        action="tray.deployment_link.create",
        user_id=int(current_user["id"]),
        entity_type="tray_deployment_link",
        entity_id=int(record["id"]),
        new_value={
            "company_id": int(company_raw),
            "label": record.get("label"),
            "expires_at": str(record.get("expires_at") or "never"),
        },
        request=request,
    )
    return flash_redirect(
        "/admin/tray#deployment-urls",
        f"Deployment URL created for {record.get('label')}.",
        "success",
    )


_TRAY_BULK_REBUILD_LABELS = {
    "failed": "failed",
    "outdated": "outdated",
    "all": "active",
}


@app.post("/admin/tray/deployment-links/bulk-rebuild/{scope}", response_class=HTMLResponse)
async def admin_tray_bulk_rebuild_deployment_links(scope: str, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    from app.services import tray_deployment_builds

    if scope not in tray_deployment_builds.REBUILD_SCOPES:
        return flash_redirect("/admin/tray#deployment-urls", "Unknown rebuild option.", "error")
    if scope == "outdated" and tray_deployment_builds.current_release_tag() is None:
        return flash_redirect(
            "/admin/tray#deployment-urls",
            "No tray release is cached on this server, so no installers can be outdated.",
            "error",
        )
    queued = await tray_deployment_builds.queue_rebuilds(scope)
    kind = _TRAY_BULK_REBUILD_LABELS[scope]
    if not queued:
        return flash_redirect(
            "/admin/tray#deployment-urls",
            f"No {kind} deployment URLs need a rebuild. URLs already queued or building are skipped.",
            "info",
        )
    await audit_service.log_action(
        action="tray.deployment_link.bulk_rebuild",
        user_id=int(current_user["id"]),
        entity_type="tray_deployment_link",
        new_value={"scope": scope, "queued": queued},
        request=request,
    )
    plural = "s" if queued != 1 else ""
    return flash_redirect(
        "/admin/tray#deployment-urls",
        f"Queued Windows installer builds for {queued} {kind} deployment URL{plural}. "
        "The build server picks them up on its next check.",
        "success",
    )


@app.post("/admin/tray/deployment-links/{link_id}/rebuild", response_class=HTMLResponse)
async def admin_tray_rebuild_deployment_link(link_id: int, request: Request):
    _current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    from app.repositories import tray as tray_repo
    from app.services import tray_deployment_builds

    link = await tray_repo.get_deployment_link(link_id)
    if not link or link.get("revoked_at"):
        return flash_redirect("/admin/tray#deployment-urls", "Deployment URL not found.", "error")
    await tray_deployment_builds.queue_build(link_id)
    return flash_redirect(
        "/admin/tray#deployment-urls",
        "Windows installer build queued. The build server picks it up on its next check.",
        "success",
    )


@app.post("/admin/tray/deployment-links/{link_id}/revoke", response_class=HTMLResponse)
async def admin_tray_revoke_deployment_link(link_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    from app.services import tray_deployment as tray_deployment_service
    from app.services import tray_deployment_builds

    if not await tray_deployment_service.revoke_deployment_link(link_id):
        return flash_redirect("/admin/tray#deployment-urls", "Deployment URL not found.", "error")
    await tray_deployment_builds.purge_link_artifacts(link_id)
    await audit_service.log_action(
        action="tray.deployment_link.revoke",
        user_id=int(current_user["id"]),
        entity_type="tray_deployment_link",
        entity_id=int(link_id),
        request=request,
    )
    return flash_redirect(
        "/admin/tray#deployment-urls",
        "Deployment URL revoked. Devices already installed keep working.",
        "success",
    )


@app.post("/admin/tray/install-tokens/{token_id}/revoke", response_class=HTMLResponse)
async def admin_tray_revoke_install_token(token_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    await tray_repo.revoke_install_token(token_id)
    return RedirectResponse(url="/admin/tray#install-tokens", status_code=303)


@app.post("/admin/tray/install-tokens/bulk-purge-revoked", response_class=HTMLResponse)
async def admin_tray_bulk_purge_revoked_install_tokens(request: Request):
    _current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    deleted_count = await tray_repo.delete_revoked_install_tokens()
    if deleted_count <= 0:
        return flash_redirect(
            "/admin/tray#install-tokens", "No revoked install tokens to purge.", "info"
        )
    suffix = "token" if deleted_count == 1 else "tokens"
    return flash_redirect(
        "/admin/tray#install-tokens",
        f"Purged {deleted_count} revoked install {suffix}.",
        "success",
    )


@app.post("/admin/tray/install-tokens/sync-tactical-rmm", response_class=HTMLResponse)
async def admin_tray_sync_install_tokens_to_tactical_rmm(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    from app.services import modules as modules_service
    from app.services import tray as tray_service

    try:
        await modules_service.ensure_tacticalrmm_ready()
    except ValueError as exc:
        log_error("Unable to sync tray tokens to Tactical RMM", error=str(exc))
        return flash_redirect("/admin/tray#install-tokens", str(exc), "error")

    task_id = uuid4().hex

    async def _on_success(summary: Mapping[str, Any]) -> None:
        log_info(
            "Tactical RMM tray token sync completed",
            task_id=task_id,
            processed=summary.get("processed"),
            updated=summary.get("updated"),
            skipped=len(summary.get("skipped") or []),
            errors=len(summary.get("errors") or []),
        )

    async def _on_error(exc: Exception) -> None:
        log_error("Tactical RMM tray token sync failed", task_id=task_id, error=str(exc))

    user_id = int(current_user["id"]) if current_user.get("id") is not None else None
    background_tasks.queue_background_task(
        lambda: tray_service.sync_all_company_trmm_tray_tokens(
            created_by_user_id=user_id
        ),
        task_id=task_id,
        description="tacticalrmm-tray-token-sync",
        on_complete=_on_success,
        on_error=_on_error,
    )

    return flash_redirect(
        "/admin/tray#install-tokens",
        f"Tactical RMM tray token sync queued. Task ID: {task_id[:8]}",
        "success",
    )


async def _tray_configurations_context() -> dict[str, Any]:
    from app.repositories import tray as tray_repo

    configurations = await tray_repo.list_menu_configs()
    for cfg in configurations:
        ref = cfg.get("scope_ref_id")
        cfg["scope_target_label"] = f"#{ref}" if ref else None
    return {"configurations": configurations}


@app.get("/admin/tray/configurations", response_class=HTMLResponse)
async def admin_tray_configurations_page(request: Request):
    return _tray_workspace_redirect(request, "menu-configurations")


async def _get_tray_trmm_scripts_for_form() -> tuple[list[dict], str | None]:
    from app.services import tacticalrmm as tacticalrmm_service

    # With Tactical RMM off there is nothing to load (and TRMM_Script items are
    # hidden from devices); MyPortal RMM's rmm_script items replace them.
    if not await asset_presence.module_enabled("tacticalrmm"):
        return [], None
    try:
        return await tacticalrmm_service.fetch_scripts(), None
    except Exception as exc:  # pragma: no cover - external integration availability
        return [], str(exc)


async def _get_tray_rmm_scripts_for_form() -> list[dict]:
    """MyPortal RMM scripts (from Gitea) with the fields a tray menu item can set."""
    from app.repositories import rmm as rmm_repo
    from app.services import rmm_scripts

    try:
        scripts = await rmm_repo.list_scripts()
    except Exception as exc:  # pragma: no cover - RMM tables missing on old installs
        log_warning("Tray configuration form could not load RMM scripts", error=str(exc))
        return []
    return [
        {
            "id": int(script["id"]),
            "name": str(script.get("name") or f"Script #{script['id']}"),
            "folder": str(script.get("folder") or ""),
            "company_id": script.get("company_id"),
            "fields": rmm_scripts.script_fields(script),
        }
        for script in scripts
    ]


async def _get_tray_companies_for_form() -> list[dict]:
    from app.repositories import companies as company_repo

    companies = await company_repo.list_companies(include_archived=True)
    return [
        {
            "id": int(company["id"]),
            "name": str(company.get("name") or f"Company #{company['id']}"),
        }
        for company in companies
        if company.get("id") is not None
    ]


def _tray_targeting_fields() -> list[dict]:
    from app.services import rmm_targeting

    return rmm_targeting.field_catalogue()


@app.get("/admin/tray/configurations/new", response_class=HTMLResponse)
async def admin_tray_new_configuration_page(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    trmm_scripts, trmm_scripts_error = await _get_tray_trmm_scripts_for_form()
    rmm_scripts_for_form = await _get_tray_rmm_scripts_for_form()
    companies = await _get_tray_companies_for_form()
    extra = {
        "title": "New tray configuration",
        "heading": "New tray menu configuration",
        "form_action": "/admin/tray/configurations",
        "config": {
            "name": "",
            "scope": "global",
            "scope_ref_id": None,
            "enabled": True,
            "display_text": "",
            "env_allowlist_csv": "",
            "branding_icon_url": "",
            "payload_json": "[]",
        },
        "targeting_fields": _tray_targeting_fields(),
        "trmm_scripts": trmm_scripts,
        "trmm_scripts_error": trmm_scripts_error,
        "trmm_enabled": await asset_presence.module_enabled("tacticalrmm"),
        "syncro_enabled": await asset_presence.module_enabled("syncro"),
        "rmm_scripts": rmm_scripts_for_form,
        "companies": companies,
    }
    return await _render_template(
        "admin/tray/configuration_form.html", request, current_user, extra=extra
    )


@app.get("/admin/tray/configurations/{config_id}/edit", response_class=HTMLResponse)
async def admin_tray_edit_configuration_page(config_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    record = await tray_repo.get_menu_config(config_id)
    if not record:
        return RedirectResponse(url="/admin/tray#menu-configurations", status_code=303)
    trmm_scripts, trmm_scripts_error = await _get_tray_trmm_scripts_for_form()
    rmm_scripts_for_form = await _get_tray_rmm_scripts_for_form()
    companies = await _get_tray_companies_for_form()
    extra = {
        "title": "Edit tray configuration",
        "heading": f"Edit configuration: {record.get('name')}",
        "form_action": f"/admin/tray/configurations/{config_id}",
        "config": {
            "name": record.get("name"),
            "scope": record.get("scope"),
            "scope_ref_id": record.get("scope_ref_id"),
            "enabled": bool(record.get("enabled")),
            "display_text": record.get("display_text") or "",
            "env_allowlist_csv": record.get("env_allowlist") or "",
            "branding_icon_url": record.get("branding_icon_url") or "",
            "payload_json": record.get("payload_json") or "[]",
            "version": record.get("version"),
            # Menu-level rules from before device rules moved onto items.
            "legacy_target_rules": record.get("target_rules") or None,
        },
        "targeting_fields": _tray_targeting_fields(),
        "trmm_scripts": trmm_scripts,
        "trmm_scripts_error": trmm_scripts_error,
        "trmm_enabled": await asset_presence.module_enabled("tacticalrmm"),
        "syncro_enabled": await asset_presence.module_enabled("syncro"),
        "rmm_scripts": rmm_scripts_for_form,
        "companies": companies,
    }
    return await _render_template(
        "admin/tray/configuration_form.html", request, current_user, extra=extra
    )


async def _save_tray_configuration_from_form(form, current_user, *, config_id: int | None):
    import json as _json
    from app.repositories import tray as tray_repo
    from app.services import sanitization
    from app.services import tray as tray_service

    name = (str(form.get("name", "")).strip() or "Untitled")[:150]
    scope = str(form.get("scope", "global")).strip().lower()
    if scope not in {"global", "company", "tag", "device"}:
        scope = "global"
    scope_ref_raw = str(form.get("scope_ref_id", "")).strip()
    scope_ref_id = int(scope_ref_raw) if scope_ref_raw.isdigit() else None
    enabled = str(form.get("enabled", "")).lower() in {"1", "true", "on", "yes"}
    payload_raw = str(form.get("payload_json", "[]")).strip() or "[]"
    try:
        parsed = _json.loads(payload_raw)
        if not isinstance(parsed, list):
            raise ValueError("Menu payload must be a JSON array")
    except (ValueError, TypeError):
        parsed = []
    try:
        tray_service.normalise_menu_rules(parsed)
    except ValueError as exc:
        return str(exc)
    payload_json = _json.dumps(parsed)
    display_text = str(form.get("display_text", "") or "")
    if display_text:
        sanitized = sanitization.sanitize_rich_text(display_text)
        display_text = sanitized.html if sanitized else None
    else:
        display_text = None
    env_csv = ",".join(
        v.strip()
        for v in str(form.get("env_allowlist", "") or "").split(",")
        if v.strip()
    )
    branding = (str(form.get("branding_icon_url", "")).strip() or None)

    if config_id is None:
        await tray_repo.create_menu_config(
            name=name,
            scope=scope,
            scope_ref_id=scope_ref_id,
            payload_json=payload_json,
            display_text=display_text,
            env_allowlist=env_csv,
            branding_icon_url=branding,
            enabled=enabled,
            created_by_user_id=int(current_user["id"]),
        )
    else:
        await tray_repo.update_menu_config(
            config_id,
            name=name,
            payload_json=payload_json,
            display_text=display_text,
            env_allowlist=env_csv,
            branding_icon_url=branding,
            enabled=enabled,
            updated_by_user_id=int(current_user["id"]),
            scope=scope,
            scope_ref_id=None if scope == "global" else scope_ref_id,
            clear_legacy_rules=True,
        )
    await tray_service.broadcast_config_changed()
    return None


@app.post("/admin/tray/configurations", response_class=HTMLResponse)
async def admin_tray_create_configuration(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    error = await _save_tray_configuration_from_form(form, current_user, config_id=None)
    if error:
        return flash_redirect("/admin/tray/configurations/new", f"Configuration not saved: {error}", "error")
    return RedirectResponse(url="/admin/tray#menu-configurations", status_code=303)


@app.post("/admin/tray/configurations/{config_id}", response_class=HTMLResponse)
async def admin_tray_update_configuration(config_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    error = await _save_tray_configuration_from_form(form, current_user, config_id=config_id)
    if error:
        return flash_redirect(
            f"/admin/tray/configurations/{config_id}/edit", f"Configuration not saved: {error}", "error"
        )
    return RedirectResponse(url="/admin/tray#menu-configurations", status_code=303)


@app.post("/admin/tray/configurations/{config_id}/delete", response_class=HTMLResponse)
async def admin_tray_delete_configuration(config_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo
    from app.services import tray as tray_service

    await tray_repo.delete_menu_config(config_id)
    await tray_service.broadcast_config_changed()
    return RedirectResponse(url="/admin/tray#menu-configurations", status_code=303)


# ---------------------------------------------------------------------------
# Phase 5 – Admin: diagnostics page
# ---------------------------------------------------------------------------


async def _tray_diagnostics_context() -> dict[str, Any]:
    from app.repositories import tray as tray_repo

    return {"bundles": await tray_repo.list_diagnostics()}


@app.get("/admin/tray/diagnostics", response_class=HTMLResponse)
async def admin_tray_diagnostics_page(request: Request):
    return _tray_workspace_redirect(request, "diagnostics")


@app.get("/admin/tray/diagnostics/{diag_id}/download")
async def admin_tray_diagnostics_download(diag_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo
    from fastapi.responses import FileResponse

    row = await tray_repo.get_diagnostic(diag_id)
    if not row:
        raise HTTPException(status_code=404, detail="Diagnostic not found.")
    path = row.get("stored_path", "")
    import os
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Diagnostic file not found on disk.")
    return FileResponse(
        path,
        media_type="application/zip",
        filename=row.get("filename", f"diag-{diag_id}.zip"),
    )


# ---------------------------------------------------------------------------
# Phase 5 – Admin: versions page
# ---------------------------------------------------------------------------


async def _tray_versions_context(request: Request) -> dict[str, Any]:
    from app.repositories import rmm_agent_deploy as rmm_agent_deploy_repo
    from app.repositories import tray as tray_repo
    from app.services import rmm_agent_deploy, tray_deployment, tray_installer

    versions = await tray_repo.list_tray_versions()
    server_installers = tray_installer.cached_server_installers(
        tray_deployment.resolve_portal_url(request)
    )
    return {
        "versions": versions,
        "server_installers": server_installers,
        "rmm_versions": await rmm_agent_deploy_repo.list_agent_versions(),
        "rmm_builds": await asyncio.to_thread(rmm_agent_deploy.server_agent_builds),
    }


@app.get("/admin/tray/versions", response_class=HTMLResponse)
async def admin_tray_versions_page(request: Request):
    return _tray_workspace_redirect(request, "versions")


@app.post("/admin/tray/versions", response_class=HTMLResponse)
async def admin_tray_versions_publish(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    form = await request.form()
    version = str(form.get("version", "")).strip()
    platform = str(form.get("platform", "all")).strip().lower()
    download_url = str(form.get("download_url", "")).strip()
    required = bool(form.get("required"))
    try:
        rollout_percent = max(1, min(100, int(form.get("rollout_percent") or 100)))
    except (TypeError, ValueError):
        rollout_percent = 100
    if version and download_url:
        from app.services import tray_installer

        await tray_repo.publish_tray_version(
            version=version,
            platform=platform,
            download_url=download_url,
            required=required,
            release_notes=None,
            published_by_user_id=int(current_user["id"]),
            rollout_percent=rollout_percent,
            # Devices check the installer against this digest before running it.
            sha256=tray_installer.cached_installer_sha256(download_url),
        )
    return RedirectResponse(url="/admin/tray#versions", status_code=303)


@app.post("/admin/tray/versions/{version_id}/rollout", response_class=HTMLResponse)
async def admin_tray_version_rollout_update(version_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray as tray_repo

    form = await request.form()
    try:
        rollout_percent = max(1, min(100, int(form.get("rollout_percent") or 100)))
    except (TypeError, ValueError):
        rollout_percent = 100
    await tray_repo.update_tray_version_rollout(version_id, rollout_percent=rollout_percent)
    return RedirectResponse(url="/admin/tray#versions", status_code=303)


def _rollout_percent(value: Any) -> int:
    try:
        return max(1, min(100, int(value or 100)))
    except (TypeError, ValueError):
        return 100


@app.post("/admin/tray/rmm-versions", response_class=HTMLResponse)
async def admin_rmm_agent_version_publish(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services import rmm_agent_deploy

    form = await request.form()
    rollout_percent = _rollout_percent(form.get("rollout_percent"))
    try:
        version = await rmm_agent_deploy.publish_version(
            str(form.get("version", "")), rollout_percent=rollout_percent, user_id=int(current_user["id"])
        )
    except rmm_agent_deploy.AgentDeployError as exc:
        return flash_redirect("/admin/tray#versions", str(exc), "error")
    await audit_service.record(
        action="rmm.agent_version.publish", request=request, user_id=int(current_user["id"]),
        entity_type="rmm_agent_version", metadata={"version": version, "rollout_percent": rollout_percent},
    )
    return flash_redirect("/admin/tray#versions", f"RMM agent {version} published.", "success")


@app.post("/admin/tray/rmm-versions/{version_id}/rollout", response_class=HTMLResponse)
async def admin_rmm_agent_version_rollout_update(version_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import rmm_agent_deploy as rmm_agent_deploy_repo

    form = await request.form()
    rollout_percent = _rollout_percent(form.get("rollout_percent"))
    await rmm_agent_deploy_repo.set_agent_version_rollout(version_id, rollout_percent)
    await audit_service.record(
        action="rmm.agent_version.rollout", request=request, user_id=int(current_user["id"]),
        entity_type="rmm_agent_version", entity_id=version_id, metadata={"rollout_percent": rollout_percent},
    )
    return flash_redirect("/admin/tray#versions", "RMM agent rollout updated.", "success")


# ---------------------------------------------------------------------------
# Tray icon (system-tray branding)
# ---------------------------------------------------------------------------


_TRAY_ICON_DIR = _private_uploads_path / "tray-icon"
_TRAY_ICON_MAX_BYTES = 1 * 1024 * 1024  # 1 MB is plenty for a multi-res .ico


def _tray_icon_uploads_root() -> Path:
    _TRAY_ICON_DIR.mkdir(parents=True, exist_ok=True)
    return _private_uploads_path


@app.get(
    "/tray/icon.ico",
    include_in_schema=False,
)
async def tray_icon_endpoint() -> Response:
    """Serve the active tray-icon ``.ico`` file.

    Returns the admin-uploaded override when present, otherwise a default
    icon generated at runtime from the website favicon palette. No
    authentication is required — the icon is public branding consumed by
    every tray client at startup.
    """
    from app.services import tray_icon as tray_icon_service

    data = await tray_icon_service.get_tray_icon_bytes(_private_uploads_path)
    return Response(
        content=data,
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get(
    "/tray/icon.png",
    include_in_schema=False,
)
async def tray_icon_png_endpoint() -> Response:
    """Serve the active tray icon as a PNG for macOS clients.

    macOS system-tray (NSStatusItem) cannot render ``.ico`` files; it
    needs a PNG.  This endpoint returns the same icon as ``/tray/icon.ico``
    but as a raw PNG: the embedded PNG is extracted from uploaded ICO files,
    or the default PNG is returned when no upload is present.
    """
    from app.services import tray_icon as tray_icon_service

    data = await tray_icon_service.get_tray_icon_png_bytes(_private_uploads_path)
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=300"},
    )


async def _tray_branding_context() -> dict[str, Any]:
    return {
        "current_path": await site_settings_repo.get_tray_icon_path(),
        "tooltip_name": await site_settings_repo.get_tray_icon_tooltip_name() or "",
        "default_tooltip_name": "MyPortal Helpdesk",
    }


@app.get("/admin/tray/branding", response_class=HTMLResponse)
async def admin_tray_branding_page(request: Request):
    return _tray_workspace_redirect(request, "tray-icon")


@app.post("/admin/tray/branding", response_class=HTMLResponse)
async def admin_tray_branding_upload(
    request: Request,
    icon: UploadFile = File(None),
    tooltip_name: str | None = Form(None),
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    from app.services import tray_icon as tray_icon_service

    normalized_tooltip_name = re.sub(r"\s+", " ", str(tooltip_name or "").strip())
    if len(normalized_tooltip_name) > 100:
        return flash_redirect(
            "/admin/tray#tray-icon",
            "Display name must be 100 characters or fewer",
            "error",
        )
    if icon is None or not icon.filename:
        if tooltip_name is not None:
            await site_settings_repo.set_tray_icon_tooltip_name(
                normalized_tooltip_name or None
            )
        await audit_service.log_action(
            action="admin.tray.branding.update",
            user_id=current_user.get("id"),
            entity_type="site_settings",
            entity_id=1,
            metadata={"tooltip_name": normalized_tooltip_name or None},
            request=request,
        )
        return flash_redirect("/admin/tray#tray-icon", "Tray branding updated", "success")

    data = await icon.read(_TRAY_ICON_MAX_BYTES + 1)
    if len(data) > _TRAY_ICON_MAX_BYTES:
        return flash_redirect("/admin/tray#tray-icon", "File too large (max 1 MB)", "error")
    if not tray_icon_service.is_valid_ico(data):
        return flash_redirect("/admin/tray#tray-icon", "Not a valid .ico file", "error")

    uploads_root = _tray_icon_uploads_root()
    target = _TRAY_ICON_DIR / "tray-icon.ico"
    try:
        target.write_bytes(data)
    except OSError as exc:
        log_error(f"Failed to write tray icon: {exc}")
        return flash_redirect("/admin/tray#tray-icon", "Failed to save icon", "error")

    relative_path = str(target.relative_to(uploads_root)).replace("\\", "/")
    await site_settings_repo.set_tray_icon_path(relative_path)
    if tooltip_name is not None:
        await site_settings_repo.set_tray_icon_tooltip_name(
            normalized_tooltip_name or None
        )
    await audit_service.log_action(
        action="admin.tray.icon.upload",
        user_id=current_user.get("id"),
        entity_type="site_settings",
        entity_id=1,
        metadata={
            "path": relative_path,
            "bytes": len(data),
            "tooltip_name": normalized_tooltip_name or None,
        },
        request=request,
    )
    return flash_redirect("/admin/tray#tray-icon", "Tray branding updated", "success")


@app.post("/admin/tray/branding/delete", response_class=HTMLResponse)
async def admin_tray_branding_delete(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    current_path = await site_settings_repo.get_tray_icon_path()
    if current_path:
        try:
            candidate = (_private_uploads_path / current_path).resolve()
            uploads_root_resolved = _private_uploads_path.resolve()
            if (
                uploads_root_resolved == candidate
                or uploads_root_resolved in candidate.parents
            ) and candidate.is_file():
                candidate.unlink()
        except OSError as exc:
            log_error(
                "Tray icon file cleanup skipped during reset",
                error=str(exc),
            )
    await site_settings_repo.set_tray_icon_path(None)
    await audit_service.log_action(
        action="admin.tray.icon.delete",
        user_id=current_user.get("id"),
        entity_type="site_settings",
        entity_id=1,
        metadata={},
        request=request,
    )
    return flash_redirect("/admin/tray#tray-icon", "Tray icon reset to default", "success")


# ---------------------------------------------------------------------------
# Tray ticket questions (global admin)
# ---------------------------------------------------------------------------


async def _tray_ticket_questions_context(request: Request) -> dict[str, Any]:
    from app.repositories import companies as companies_repo
    from app.repositories import tray_ticket_questions as tq_repo

    questions = await tq_repo.list_questions()
    cond_rows = await tq_repo.list_conditions_for_questions([int(q["id"]) for q in questions])
    cond_index: dict = {}
    for c in cond_rows:
        cond_index.setdefault(int(c["question_id"]), []).append(dict(c))
    for q in questions:
        q["conditions"] = cond_index.get(int(q["id"]), [])
    params = request.query_params
    return {
        "questions": questions,
        "companies": await companies_repo.list_companies(),
        "success_message": params.get("success"),
        "error_message": params.get("error"),
    }


@app.get("/admin/tray/ticket-questions", response_class=HTMLResponse)
async def admin_tray_ticket_questions_page(request: Request):
    return _tray_workspace_redirect(request, "ticket-questions")


@app.get("/admin/tray/ticket-questions/new", response_class=HTMLResponse)
async def admin_tray_new_ticket_question_page(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray_ticket_questions as tq_repo
    from app.repositories import companies as companies_repo

    all_questions = await tq_repo.list_questions(active_only=False)
    companies = await companies_repo.list_companies()
    extra = {
        "title": "New ticket intake question",
        "question": None,
        "all_questions": all_questions,
        "companies": companies,
        "error_message": None,
    }
    return await _render_template(
        "admin/tray/ticket_question_form.html", request, current_user, extra=extra
    )


@app.post("/admin/tray/ticket-questions/new", response_class=HTMLResponse)
async def admin_tray_create_ticket_question(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray_ticket_questions as tq_repo
    from app.repositories import companies as companies_repo

    form = await request.form()
    scope = str(form.get("scope") or "global").strip()
    company_id_raw = form.get("company_id")
    company_id = int(company_id_raw) if company_id_raw else None
    field_type = str(form.get("field_type") or "text").strip()
    label = str(form.get("label") or "").strip()
    placeholder = str(form.get("placeholder") or "").strip() or None
    is_required = bool(form.get("is_required"))
    is_active = bool(form.get("is_active"))
    sort_order = int(form.get("sort_order") or 0)
    options_text = str(form.get("options_text") or "")
    options = [o.strip() for o in options_text.splitlines() if o.strip()]

    if not label:
        all_questions = await tq_repo.list_questions(active_only=False)
        companies = await companies_repo.list_companies()
        extra = {
            "title": "New ticket intake question",
            "question": None,
            "all_questions": all_questions,
            "companies": companies,
            "error_message": "Label is required.",
        }
        return await _render_template(
            "admin/tray/ticket_question_form.html", request, current_user, extra=extra
        )

    record = await tq_repo.create_question(
        scope=scope,
        company_id=company_id,
        field_type=field_type,
        label=label,
        placeholder=placeholder,
        is_required=is_required,
        options=options,
        sort_order=sort_order,
        is_active=is_active,
        created_by_user_id=int(current_user["id"]),
    )

    # Conditions
    parent_ids = form.getlist("cond_parent_id[]")
    operators = form.getlist("cond_operator[]")
    expected_vals = form.getlist("cond_expected[]")
    conditions = [
        {"parent_question_id": int(p), "operator": o, "expected_value": e}
        for p, o, e in zip(parent_ids, operators, expected_vals)
        if p
    ]
    if conditions:
        await tq_repo.replace_conditions_for_question(int(record["id"]), conditions)

    from urllib.parse import urlencode
    return RedirectResponse(
        url="/admin/tray?" + urlencode({"success": "Question created."}) + "#ticket-questions",
        status_code=303,
    )


@app.get("/admin/tray/ticket-questions/{question_id}/edit", response_class=HTMLResponse)
async def admin_tray_edit_ticket_question_page(question_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray_ticket_questions as tq_repo
    from app.repositories import companies as companies_repo

    question = await tq_repo.get_question(question_id)
    if not question:
        return RedirectResponse(url="/admin/tray#ticket-questions", status_code=303)
    question["conditions"] = await tq_repo.list_conditions_for_question(question_id)
    all_questions = await tq_repo.list_questions(active_only=False)
    companies = await companies_repo.list_companies()
    extra = {
        "title": f"Edit question — {question['label']}",
        "question": question,
        "all_questions": all_questions,
        "companies": companies,
        "error_message": None,
    }
    return await _render_template(
        "admin/tray/ticket_question_form.html", request, current_user, extra=extra
    )


@app.post("/admin/tray/ticket-questions/{question_id}/edit", response_class=HTMLResponse)
async def admin_tray_update_ticket_question(question_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray_ticket_questions as tq_repo
    from app.repositories import companies as companies_repo

    question = await tq_repo.get_question(question_id)
    if not question:
        return RedirectResponse(url="/admin/tray#ticket-questions", status_code=303)

    form = await request.form()
    field_type = str(form.get("field_type") or "text").strip()
    label = str(form.get("label") or "").strip()
    placeholder = str(form.get("placeholder") or "").strip() or None
    is_required = bool(form.get("is_required"))
    is_active = bool(form.get("is_active"))
    sort_order = int(form.get("sort_order") or 0)
    options_text = str(form.get("options_text") or "")
    options = [o.strip() for o in options_text.splitlines() if o.strip()]

    if not label:
        question["conditions"] = await tq_repo.list_conditions_for_question(question_id)
        all_questions = await tq_repo.list_questions(active_only=False)
        companies = await companies_repo.list_companies()
        extra = {
            "title": f"Edit question — {question.get('label')}",
            "question": question,
            "all_questions": all_questions,
            "companies": companies,
            "error_message": "Label is required.",
        }
        return await _render_template(
            "admin/tray/ticket_question_form.html", request, current_user, extra=extra
        )

    await tq_repo.update_question(
        question_id,
        field_type=field_type,
        label=label,
        placeholder=placeholder,
        is_required=is_required,
        options=options,
        sort_order=sort_order,
        is_active=is_active,
    )

    parent_ids = form.getlist("cond_parent_id[]")
    operators = form.getlist("cond_operator[]")
    expected_vals = form.getlist("cond_expected[]")
    conditions = [
        {"parent_question_id": int(p), "operator": o, "expected_value": e}
        for p, o, e in zip(parent_ids, operators, expected_vals)
        if p
    ]
    await tq_repo.replace_conditions_for_question(question_id, conditions)

    from urllib.parse import urlencode
    return RedirectResponse(
        url="/admin/tray?" + urlencode({"success": "Question updated."}) + "#ticket-questions",
        status_code=303,
    )


@app.post("/admin/tray/ticket-questions/{question_id}/delete", response_class=HTMLResponse)
async def admin_tray_delete_ticket_question(question_id: int, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.repositories import tray_ticket_questions as tq_repo

    await tq_repo.delete_question(question_id)
    from urllib.parse import urlencode
    return RedirectResponse(
        url="/admin/tray?" + urlencode({"success": "Question deleted."}) + "#ticket-questions",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# Per-company tray settings
# ---------------------------------------------------------------------------

@app.get("/admin/audit-logs", response_class=HTMLResponse)
async def admin_audit_logs(
    request: Request,
    entity_type: str | None = None,
    entity_id: str | None = None,
    user_id: str | None = None,
    impersonator_user_id: str | None = None,
    action: str | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    limit = max(1, min(limit, 500))
    offset = max(0, int(offset))

    def _parse_filter_dt(value: str | None):
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _parse_filter_id(value: str | None) -> int | None:
        # The filter form submits every box, so blank means "no filter".
        text = (value or "").strip()
        return int(text) if text.isdecimal() else None

    since_dt = _parse_filter_dt(since)
    until_dt = _parse_filter_dt(until)

    filter_kwargs = dict(
        entity_type=entity_type or None,
        entity_id=_parse_filter_id(entity_id),
        user_id=_parse_filter_id(user_id),
        impersonator_user_id=_parse_filter_id(impersonator_user_id),
        action=(action or "").strip() or None,
        request_id=(request_id or "").strip() or None,
        ip_address=(ip_address or "").strip() or None,
        since=since_dt,
        until=until_dt,
        search=(search or "").strip() or None,
    )
    logs = await audit_repo.list_audit_logs(
        **filter_kwargs,
        limit=limit,
        offset=offset,
    )
    total = await audit_repo.count_audit_logs(**filter_kwargs)
    available_actions = await audit_repo.list_distinct_actions()

    for log in logs:
        log["created_at_iso"] = _to_iso(log.get("created_at"))
        log["diff_rows"] = _build_audit_diff_rows(
            log.get("previous_value"), log.get("new_value")
        )

    extra = {
        "title": "Audit trail",
        "logs": logs,
        "available_actions": available_actions,
        "total": total,
        "filters": {
            "entity_type": entity_type or "",
            "entity_id": entity_id or "",
            "user_id": user_id or "",
            "impersonator_user_id": impersonator_user_id or "",
            "action": action or "",
            "request_id": request_id or "",
            "ip_address": ip_address or "",
            "since": since or "",
            "until": until or "",
            "search": search or "",
            "limit": limit,
            "offset": offset,
        },
        "pagination": {
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_prev": offset > 0,
            "has_next": (offset + limit) < total,
            "prev_offset": max(0, offset - limit),
            "next_offset": offset + limit,
        },
    }
    return await _render_template("admin/audit_logs.html", request, current_user, extra=extra)


def _build_audit_diff_rows(previous: Any, current: Any) -> list[dict[str, Any]]:
    """Convert previous/new JSON snapshots into a per-field table for the UI.

    Returns a list of ``{"field", "previous", "current", "changed"}`` entries
    sorted by field name. The diff helper already filtered to changed fields
    when callers used ``audit.record``, but we still flag rows so legacy
    entries (which stored full snapshots) render with a visual hint.
    """

    if isinstance(previous, str):
        try:
            previous = json.loads(previous)
        except (TypeError, ValueError):
            previous = {"value": previous}
    if isinstance(current, str):
        try:
            current = json.loads(current)
        except (TypeError, ValueError):
            current = {"value": current}

    if not isinstance(previous, dict) and not isinstance(current, dict):
        if previous is None and current is None:
            return []
        return [
            {
                "field": "value",
                "previous": previous,
                "current": current,
                "changed": previous != current,
            }
        ]

    keys: set[str] = set()
    if isinstance(previous, dict):
        keys.update(str(k) for k in previous.keys())
    if isinstance(current, dict):
        keys.update(str(k) for k in current.keys())

    rows: list[dict[str, Any]] = []
    for key in sorted(keys):
        prev_value = previous.get(key) if isinstance(previous, dict) else None
        curr_value = current.get(key) if isinstance(current, dict) else None
        rows.append(
            {
                "field": key,
                "previous": prev_value,
                "current": curr_value,
                "changed": prev_value != curr_value,
            }
        )
    return rows


@app.get("/admin/change-log", response_class=HTMLResponse)
async def admin_change_log(
    request: Request,
    change_type: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    limit = max(1, min(limit, 500))
    available_types = await change_log_repo.list_change_types()

    selected_type: str | None = None
    raw_change_type = (change_type or "").strip()
    if raw_change_type:
        lowered = raw_change_type.lower()
        for candidate in available_types:
            if candidate.lower() == lowered:
                selected_type = candidate
                break

    entries = await change_log_repo.list_change_log_entries(
        change_type=selected_type,
        limit=limit,
    )
    for entry in entries:
        entry["occurred_at_iso"] = _to_iso(entry.get("occurred_at_utc"))

    extra = {
        "title": "Change log",
        "change_entries": entries,
        "change_types": available_types,
        "filters": {
            "change_type": raw_change_type,
            "selected_change_type": selected_type.lower() if selected_type else "",
            "limit": limit,
        },
    }
    return await _render_template("admin/change_log.html", request, current_user, extra=extra)


@app.get("/admin/tag-exclusions", response_class=HTMLResponse)
async def admin_tag_exclusions_page(
    request: Request,
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    
    context = await _build_base_context(
        request,
        current_user,
        extra={

        },
    )
    return templates.TemplateResponse(
        context["request"],
        "admin/tag_exclusions.html",
        context,
    )


@app.get("/admin/tag-synonyms", response_class=HTMLResponse)
async def admin_tag_synonyms_page(
    request: Request,
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    context = await _build_base_context(request, current_user)
    return templates.TemplateResponse(
        context["request"],
        "admin/tag_synonyms.html",
        context,
    )


async def _prepare_kb_editor_options() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    users_task = asyncio.create_task(user_repo.list_users())
    companies_task = asyncio.create_task(company_repo.list_companies())
    users, companies = await asyncio.gather(users_task, companies_task)

    user_options: list[dict[str, Any]] = []
    for user in users:
        user_id = user.get("id")
        if user_id is None:
            continue
        try:
            user_id_int = int(user_id)
        except (TypeError, ValueError):
            continue
        first_name = (user.get("first_name") or "").strip()
        last_name = (user.get("last_name") or "").strip()
        name_parts = [part for part in (first_name, last_name) if part]
        full_name = " ".join(name_parts)
        email = (user.get("email") or "").strip()
        if full_name and email:
            label = f"{full_name} ({email})"
        elif full_name:
            label = full_name
        elif email:
            label = email
        else:
            label = f"User {user_id_int}"
        user_options.append({"id": user_id_int, "label": label})

    user_options.sort(key=lambda item: item.get("label", "").lower())

    company_options: list[dict[str, Any]] = []
    for company in companies:
        company_id = company.get("id")
        if company_id is None:
            continue
        try:
            company_id_int = int(company_id)
        except (TypeError, ValueError):
            continue
        name = (company.get("name") or "").strip()
        if not name:
            name = f"Company {company_id_int}"
        company_options.append({"id": company_id_int, "name": name})

    company_options.sort(key=lambda item: item.get("name", "").lower())
    return user_options, company_options


async def _render_portal_tickets_page(
    request: Request,
    user: dict[str, Any],
    *,
    status_filter: str | None = None,
    search_term: str | None = None,
    success_message: str | None = None,
    error_message: str | None = None,
    form_values: dict[str, str] | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied") from None

    available_companies = await company_access.list_accessible_companies(user)
    active_company_id = getattr(request.state, "active_company_id", None)
    company_lookup: dict[int, dict[str, Any]] = {}
    available_company_ids: list[int] = []
    for entry in available_companies:
        company_id = entry.get("company_id")
        try:
            numeric_id = int(company_id)
        except (TypeError, ValueError):
            continue
        available_company_ids.append(numeric_id)
        company_lookup[numeric_id] = entry if isinstance(entry, dict) else dict(entry)

    active_company_ids: list[int] = []
    if active_company_id is not None:
        try:
            active_company_ids = [int(active_company_id)]
        except (TypeError, ValueError):
            active_company_ids = []
    if not active_company_ids:
        active_company_ids = available_company_ids

    status_definitions = await tickets_service.list_status_definitions()

    def _normalise_status_slug(value: str | None) -> str | None:
        if value in (None, ""):
            return None
        slug = str(value).strip().lower()
        if not slug:
            return None
        for character in slug:
            if not (character.isalnum() or character in {"_", "-"}):
                return None
        return slug

    def _encode_status_value(slugs: Sequence[str]) -> str:
        unique = []
        seen: set[str] = set()
        for slug in slugs:
            normalised = _normalise_status_slug(slug)
            if not normalised or normalised in seen:
                continue
            seen.add(normalised)
            unique.append(normalised)
        if not unique:
            return ""
        if len(unique) == 1:
            return unique[0]
        unique.sort()
        return ",".join(unique)

    grouped_statuses: dict[str, dict[str, Any]] = {}
    slug_to_group: dict[str, str] = {}
    for definition in status_definitions:
        label = definition.public_status
        group_key = label.casefold()
        entry = grouped_statuses.setdefault(
            group_key,
            {
                "label": label,
                "slugs": [],
            },
        )
        normalised_slug = _normalise_status_slug(definition.tech_status)
        if not normalised_slug:
            continue
        if normalised_slug not in entry["slugs"]:
            entry["slugs"].append(normalised_slug)
        slug_to_group[normalised_slug] = group_key

    status_label_map = {
        definition.tech_status: definition.public_status for definition in status_definitions
    }

    for entry in grouped_statuses.values():
        entry["slugs"].sort()
        entry["value"] = _encode_status_value(entry["slugs"])

    value_to_group: dict[str, str] = {
        entry["value"]: key
        for key, entry in grouped_statuses.items()
        if entry.get("value")
    }

    raw_status_filter = (status_filter or "").strip()
    status_filter_value: str | None = None
    selected_status_slugs: list[str] | None = None
    if raw_status_filter:
        candidate = _normalise_status_slug(raw_status_filter)
        if candidate and candidate in value_to_group:
            group_key = value_to_group[candidate]
            entry = grouped_statuses.get(group_key) or {}
            selected_status_slugs = list(entry.get("slugs") or [])
            status_filter_value = entry.get("value")
        else:
            parts = [segment for segment in raw_status_filter.split(",") if segment.strip()]
            slugs: list[str] = []
            for part in parts:
                slug = _normalise_status_slug(part)
                if not slug or slug in slugs:
                    continue
                slugs.append(slug)
            if slugs:
                selected_status_slugs = slugs
                status_filter_value = _encode_status_value(slugs)

    search_value = (search_term or "").strip()
    effective_search = search_value or None

    has_all_ticket_access = await _has_menu_page_access(request, user, "menu.tickets", write=True)
    has_platform_ticket_access = await _has_admin_technician_access(user, request)

    try:
        if has_platform_ticket_access:
            tickets = await tickets_repo.list_tickets_in_companies(
                company_ids=None,
                status=selected_status_slugs,
                search=effective_search,
                limit=200,
            )
            total_count = await tickets_repo.count_tickets_in_companies(
                company_ids=None,
                status=selected_status_slugs,
                search=effective_search,
            )
        elif has_all_ticket_access:
            tickets = await tickets_repo.list_tickets_in_companies(
                company_ids=active_company_ids,
                status=selected_status_slugs,
                search=effective_search,
                limit=200,
            )
            total_count = await tickets_repo.count_tickets_in_companies(
                company_ids=active_company_ids,
                status=selected_status_slugs,
                search=effective_search,
            )
        else:
            tickets = await tickets_repo.list_tickets_for_user(
                user_id,
                company_ids=active_company_ids or None,
                status=selected_status_slugs,
                search=effective_search,
                limit=200,
            )
            total_count = await tickets_repo.count_tickets_for_user(
                user_id,
                company_ids=active_company_ids or None,
                status=selected_status_slugs,
                search=effective_search,
            )
    except Exception as exc:  # pragma: no cover - defensive fallback
        log_error("Failed to load portal tickets", error=str(exc))
        tickets = []
        total_count = 0
        if not error_message:
            error_message = "Unable to load tickets right now. Please try again."

    status_counts: Counter[str] = Counter()
    formatted_tickets: list[dict[str, Any]] = []
    for record in tickets:
        status_value = str(record.get("status") or "open").lower()
        status_counts[status_value] += 1
        status_label = status_label_map.get(status_value) or status_value.replace("_", " ").title()
        priority_value = str(record.get("priority") or "normal")
        priority_label = priority_value.replace("_", " ").title()
        company_name = None
        company_identifier = record.get("company_id")
        try:
            company_numeric = int(company_identifier) if company_identifier is not None else None
        except (TypeError, ValueError):
            company_numeric = None
        if company_numeric is not None:
            company_entry = company_lookup.get(company_numeric) or {}
            company_name = (
                str(company_entry.get("company_name") or company_entry.get("name") or "").strip()
                or None
            )
        updated_at = record.get("updated_at")
        created_at = record.get("created_at")
        updated_iso = (
            updated_at.astimezone(timezone.utc).isoformat()
            if hasattr(updated_at, "astimezone")
            else ""
        )
        created_iso = (
            created_at.astimezone(timezone.utc).isoformat()
            if hasattr(created_at, "astimezone")
            else ""
        )
        requester_name = " ".join(
            part
            for part in (
                str(record.get("requester_first_name") or "").strip(),
                str(record.get("requester_last_name") or "").strip(),
            )
            if part
        )
        requester_label = requester_name or str(record.get("requester_email") or "").strip() or None
        formatted_tickets.append(
            {
                "id": record.get("id"),
                "subject": record.get("subject"),
                "status": status_value,
                "status_label": status_label,
                "status_badge": _PORTAL_STATUS_BADGE_MAP.get(status_value, "badge--muted"),
                "priority_label": priority_label,
                "company_name": company_name,
                "company_id": record.get("company_id"),
                "requester_label": requester_label,
                "updated_iso": updated_iso,
                "created_iso": created_iso,
            }
        )

    for slug, group_key in slug_to_group.items():
        label = grouped_statuses[group_key]["label"]
        status_label_map.setdefault(slug, label)

    for slug, count in status_counts.items():
        if slug in slug_to_group:
            continue
        label = slug.replace("_", " ").title()
        group_key = f"dynamic::{slug}"
        grouped_statuses[group_key] = {
            "label": label,
            "slugs": [slug],
            "value": _encode_status_value([slug]),
        }
        slug_to_group[slug] = group_key
        value_to_group[grouped_statuses[group_key]["value"]] = group_key
        status_label_map.setdefault(slug, label)

    summary_entries: list[dict[str, Any]] = []
    for entry in sorted(grouped_statuses.values(), key=lambda item: item["label"].lower()):
        count = sum(status_counts.get(slug, 0) for slug in entry["slugs"])
        if count <= 0:
            continue
        summary_entries.append(
            {
                "slug": entry.get("value"),
                "label": entry["label"],
                "count": count,
            }
        )

    status_options = [
        {"value": entry["value"], "label": entry["label"]}
        for entry in sorted(grouped_statuses.values(), key=lambda item: item["label"].lower())
        if entry.get("value")
    ]

    if status_filter_value is None and selected_status_slugs:
        status_filter_value = _encode_status_value(selected_status_slugs)

    from app.services import ticket_custom_fields as ticket_custom_fields_service
    from app.services import ticket_form_help

    ticket_custom_columns = await ticket_custom_fields_service.list_columns(
        is_super_admin=bool(user.get("is_super_admin")),
        is_staff=await _has_admin_technician_access(user, request),
    )
    ticket_custom_values = await ticket_custom_fields_service.list_values(
        [ticket.get("id") for ticket in formatted_tickets], ticket_custom_columns
    )
    extra = {
        "title": "Tickets",
        "tickets": formatted_tickets,
        "ticket_custom_columns": ticket_custom_columns,
        "ticket_custom_values": ticket_custom_values,
        "tickets_total": total_count,
        "status_options": status_options,
        "status_filter": status_filter_value,
        "status_summary": summary_entries,
        "search_term": search_value,
        "filters_active": bool(status_filter_value or search_value),
        "success_message": success_message,
        "error_message": error_message,
        "form_values": form_values or {},
        "request_help_available": await ticket_form_help.is_available(user),
    }
    response = await _render_template("tickets/index.html", request, user, extra=extra)
    response.status_code = status_code
    return response


def _timeline_utc(value: Any) -> datetime | None:
    """Return a timeline timestamp as aware UTC; stored naive values are UTC."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_attachment_uploaded_iso(uploaded_at: datetime | None) -> str | None:
    """Normalize attachment timestamps to UTC ISO strings."""
    if not isinstance(uploaded_at, datetime):
        return None
    uploaded_dt = (
        uploaded_at.replace(tzinfo=timezone.utc)
        if uploaded_at.tzinfo is None
        else uploaded_at.astimezone(timezone.utc)
    )
    return uploaded_dt.isoformat()


def _format_user_label(user_record: Mapping[str, Any] | None) -> str:
    """Build a safe display label for a user or staff-like record."""
    if not isinstance(user_record, Mapping):
        return "System"
    first = str(user_record.get("first_name") or "").strip()
    last = str(user_record.get("last_name") or "").strip()
    name_parts = [part for part in (first, last) if part]
    if name_parts:
        return " ".join(name_parts)
    email = str(user_record.get("email") or "").strip()
    return email or "System"


def _format_booking_requester_name(user_record: Mapping[str, Any] | None) -> str:
    """Build a booking prefill name from first/last name parts only."""
    if not isinstance(user_record, Mapping):
        return ""
    return " ".join(
        part.strip()
        for part in (
            str(user_record.get("first_name") or ""),
            str(user_record.get("last_name") or ""),
        )
        if part and part.strip()
    ).strip()


# Reply kinds shown to end users (customers) on the portal ticket detail.
# The admin ticket timeline classifies every reply into one of: 'customer',
# 'technician', 'internal', 'automation', or 'ai'. End users should see the
# customer/technician conversation plus public shipment-tracking updates;
# internal notes, AI troubleshooter notes, internal shipment updates, and
# automation actions are hidden from them.
CUSTOMER_VISIBLE_REPLY_KINDS = {"customer", "technician", "shipment"}


def _portal_reply_kind(reply: Mapping[str, Any], requester_id: Any) -> str:
    """Classify a reply the same way the admin ticket timeline does.

    Returns one of ``'shipment'``, ``'automation'``, ``'internal'``,
    ``'technician'``, or ``'customer'``. Shipment-watch entries are split
    into public (customer-visible) and internal. AI troubleshooter notes are
    always stored as internal replies, so they are classified as
    ``'internal'`` here.
    """
    external_reference = str(reply.get("external_reference") or "")
    if external_reference.startswith("shipment-watch:"):
        # Public shipment-tracking updates are customer-facing and stay
        # visible on the portal; internal ones are hidden like other notes.
        return "internal" if reply.get("is_internal") else "shipment"
    if external_reference.startswith("automation:"):
        return "automation"
    if reply.get("is_internal"):
        return "internal"
    if reply.get("author_id") and reply.get("author_id") != requester_id:
        return "technician"
    return "customer"


async def _render_portal_ticket_detail(
    request: Request,
    user: dict[str, Any],
    *,
    ticket_id: int,
    success_message: str | None = None,
    error_message: str | None = None,
    reply_error: str | None = None,
    reply_body: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    has_helpdesk_access = await _has_admin_technician_access(user, request)
    is_super_admin = bool(user.get("is_super_admin"))

    user_id = user.get("id")
    try:
        user_id_int = int(user_id) if user_id is not None else None
    except (TypeError, ValueError):
        user_id_int = None

    is_requester = user_id_int is not None and ticket.get("requester_id") == user_id_int
    is_watcher = False
    if user_id_int is not None and not is_requester:
        try:
            is_watcher = await tickets_repo.is_ticket_watcher(ticket_id, user_id_int)
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Failed to determine ticket watcher state", error=str(exc))
            is_watcher = False

    # Mirrors the reply POST handler: company users with ``menu.tickets`` write
    # access may view and reply to any ticket in their company, including
    # tickets they only watch.
    has_company_ticket_access = False
    if not (has_helpdesk_access or is_super_admin or is_requester):
        has_all_ticket_access = await _has_menu_page_access(request, user, "menu.tickets", write=True)
        if has_all_ticket_access:
            available_companies = await company_access.list_accessible_companies(user)
            active_company_id = getattr(request.state, "active_company_id", None)
            allowed_company_ids: set[int] = set()
            parsed_active_company_id = tickets_service.parse_company_id(active_company_id)
            if parsed_active_company_id is not None:
                allowed_company_ids.add(parsed_active_company_id)
            if not allowed_company_ids:
                for entry in available_companies:
                    try:
                        allowed_company_ids.add(int(entry.get("company_id")))
                    except (TypeError, ValueError):
                        continue
            try:
                ticket_company_id = int(ticket.get("company_id"))
            except (TypeError, ValueError):
                ticket_company_id = 0
            has_company_ticket_access = ticket_company_id in allowed_company_ids

    if not (has_helpdesk_access or is_super_admin or is_requester or is_watcher or has_company_ticket_access):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    sanitized_description = sanitize_rich_text(str(ticket.get("description") or ""))
    status_definitions = await tickets_service.list_status_definitions()
    selectable_status_definitions = [
        definition
        for definition in status_definitions
        if (is_super_admin and not definition.hide_from_admins) or (not is_super_admin and not definition.hide_from_technicians)
    ]
    status_label_map = {definition.tech_status: definition.public_status for definition in status_definitions}
    available_statuses = [definition.tech_status for definition in selectable_status_definitions]
    reply_default_status = next((definition.tech_status for definition in selectable_status_definitions if definition.is_default), None)
    if not reply_default_status:
        reply_default_status = "pending" if "pending" in available_statuses else (available_statuses[0] if available_statuses else "open")
    status_value = str(ticket.get("status") or "open").lower()
    status_label = status_label_map.get(status_value) or status_value.replace("_", " ").title()
    priority_value = str(ticket.get("priority") or "normal")
    priority_label = priority_value.replace("_", " ").title()

    created_at = ticket.get("created_at")
    updated_at = ticket.get("updated_at")
    created_iso = (
        created_at.astimezone(timezone.utc).isoformat()
        if hasattr(created_at, "astimezone")
        else ""
    )
    updated_iso = (
        updated_at.astimezone(timezone.utc).isoformat()
        if hasattr(updated_at, "astimezone")
        else ""
    )
    billed_at = ticket.get("billed_at")
    billed_at_iso = (
        billed_at.astimezone(timezone.utc).isoformat()
        if hasattr(billed_at, "astimezone")
        else ""
    )

    company_record: Mapping[str, Any] | None = None
    company_name = None
    company_identifier = ticket.get("company_id")
    try:
        company_numeric = int(company_identifier) if company_identifier is not None else None
    except (TypeError, ValueError):
        company_numeric = None
    if company_numeric is not None:
        company_record = await company_repo.get_company_by_id(company_numeric)
        if isinstance(company_record, Mapping):
            company_name = (
                str(company_record.get("name") or "").strip()
                or None
            )
        else:
            company_record = None

    # The portal (non-admin) ticket detail is the customer-facing view, so it
    # always renders the customer/technician conversation plus public
    # shipment-tracking updates for every viewer — end users, technicians, and
    # admins previewing a ticket all see the same replies. Internal notes, AI
    # troubleshooter notes, internal shipment updates, and automation actions
    # are hidden here; staff who need the full timeline use the admin view.
    replies = await tickets_repo.list_replies(ticket_id, include_internal=True)
    ticket_requester_id = ticket.get("requester_id")
    replies = [
        reply
        for reply in replies
        if _portal_reply_kind(reply, ticket_requester_id) in CUSTOMER_VISIBLE_REPLY_KINDS
    ]

    ordered_replies = sorted(
        replies,
        key=lambda item: item.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    # Per-recipient delivery counts power the click-through delivery-status
    # popup. We only show the click trigger when there is more than one
    # recipient on the send.
    from app.services import email_recipients as _email_recipients_svc

    reply_recipient_counts: dict[int, int] = {}
    try:
        reply_ids_for_counts = [r.get("id") for r in ordered_replies if r.get("id") is not None]
        reply_recipient_counts = await _email_recipients_svc.get_recipient_count_map(reply_ids_for_counts)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to load per-reply recipient counts", error=str(exc))
        reply_recipient_counts = {}

    # Call recordings and their transcriptions are internal notes: they are
    # only shown on the staff (admin) ticket view, never on this
    # customer-facing page.

    # Get ticket watchers (fetched early so user IDs are included in the batch lookup)
    watcher_records = await tickets_repo.list_watchers(ticket_id)

    related_user_ids: set[int] = set()
    for key in ("assigned_user_id", "requester_id"):
        value = ticket.get(key)
        try:
            if value is not None:
                related_user_ids.add(int(value))
        except (TypeError, ValueError):
            continue
    for reply in ordered_replies:
        author_id = reply.get("author_id")
        try:
            if author_id is not None:
                related_user_ids.add(int(author_id))
        except (TypeError, ValueError):
            continue
    for watcher in watcher_records:
        watcher_user_id = watcher.get("user_id")
        try:
            if watcher_user_id is not None:
                related_user_ids.add(int(watcher_user_id))
        except (TypeError, ValueError):
            continue

    user_lookup: dict[int, Mapping[str, Any]] = {}
    if related_user_ids:
        lookup_results = await asyncio.gather(
            *(user_repo.get_user_by_id(identifier) for identifier in related_user_ids),
            return_exceptions=True,
        )
        for record in lookup_results:
            if isinstance(record, Mapping) and record.get("id") is not None:
                try:
                    identifier = int(record["id"])
                except (TypeError, ValueError):
                    continue
                user_lookup[identifier] = record

    def _format_user_label(user_record: Mapping[str, Any] | None) -> str:
        if not isinstance(user_record, Mapping):
            return "System"
        first = str(user_record.get("first_name") or "").strip()
        last = str(user_record.get("last_name") or "").strip()
        name_parts = [part for part in (first, last) if part]
        if name_parts:
            return " ".join(name_parts)
        email = str(user_record.get("email") or "").strip()
        return email or "System"

    requester_record = user_lookup.get(ticket.get("requester_id"))
    requester_staff_record = None
    requester_staff_id = ticket.get("requester_staff_id")
    if requester_staff_id is not None:
        try:
            requester_staff_record = await staff_repo.get_staff_by_id(int(requester_staff_id))
        except (TypeError, ValueError):
            requester_staff_record = None
    assigned_record = user_lookup.get(ticket.get("assigned_user_id"))
    booking_link_url = tickets_service.build_booking_link_url(
        assigned_record.get("booking_link_url") if assigned_record else None,
        ticket_id=ticket.get("id"),
        ticket_number=ticket.get("ticket_number") or ticket.get("id"),
        ticket_subject=ticket.get("subject"),
        user_name=_format_booking_requester_name(user),
        user_email=str(user.get("email") or ""),
        user_phone=str(user.get("mobile_phone") or ""),
        ticket_url=str(request.url),
    )
    booking_link_url, booking_native = await booking_links_service.page_booking_url(
        ticket, external_url=booking_link_url
    )

    timeline_entries: list[dict[str, Any]] = []
    for reply in ordered_replies:
        sanitized_reply = sanitize_rich_text(str(reply.get("body") or ""))
        minutes_value = reply.get("minutes_spent")
        minutes_spent = minutes_value if isinstance(minutes_value, int) and minutes_value >= 0 else None
        billable_flag = bool(reply.get("is_billable"))
        labour_type_name = str(reply.get("labour_type_name") or "").strip() or None
        time_summary = tickets_service.format_reply_time_summary(
            minutes_spent,
            billable_flag,
            labour_type_name,
        )
        created_at = reply.get("created_at")
        created_iso = (
            created_at.astimezone(timezone.utc).isoformat()
            if hasattr(created_at, "astimezone")
            else ""
        )
        author_record = user_lookup.get(reply.get("author_id"))
        
        # Get email tracking status if available
        email_tracking_id = reply.get("email_tracking_id")
        email_opened_at = reply.get("email_opened_at")
        email_open_count = reply.get("email_open_count", 0)
        email_sent_at = reply.get("email_sent_at")
        has_tracking = email_tracking_id is not None
        is_email_opened = email_opened_at is not None
        try:
            recipient_count_for_reply = int(reply_recipient_counts.get(int(reply.get("id")), 0))
        except (TypeError, ValueError):
            recipient_count_for_reply = 0
        
        timeline_entries.append(
            {
                "id": reply.get("id"),
                "type": "reply",
                "author": author_record,
                "author_label": _format_user_label(author_record),
                "created_iso": created_iso,
                "body_html": sanitized_reply.html,
                "has_content": sanitized_reply.has_rich_content,
                "time_summary": time_summary,
                "is_internal": bool(reply.get("is_internal")),
                "labour_type_name": labour_type_name,
                "labour_type_code": reply.get("labour_type_code"),
                "external_reference": reply.get("external_reference"),
                "email_tracking_id": email_tracking_id,
                "email_sent_at": email_sent_at,
                "email_opened_at": email_opened_at,
                "email_open_count": email_open_count,
                "has_email_tracking": has_tracking,
                "is_email_opened": is_email_opened,
                "recipient_count": recipient_count_for_reply,
                "is_split_hidden": bool(reply.get("is_split_hidden")),
                "split_to_ticket_id": reply.get("split_to_ticket_id"),
                "split_to_ticket_number": reply.get("split_to_ticket_number"),
            }
        )
    
    # Sort timeline entries by date
    timeline_entries.sort(key=lambda e: e.get("created_iso", ""), reverse=True)

    # Find relevant knowledge base articles based on AI tag matching
    relevant_articles: list[dict[str, Any]] = []
    ticket_ai_tags = ticket.get("ai_tags") or []
    if ticket_ai_tags:
        min_matching_tags = settings.ai_tag_threshold
        relevant_articles = await knowledge_base_repo.find_relevant_articles_for_ticket(
            ticket_ai_tags=ticket_ai_tags,
            min_matching_tags=min_matching_tags,
        )

    # Build watcher display list (watcher_records fetched earlier for batch user lookup)
    watchers = []
    for watcher in watcher_records:
        if watcher.get("user_id"):
            watcher_user = user_lookup.get(watcher.get("user_id"))
            watchers.append({
                "id": watcher.get("user_id"),
                "label": _format_user_label(watcher_user) if watcher_user else "Unknown User",
                "email": watcher.get("email"),
            })
        elif watcher.get("email"):
            watchers.append({
                "id": None,
                "label": watcher.get("email"),
                "email": watcher.get("email"),
            })

    ticket_mention_staff_options: list[dict[str, Any]] = []
    if has_helpdesk_access or is_super_admin:
        try:
            ticket_company_id = int(ticket.get("company_id")) if ticket.get("company_id") is not None else None
        except (TypeError, ValueError):
            ticket_company_id = None
        if ticket_company_id is not None:
            for staff_user in await staff_repo.list_enabled_staff_users(ticket_company_id):
                user_id_value = staff_user.get("user_id")
                if user_id_value is None:
                    continue
                try:
                    user_id_int = int(user_id_value)
                except (TypeError, ValueError):
                    continue
                label = _format_user_label(staff_user) or str(staff_user.get("email") or "").strip()
                ticket_mention_staff_options.append({
                    "id": user_id_int,
                    "label": label,
                    "email": str(staff_user.get("email") or "").strip(),
                })

    # Get ticket attachments
    attachment_records: list[Mapping[str, Any]] = []
    try:
        if has_helpdesk_access or is_super_admin:
            attachment_records = await attachments_repo.list_attachments(ticket_id)
        else:
            attachment_records = await attachments_repo.list_attachments(
                ticket_id, access_levels=("open", "closed")
            )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to load ticket attachments", ticket_id=ticket_id, error=str(exc))
        attachment_records = []

    formatted_attachments: list[dict[str, Any]] = []
    for attachment in attachment_records:
        uploaded_at = attachment.get("uploaded_at")
        uploaded_iso = _format_attachment_uploaded_iso(uploaded_at)
        try:
            file_size = int(attachment.get("file_size", 0) or 0)
        except (TypeError, ValueError):
            file_size = 0

        formatted_attachments.append(
            {
                **attachment,
                "uploaded_iso": uploaded_iso,
                "file_size": file_size,
            }
        )

    # Get linked assets
    ticket_assets = await tickets_repo.list_ticket_assets(ticket_id)
    await asset_presence.apply_tray_presence(ticket_assets, id_key="asset_id", fields=("status", "last_user"))
    
    # Find relevant service statuses based on AI tag matching
    from app.services import service_status as service_status_service
    relevant_services: list[dict[str, Any]] = []
    if ticket_ai_tags:
        relevant_services = await service_status_service.find_relevant_services_for_ticket(
            ticket_ai_tags=ticket_ai_tags,
            company_id=company_numeric,
        )
    
    # Create service status lookup for consistent styling
    service_status_lookup = {entry["value"]: entry for entry in service_status_service.STATUS_DEFINITIONS}

    merged_child_tickets: list[dict[str, Any]] = []
    try:
        merged_child_tickets = await tickets_repo.list_merged_child_tickets(int(ticket_id))
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to load merged child tickets", ticket_id=ticket_id, error=str(exc))

    # Fetch linked chat room for this ticket (if matrix chat is enabled)
    ticket_chat_room: dict[str, Any] | None = None
    if settings.matrix_enabled:
        from app.repositories import chat as chat_repo
        try:
            ticket_chat_room = await chat_repo.get_room_by_ticket_id(ticket_id)
        except Exception as exc:
            log_error("Failed to load linked chat room for ticket", ticket_id=ticket_id, error=str(exc))

    from app.services import ai_text_outputs

    user_resolved_status = await tickets_service.resolve_user_resolved_status(status_definitions)
    can_mark_resolved = bool(
        has_helpdesk_access or is_super_admin or is_requester or has_company_ticket_access
    ) and status_value not in {user_resolved_status, "closed"}

    extra = {
        "title": f"Ticket {ticket_id}",
        "ai_rating_ids": await ai_text_outputs.ticket_rating_ids(ticket, viewer_id=user.get("id")),
        "ticket": {
            **ticket,
            "status_label": status_label,
            "status_badge": _PORTAL_STATUS_BADGE_MAP.get(status_value, "badge--muted"),
            "priority_label": priority_label,
            "description_html": sanitized_description.html,
            "description_has_content": sanitized_description.has_rich_content,
            "company": company_record,
            "company_name": company_name,
            "requester": requester_record,
            "requester_label": (
                _format_user_label(requester_staff_record)
                if requester_staff_record
                else (_format_user_label(requester_record) if requester_record else None)
            ),
            "assigned_user": assigned_record,
            "assigned_label": _format_user_label(assigned_record) if assigned_record else None,
            "created_iso": created_iso,
            "updated_iso": updated_iso,
            "billed_at_iso": billed_at_iso,
        },
        "assigned_user": assigned_record,
        "ticket_booking_link_url": booking_link_url,
        "ticket_booking_native": booking_native,
        "ticket_replies": timeline_entries,
        "ticket_watchers": watchers,
        "ticket_mention_staff_options": ticket_mention_staff_options,
        "ticket_attachments": formatted_attachments,
        "ticket_assets": ticket_assets,
        "ticket_status_definitions": [
            {
                "tech_status": definition.tech_status,
                "tech_label": definition.tech_label,
                "public_status": definition.public_status,
                "is_default": definition.is_default,
                "hide_from_technicians": definition.hide_from_technicians,
                "hide_from_admins": definition.hide_from_admins,
            }
            for definition in status_definitions
        ],
        "ticket_reply_default_status": reply_default_status,
        "relevant_services": relevant_services,
        "service_status_lookup": service_status_lookup,
        "matrix_chat_enabled": settings.matrix_enabled,
        "ticket_chat_room": ticket_chat_room,
        "merged_child_tickets": merged_child_tickets,
        "can_reply": bool(
            has_helpdesk_access or is_super_admin or is_requester or has_company_ticket_access
        ),
        "is_requester": is_requester,
        "is_watcher": is_watcher,
        "has_helpdesk_access": has_helpdesk_access,
        "can_mark_resolved": can_mark_resolved,
        "relevant_kb_articles": relevant_articles,
        "success_message": success_message,
        "error_message": error_message,
        "reply_error": reply_error,
        "reply_body": reply_body or "",
    }
    from app.services import ticket_custom_fields as ticket_custom_fields_service

    extra["ticket_custom_fields"] = await ticket_custom_fields_service.build_ticket_fields(
        int(ticket_id), is_super_admin=is_super_admin, is_staff=bool(has_helpdesk_access)
    )
    response = await _render_template("tickets/detail.html", request, user, extra=extra)
    response.status_code = status_code
    return response


async def _get_ticket_dashboard_reference_data() -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    expires_at = _ticket_dashboard_reference_cache.get("expires_at")
    if isinstance(expires_at, datetime) and expires_at > now:
        return {
            "modules": list(_ticket_dashboard_reference_cache.get("modules") or []),
            "companies": list(_ticket_dashboard_reference_cache.get("companies") or []),
            "technicians": list(_ticket_dashboard_reference_cache.get("technicians") or []),
            "company_lookup": dict(_ticket_dashboard_reference_cache.get("company_lookup") or {}),
            "user_lookup": dict(_ticket_dashboard_reference_cache.get("user_lookup") or {}),
        }

    async with _ticket_dashboard_reference_lock:
        expires_at = _ticket_dashboard_reference_cache.get("expires_at")
        if isinstance(expires_at, datetime) and expires_at > datetime.now(timezone.utc):
            return {
                "modules": list(_ticket_dashboard_reference_cache.get("modules") or []),
                "companies": list(_ticket_dashboard_reference_cache.get("companies") or []),
                "technicians": list(_ticket_dashboard_reference_cache.get("technicians") or []),
                "company_lookup": dict(_ticket_dashboard_reference_cache.get("company_lookup") or {}),
                "user_lookup": dict(_ticket_dashboard_reference_cache.get("user_lookup") or {}),
            }

        dashboard = await tickets_service.load_dashboard_state(
            status_filter=None,
            module_filter=None,
            limit=0,
            include_reference_data=True,
        )
        _ticket_dashboard_reference_cache.update(
            {
                "expires_at": datetime.now(timezone.utc) + timedelta(seconds=_TICKET_DASHBOARD_REFERENCE_TTL_SECONDS),
                "modules": list(dashboard.modules),
                "companies": list(dashboard.companies),
                "technicians": list(dashboard.technicians),
                "company_lookup": dict(dashboard.company_lookup),
                "user_lookup": dict(dashboard.user_lookup),
            }
        )
        return {
            "modules": list(dashboard.modules),
            "companies": list(dashboard.companies),
            "technicians": list(dashboard.technicians),
            "company_lookup": dict(dashboard.company_lookup),
            "user_lookup": dict(dashboard.user_lookup),
        }


async def _render_tickets_dashboard(
    request: Request,
    user: dict[str, Any],
    *,
    success_message: str | None = None,
    error_message: str | None = None,
    status_filter: list[str] | None = None,
    company_id: int | None = None,
    assigned_user_id: int | None = None,
    search: str | None = None,
    module_slug: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    # Load status definitions for sidebar and filter options (no ticket rows needed)
    dashboard = await tickets_service.load_dashboard_state(
        status_filter=None,
        module_filter=None,
        limit=0,
        include_reference_data=False,
    )
    # Global status counts for the sidebar stats (fast GROUP BY query)
    global_status_counts: dict[str, int] = await tickets_repo.count_tickets_by_status()

    tickets: list[dict[str, Any]] = []
    ticket_total = 0
    ticket_time_lookup: dict[int, dict[str, Any]] = {}
    ticket_automation_filter_lookup: dict[int, dict[str, Any]] = {}
    ticket_autoload = True

    if tickets:
        ticket_ids = [int(t.get("id")) for t in tickets if t.get("id") is not None]
        ticket_time_lookup = await tickets_repo.get_time_totals_by_ticket_ids(ticket_ids)
        ticket_automation_filter_lookup = await tickets_repo.get_automation_filter_context_by_ticket_ids(ticket_ids)

    reference_data = await _get_ticket_dashboard_reference_data()

    # Build the initial dashboard API endpoint URL with active filter params
    _dashboard_params: list[str] = []
    if status_filter:
        for s in status_filter:
            _dashboard_params.append(f"status={s}")
    if company_id is not None:
        _dashboard_params.append(f"companyId={company_id}")
    if assigned_user_id is not None:
        _dashboard_params.append(f"assignedUserId={assigned_user_id}")
    if search:
        from urllib.parse import quote as _url_quote
        _dashboard_params.append(f"search={_url_quote(search, safe='')}")
    if module_slug:
        _dashboard_params.append(f"module={module_slug}")
    dashboard_endpoint = "/api/tickets/dashboard"
    if _dashboard_params:
        dashboard_endpoint = f"{dashboard_endpoint}?{'&'.join(_dashboard_params)}"

    selectable_status_definitions = [
        definition
        for definition in dashboard.status_definitions
        if (bool(user.get("is_super_admin")) and not definition.hide_from_admins) or (not bool(user.get("is_super_admin")) and not definition.hide_from_technicians)
    ]
    def _status_definition_payload(definition: tickets_service.TicketStatusDefinition) -> dict[str, Any]:
        return {
            "tech_status": definition.tech_status,
            "tech_label": definition.tech_label,
            "public_status": definition.public_status,
            "is_default": definition.is_default,
            "hide_from_technicians": definition.hide_from_technicians,
            "hide_from_admins": definition.hide_from_admins,
        }

    status_definitions_payload = [
        _status_definition_payload(definition)
        for definition in selectable_status_definitions
    ]
    filter_status_definitions_payload = [
        _status_definition_payload(definition)
        for definition in dashboard.status_definitions
    ]
    status_label_map = {
        definition.tech_status: definition.tech_label for definition in dashboard.status_definitions
    }
    public_status_map = {
        definition.tech_status: definition.public_status for definition in dashboard.status_definitions
    }
    reply_default_status = next(
        (definition.tech_status for definition in selectable_status_definitions if definition.is_default),
        None,
    )
    if not reply_default_status:
        reply_default_status = (
            "pending"
            if "pending" in dashboard.available_statuses
            else (dashboard.available_statuses[0] if dashboard.available_statuses else "open")
        )
    labour_types = await labour_types_service.list_labour_types()
    from app.repositories import ticket_canned_responses as canned_responses_repo

    if await _is_helpdesk_technician(user, request):
        ticket_canned_responses = await canned_responses_repo.list_responses()
    else:
        ticket_canned_responses = []
    from app.services import ticket_custom_fields as ticket_custom_fields_service

    ticket_custom_columns = await ticket_custom_fields_service.list_columns(
        is_super_admin=bool(user.get("is_super_admin")), is_staff=True
    )
    ticket_custom_values = await ticket_custom_fields_service.list_values(
        [ticket.get("id") for ticket in tickets], ticket_custom_columns
    )
    extra = {
        "title": "Ticketing workspace",
        "tickets": tickets,
        "ticket_custom_columns": ticket_custom_columns,
        "ticket_custom_values": ticket_custom_values,
        "ticket_total": ticket_total,
        "ticket_status_counts": global_status_counts,
        "ticket_available_statuses": dashboard.available_statuses,
        "ticket_status_definitions": status_definitions_payload,
        "ticket_filter_status_definitions": filter_status_definitions_payload,
        # Status visibility only controls ticket editing.  The configuration
        # editor must retain every definition so saving it cannot implicitly
        # delete statuses hidden from the current admin.
        "ticket_status_configuration_definitions": filter_status_definitions_payload,
        "ticket_status_label_map": status_label_map,
        "ticket_public_status_map": public_status_map,
        "ticket_reply_default_status": reply_default_status,
        "ticket_modules": reference_data["modules"],
        "ticket_company_options": reference_data["companies"],
        "ticket_user_options": reference_data["technicians"],
        "ticket_company_lookup": reference_data["company_lookup"],
        "ticket_user_lookup": reference_data["user_lookup"],
        "ticket_labour_types": labour_types,
        "ticket_canned_responses": ticket_canned_responses,
        "ticket_time_lookup": ticket_time_lookup,
        "ticket_automation_filter_lookup": ticket_automation_filter_lookup,
        "ticket_dashboard_now": datetime.now(timezone.utc),
        "can_bulk_delete_tickets": bool(user.get("is_super_admin")),
        "next_ticket_number": await site_settings_repo.get_next_ticket_number(),
        "success_message": success_message,
        "error_message": error_message,
        "ticket_dashboard_endpoint": dashboard_endpoint,
        "ticket_refresh_topics": ["tickets"],
        "ticket_autoload": ticket_autoload,
        "ticket_initial_status_filter": status_filter or [],
    }
    response = await _render_template("admin/tickets.html", request, user, extra=extra)
    response.status_code = status_code
    return response


_RELATIONSHIP_LABELS = {
    "DIRECT_MATCH": "Direct match",
    "DUPLICATE": "Duplicate",
    "FOLLOW_UP": "Follow-up",
    "KNOWN_ISSUE": "Known issue",
    "PARENT_CHILD": "Parent / child",
    "RELATED": "Related",
    "SUPPORTING": "Supporting evidence",
}


def _relationship_confidence_band(value: Any) -> str:
    try:
        score = float(value or 0)
    except (TypeError, ValueError):
        score = 0
    if score >= 0.85:
        return "High confidence"
    if score >= 0.65:
        return "Medium confidence"
    return "Low confidence"


async def _load_ticket_stored_related_items(
    ticket_id: int,
    *,
    user: Mapping[str, Any],
    memberships: Sequence[Mapping[str, Any]],
    limit: int = 12,
) -> list[dict[str, Any]]:
    try:
        document = await rag_index_repo.get_document_by_source(
            "tickets",
            str(ticket_id),
            rag_index_service.embedding_model(),
        )
        if not document:
            return []
        evidence_rows = await rag_relationship_repo.list_relationship_evidence(
            int(document["id"]),
            limit=limit,
            ticket_id=ticket_id,
            user_id=int(user.get("id") or 0),
        )
    except Exception as exc:  # pragma: no cover - defensive UI fallback
        log_error("Failed to load stored ticket related content", ticket_id=ticket_id, error=str(exc))
        return []

    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for row in evidence_rows:
        relationship_type = str(row.get("relationship_type") or "RELATED")
        feedback = {
            "relationship_id": row.get("relationship_id"),
            "my_rating": row.get("my_rating"),
        }
        if not bool(row.get("target_available")):
            items.append({
                **feedback,
                "available": False,
                "relationship_label": _RELATIONSHIP_LABELS.get(relationship_type, "Related"),
                "confidence_band": _relationship_confidence_band(row.get("confidence")),
                "label": "Related target is unavailable or has been deleted",
            })
            continue
        try:
            permission_scope = json.loads(str(row.get("permission_scope_json") or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            permission_scope = {}
        if not can_access_candidate(
            {"permission_scope": permission_scope}, user=user, memberships=memberships
        ):
            continue
        source_type = str(row.get("source_type") or "").strip()
        source_id = row.get("source_id")
        if source_type == "tickets":
            try:
                if int(source_id) == ticket_id:
                    continue
            except (TypeError, ValueError):
                source_id = None
        try:
            metadata = json.loads(str(row.get("metadata_json") or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            metadata = {}
        url = canonical_source_url(
            source_type, source_id, metadata=metadata, supplied_url=row.get("url")
        )
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        label = str(row.get("title") or f"{source_type.title()} {source_id}").strip()[:180]
        reason = str(row.get("reason") or row.get("supporting_excerpt") or "").strip()[:300]
        items.append({
            **feedback,
            "available": True,
            "type": source_type,
            "label": label,
            "url": url,
            "relationship_type": relationship_type,
            "relationship_label": _RELATIONSHIP_LABELS.get(relationship_type, "Related"),
            "confidence_band": _relationship_confidence_band(row.get("confidence")),
            "score": round(float(row.get("relevance_score") or 0) * 100),
            "reason": reason,
        })
    return items


def _format_ticket_requester_phone(phone_number: Any) -> str | None:
    digits = re.sub(r"\D+", "", str(phone_number or ""))
    if not digits:
        return None
    if digits.startswith("61") and len(digits) == 11:
        digits = f"0{digits[2:]}"
    if len(digits) == 10:
        return f"{digits[:4]} {digits[4:7]} {digits[7:]}"
    if len(digits) == 11:
        return f"{digits[:5]} {digits[5:8]} {digits[8:]}"
    return str(phone_number or "").strip() or None


async def _ticket_remote_control_providers(
    request: Request, user: dict[str, Any], ticket: Mapping[str, Any]
) -> list[dict[str, str]]:
    """RustDesk / MeshCentral buttons for the ticket's linked assets."""

    if not _feature_pack_available("rmm"):
        return []
    from app.features.rmm import remote_control_routes

    try:
        return await remote_control_routes.providers_for_company(request, user, ticket.get("company_id"))
    except RuntimeError as exc:
        if "not initialised" not in str(exc):
            raise
        return []


async def _render_ticket_detail(
    request: Request,
    user: dict[str, Any],
    *,
    ticket_id: int,
    success_message: str | None = None,
    error_message: str | None = None,
    reply_error: str | None = None,
    reply_body: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")

    from app.repositories import approval_matrix as approval_matrix_repo
    try:
        ticket_approval_workflow = await approval_matrix_repo.get_ticket_workflow(ticket_id)
    except RuntimeError as exc:
        if "not initialised" not in str(exc):
            raise
        ticket_approval_workflow = None

    try:
        from app.services.sms_gate import ticket_replies as sms_ticket_replies

        ticket_reply_sms = await sms_ticket_replies.reply_sms_option(ticket)
    except Exception as exc:  # pragma: no cover - the reply box works without SMS
        log_error("Unable to work out the SMS option for the reply box", ticket_id=ticket_id, error_type=type(exc).__name__)
        ticket_reply_sms = None
    try:
        ticket_reply_sms_statuses = await sms_ticket_replies.reply_sms_statuses(ticket_id)
    except Exception as exc:  # pragma: no cover - the timeline works without SMS status
        log_error("Unable to load SMS delivery status for ticket replies", ticket_id=ticket_id, error_type=type(exc).__name__)
        ticket_reply_sms_statuses = {}

    sanitized_description = sanitize_rich_text(str(ticket.get("description") or ""))
    ticket = {
        **ticket,
        "description_html": sanitized_description.html,
        "description_text": sanitized_description.text_content,
    }
    from app.services import slas as sla_service
    ticket_sla = (await sla_service.statuses_for_tickets([ticket_id])).get(
        ticket_id,
        {"state": "not_applicable", "label": "No SLA"},
    )
    ticket_business_hours: dict[str, Any] | None = None
    ticket_deferred_automations: list[dict[str, Any]] = []
    try:
        from app.repositories import business_hours as business_hours_repo
        from app.services import business_hours as business_hours_service

        if ticket.get("company_id"):
            ticket_business_hours = await business_hours_service.status_for_company(
                int(ticket["company_id"])
            )
        ticket_deferred_automations = (
            await business_hours_repo.list_pending_deferred_runs_for_ticket(ticket_id)
        )
    except Exception as exc:  # pragma: no cover - business hours must not break the page
        log_error("Failed to load ticket business hours", ticket_id=ticket_id, error=str(exc))

    replies = await tickets_repo.list_replies(ticket_id)
    split_replies = await tickets_repo.list_split_replies_for_original(ticket_id)
    replies = [*replies, *split_replies]
    watchers = await tickets_repo.list_watchers(ticket_id)
    from app.services import ticket_shipment_tracking as shipment_watch_service

    shipment_watch = await shipment_watch_service.get_watch_for_ticket(ticket_id)

    related_user_ids: set[int] = set()
    for key in ("assigned_user_id", "requester_id"):
        value = ticket.get(key)
        if value:
            try:
                related_user_ids.add(int(value))
            except (TypeError, ValueError):
                continue
    for reply in replies:
        author_id = reply.get("author_id")
        if author_id:
            related_user_ids.add(int(author_id))
    for watcher in watchers:
        watcher_user_id = watcher.get("user_id")
        if watcher_user_id:
            related_user_ids.add(int(watcher_user_id))

    user_lookup: dict[int, dict[str, Any]] = {}
    if related_user_ids:
        lookup_results = await asyncio.gather(
            *(user_repo.get_user_by_id(user_id) for user_id in related_user_ids)
        )
        for record in lookup_results:
            if record and record.get("id") is not None:
                try:
                    identifier = int(record["id"])
                except (TypeError, ValueError):
                    continue
                user_lookup[identifier] = record

    company: dict[str, Any] | None = None
    ticket_company_id: int | None = None
    company_id_value = ticket.get("company_id")
    if company_id_value is not None:
        try:
            ticket_company_id = int(company_id_value)
        except (TypeError, ValueError):
            ticket_company_id = None
        else:
            company = await company_repo.get_company_by_id(ticket_company_id)

    modules = await modules_service.list_modules()

    module_info: dict[str, Any] | None = None
    module_slug = ticket.get("module_slug")
    if module_slug:
        for module in modules:
            if module.get("slug") == module_slug:
                module_info = module
                break

    tactical_module = next((module for module in modules if module.get("slug") == "tacticalrmm"), None)
    tactical_base_url = ""
    if tactical_module:
        tactical_settings = tactical_module.get("settings") or {}
        if isinstance(tactical_settings, Mapping):
            base_rmm_url = str(
                tactical_settings.get("base_rmm_url")
                or tactical_settings.get("base_url")
                or ""
            ).strip()
            if base_rmm_url:
                tactical_base_url = base_rmm_url.rstrip("/")

    hudu_module = next((module for module in modules if module.get("slug") == "hudu"), None)
    hudu_base_url = ""
    hudu_company_url = ""
    if hudu_module and hudu_module.get("enabled"):
        hudu_settings = hudu_module.get("settings") or {}
        if isinstance(hudu_settings, Mapping):
            hudu_base_url = str(hudu_settings.get("base_url") or "").strip().rstrip("/")
        if hudu_base_url and company and company.get("hudu_id"):
            from app.services import hudu as hudu_service
            from app.services.hudu import HuduConfigurationError
            try:
                hudu_company_url = await hudu_service.get_company_url(str(company["hudu_id"])) or ""
            except HuduConfigurationError:
                # Hudu not configured - fall back to constructing URL from base_url
                hudu_company_url = f"{hudu_base_url}/companies/{company['hudu_id']}"
            except Exception as _exc:
                log_error(
                    "Failed to resolve Hudu company URL, using fallback",
                    company_id=ticket_company_id,
                    hudu_id=company.get("hudu_id"),
                    error=str(_exc),
                )
                hudu_company_url = f"{hudu_base_url}/companies/{company['hudu_id']}"

    # Resolve Solidtime project link / timer URL for the top-right action menu.
    solidtime_links: dict[str, Any] = {
        "enabled": False,
        "project_url": "",
        "timer_url": "",
        "project_id": "",
        "organization_id": "",
        "last_synced_at": None,
        "sync_status": "",
    }
    try:
        from app.services import solidtime as _solidtime_service

        solidtime_links = await _solidtime_service.get_ticket_links(int(ticket_id))
    except Exception as _exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to resolve Solidtime ticket links",
            ticket_id=ticket_id,
            error=str(_exc),
        )

    ordered_replies = sorted(
        replies,
        key=lambda item: item.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    # Per-recipient delivery counts so the delivery-status badge in the admin
    # ticket detail can be rendered as a click trigger when the email had
    # more than one recipient (To/CC/BCC).
    from app.services import email_recipients as _email_recipients_svc

    admin_reply_recipient_counts: dict[int, int] = {}
    try:
        _admin_reply_ids = [r.get("id") for r in ordered_replies if r.get("id") is not None]
        admin_reply_recipient_counts = await _email_recipients_svc.get_recipient_count_map(_admin_reply_ids)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to load per-reply recipient counts (admin)", error=str(exc))
        admin_reply_recipient_counts = {}

    # Fetch call recordings linked to this ticket
    from app.repositories import call_recordings as call_recordings_repo
    from app.repositories import ticket_canned_responses as canned_responses_repo
    call_recordings = await call_recordings_repo.list_ticket_call_recordings(ticket_id)

    attachment_records: list[Mapping[str, Any]] = []
    try:
        attachment_records = await attachments_repo.list_attachments(ticket_id)
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error(
            "Failed to load ticket attachments",
            ticket_id=ticket_id,
            error=str(exc),
        )
        attachment_records = []

    formatted_attachments: list[dict[str, Any]] = []
    for attachment in attachment_records:
        uploaded_at = attachment.get("uploaded_at")
        uploaded_iso = _format_attachment_uploaded_iso(uploaded_at)
        try:
            file_size = int(attachment.get("file_size", 0) or 0)
        except (TypeError, ValueError):
            file_size = 0

        formatted_attachments.append(
            {
                **attachment,
                "uploaded_iso": uploaded_iso,
                "file_size": file_size,
            }
        )

    attachments_by_reply: dict[int, list[dict[str, Any]]] = {}
    for formatted in sorted(formatted_attachments, key=lambda item: item.get("id") or 0):
        linked_reply_id = formatted.get("reply_id")
        if linked_reply_id is not None:
            attachments_by_reply.setdefault(int(linked_reply_id), []).append(formatted)

    total_billable_minutes = 0
    total_non_billable_minutes = 0
    enriched_replies: list[dict[str, Any]] = []
    for reply in ordered_replies:
        author_id = reply.get("author_id")
        author = user_lookup.get(author_id) if author_id else None
        sanitized_reply = sanitize_rich_text(str(reply.get("body") or ""))
        minutes_value = reply.get("minutes_spent")
        minutes_spent = minutes_value if isinstance(minutes_value, int) and minutes_value >= 0 else None
        billable_flag = bool(reply.get("is_billable"))
        if minutes_spent is not None:
            if billable_flag:
                total_billable_minutes += minutes_spent
            else:
                total_non_billable_minutes += minutes_spent
        labour_type_name = str(reply.get("labour_type_name") or "").strip() or None
        time_summary = tickets_service.format_reply_time_summary(
            minutes_spent,
            billable_flag,
            labour_type_name,
        )
        
        # Get email tracking status if available
        email_tracking_id = reply.get("email_tracking_id")
        email_opened_at = reply.get("email_opened_at")
        email_open_count = reply.get("email_open_count", 0)
        email_sent_at = reply.get("email_sent_at")
        email_delivered_at = reply.get("email_delivered_at")
        email_bounced_at = reply.get("email_bounced_at")
        smtp2go_message_id = reply.get("smtp2go_message_id")
        
        has_tracking = email_tracking_id is not None or smtp2go_message_id is not None
        is_email_opened = email_opened_at is not None
        is_email_delivered = email_delivered_at is not None
        is_email_bounced = email_bounced_at is not None
        try:
            recipient_count_for_reply = int(admin_reply_recipient_counts.get(int(reply.get("id")), 0))
        except (TypeError, ValueError):
            recipient_count_for_reply = 0

        enriched_replies.append(
            {
                **reply,
                "author": author,
                "body": sanitized_reply.html,
                "text_body": sanitized_reply.text_content,
                "minutes_spent": minutes_spent,
                "is_billable": billable_flag,
                "time_summary": time_summary,
                "labour_type_name": labour_type_name,
                "email_tracking_id": email_tracking_id,
                "email_sent_at": email_sent_at,
                "email_opened_at": email_opened_at,
                "email_open_count": email_open_count,
                "email_delivered_at": email_delivered_at,
                "email_bounced_at": email_bounced_at,
                "smtp2go_message_id": smtp2go_message_id,
                "has_email_tracking": has_tracking,
                "is_email_opened": is_email_opened,
                "is_email_delivered": is_email_delivered,
                "is_email_bounced": is_email_bounced,
                "recipient_count": recipient_count_for_reply,
                "attachments": attachments_by_reply.get(int(reply["id"]), []) if reply.get("id") is not None else [],
                "is_split_hidden": bool(reply.get("is_split_hidden")),
                "split_to_ticket_id": reply.get("split_to_ticket_id"),
                "split_to_ticket_number": reply.get("split_to_ticket_number"),
            }
        )
    
    # Process call recordings
    enriched_recordings: list[dict[str, Any]] = []
    for recording in call_recordings:
        minutes_value = recording.get("minutes_spent")
        minutes_spent = minutes_value if isinstance(minutes_value, int) and minutes_value >= 0 else None
        billable_flag = bool(recording.get("is_billable"))
        if minutes_spent is not None:
            if billable_flag:
                total_billable_minutes += minutes_spent
            else:
                total_non_billable_minutes += minutes_spent
        labour_type_name = str(recording.get("labour_type_name") or "").strip() or None
        time_summary = tickets_service.format_reply_time_summary(
            minutes_spent,
            billable_flag,
            labour_type_name,
        )
        
        # Format caller/callee information
        caller_name = None
        if recording.get("caller_first_name") or recording.get("caller_last_name"):
            caller_name = f"{recording.get('caller_first_name', '')} {recording.get('caller_last_name', '')}".strip()
        elif recording.get("caller_number"):
            caller_name = recording.get("caller_number")
        
        callee_name = None
        if recording.get("callee_first_name") or recording.get("callee_last_name"):
            callee_name = f"{recording.get('callee_first_name', '')} {recording.get('callee_last_name', '')}".strip()
        elif recording.get("callee_number"):
            callee_name = recording.get("callee_number")
        
        enriched_recordings.append(
            {
                **recording,
                "call_date": _timeline_utc(recording.get("call_date")) or recording.get("call_date"),
                "caller_name": caller_name,
                "callee_name": callee_name,
                "minutes_spent": minutes_spent,
                "is_billable": billable_flag,
                "time_summary": time_summary,
                "labour_type_name": labour_type_name,
            }
        )

    enriched_watchers: list[dict[str, Any]] = []
    for watcher in watchers:
        watcher_user = user_lookup.get(watcher.get("user_id"))
        enriched_watchers.append({**watcher, "user": watcher_user})

    assigned_user = user_lookup.get(ticket.get("assigned_user_id"))
    ticket_booking_link_url = tickets_service.build_booking_link_url(
        assigned_user.get("booking_link_url") if assigned_user else None,
        ticket_id=ticket.get("id"),
        ticket_number=ticket.get("ticket_number") or ticket.get("id"),
        ticket_subject=ticket.get("subject"),
        user_name=_format_booking_requester_name(user),
        user_email=str(user.get("email") or ""),
        user_phone=str(user.get("mobile_phone") or ""),
        ticket_url=str(request.url),
    )
    ticket_booking_link_url, ticket_booking_native = await booking_links_service.page_booking_url(
        ticket, external_url=ticket_booking_link_url
    )

    from app.services import tray as tray_service

    timeline_entries = sorted(
        [
            *(
                {
                    **reply,
                    "type": "reply",
                    "is_ai": tray_service.is_troubleshoot_agent_reply(reply),
                }
                for reply in enriched_replies
            ),
            *({**recording, "type": "call_recording"} for recording in enriched_recordings),
        ],
        key=lambda item: _timeline_utc(
            item.get("call_date")
            if item.get("type") == "call_recording"
            else item.get("created_at")
        )
        or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    labour_types = await labour_types_service.list_labour_types()

    status_definitions = await tickets_service.list_status_definitions()
    selectable_status_definitions = [
        definition
        for definition in status_definitions
        if (bool(user.get("is_super_admin")) and not definition.hide_from_admins) or (not bool(user.get("is_super_admin")) and not definition.hide_from_technicians)
    ]
    status_label_map = {definition.tech_status: definition.tech_label for definition in status_definitions}
    public_status_map = {definition.tech_status: definition.public_status for definition in status_definitions}
    available_statuses = [definition.tech_status for definition in selectable_status_definitions]
    reply_default_status = next((definition.tech_status for definition in selectable_status_definitions if definition.is_default), None)
    if not reply_default_status:
        reply_default_status = "pending" if "pending" in available_statuses else (available_statuses[0] if available_statuses else "open")
    ticket_status_slug = ticket.get("status") or "open"
    if ticket_status_slug not in available_statuses:
        available_statuses.append(ticket_status_slug)

    companies = await company_repo.list_companies()
    technician_users = await membership_repo.list_users_with_permission(
        tickets_service.TICKET_ASSIGNEE_PERMISSION_KEY
    )
    requester_options: list[dict[str, Any]] = []
    enabled_staff: list[dict[str, Any]] = []
    watcher_staff_options: list[dict[str, Any]] = []
    if ticket_company_id is not None:
        requester_options = await staff_repo.list_ticket_requester_options(
            ticket_company_id,
            current_staff_id=ticket.get("requester_staff_id"),
            current_user_id=ticket.get("requester_id"),
        )
        enabled_staff = await staff_repo.list_enabled_staff_users(ticket_company_id)
        watcher_staff_options = [
            option for option in enabled_staff if not is_onmicrosoft_address(option.get("email"))
        ]

    try:
        ticket_approval_configurations = (
            await approval_matrix_repo.list_configurations(ticket_company_id)
            if ticket_company_id is not None else []
        )
    except RuntimeError as exc:
        if "not initialised" not in str(exc):
            raise
        ticket_approval_configurations = []


    ticket_mention_staff_options = [
        {
            "id": int(option.get("user_id")),
            "label": _format_user_label(option) or str(option.get("email") or "").strip(),
            "email": str(option.get("email") or "").strip(),
        }
        for option in enabled_staff
        if option.get("user_id") is not None
    ]

    current_requester_id = ticket.get("requester_id")
    if isinstance(current_requester_id, int):
        existing_ids = {
            int(option.get("id"))
            for option in requester_options
            if option.get("id") is not None
        }
        if current_requester_id not in existing_ids:
            current_requester = user_lookup.get(current_requester_id)
            if current_requester:
                requester_options.append(current_requester)

        def _requester_sort_key(record: dict[str, Any]) -> tuple[str, int]:
            email_value = str(record.get("email") or "").lower()
            identifier = record.get("id")
            try:
                identifier_int = int(identifier)
            except (TypeError, ValueError):
                identifier_int = 0
            return email_value, identifier_int

        requester_options.sort(key=_requester_sort_key)

    ticket_requester_phone_display: str | None = None
    ticket_requester_landline_display: str | None = None
    requester_staff_id = ticket.get("requester_staff_id")
    requester_user_id = ticket.get("requester_id")
    def _same_identifier(left: Any, right: Any) -> bool:
        if left is None or right is None:
            return False
        try:
            return int(left) == int(right)
        except (TypeError, ValueError):
            return str(left) == str(right)

    for requester_option in requester_options:
        if (
            _same_identifier(requester_option.get("staff_id"), requester_staff_id)
            or _same_identifier(requester_option.get("user_id"), requester_user_id)
            or _same_identifier(requester_option.get("id"), requester_user_id)
        ):
            ticket_requester_phone_display = _format_ticket_requester_phone(
                requester_option.get("mobile_phone")
            )
            ticket_requester_landline_display = _format_ticket_requester_phone(
                requester_option.get("landline_phone")
            )
            break
    if ticket_requester_phone_display is None:
        requester_record = user_lookup.get(ticket.get("requester_id"))
        if requester_record:
            ticket_requester_phone_display = _format_ticket_requester_phone(
                requester_record.get("mobile_phone")
            )
    ticket_company_phone_display = _format_ticket_requester_phone(
        company.get("phone") if company else None
    )
    ticket_requester_lookup_name = ""
    ticket_requester_email: str | None = None
    for requester_option in requester_options:
        if (_same_identifier(requester_option.get("staff_id"), requester_staff_id)
                or _same_identifier(requester_option.get("user_id"), requester_user_id)
                or _same_identifier(requester_option.get("id"), requester_user_id)):
            ticket_requester_lookup_name = " ".join(filter(None, (
                str(requester_option.get("first_name") or "").strip(),
                str(requester_option.get("last_name") or "").strip(),
            )))
            ticket_requester_email = requester_option.get("email")
            break
    if not ticket_requester_email:
        requester_record = user_lookup.get(requester_user_id)
        if requester_record:
            ticket_requester_email = requester_record.get("email")
    ticket_blocked_reply_recipients = await tickets_service.blocked_reply_recipients(
        ticket_requester_email,
        enriched_watchers,
    )

    default_priorities = ["urgent", "high", "normal", "low"]
    current_priority = str(ticket.get("priority") or "normal")
    seen_priorities: set[str] = set()
    priority_options: list[str] = []
    for option in [*default_priorities, current_priority]:
        option_str = str(option)
        normalised = option_str.lower()
        if normalised in seen_priorities:
            continue
        seen_priorities.add(normalised)
        priority_options.append(option_str)

    ticket_assets = await tickets_repo.list_ticket_assets(ticket_id)
    # Without Tactical RMM its synced status (e.g. "overdue") never refreshes.
    await asset_presence.apply_tray_presence(ticket_assets, id_key="asset_id", fields=("status", "last_user"))
    ticket_suggested_assets = await tickets_repo.list_ticket_suggested_assets(ticket_id)
    asset_selection: list[int] = []
    for linked in ticket_assets:
        asset_id = linked.get("asset_id")
        try:
            asset_selection.append(int(asset_id))
        except (TypeError, ValueError):
            continue

    remote_control_providers = await _ticket_remote_control_providers(request, user, ticket)
    # Each linked asset's RMM agent ("connected" / "offline"); RustDesk and
    # MeshCentral show only for assets that have one.
    ticket_rmm_agent_states: dict[str, str] = {}
    if remote_control_providers and ticket.get("company_id") is not None:
        from app.features.rmm import routes as rmm_routes

        ticket_rmm_agent_states = {
            str(asset_id): state
            for asset_id, state in (await rmm_routes.company_agent_states(int(ticket["company_id"]))).items()
        }

    serialisable_ticket_assets: list[dict[str, Any]] = []
    for asset in ticket_assets:
        if not isinstance(asset, Mapping):
            continue
        asset_identifier = asset.get("asset_id")
        serialisable_ticket_assets.append(
            {
                "id": asset_identifier,
                "asset_id": asset_identifier,
                "name": str(asset.get("name") or "").strip() or (f"Asset {asset_identifier}" if asset_identifier else "Asset"),
                "serial_number": (str(asset.get("serial_number") or "").strip() or None),
                "status": (str(asset.get("status") or "").strip() or None),
                "last_user": (str(asset.get("last_user") or "").strip() or None),
                "tactical_asset_id": (str(asset.get("tactical_asset_id") or "").strip() or None),
                "tray_device_uid": (str(asset.get("tray_device_uid") or "").strip() or None),
            }
        )

    asset_options: list[dict[str, Any]] = []
    if ticket_company_id is not None:
        company_assets = await assets_repo.list_company_assets(ticket_company_id)
        company_asset_ids: list[int] = []
        for asset_row in company_assets:
            try:
                company_asset_ids.append(int(asset_row.get("id")))
            except (AttributeError, TypeError, ValueError):
                continue
        from app.repositories import tray as tray_repo

        tray_devices_by_asset = await tray_repo.list_active_devices_by_asset_ids(company_asset_ids)
        await asset_presence.apply_tray_presence(
            company_assets, fields=("status", "last_user"), devices=tray_devices_by_asset,
        )

        def _format_asset_label(asset_row: Mapping[str, Any]) -> str:
            asset_name = str(asset_row.get("name") or "").strip() or "Asset"
            serial_value = str(asset_row.get("serial_number") or "").strip()
            status_value = str(asset_row.get("status") or "").strip()
            parts = [asset_name]
            if serial_value:
                parts.append(f"SN {serial_value}")
            if status_value:
                parts.append(status_value.title())
            return " · ".join(parts)

        for asset_row in company_assets:
            asset_id = asset_row.get("id")
            if asset_id is None:
                continue
            try:
                asset_id_int = int(asset_id)
            except (TypeError, ValueError):
                continue
            tray_device = tray_devices_by_asset.get(asset_id_int)
            asset_options.append(
                {
                    "id": asset_id_int,
                    "label": _format_asset_label(asset_row),
                    "name": str(asset_row.get("name") or "").strip() or f"Asset {asset_id_int}",
                    "serial_number": str(asset_row.get("serial_number") or "").strip() or None,
                    "status": str(asset_row.get("status") or "").strip() or None,
                    "last_user": str(asset_row.get("last_user") or "").strip() or None,
                    "tactical_asset_id": str(asset_row.get("tactical_asset_id") or "").strip() or None,
                    "tray_device_uid": (
                        str((tray_device or {}).get("device_uid") or asset_row.get("tray_device_uid") or "").strip()
                        or None
                    ),
                }
            )

    asset_options.sort(key=lambda option: option["label"].lower())

    ticket_related_items = await _load_ticket_stored_related_items(
        ticket_id,
        user=user,
        memberships=getattr(request.state, "available_companies", None) or [],
    )
    ticket_expenses = await expenses_repo.list_expenses(ticket_id)
    ticket_canned_responses = await canned_responses_repo.list_responses()
    ticket_expense_total = sum(Decimal(str(expense.get("amount") or 0)) for expense in ticket_expenses)

    # Find relevant knowledge base articles based on AI tag matching
    relevant_articles: list[dict[str, Any]] = []
    ticket_ai_tags = ticket.get("ai_tags") or []
    if ticket_ai_tags:
        min_matching_tags = settings.ai_tag_threshold
        relevant_articles = await knowledge_base_repo.find_relevant_articles_for_ticket(
            ticket_ai_tags=ticket_ai_tags,
            min_matching_tags=min_matching_tags,
        )

    # Find relevant service statuses based on AI tag matching
    from app.services import service_status as service_status_service
    relevant_services: list[dict[str, Any]] = []
    if ticket_ai_tags:
        relevant_services = await service_status_service.find_relevant_services_for_ticket(
            ticket_ai_tags=ticket_ai_tags,
            company_id=ticket_company_id,
        )
    
    # Create service status lookup for consistent styling
    service_status_lookup = {entry["value"]: entry for entry in service_status_service.STATUS_DEFINITIONS}

    merged_child_tickets: list[dict[str, Any]] = []
    try:
        merged_child_tickets = await tickets_repo.list_merged_child_tickets(int(ticket_id))
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to load merged child tickets", ticket_id=ticket_id, error=str(exc))

    # Fetch linked chat room for this ticket (if matrix chat is enabled)
    ticket_chat_room: dict[str, Any] | None = None
    if settings.matrix_enabled:
        from app.repositories import chat as chat_repo
        try:
            ticket_chat_room = await chat_repo.get_room_by_ticket_id(ticket_id)
        except Exception as exc:
            log_error("Failed to load linked chat room for ticket", ticket_id=ticket_id, error=str(exc))

    from app.services import ai_consent, ticket_reply_suggestions, ticket_writing

    ticket_ai_opted_out = not await ai_consent.is_ai_allowed_for_ticket(ticket)
    ticket_mood = None
    try:
        from app.services import ticket_risk

        ticket_mood = await ticket_risk.current_mood(ticket, replies)
    except Exception as exc:  # the page opens without it
        log_error("Failed to load the customer's mood", ticket_id=ticket_id, error=str(exc))
    ticket_triage_view = None
    if not ticket_ai_opted_out:
        try:
            from app.services import ticket_triage

            ticket_triage_view = await ticket_triage.present(ticket)
        except Exception as exc:
            log_error("Failed to load ticket AI triage", ticket_id=ticket_id, error=str(exc))
    from app.services import ai_text_outputs

    extra = {
        "title": f"Ticket #{ticket_id}",
        "ai_rating_ids": await ai_text_outputs.ticket_rating_ids(ticket, viewer_id=user.get("id")),
        "ticket": ticket,
        "ticket_sla": ticket_sla,
        "ticket_business_hours": ticket_business_hours,
        "ticket_deferred_automations": ticket_deferred_automations,
        "ticket_company": company,
        "ticket_module": module_info,
        "ticket_assigned_user": assigned_user,
        "ticket_booking_link_url": ticket_booking_link_url,
        "ticket_booking_native": ticket_booking_native,
        "ticket_requester": user_lookup.get(ticket.get("requester_id")),
        "ticket_replies": enriched_replies,
        "ticket_call_recordings": enriched_recordings,
        "ticket_timeline_entries": timeline_entries,
        "ticket_watchers": enriched_watchers,
        "ticket_shipment_watch": shipment_watch,
        "ticket_attachments": formatted_attachments,
        "ticket_expenses": ticket_expenses,
        "ticket_canned_responses": ticket_canned_responses,
        "ticket_expense_total": ticket_expense_total,
        "ticket_related_auto_scan": False,
        "ticket_related_items": ticket_related_items,
        "ticket_suggest_reply_available": not ticket_ai_opted_out,
        "ticket_reply_kinds": ticket_reply_suggestions.REPLY_KINDS,
        "ticket_reply_tones": ticket_reply_suggestions.TONES,
        "ticket_text_changes": ticket_writing.CHANGES,
        "ticket_text_languages": ticket_writing.LANGUAGES,
        "ticket_triage": ticket_triage_view,
        "ticket_mood": ticket_mood,
        "ticket_labour_types": labour_types,
        "ticket_billable_minutes": total_billable_minutes,
        "ticket_non_billable_minutes": total_non_billable_minutes,
        "ticket_available_statuses": available_statuses,
        "ticket_selectable_status_values": [definition.tech_status for definition in selectable_status_definitions],
        "ticket_status_definitions": [
            {
                "tech_status": definition.tech_status,
                "tech_label": definition.tech_label,
                "public_status": definition.public_status,
                "is_default": definition.is_default,
                "hide_from_technicians": definition.hide_from_technicians,
                "hide_from_admins": definition.hide_from_admins,
            }
            for definition in selectable_status_definitions
        ],
        "ticket_status_label_map": status_label_map,
        "ticket_public_status_map": public_status_map,
        "ticket_reply_sms": ticket_reply_sms,
        "ticket_reply_sms_statuses": ticket_reply_sms_statuses,
        "ticket_reply_default_status": reply_default_status,
        "ticket_company_options": companies,
        "ticket_user_options": technician_users,
        "ticket_requester_options": requester_options,
        "ticket_requester_phone_display": ticket_requester_phone_display,
        "ticket_requester_landline_display": ticket_requester_landline_display,
        "ticket_company_phone_display": ticket_company_phone_display,
        "ticket_requester_lookup_name": ticket_requester_lookup_name,
        "ticket_blocked_reply_recipients": ticket_blocked_reply_recipients,
        "ticket_watcher_staff_options": watcher_staff_options,
        "ticket_approval_configurations": ticket_approval_configurations,
        "ticket_approval_workflow": ticket_approval_workflow,
        "ticket_mention_staff_options": ticket_mention_staff_options,
        "ticket_priority_options": priority_options,
        "ticket_return_url": request.url.path,
        "ticket_assets": ticket_assets,
        "ticket_suggested_assets": ticket_suggested_assets,
        "ticket_asset_options": asset_options,
        "ticket_asset_selection": asset_selection,
        "ticket_asset_linked_data": serialisable_ticket_assets,
        "tacticalrmm_base_url": tactical_base_url,
        "remote_control_providers": remote_control_providers,
        "ticket_rmm_agent_states": ticket_rmm_agent_states,
        "hudu_base_url": hudu_base_url,
        "hudu_company_url": hudu_company_url,
        "solidtime_links": solidtime_links,
        "can_delete_ticket": bool(user.get("is_super_admin")),
        "can_reprocess_ticket_ai": bool(user.get("is_super_admin")) and not ticket_ai_opted_out,
        "ticket_ai_opted_out": ticket_ai_opted_out,
        "relevant_kb_articles": relevant_articles,
        "relevant_services": relevant_services,
        "service_status_lookup": service_status_lookup,
        "ticket_chat_room": ticket_chat_room,
        "merged_child_tickets": merged_child_tickets,
        "success_message": success_message,
        "error_message": error_message,
        "reply_error": reply_error,
        "reply_body": reply_body or "",
    }
    from app.services import ticket_custom_fields as ticket_custom_fields_service

    extra["ticket_custom_fields"] = await ticket_custom_fields_service.build_ticket_fields(
        int(ticket_id), is_super_admin=bool(user.get("is_super_admin")), is_staff=True
    )
    if _feature_pack_available("scheduling"):
        from app.features.scheduling import routes as scheduling_routes

        try:
            extra["ticket_appointments"] = await scheduling_routes.ticket_appointments_context(int(ticket_id))
        except Exception as exc:  # noqa: BLE001 - the ticket page must render without its Appointments card
            log_warning("Could not load ticket appointments", ticket_id=ticket_id, error=str(exc))
    response = await _render_template("admin/ticket_detail.html", request, user, extra=extra)
    response.status_code = status_code
    return response


def _get_current_user_id(user: Mapping[str, Any] | None) -> int | None:
    if not user:
        return None
    try:
        return int(user.get("id"))  # type: ignore[arg-type]
    except (TypeError, ValueError, AttributeError):
        return None
async def _render_modules_dashboard(
    request: Request,
    user: dict[str, Any],
    *,
    success_message: str | None = None,
    error_message: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    modules = await modules_service.list_modules()
    operations_center = await integration_operations_service.build_operations_center(modules)
    public_base = str(settings.public_base_url or "").strip().rstrip("/")
    if not public_base:
        public_base = str(request.base_url).rstrip("/")

    from app.services import trello as _trello_service

    module_webhook_urls = {
        "smtp2go": f"{public_base}/api/webhooks/smtp2go/events",
        "trello": f"{public_base}/api/integration-modules/trello/webhook",
        "trello_oauth_callback": _trello_service.build_oauth_redirect_uri(
            str(request.base_url)
        ),
        "uptimekuma": f"{public_base}/api/integration-modules/uptimekuma/alerts",
        "huntress": f"{public_base}/api/integration-modules/huntress/callback",
        "xero": f"{public_base}/api/integration-modules/xero/callback",
        "xero_webhook": f"{public_base}/api/integration-modules/xero/webhook",
    }
    extra = {
        "title": "Integration modules",
        "modules": modules,
        "module_webhook_urls": module_webhook_urls,
        "operations_center": operations_center,
        "success_message": success_message,
        "error_message": error_message,
    }
    response = await _render_template("admin/modules.html", request, user, extra=extra)
    response.status_code = status_code
    return response


@app.get("/admin/modules", response_class=HTMLResponse)
async def admin_modules_page(
    request: Request,
):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    return await _render_modules_dashboard(
        request,
        current_user,
    )


@app.get("/admin/env-checker", response_class=HTMLResponse)
async def admin_env_checker_page(request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services.env_catalog import build_environment_catalog

    catalog = build_environment_catalog(
        await modules_service.list_modules(), feature_registry.list()
    )
    response = await _render_template(
        "admin/env_checker.html", request, current_user,
        extra={"title": ".env checker / formatter", "env_catalog": catalog},
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/admin/feature-packs", response_class=HTMLResponse)
async def admin_feature_packs_page(
    request: Request,
):
    """Admin UI wrapping the feature pack registry.

    Lists every loaded ``app/features/<slug>/`` pack with its current
    version, last-loaded timestamp, in-flight request count, last
    reload duration, and last error.  Each row has a Reload button
    that POSTs to ``/api/features/{slug}/reload`` (CSRF-protected,
    super-admin only) — the same API documented in
    ``docs/feature_packs.md``.
    """

    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect

    from app.services.component_availability import get_component_availability
    availability = get_component_availability()
    loaded = [item for item in feature_registry.list()
              if availability.feature_pack_available(str(item.get("slug") or ""))]
    packs = sorted(
        [item for item in loaded if not str(item.get("slug", "")).startswith("plugin.")],
        key=lambda p: p["slug"],
    )
    plugins = await get_plugin_loader().list_admin_rows(feature_registry)
    from app.core.core_components import CORE_COMPONENTS
    core_components = [
        {
            "slug": component.slug,
            "label": component.label,
            "description": component.description,
            "parent_pack": component.parent_pack,
            "available": availability.feature_pack_available(component.slug),
        }
        for component in CORE_COMPONENTS
    ]

    extra = {
        "title": "Feature packs",
        "packs": packs,
        "plugins": plugins,
        "plugin_signature_required": bool(settings.plugin_trusted_keys.strip()),
        "core_components": core_components,
    }
    return await _render_template(
        "admin/feature_packs.html", request, current_user, extra=extra
    )


@app.post("/admin/modules/{slug}", response_class=HTMLResponse)
async def admin_update_module(slug: str, request: Request):
    current_user, redirect = await _require_super_admin_page(request)
    if redirect:
        return redirect
    from app.services.component_availability import get_component_availability
    if not get_component_availability().module_available(slug):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    form = await request.form()
    raw_enabled = form.get("enabled")
    enabled = False
    if raw_enabled is not None:
        if isinstance(raw_enabled, str):
            enabled = raw_enabled.strip().lower() not in {"", "0", "false", "off"}
        else:
            enabled = bool(raw_enabled)
    try:
        await modules_service.update_module(slug, enabled=enabled)
    except AvailabilityConfigurationError as exc:
        return await _render_modules_dashboard(
            request,
            current_user,
            error_message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        log_error("Failed to update integration module", slug=slug, error=str(exc))
        return await _render_modules_dashboard(
            request,
            current_user,
            error_message="Unable to update module. Please try again.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    return flash_redirect("/admin/modules", f"Module {slug} updated.", "success")


def _form_bool(form: Mapping[str, Any], key: str) -> bool:
    value = form.get(key)
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "off"}
    return bool(value)


@app.get(TOTP_ENROLLMENT_PAGE_PATH, response_class=HTMLResponse)
async def totp_enrollment_page(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    assert user is not None
    if not await _user_requires_totp_enrollment(user):
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    context = await _build_base_context(
        request,
        user,
        extra={
            "title": "Set up two-factor authentication",
        },
    )
    return templates.TemplateResponse(context["request"], "auth/totp_enrol.html", context)


@app.get(admin_sign_in.PASSKEY_PAGE_PATH, response_class=HTMLResponse, include_in_schema=False)
async def passkey_enrollment_page(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    assert user is not None
    real_user = await user_repo.get_user_by_id(int(user["id"]))
    if not real_user or not await admin_sign_in.must_add_passkey(real_user, request.state.session):
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    context = await _build_base_context(request, user, extra={"title": "Add a passkey", "suggest_passkey": False})
    return templates.TemplateResponse(context["request"], "auth/passkey_enrol.html", context)


@app.get(action_confirmation.CONFIRMATION_PAGE_PATH, response_class=HTMLResponse, include_in_schema=False)
async def confirm_identity_page(request: Request):
    user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    return await _render_template(
        "auth/confirm_identity.html",
        request,
        user,
        extra={"title": "Confirm it's you", "next_path": _safe_next_path(request.query_params.get("next")) or "/"},
    )


@app.post(action_confirmation.CONFIRMATION_PAGE_PATH, response_class=HTMLResponse, include_in_schema=False)
async def confirm_identity_submit(request: Request):
    _user, redirect = await _require_authenticated_user(request)
    if redirect:
        return redirect
    form = await request.form()
    next_path = _safe_next_path(str(form.get("next") or "")) or "/"
    try:
        await identity_confirmation.confirm_with_code(request, request.state.session, str(form.get("code") or ""))
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            return flash_redirect("/login", str(exc.detail), "error")
        return flash_redirect(
            f"{action_confirmation.CONFIRMATION_PAGE_PATH}?next={quote(next_path, safe='')}", str(exc.detail), "error"
        )
    return flash_redirect(next_path, "Confirmed. You can carry on for the next 15 minutes.", "success")


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    next_path = _safe_next_path(request.query_params.get("next"))
    session = await session_manager.load_session(request)
    if session:
        user = await user_repo.get_user_by_id(session.user_id)
        if user and await _user_requires_totp_enrollment(user):
            return RedirectResponse(url=TOTP_ENROLLMENT_PAGE_PATH, status_code=status.HTTP_303_SEE_OTHER)
        return RedirectResponse(url=next_path or "/", status_code=status.HTTP_303_SEE_OTHER)

    try:
        user_count = await user_repo.count_users()
    except Exception as exc:  # pragma: no cover - defensive logging for startup issues
        log_error("Failed to determine user count during login", error=str(exc))
        user_count = 1

    if user_count == 0:
        return RedirectResponse(url="/register", status_code=status.HTTP_303_SEE_OTHER)

    page_flash = pop_flash(request)
    context = await _build_public_context(
        request,
        extra={
            "title": "Sign in",
            "verification_success": request.query_params.get("verified") == "1",
            "next_path": next_path or "/",
            "page_flash": page_flash,
            "sso_auto_redirect": not (
                page_flash and page_flash.get("message") in auth.SSO_FAILURE_MESSAGES
            ),
        },
    )
    response = templates.TemplateResponse(context["request"], "auth/login.html", context)
    clear_flash(response)
    return response


@app.get("/login/microsoft/verify", response_class=HTMLResponse)
async def microsoft_sign_in_verify_page(request: Request, t: str | None = None):
    token = str(t or "")
    envelope: Any = None
    if token:
        try:
            envelope = oauth_state_serializer.loads(token)
        except BadSignature:
            envelope = None
    pending_id = envelope.get("sso_pending_id") if isinstance(envelope, dict) else None
    if not isinstance(pending_id, str) or not request.cookies.get(auth.SSO_PENDING_COOKIE):
        return flash_redirect("/login", auth.SSO_EXPIRED_MESSAGE, "error")
    context = await _build_public_context(
        request,
        extra={"title": "Verify it's you", "pending_token": token},
    )
    response = templates.TemplateResponse(context["request"], "auth/sso_totp.html", context)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    session = await session_manager.load_session(request)
    if session:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    context = await _build_public_context(
        request,
        extra={
            "title": "Forgot password",
        },
    )
    return templates.TemplateResponse(context["request"], "auth/forgot_password.html", context)


@app.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(request: Request, token: str = ""):
    session = await session_manager.load_session(request)
    if session:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    context = await _build_public_context(
        request,
        extra={
            "title": "Reset password",
            "reset_token": token.strip(),
        },
    )
    return templates.TemplateResponse(context["request"], "auth/reset_password.html", context)


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    session = await session_manager.load_session(request)
    if session:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

    try:
        user_count = await user_repo.count_users()
    except Exception as exc:  # pragma: no cover - defensive logging for startup issues
        log_error("Failed to determine user count during registration", error=str(exc))
        user_count = 1

    is_first_user = user_count == 0

    context = await _build_public_context(
        request,
        extra={
            "title": "Create super administrator" if is_first_user else "Create your account",
            "is_first_user": is_first_user,
        },
    )
    return templates.TemplateResponse(context["request"], "auth/register.html", context)



def _legal_context_extra(policy_slug: str | None) -> dict[str, Any]:
    policy = LEGAL_POLICIES.get(policy_slug) if policy_slug else None
    return {
        "title": policy["title"] if policy else "Policies",
        "legal_policies": LEGAL_POLICIES,
        "legal_policy_slug": policy_slug if policy else None,
        "legal_policy": policy,
        "legal_updated": LEGAL_POLICIES_UPDATED,
        "legal_policies_change_summary": LEGAL_POLICIES_CHANGE_SUMMARY,
        "legal_entity_name": (settings.legal_entity_name or "").strip() or settings.app_name,
        "legal_contact_email": (settings.legal_contact_email or "").strip()
        or (settings.smtp_from or "").strip(),
    }


async def _render_legal_page(request: Request, policy_slug: str | None) -> HTMLResponse:
    user, _ = await _get_optional_user(request)
    context = await _build_portal_context(request, user, extra=_legal_context_extra(policy_slug))
    return templates.TemplateResponse(context["request"], "legal/policy.html", context)


@app.get("/legal", response_class=HTMLResponse, include_in_schema=False)
async def legal_index_page(request: Request):
    return await _render_legal_page(request, None)


@app.get("/legal/{policy_slug}", response_class=HTMLResponse, include_in_schema=False)
async def legal_policy_page(request: Request, policy_slug: str):
    if policy_slug not in LEGAL_POLICIES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
    return await _render_legal_page(request, policy_slug)


@app.get("/health")
async def health_check():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}


# ---------------------------------------------------------------------------
# Liveness and readiness probes
# ---------------------------------------------------------------------------
# ``/healthz`` is the cheap "is the process alive" check that nginx,
# systemd, and load balancers can poll constantly.  It must succeed even
# before the database is reachable.
#
# ``/readyz`` is the deeper "is this instance ready to serve traffic"
# check.  It returns 503 until startup has finished in every worker of the
# service, the database is reachable, and every registered feature pack is in
# a healthy state.  A brief database outage after that reports "degraded"
# with 200 rather than taking the instance out of rotation.
# nginx uses this to decide when a blue/green instance is back online
# during a rolling deploy (see ``docs/zero_downtime_upgrades.md``).
_app_ready: bool = False

# Load balancers drop a server on one failed or slow health check, and with a
# single serving instance that leaves nothing to route to ("no available
# server") although every other request would have succeeded. The database
# check therefore answers within a few seconds, well inside typical probe
# timeouts, and once it has passed, failures only make the instance unready
# after the database has stayed unreachable for the grace period.
_READYZ_DATABASE_TIMEOUT = 3.0
_READYZ_DATABASE_GRACE = 30.0
# Event loop time of this worker's last successful database check.
_readiness_database: dict[str, float] = {}

# Optional dev-only file watcher; started in ``on_startup`` when the
# ``FEATURE_PACK_WATCH`` setting is true.  Held module-level so the
# shutdown hook can cancel it.
_feature_pack_watcher: Any = None
_env_reloader: EnvReloader | None = None


@app.get("/healthz")
async def liveness_probe() -> dict[str, str]:
    """Liveness: the process is running and event loop is responsive."""

    return {"status": "ok"}


@app.get(
    "/upgrade-status",
    response_model=None,
    summary="Read planned upgrade progress",
    description="Unauthenticated, cache-disabled status used by the deployment-independent upgrade page.",
)
async def upgrade_status_endpoint() -> JSONResponse:
    try:
        state = system_state_service.get_public_upgrade_state()
    except Exception as exc:
        logger.error("Failed to read upgrade state; reporting idle", error=str(exc))
        state = {"phase": "idle", "maintenance": False, "outcome": None}
    return JSONResponse(
        state,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/readyz")
async def readiness_probe() -> JSONResponse:
    """Readiness: startup has finished, DB is reachable, packs healthy."""

    checks: dict[str, str] = {"startup": "ok" if _app_ready else "pending"}
    ok = _app_ready
    degraded = False

    if _app_ready:
        now = asyncio.get_running_loop().time()
        try:
            await asyncio.wait_for(db.fetch_one("SELECT 1"), timeout=_READYZ_DATABASE_TIMEOUT)
            checks["database"] = "ok"
            _readiness_database["last_ok"] = now
        except Exception as exc:
            name = "Timeout" if isinstance(exc, asyncio.TimeoutError) else exc.__class__.__name__
            checks["database"] = f"error: {name}"
            last_ok = _readiness_database.get("last_ok")
            if last_ok is not None and now - last_ok < _READYZ_DATABASE_GRACE:
                degraded = True
            else:
                ok = False
            log_warning(
                "Readiness database check failed",
                error=name,
                seconds_since_last_success=None if last_ok is None else round(now - last_ok, 1),
                reported_unready=not degraded,
            )
        # With several Uvicorn workers, this one being ready says nothing about
        # the rest; deployments must not switch to a service still starting.
        workers = worker_readiness.status()
        if workers is not None:
            checks["workers"] = workers
            ok = ok and workers == "ok"

    if feature_registry.list() and not feature_registry.all_loaded():
        checks["feature_packs"] = "degraded"
        ok = False
    else:
        checks["feature_packs"] = "ok"

    # "degraded" still answers 200 so load balancers keep routing, but is not
    # "ok", so upgrades do not switch to an instance in that state.
    status_code = HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE
    return JSONResponse(
        status_code=status_code,
        content={
            "status": ("degraded" if degraded else "ok") if ok else "not_ready",
            "version": _APP_VERSION,
            "checks": checks,
        },
    )


# Chat page routes have been migrated to the ``chat`` feature pack
# at ``app/features/chat/``.  They are loaded on startup via the
# ``FEATURE_PACKS`` setting and can be hot-reloaded without restarting
# the application.


def _public_shop_product_payload(product: Mapping[str, Any], *, is_vip: bool) -> dict[str, Any]:
    """Compatibility wrapper for the shop feature-pack public payload helper."""

    from app.features.shop.handlers import _public_shop_product_payload as shop_payload

    return shop_payload(product, is_vip=is_vip)
