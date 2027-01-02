from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import (
    AnyHttpUrl,
    AliasChoices,
    BaseModel,
    EmailStr,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from loguru import logger

from app.core.features import discover_builtin_feature_pack_slugs

# Placeholder values that must be replaced before running in production. These
# match the defaults distributed in ``.env.example`` and other template files.
_PLACEHOLDER_SECRETS: frozenset[str] = frozenset(
    {
        "change-me",
        "changeme",
        "change_me",
        "please-change",
        "replace-me",
        "secret",
        "password",
    }
)

# Environments that may run with weak secrets, but only when ENVIRONMENT is
# set explicitly (the implicit ``development`` default does not count).
_SECRET_CHECK_EXEMPT_ENVIRONMENTS: frozenset[str] = frozenset(
    {"development", "dev", "test", "testing"}
)

# Minimum byte length required for cryptographic secrets used in production.
_MIN_PRODUCTION_SECRET_LENGTH: int = 32
_MARKETING_ELEMENT_PLACEHOLDER_SAMPLE: str = "element"
_DEFAULT_FEATURE_PACK_SLUGS: tuple[str, ...] = tuple(
    discover_builtin_feature_pack_slugs()
)
_DEFAULT_FEATURE_PACKS: str = ",".join(_DEFAULT_FEATURE_PACK_SLUGS)


def parse_slug_list(value: object) -> tuple[str, ...]:
    """Parse a comma-separated slug list, trimming and de-duplicating it."""

    if isinstance(value, (tuple, list, set, frozenset)):
        parts = value
    else:
        parts = str(value or "").split(",")
    return tuple(
        dict.fromkeys(str(part).strip() for part in parts if str(part).strip())
    )


def _normalize_feature_packs(value: Any) -> str:
    configured = [slug.strip() for slug in str(value or "").split(",") if slug.strip()]
    merged: list[str] = []
    for slug in configured + list(_DEFAULT_FEATURE_PACK_SLUGS):
        if slug not in merged:
            merged.append(slug)
    return ",".join(merged)


def _is_weak_secret(value: str | None) -> tuple[bool, str]:
    """Return ``(is_weak, reason)`` for a secret value.

    The check is intentionally simple: it flags empty/placeholder values, short
    secrets, and values that have almost no unique characters (e.g. ``aaaaaa``).
    """

    if value is None or not value.strip():
        return True, "is empty"
    stripped = value.strip()
    if stripped.lower() in _PLACEHOLDER_SECRETS:
        return True, "uses a placeholder default"
    if len(stripped) < _MIN_PRODUCTION_SECRET_LENGTH:
        return True, (
            f"is shorter than the required {_MIN_PRODUCTION_SECRET_LENGTH} characters"
        )
    # Entropy sanity check – reject values with only a handful of unique
    # characters (e.g. ``aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa``).
    if len(set(stripped)) < 8:
        return True, "has too few unique characters (low entropy)"
    return False, ""


class Settings(BaseSettings):
    """Application configuration loaded from environment variables.

    The settings preserve the existing environment variable semantics from prior
    deployments while providing strongly-typed access for the Python stack.
    """

    app_name: str = "MyPortal"
    company_name: str = Field(default="", validation_alias="COMPANY_NAME")

    @field_validator("company_name")
    @classmethod
    def validate_company_name(cls, value: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("COMPANY_NAME must not contain line breaks")
        return value.strip()

    legal_entity_name: str = Field(
        default="",
        validation_alias="LEGAL_ENTITY_NAME",
        description=(
            "Name of the organisation operating this portal, shown in the "
            "Privacy Policy, Acceptable Use Policy and Terms and Conditions. "
            "Falls back to the application name when empty."
        ),
    )
    legal_contact_email: str = Field(
        default="",
        validation_alias="LEGAL_CONTACT_EMAIL",
        description=(
            "Contact address for privacy and policy enquiries shown on the "
            "legal pages. Falls back to SMTP_FROM when empty."
        ),
    )
    privacy_erasure_ledger_path: str = Field(
        default="",
        validation_alias="PRIVACY_ERASURE_LEDGER_PATH",
        description=(
            "File that records every account anonymisation so it is re-applied "
            "when an older database backup is restored. Keep it out of database "
            "backups. Defaults to var/data/privacy/erasure-ledger.jsonl."
        ),
    )
    environment: str = "development"
    app_instance_id: str = Field(default="", validation_alias="APP_INSTANCE_ID")
    secret_key: str = Field(
        validation_alias=AliasChoices("SESSION_SECRET", "SECRET_KEY")
    )
    totp_encryption_key: str = Field(validation_alias="TOTP_ENCRYPTION_KEY")
    vault_keys: str = Field(default="", validation_alias="VAULT_KEYS")
    vault_active_key_id: str = Field(default="", validation_alias="VAULT_ACTIVE_KEY_ID")
    sms_encryption_keys: str = Field(default="", validation_alias="SMS_ENCRYPTION_KEYS")
    sms_encryption_active_key_id: str = Field(default="", validation_alias="SMS_ENCRYPTION_ACTIVE_KEY_ID")
    sms_fingerprint_key: str = Field(default="", validation_alias="SMS_FINGERPRINT_KEY")
    sms_gate_url: str = Field(default="", validation_alias="SMS_GATE_URL")
    sms_gate_public_url: str = Field(default="", validation_alias="SMS_GATE_PUBLIC_URL")
    sms_gate_username: str = Field(default="", validation_alias="SMS_GATE_USERNAME")
    sms_gate_password: str = Field(default="", validation_alias="SMS_GATE_PASSWORD")
    sms_gate_webhook_signing_key: str = Field(default="", validation_alias="SMS_GATE_WEBHOOK_SIGNING_KEY")
    sms_gate_e2e_passphrase: str = Field(default="", validation_alias="SMS_GATE_E2E_PASSPHRASE")
    database_host: str | None = Field(default=None, validation_alias="DB_HOST")
    database_port: int = Field(default=3306, validation_alias="DB_PORT", ge=1, le=65535)
    database_user: str | None = Field(default=None, validation_alias="DB_USER")
    database_password: str | None = Field(default=None, validation_alias="DB_PASSWORD")
    database_name: str | None = Field(default=None, validation_alias="DB_NAME")
    db_pool_min_size: int = Field(default=1, ge=0, le=1000, validation_alias="DB_POOL_MIN_SIZE")
    db_pool_max_size: int = Field(default=100, ge=1, le=1000, validation_alias="DB_POOL_MAX_SIZE")
    db_lock_pool_max_size: int = Field(
        default=10, ge=1, le=1000, validation_alias="DB_LOCK_POOL_MAX_SIZE"
    )
    db_pool_wait_timeout: float = Field(
        default=10.0,
        ge=0.5,
        le=600,
        validation_alias="DB_POOL_WAIT_TIMEOUT",
        description=(
            "Seconds to wait for a free connection from the MySQL pool before "
            "raising instead of blocking forever when the pool is exhausted. "
            "Default: 10."
        ),
    )
    db_connect_timeout: float = Field(
        default=10.0, ge=0.5, le=600, validation_alias="DB_CONNECT_TIMEOUT",
        description="Seconds for MySQL TCP connection setup (excludes authentication).",
    )
    db_startup_wait_seconds: float = Field(
        default=600.0, ge=0, le=86400, validation_alias="DB_STARTUP_WAIT_SECONDS",
        description=(
            "Seconds a starting instance keeps retrying while MySQL is down or "
            "still recovering (for example after a power loss) before it gives up "
            "and lets systemd restart it. Default: 600."
        ),
    )
    db_query_timeout: float = Field(
        default=60.0, ge=0.5, le=3600, validation_alias="DB_QUERY_TIMEOUT",
        description=(
            "Seconds for a MySQL repository query, including fetching results. "
            "An expired query discards its connection and is never retried automatically. "
            "Direct connection contexts used for migrations are excluded."
        ),
    )
    slow_request_queries: int = Field(
        default=100, ge=0, validation_alias="SLOW_REQUEST_QUERIES",
        description="Log a warning when a request runs at least this many queries. 0 turns it off.",
    )
    slow_request_database_ms: int = Field(
        default=1000, ge=0, validation_alias="SLOW_REQUEST_DATABASE_MS",
        description=(
            "Log a warning when a request spends at least this long on database "
            "queries, in milliseconds. 0 turns it off."
        ),
    )

    @model_validator(mode="after")
    def _validate_database_pool_sizes(self) -> "Settings":
        if self.db_pool_min_size > self.db_pool_max_size:
            raise ValueError("DB_POOL_MIN_SIZE must not exceed DB_POOL_MAX_SIZE")
        return self

    # Secondary MySQL/MariaDB database for RMM event logs. Event log collection
    # is off until host, user and name are all set; it never falls back to the
    # main database. See app/core/event_log_database.py.
    event_log_database_host: str | None = Field(default=None, validation_alias="EVENT_LOG_DB_HOST")
    event_log_database_port: int = Field(default=3306, validation_alias="EVENT_LOG_DB_PORT", ge=1, le=65535)
    event_log_database_user: str | None = Field(default=None, validation_alias="EVENT_LOG_DB_USER")
    event_log_database_password: str | None = Field(default=None, validation_alias="EVENT_LOG_DB_PASSWORD")
    event_log_database_name: str | None = Field(default=None, validation_alias="EVENT_LOG_DB_NAME")
    event_log_database_backup: bool = Field(
        default=False,
        validation_alias="EVENT_LOG_DB_BACKUP",
        description=(
            "Include the event log database in scripts/backup.sh and "
            "myportal-docker backups. Off by default: event logs are large "
            "and can be collected again."
        ),
    )
    event_log_default_logs: str = Field(
        default="Application;System",
        validation_alias="EVENT_LOG_DEFAULT_LOGS",
        description=(
            "Windows event logs every RMM agent sends, separated by ';' or ','. "
            "Companies and devices can add more. Empty uses Application and System."
        ),
    )
    event_log_default_logs_linux: str = Field(
        default=(
            "journal;/var/log/syslog;/var/log/messages;/var/log/auth.log;/var/log/secure;"
            "/var/log/cron;/var/log/apt/history.log;"
            "/var/log/unattended-upgrades/unattended-upgrades.log;/var/log/dnf.rpm.log;"
            "/var/log/yum.log;/var/log/zypp/history;/var/log/pacman.log;/var/log/fail2ban.log"
        ),
        validation_alias="EVENT_LOG_DEFAULT_LOGS_LINUX",
        description=(
            "Log files every Linux RMM agent sends when the device has them, separated "
            "by ';' or ','. 'journal' is the system journal, read only on devices "
            "without syslog files. Empty uses the built-in list; 'none' sends nothing."
        ),
    )
    event_log_default_logs_macos: str = Field(
        default=(
            "unified;/var/log/system.log;/var/log/install.log;/var/log/wifi.log;/var/log/appfirewall.log;"
            "/var/log/fsck_apfs.log;/var/log/fsck_hfs.log"
        ),
        validation_alias="EVENT_LOG_DEFAULT_LOGS_MACOS",
        description=(
            "Log files every macOS RMM agent sends when the device has them, separated "
            "by ';' or ','. 'unified' is the macOS unified log, of which only serious "
            "events are sent. Empty uses the built-in list; 'none' sends nothing."
        ),
    )
    event_log_retention_days: int = Field(
        default=30,
        ge=0,
        validation_alias="EVENT_LOG_RETENTION_DAYS",
        description="Days of RMM event log entries to keep. 0 keeps them forever.",
    )
    event_log_min_level: str = Field(
        default="warning",
        validation_alias="EVENT_LOG_MIN_LEVEL",
        description=(
            "Least severe event level RMM agents send: critical, error, warning, "
            "information or verbose (everything). Companies and devices can "
            "choose their own. 'Log always' events, such as Security audits, "
            "are always sent."
        ),
    )
    event_log_repeat_window_minutes: int = Field(
        default=60,
        ge=0,
        le=24 * 60,
        validation_alias="EVENT_LOG_REPEAT_WINDOW_MINUTES",
        description=(
            "An event a device repeats within this many minutes of its first "
            "occurrence is stored once with a count. 0 stores every occurrence."
        ),
    )
    # Secondary MySQL/MariaDB database for RMM device stats (the disk, ping,
    # CPU, memory and network values behind checks). Off until host, user and
    # name are all set; checks still run without it. See
    # app/core/stats_database.py.
    stats_database_host: str | None = Field(default=None, validation_alias="STATS_DB_HOST")
    stats_database_port: int = Field(default=3306, validation_alias="STATS_DB_PORT", ge=1, le=65535)
    stats_database_user: str | None = Field(default=None, validation_alias="STATS_DB_USER")
    stats_database_password: str | None = Field(default=None, validation_alias="STATS_DB_PASSWORD")
    stats_database_name: str | None = Field(default=None, validation_alias="STATS_DB_NAME")
    stats_database_backup: bool = Field(
        default=False,
        validation_alias="STATS_DB_BACKUP",
        description=(
            "Include the stats database in scripts/backup.sh and myportal-docker "
            "backups. Off by default: device stats are large and only history."
        ),
    )
    stats_retention_days: int = Field(
        default=90,
        ge=0,
        validation_alias="STATS_RETENTION_DAYS",
        description="Days of RMM device stats to keep. 0 keeps them forever.",
    )
    asset_power_history_retention_days: int = Field(
        default=0,
        ge=0,
        le=3650,
        validation_alias="ASSET_POWER_HISTORY_RETENTION_DAYS",
        description=(
            "Days of asset power and sign-in history to keep. 0 (the default) keeps "
            "it forever; otherwise older sessions are pruned daily and as devices check in."
        ),
    )
    stats_sample_minutes: int = Field(
        default=5,
        ge=1,
        le=60,
        validation_alias="STATS_SAMPLE_MINUTES",
        description="Minutes between the RMM device stats samples kept for each device.",
    )
    migration_lock_timeout: int = Field(
        default=60, validation_alias="MIGRATION_LOCK_TIMEOUT"
    )
    migration_bootstrap_on_start: bool = Field(
        default=False,
        description="Run migrations during application startup (development/test only).",
    )
    redis_url: str | None = Field(default=None, validation_alias="REDIS_URL")
    redis_socket_timeout: float = Field(
        default=5.0,
        ge=0.1,
        le=300,
        validation_alias="REDIS_SOCKET_TIMEOUT",
        description=(
            "Seconds to wait for a Redis response before raising. Prevents a "
            "half-open connection from blocking a worker indefinitely. "
            "Default: 5."
        ),
    )
    redis_connect_timeout: float = Field(
        default=5.0,
        ge=0.1,
        le=300,
        validation_alias="REDIS_CONNECT_TIMEOUT",
        description="Seconds to wait while establishing a Redis connection. Default: 5.",
    )
    website_check_interval_seconds: int = Field(default=86400, ge=60, le=2592000)
    website_check_poll_seconds: int = Field(default=30, ge=5, le=3600)
    website_check_lease_seconds: int = Field(default=120, ge=30, le=3600)
    website_check_batch_size: int = Field(default=20, ge=1, le=100)
    website_check_company_concurrency: int = Field(default=2, ge=1, le=20)
    m365_spam_purge_poll_seconds: int = Field(
        default=10,
        ge=0,
        le=3600,
        validation_alias="M365_SPAM_PURGE_POLL_SECONDS",
        description=(
            "How often the in-app scheduler polls for queued M365 spam "
            "search/purge requests. Set to 0 to disable the in-app worker "
            "(fall back to an external cron). "
            "Default: 10 seconds."
        ),
    )
    m365_it_external_email_address: str = Field(
        default="", validation_alias="M365_IT_EXTERNAL_EMAIL_ADDRESS"
    )
    m365_it_support_external_email_address: str = Field(
        default="", validation_alias="M365_IT_SUPPORT_EXTERNAL_EMAIL_ADDRESS"
    )
    m365_it_recipient_address_contains_words: str = Field(
        default="", validation_alias="M365_IT_RECIPIENT_ADDRESS_CONTAINS_WORDS"
    )
    session_cookie_name: str = Field(
        default="myportal_session",
        validation_alias=AliasChoices("SESSION_COOKIE_NAME", "SESSION_COOKIE"),
    )
    session_absolute_ttl_hours: int = Field(
        default=168,
        ge=1,
        le=8760,
        validation_alias="SESSION_ABSOLUTE_TTL_HOURS",
        description=(
            "Maximum lifetime of a sign-in session in hours, measured from when "
            "it was created. Activity extends the idle timeout but never past "
            "this cap."
        ),
    )
    super_admin_session_idle_minutes: int = Field(
        default=120,
        ge=5,
        le=720,
        validation_alias="SUPER_ADMIN_SESSION_IDLE_MINUTES",
        description="Minutes a super admin can be inactive before they are signed out.",
    )
    super_admin_session_max_hours: int = Field(
        default=12,
        ge=1,
        le=168,
        validation_alias="SUPER_ADMIN_SESSION_MAX_HOURS",
        description=(
            "Longest a super admin stays signed in, in hours from when they "
            "signed in. Activity does not extend it."
        ),
    )
    super_admin_require_passkey: bool = Field(
        default=False,
        validation_alias="SUPER_ADMIN_REQUIRE_PASSKEY",
        description=(
            "Require super admins to sign in with a passkey (or Microsoft). A "
            "super admin without one must add it the next time they sign in."
        ),
    )
    rmm_require_confirmation: bool = Field(
        default=True,
        validation_alias="RMM_REQUIRE_CONFIRMATION",
        description=(
            "Ask people to confirm it's them, with a passkey or authenticator "
            "code, before ad hoc commands, live tools and changes to several "
            "devices at once. A confirmation lasts 15 minutes."
        ),
    )
    rmm_volume_alert_devices: int = Field(
        default=50,
        ge=0,
        le=100000,
        validation_alias="RMM_VOLUME_ALERT_DEVICES",
        description=(
            "Alert super admins when one person runs scripts or commands on at "
            "least this many devices within an hour. 0 turns the alert off."
        ),
    )
    impersonation_max_minutes: int = Field(
        default=60,
        ge=1,
        le=1440,
        validation_alias="IMPERSONATION_MAX_MINUTES",
        description=(
            "Longest a super admin can stay signed in as another user, in "
            "minutes from when they started. Activity does not extend it."
        ),
    )
    allowed_origins: str = Field(
        default="",
        validation_alias="ALLOWED_ORIGINS",
    )
    click_to_call_phone_prefixes: str = Field(
        default="+61,617,614,04",
        validation_alias="CLICK_TO_CALL_PHONE_PREFIXES",
        description=(
            "Comma-separated phone prefixes eligible for automatic click-to-call "
            "detection. Prefixes are compared after removing display formatting."
        ),
    )
    blocked_email_domains: str = Field(
        default="",
        validation_alias="BLOCKED_EMAIL_DOMAINS",
        description=(
            "Comma-separated domains that can never be added to a company's email "
            "domains. Each entry also blocks all of its subdomains. Blocked domains "
            "are skipped silently so imports continue with the remaining domains."
        ),
    )
    smtp_host: str | None = Field(default=None, validation_alias="SMTP_HOST")
    smtp_port: int = Field(default=587, validation_alias="SMTP_PORT")
    smtp_user: str | None = Field(default=None, validation_alias="SMTP_USER")
    smtp_from: str | None = Field(default=None, validation_alias="SMTP_FROM")
    outbound_audit_bcc: EmailStr | None = Field(
        default=None,
        validation_alias="OUTBOUND_AUDIT_BCC",
        description=(
            "Environment-only shared mailbox that receives a blind copy of every "
            "outbound email. This value is intentionally not stored in module settings."
        ),
    )
    smtp_password: str | None = Field(default=None, validation_alias="SMTP_PASS")
    smtp_use_tls: bool = Field(default=True, validation_alias="SMTP_SECURE")
    dmarc_max_compressed_bytes: int = Field(
        default=5 * 1024 * 1024, validation_alias="DMARC_MAX_COMPRESSED_BYTES", ge=1024
    )
    dmarc_max_expanded_bytes: int = Field(
        default=25 * 1024 * 1024, validation_alias="DMARC_MAX_EXPANDED_BYTES", ge=1024
    )
    dmarc_max_attachments: int = Field(
        default=10, validation_alias="DMARC_MAX_ATTACHMENTS", ge=1, le=100
    )
    dmarc_max_xml_depth: int = Field(
        default=32, validation_alias="DMARC_MAX_XML_DEPTH", ge=4, le=128
    )
    dmarc_max_records: int = Field(
        default=100000, validation_alias="DMARC_MAX_RECORDS", ge=1
    )
    dmarc_retention_days: int = Field(
        default=365, validation_alias="DMARC_RETENTION_DAYS", ge=1
    )
    stock_feed_url: AnyHttpUrl | None = Field(
        default=None, validation_alias="STOCK_FEED_URL"
    )
    syncro_webhook_url: AnyHttpUrl | None = Field(
        default=None, validation_alias="SYNCRO_WEBHOOK_URL"
    )
    syncro_api_key: str | None = Field(default=None, validation_alias="SYNCRO_API_KEY")
    nvd_api_key: str | None = Field(default=None, validation_alias="NVD_API_KEY")
    verify_webhook_url: AnyHttpUrl | None = Field(
        default=None, validation_alias="VERIFY_WEBHOOK_URL"
    )
    verify_api_key: str | None = Field(default=None, validation_alias="VERIFY_API_KEY")
    sms_endpoint: AnyHttpUrl | None = Field(
        default=None, validation_alias="SMS_ENDPOINT"
    )
    sms_auth: str | None = Field(default=None, validation_alias="SMS_AUTH")
    portal_url: AnyHttpUrl | None = Field(default=None, validation_alias="PORTAL_URL")
    # MyPortal's address as Gitea reaches it, for push webhooks; PORTAL_URL when unset.
    gitea_webhook_url: AnyHttpUrl | None = Field(default=None, validation_alias="GITEA_WEBHOOK_URL")
    passkey_rp_id: str = Field(default="", validation_alias="PASSKEY_RP_ID")
    passkey_rp_name: str = Field(default="", validation_alias="PASSKEY_RP_NAME")
    passkey_allowed_origins: str = Field(
        default="", validation_alias="PASSKEY_ALLOWED_ORIGINS"
    )
    azure_client_id: str | None = Field(
        default=None, validation_alias="AZURE_CLIENT_ID"
    )
    azure_client_secret: str | None = Field(
        default=None, validation_alias="AZURE_CLIENT_SECRET"
    )
    azure_tenant_id: str | None = Field(
        default=None, validation_alias="AZURE_TENANT_ID"
    )
    licenses_webhook_url: AnyHttpUrl | None = Field(
        default=None, validation_alias="LICENSES_WEBHOOK_URL"
    )
    licenses_webhook_api_key: str | None = Field(
        default=None, validation_alias="LICENSES_WEBHOOK_API_KEY"
    )
    shop_webhook_url: AnyHttpUrl | None = Field(
        default=None, validation_alias="SHOP_WEBHOOK_URL"
    )
    shop_webhook_api_key: str | None = Field(
        default=None, validation_alias="SHOP_WEBHOOK_API_KEY"
    )
    shop_product_name_min_visible_chars: int = Field(
        default=24,
        validation_alias="SHOP_PRODUCT_NAME_MIN_VISIBLE_CHARS",
        ge=1,
        le=120,
    )
    quote_expiry_days: int = Field(
        default=7, validation_alias="QUOTE_EXPIRY_DAYS", ge=1
    )
    trello_api_secret: str | None = Field(
        default=None, validation_alias="TRELLO_API_SECRET"
    )
    trello_webhook_secret: str | None = Field(
        default=None, validation_alias="TRELLO_WEBHOOK_SECRET"
    )
    google_calendar_client_id: str | None = Field(
        default=None, validation_alias="GOOGLE_CALENDAR_CLIENT_ID"
    )
    google_calendar_client_secret: str | None = Field(
        default=None, validation_alias="GOOGLE_CALENDAR_CLIENT_SECRET", repr=False
    )
    m365_admin_client_id: str | None = Field(
        default=None, validation_alias="M365_ADMIN_CLIENT_ID"
    )
    m365_admin_client_secret: str | None = Field(
        default=None, validation_alias="M365_ADMIN_CLIENT_SECRET"
    )
    m365_bootstrap_client_id: str | None = Field(
        default=None, validation_alias="M365_BOOTSTRAP_CLIENT_ID"
    )
    m365_bootstrap_client_secret: str | None = Field(
        default=None, validation_alias="M365_BOOTSTRAP_CLIENT_SECRET"
    )
    m365_pkce_client_id: str | None = Field(
        default=None, validation_alias="M365_PKCE_CLIENT_ID"
    )
    m365_client_secret_lifetime_days: int = Field(
        default=730, validation_alias="M365_CLIENT_SECRET_LIFETIME_DAYS", ge=1
    )
    m365_client_secret_renewal_days: int = Field(
        default=30, validation_alias="M365_CLIENT_SECRET_RENEWAL_DAYS", ge=1
    )
    m365_client_secret_overlap_days: int = Field(
        default=7, validation_alias="M365_CLIENT_SECRET_OVERLAP_DAYS", ge=1
    )
    integration_credential_warning_days: int = Field(
        default=30, validation_alias="INTEGRATION_CREDENTIAL_WARNING_DAYS", ge=1
    )
    m365_onedrive_export_destination_parent_item_id: str = Field(
        default="root",
        validation_alias="M365_ONEDRIVE_EXPORT_DESTINATION_PARENT_ITEM_ID",
    )
    m365_onedrive_export_mark_source_read_only: bool = Field(
        default=True, validation_alias="M365_ONEDRIVE_EXPORT_MARK_SOURCE_READ_ONLY"
    )
    m365_onedrive_export_wait_for_completion: bool = Field(
        default=True, validation_alias="M365_ONEDRIVE_EXPORT_WAIT_FOR_COMPLETION"
    )
    m365_onedrive_export_copy_timeout_seconds: int = Field(
        default=3600, validation_alias="M365_ONEDRIVE_EXPORT_COPY_TIMEOUT_SECONDS", ge=1
    )
    m365_onedrive_export_folder_conflict_behavior: str = Field(
        default="fail", validation_alias="M365_ONEDRIVE_EXPORT_FOLDER_CONFLICT_BEHAVIOR"
    )
    default_timezone: str = Field(default="UTC", validation_alias="CRON_TIMEZONE")
    enable_csrf: bool = Field(default=True, validation_alias="ENABLE_CSRF")
    feature_packs: str = Field(
        default=_DEFAULT_FEATURE_PACKS,
        validation_alias="FEATURE_PACKS",
        description=(
            "Comma-separated built-in feature pack slugs discovered from "
            "``app.features`` at startup.  This internal manifest is "
            "auto-populated from the repository rather than configured via "
            "environment variables. Legacy ``FEATURE_PACKS`` values are "
            "merged with the built-in set and cannot disable bundled packs."
        ),
    )
    disabled_feature_packs: str = Field(
        default="", validation_alias="DISABLED_FEATURE_PACKS"
    )
    disabled_modules: str = Field(default="", validation_alias="DISABLED_MODULES")

    @field_validator("disabled_feature_packs", "disabled_modules", mode="before")
    @classmethod
    def normalise_disabled_components(cls, value: Any) -> str:
        return ",".join(parse_slug_list(value))

    @field_validator("disabled_feature_packs")
    @classmethod
    def validate_disabled_feature_packs(cls, value: str) -> str:
        from app.core.core_components import CORE_COMPONENT_SLUGS

        unknown = sorted(
            set(parse_slug_list(value))
            - set(_DEFAULT_FEATURE_PACK_SLUGS)
            - set(CORE_COMPONENT_SLUGS)
        )
        if not unknown:
            return value
        # A typo must not stop the portal from starting: ignore the unknown
        # slug(s) and keep disabling the valid ones.
        logger.warning(
            "DISABLED_FEATURE_PACKS contains unknown slug(s); ignoring them",
            unknown=unknown,
        )
        return ",".join(slug for slug in parse_slug_list(value) if slug not in unknown)

    @field_validator("feature_packs", mode="before")
    @classmethod
    def ensure_builtin_feature_packs_present(cls, value: Any) -> str:
        """Merge legacy FEATURE_PACKS values with bundled feature packs."""
        return _normalize_feature_packs(value)

    @model_validator(mode="after")
    def exclude_disabled_feature_packs(self) -> "Settings":
        """Keep deployment-disabled packs out of the effective startup manifest."""

        disabled = set(parse_slug_list(self.disabled_feature_packs))
        self.feature_packs = ",".join(
            slug for slug in parse_slug_list(self.feature_packs) if slug not in disabled
        )
        return self

    @field_validator("outbound_audit_bcc", mode="before")
    @classmethod
    def normalise_optional_audit_mailbox(cls, value: Any) -> Any:
        """Treat a blank env value as disabled; otherwise validate as an email."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    feature_pack_watch: bool = Field(
        default=False,
        validation_alias="FEATURE_PACK_WATCH",
        description=(
            "Dev-only: when true, start a ``watchfiles`` watcher per "
            "loaded feature pack that auto-reloads the pack on file "
            "changes under ``app/features/<slug>/``. Off in production "
            "— use the admin UI or the reload API instead."
        ),
    )
    plugin_dirs: str = Field(
        default="./plugins",
        validation_alias="PLUGIN_DIRS",
        description=(
            "Comma-separated plugin search directories. Each directory is "
            "added to ``sys.path`` so out-of-tree plugin packages can be "
            "discovered and loaded."
        ),
    )
    plugin_trusted_keys: str = Field(
        default="",
        validation_alias="PLUGIN_TRUSTED_KEYS",
        description=(
            "Comma-separated base64 Ed25519 public keys. When set, only plugin "
            "ZIP files signed by one of them can be installed. Create keys and "
            "signatures with ``scripts/sign_plugin.py``."
        ),
    )
    enable_auto_refresh: bool = Field(
        default=False, validation_alias="ENABLE_AUTO_REFRESH"
    )
    # How the asset type picker behaves: "auto" offers only the built-in IT
    # catalogue, "custom" also accepts typed-in types, and "manual" drops the
    # catalogue entirely for deployments that do not track IT equipment.
    asset_type_mode: str = Field(default="auto", validation_alias="ASSET_TYPE_MODE")
    force_env_module_settings: bool = Field(
        default=False, validation_alias="FORCE_ENV_MODULE_SETTINGS"
    )
    disable_caching: bool = Field(default=True, validation_alias="DISABLE_CACHING")
    rag_embedding_model: str = Field(
        default="myportal-lexical-v3",
        validation_alias="RAG_EMBEDDING_MODEL",
        description=(
            "Embedding model/version identifier stored with RAG chunks. Change this "
            "when switching embedding providers or dimensions so new vectors are "
            "indexed separately from old vectors."
        ),
    )
    rag_embedding_provider: str = Field(
        default="lexical", validation_alias="RAG_EMBEDDING_PROVIDER"
    )
    rag_embedding_base_url: str = Field(
        default="http://127.0.0.1:11434", validation_alias="RAG_EMBEDDING_BASE_URL"
    )
    rag_embedding_api_key: str | None = Field(
        default=None, validation_alias="RAG_EMBEDDING_API_KEY"
    )
    rag_embedding_timeout_seconds: float = Field(
        default=120.0,
        validation_alias="RAG_EMBEDDING_TIMEOUT_SECONDS",
        gt=0,
        le=600,
        description="HTTP timeout for embedding requests, including model loading and queue time.",
    )
    rag_embedding_dimensions: int = Field(
        default=256, validation_alias="RAG_EMBEDDING_DIMENSIONS", ge=16, le=4096
    )
    rag_embedding_query_prefix: str = Field(
        default="",
        validation_alias="RAG_EMBEDDING_QUERY_PREFIX",
        description=(
            "Text some embedding models need before a search question, for example "
            "'search_query: ' for nomic-embed-text or 'query: ' for the E5 family."
        ),
    )
    rag_embedding_document_prefix: str = Field(
        default="",
        validation_alias="RAG_EMBEDDING_DOCUMENT_PREFIX",
        description=(
            "Text some embedding models need before an indexed passage, for example "
            "'search_document: ' for nomic-embed-text or 'passage: ' for the E5 family."
        ),
    )
    rag_chunk_words: int = Field(
        default=180, validation_alias="RAG_CHUNK_WORDS", ge=50, le=2000
    )
    rag_chunk_max_chars: int = Field(
        default=2000,
        validation_alias="RAG_CHUNK_MAX_CHARS",
        ge=100,
        le=10000,
        description="Additional size limit for each RAG text chunk before its section label.",
    )
    rag_chunk_max_tokens: int = Field(
        default=400,
        validation_alias="RAG_CHUNK_MAX_TOKENS",
        ge=32,
        le=8192,
        description=(
            "Estimated token budget for each RAG text chunk. Keep it below the "
            "embedding server's batch size (llama.cpp defaults to 512)."
        ),
    )
    rag_chunk_overlap_words: int = Field(
        default=35, validation_alias="RAG_CHUNK_OVERLAP_WORDS", ge=0, le=500
    )
    rag_candidate_limit: int = Field(
        default=8, validation_alias="RAG_CANDIDATE_LIMIT", ge=1, le=50
    )
    rag_active_chunk_limit: int = Field(
        default=10000,
        validation_alias="RAG_ACTIVE_CHUNK_LIMIT",
        ge=100,
        le=100000,
        description=(
            "Maximum number of active chunks fetched per source type during retrieval. "
            "Increase for large corpora to avoid excluding older but relevant documents."
        ),
    )
    rag_vector_prefilter: bool = Field(
        default=True,
        validation_alias="RAG_VECTOR_PREFILTER",
        description=(
            "Use the database vector index (MariaDB 11.7+) to pre-select the nearest "
            "and best lexical chunks before hybrid scoring. Falls back to scoring "
            "every active chunk in Python when the database has no vector support."
        ),
    )
    rag_prefilter_top_k: int = Field(
        default=400,
        validation_alias="RAG_PREFILTER_TOP_K",
        ge=50,
        le=10000,
        description=(
            "Nearest chunks and full-text matches fetched per source type when the "
            "vector pre-filter is active."
        ),
    )
    rag_min_score: float = Field(
        default=0.35,
        validation_alias=AliasChoices("RAG_MIN_SCORE", "MIN_SIMILARITY"),
        ge=0.0,
        le=1.0,
    )
    llm_log_prompts: bool = Field(
        default=False,
        validation_alias="LLM_LOG_PROMPTS",
        description=(
            "Store the text of AI prompts and replies in the webhook monitor. Off by "
            "default because they contain ticket and customer details."
        ),
    )
    rag_kb_min_similarity: float = Field(
        default=0.55,
        validation_alias="RAG_KB_MIN_SIMILARITY",
        ge=0.0,
        le=1.0,
        description=(
            "How close in meaning an article must be to appear in knowledge base "
            "search without sharing the searched words."
        ),
    )
    rag_vector_weight: float = Field(
        default=0.45,
        validation_alias=AliasChoices("RAG_VECTOR_WEIGHT", "VECTOR_WEIGHT"),
        ge=0.0,
        le=1.0,
    )
    rag_bm25_weight: float = Field(
        default=0.45,
        validation_alias=AliasChoices("RAG_BM25_WEIGHT", "BM25_WEIGHT"),
        ge=0.0,
        le=1.0,
        description=(
            "Weight applied to BM25 lexical scores. Together with "
            "rag_vector_weight and rag_metadata_weight these three additive "
            "components form the final hybrid score and should sum to 1.0."
        ),
    )
    rag_metadata_weight: float = Field(
        default=0.10, validation_alias="RAG_METADATA_WEIGHT", ge=0.0, le=1.0
    )
    rag_rerank_enabled: bool = Field(default=False, validation_alias="RERANK_ENABLED")
    rag_rerank_model: str = Field(default="", validation_alias="RAG_RERANK_MODEL")
    rag_rerank_provider: str = Field(
        default="chat",
        validation_alias="RAG_RERANK_PROVIDER",
        description=(
            "'rerank' calls a dedicated reranking model at /v1/rerank (llama.cpp, "
            "Jina, Cohere-compatible). 'chat' asks a chat model to order the results."
        ),
    )
    rag_rerank_base_url: str = Field(
        default="",
        validation_alias="RAG_RERANK_BASE_URL",
        description="Reranking server. Blank uses the embedding server and its key.",
    )
    rag_rerank_api_key: str | None = Field(
        default=None, validation_alias="RAG_RERANK_API_KEY"
    )
    rag_rerank_top_n: int = Field(
        default=12, validation_alias="RAG_RERANK_TOP_N", ge=1, le=50
    )
    rag_query_expansion: bool = Field(default=True, validation_alias="QUERY_EXPANSION")
    rag_entity_extraction: bool = Field(
        default=True, validation_alias="ENTITY_EXTRACTION"
    )
    rag_max_context_tokens: int = Field(
        default=6000, validation_alias="RAG_MAX_CONTEXT_TOKENS", ge=500, le=20000
    )

    @model_validator(mode="after")
    def _validate_rag_configuration(self) -> "Settings":
        provider = self.rag_embedding_provider.strip().lower()
        if provider not in {"lexical", "ollama", "openai_compatible"}:
            raise ValueError(
                "RAG_EMBEDDING_PROVIDER must be lexical, ollama, or openai_compatible"
            )
        if (
            abs(
                self.rag_vector_weight
                + self.rag_bm25_weight
                + self.rag_metadata_weight
                - 1.0
            )
            > 1e-6
        ):
            raise ValueError("RAG vector, BM25, and metadata weights must sum to 1.0")
        if self.rag_rerank_provider.strip().lower() not in {"chat", "rerank"}:
            raise ValueError("RAG_RERANK_PROVIDER must be chat or rerank")
        if self.rag_rerank_enabled and not self.rag_rerank_model.strip():
            raise ValueError("RAG_RERANK_MODEL is required when RERANK_ENABLED=true")
        return self

    enable_background_relationships: bool = Field(
        default=True, validation_alias="ENABLE_BACKGROUND_RELATIONSHIPS"
    )
    enable_ticket_relationships: bool = Field(
        default=False,
        validation_alias="ENABLE_TICKET_RELATIONSHIPS",
        description=(
            "Admin-controlled opt-in for ticket-to-ticket relationship evaluation. "
            "Ticket-to-KB and ticket-to-asset candidates are unaffected."
        ),
    )
    rag_relationship_candidate_limit: int = Field(
        default=24,
        validation_alias="RAG_RELATIONSHIP_CANDIDATE_LIMIT",
        ge=1,
        le=100,
        description="Hard maximum candidate evaluations queued per changed document.",
    )
    rag_relationship_ticket_candidate_limit: int = Field(
        default=5,
        validation_alias="RAG_RELATIONSHIP_TICKET_CANDIDATE_LIMIT",
        ge=1,
        le=20,
        description="Additional per-source safety cap for ticket targets.",
    )
    rag_relationship_model: str = Field(
        default="", validation_alias="RAG_RELATIONSHIP_MODEL"
    )
    rag_relationship_workers: int = Field(
        default=2, validation_alias="RAG_RELATIONSHIP_WORKERS", ge=0, le=16
    )
    rag_relationship_max_concurrent: int = Field(
        default=1, validation_alias="RAG_RELATIONSHIP_MAX_CONCURRENT", ge=1, le=16
    )
    rag_relationship_batch_size: int = Field(
        default=20, validation_alias="RAG_RELATIONSHIP_BATCH_SIZE", ge=1, le=200
    )
    rag_relationship_pairs_per_request: int = Field(
        default=4, validation_alias="RAG_RELATIONSHIP_PAIRS_PER_REQUEST", ge=1, le=10
    )
    rag_relationship_max_context_tokens: int = Field(
        default=2500,
        validation_alias="RAG_RELATIONSHIP_MAX_CONTEXT_TOKENS",
        ge=500,
        le=20000,
        description="Maximum input tokens sent to the relationship evaluator.",
    )
    rag_relationship_max_output_tokens: int = Field(
        default=1024,
        validation_alias="RAG_RELATIONSHIP_MAX_OUTPUT_TOKENS",
        ge=64,
        le=8192,
        description=(
            "Maximum completion tokens the relationship evaluator may generate. "
            "Prevents runaway output from exhausting the model context window."
        ),
    )
    rag_relationship_min_score: float = Field(
        default=0.55, validation_alias="RAG_RELATIONSHIP_MIN_SCORE", ge=0.0, le=1.0
    )
    rag_relationship_idle_delay_ms: int = Field(
        default=5000,
        validation_alias="RAG_RELATIONSHIP_IDLE_DELAY_MS",
        ge=100,
        le=60000,
    )
    rag_relationship_lease_seconds: int = Field(
        default=300,
        validation_alias="RAG_RELATIONSHIP_LEASE_SECONDS",
        ge=30,
        le=3600,
        description="Seconds a relationship queue claim remains valid without a heartbeat.",
    )
    rag_kb_review_supporting_threshold: int = Field(
        default=3,
        validation_alias="RAG_KB_REVIEW_SUPPORTING_THRESHOLD",
        ge=1,
        le=100,
        description=(
            "Tickets that must link a KB article as SUPPORTING while a different "
            "document fixed them before the article is flagged for review."
        ),
    )
    swagger_ui_url: str = Field(default="/docs", validation_alias="SWAGGER_UI_URL")
    public_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("PUBLIC_BASE_URL", "PUBLIC_URL"),
        description=(
            "Public base URL of this MyPortal instance (e.g. 'https://portal.example.com'). "
            "Used to build callback URLs registered with external services such as Trello "
            "webhooks when the reverse proxy does not forward 'X-Forwarded-Proto' / "
            "'X-Forwarded-Host' headers. If unset, the URL is inferred from the incoming "
            "request, defaulting to https:// when a proxy is detected."
        ),
    )
    recaptcha_site_key: str = Field(default="", validation_alias="RECAPTCHA_SITE_KEY")
    recaptcha_secret_key: str = Field(
        default="", validation_alias="RECAPTCHA_SECRET_KEY", repr=False
    )
    verbose_logging: bool = Field(
        default=False,
        validation_alias="VERBOSE_LOGGING",
        description=(
            "Enable verbose DEBUG-level request and access logging, including "
            "high-frequency tray heartbeat events."
        ),
    )
    log_level: str | None = Field(
        default=None,
        validation_alias="LOG_LEVEL",
        description=(
            "Minimum server log level for console and main application log output. "
            "Accepted values: DEBUG, INFO, WARNING, ERROR, CRITICAL. "
            "Defaults to DEBUG when VERBOSE_LOGGING is true, otherwise INFO."
        ),
    )
    app_log_path: Path | None = Field(
        default=Path("/var/log/myportal/myportal.log"),
        validation_alias="APP_LOG_PATH",
        description=(
            "Main application log file. Receives server events at LOG_LEVEL and above "
            "sent to journald/stdout, with one entry per line and the "
            "feature pack field included for filtering. Set empty to disable."
        ),
    )
    fail2ban_log_path: Path | None = Field(
        default=None,
        validation_alias="FAIL2BAN_LOG_PATH",
    )
    fail2ban_status_path: Path | None = Field(
        default=Path("/var/lib/myportal-fail2ban/status.json"),
        validation_alias="FAIL2BAN_STATUS_PATH",
        description=(
            "Read-only Fail2ban snapshot written every minute by the root "
            "myportal-fail2ban-snapshot.timer and shown on /admin/fail2ban. "
            "Set empty to hide the ban list."
        ),
    )
    fail2ban_whois_enabled: bool = Field(
        default=True,
        validation_alias="FAIL2BAN_WHOIS_ENABLED",
        description=(
            "Look up WHOIS details (ISP, network, country) for addresses on /admin/fail2ban. "
            "Needs outbound TCP port 43 to the regional registries."
        ),
    )
    fail2ban_whois_daily_limit: int = Field(
        default=500,
        ge=10,
        le=5000,
        validation_alias="FAIL2BAN_WHOIS_DAILY_LIMIT",
        description=(
            "Most WHOIS queries sent to each registry server in 24 hours. The background "
            "backfill uses at most 80% of it so manual refreshes still work."
        ),
    )
    fail2ban_whois_cache_days: int = Field(
        default=30,
        ge=1,
        le=365,
        validation_alias="FAIL2BAN_WHOIS_CACHE_DAYS",
        description="Days a saved WHOIS answer is reused before it is looked up again.",
    )

    fail2ban_release_known: bool = Field(
        default=True,
        validation_alias="FAIL2BAN_RELEASE_KNOWN",
        description=(
            "Every hour, unblock addresses that tray agents reported as their public IP in the last 7 days. "
            "Manual blocks are never released."
        ),
    )
    fail2ban_never_block: str | None = Field(
        default=None,
        validation_alias="FAIL2BAN_NEVER_BLOCK",
        description=(
            "Comma-separated addresses and ranges that can't be blocked from the Fail2ban page and are never "
            "sent to the UniFi gateway. Fail2ban's own rules use its ignoreip setting instead."
        ),
    )

    # Fail2ban blocks on a UniFi gateway. Everything that can unblock an
    # address lives here rather than in the web UI.
    unifi_firewall_enabled: bool = Field(
        default=False,
        validation_alias="UNIFI_FIREWALL_ENABLED",
        description="Block every address Fail2ban blocks on a UniFi gateway too. Turning it off empties the lists.",
    )
    unifi_firewall_url: str | None = Field(
        default=None,
        validation_alias="UNIFI_FIREWALL_URL",
        description="HTTPS address of the UniFi gateway on the local network, such as https://192.168.1.1.",
    )
    unifi_firewall_api_key: str | None = Field(
        default=None,
        validation_alias="UNIFI_FIREWALL_API_KEY",
        repr=False,
        description="UniFi Network API key allowed to change the gateway's network lists.",
    )
    unifi_firewall_site: str = Field(
        default="",
        validation_alias="UNIFI_FIREWALL_SITE",
        description="UniFi site name. Only needed when the gateway's controller has several sites.",
    )
    unifi_firewall_verify_ssl: bool = Field(
        default=False,
        validation_alias="UNIFI_FIREWALL_VERIFY_SSL",
        description="Check the gateway's certificate. Gateways ship a self-signed one, so this is off by default.",
    )
    unifi_firewall_ipv4_list: str = Field(
        default="MyPortal blocked IPv4",
        validation_alias="UNIFI_FIREWALL_IPV4_LIST",
        description="Name of the UniFi IPv4 network list MyPortal keeps up to date.",
    )
    unifi_firewall_ipv6_list: str = Field(
        default="MyPortal blocked IPv6",
        validation_alias="UNIFI_FIREWALL_IPV6_LIST",
        description="Name of the UniFi IPv6 network list MyPortal keeps up to date.",
    )
    unifi_firewall_max_entries: int = Field(
        default=10000,
        ge=1,
        le=100000,
        validation_alias="UNIFI_FIREWALL_MAX_ENTRIES",
        description="Most addresses MyPortal puts in each UniFi list. Lower it if the gateway refuses a long list.",
    )
    unifi_firewall_keep_blocked: str = Field(
        default="off",
        validation_alias="UNIFI_FIREWALL_KEEP_BLOCKED",
        description=(
            "Whether addresses stay blocked on the UniFi gateway after Fail2ban releases them: 'off', 'all', "
            "or a comma-separated list of jails. Addresses tray agents reported and UNIFI_FIREWALL_AUTO_UNBLOCK are still released."
        ),
    )
    unifi_firewall_auto_unblock: str | None = Field(
        default=None,
        validation_alias="UNIFI_FIREWALL_AUTO_UNBLOCK",
        description=(
            "Comma-separated addresses and ranges the UniFi gateway always unblocks when Fail2ban does, even "
            "when UNIFI_FIREWALL_KEEP_BLOCKED would keep them."
        ),
    )
    log_rotation: str | None = Field(
        default="00:00",
        validation_alias="LOG_ROTATION",
        description=(
            "Loguru rotation policy for disk log sinks. Defaults to midnight daily. "
            "Accepts a size (e.g. '50 MB'), an interval (e.g. '1 day'), or a clock "
            "time (e.g. '00:00'). Set empty to disable."
        ),
    )
    log_retention: str | None = Field(
        default="7 days",
        validation_alias="LOG_RETENTION",
        description=(
            "Loguru retention policy controlling how long old rotated log files are kept "
            "(e.g. '30 days', '4 weeks'). Set empty to keep indefinitely."
        ),
    )
    log_compression: str | None = Field(
        default="gz",
        validation_alias="LOG_COMPRESSION",
        description=(
            "Compression format applied to rotated log files (e.g. 'gz', 'zip'). "
            "Set empty to keep rotated files uncompressed."
        ),
    )
    error_log_path: Path | None = Field(
        default=None,
        validation_alias="ERROR_LOG_PATH",
        description=(
            "Optional dedicated log file that receives WARNING and above only. "
            "Useful for tailing 'just the bad stuff' for troubleshooting."
        ),
    )
    audit_retention_days: int = Field(
        default=365,
        validation_alias="AUDIT_RETENTION_DAYS",
        ge=0,
        description=(
            "Number of days of audit_logs history to retain. Set to 0 to disable pruning."
        ),
    )
    ai_tag_threshold: int = Field(
        default=1,
        validation_alias="AI_TAG_THRESHOLD",
        ge=1,
    )
    ticket_ai_triage_enabled: bool = Field(
        default=True,
        validation_alias="TICKET_AI_TRIAGE_ENABLED",
        description=(
            "Suggest a category, priority, likely duplicate, missing-detail "
            "questions and an assignee for each new ticket with one AI call. "
            "Suggestions are only applied when a technician accepts them."
        ),
    )
    ticket_ai_refresh_debounce_seconds: float = Field(
        default=45,
        validation_alias="TICKET_AI_REFRESH_DEBOUNCE_SECONDS",
        ge=0,
        le=3600,
        description=(
            "Seconds a ticket must be quiet before its combined AI summary and "
            "tags refresh runs. Each new reply restarts the timer; 0 runs it "
            "straight away in the background."
        ),
    )
    ticket_user_resolved_status: str = Field(
        default="resolved",
        validation_alias="TICKET_USER_RESOLVED_STATUS",
        description=(
            "Ticket status applied when an end user clicks \"My issue is "
            "resolved\" on the portal ticket page. Falls back to 'resolved' "
            "when unset or not a configured ticket status."
        ),
    )
    bcp_enabled: bool = Field(
        default=True,
        validation_alias="BCP_ENABLED",
    )
    essential8_compliance_marketing_url: str = Field(
        default="/marketing/essential8",
        validation_alias="ESSENTIAL8_COMPLIANCE_MARKETING_URL",
        description=(
            "Customer-facing base URL for Essential 8 compliance upsell CTAs. "
            "Accepts either a relative path (e.g. '/marketing/essential8') "
            "or an absolute HTTP(S) URL. MyPortal appends '?element=<slug>' "
            "per control by default; optional '{element}' placeholders are "
            "also supported in the configured URL."
        ),
    )
    bcp_compliance_marketing_url: str = Field(
        default="/marketing/bcp",
        validation_alias="BCP_COMPLIANCE_MARKETING_URL",
        description=(
            "Customer-facing help page URL for BCP compliance upsell CTAs. "
            "Accepts either a relative path (e.g. '/marketing/bcp') "
            "or an absolute HTTP(S) URL."
        ),
    )
    enable_hsts: bool = Field(
        default=False,
        validation_alias="ENABLE_HSTS",
    )
    hsts_include_subdomains: bool = Field(
        default=False,
        validation_alias="HSTS_INCLUDE_SUBDOMAINS",
        description=(
            "Also force HTTPS on every subdomain of the portal's host name. "
            "Turn on only when all of them serve HTTPS."
        ),
    )
    hsts_preload: bool = Field(
        default=False,
        validation_alias="HSTS_PRELOAD",
        description=(
            "Allow the portal's domain on the browsers' HSTS preload list. "
            "Implies HSTS_INCLUDE_SUBDOMAINS and takes months to undo."
        ),
    )

    # MCP (Model Context Protocol) Server Configuration
    mcp_enabled: bool = Field(
        default=False,
        validation_alias="MCP_ENABLED",
    )
    mcp_token: str | None = Field(
        default=None,
        validation_alias="MCP_TOKEN",
    )
    mcp_allowed_models: str = Field(
        default="users,tickets,change_log",
        validation_alias="MCP_ALLOWED_MODELS",
    )
    mcp_readonly: bool = Field(
        default=True,
        validation_alias="MCP_READONLY",
    )
    general_rate_limit: int = Field(
        default=1200,
        validation_alias="GENERAL_RATE_LIMIT",
        ge=1,
        description="Maximum general HTTP requests per rate-limit window per session or IP.",
    )
    general_rate_limit_window_seconds: int = Field(
        default=60,
        validation_alias="GENERAL_RATE_LIMIT_WINDOW_SECONDS",
        ge=1,
        description="Window in seconds for the general HTTP request rate limit.",
    )
    api_keys_default_deny_when_unscoped: bool = Field(
        default=False,
        validation_alias="API_KEYS_DEFAULT_DENY_WHEN_UNSCOPED",
        description=(
            "When true, API keys whose permissions list is empty are denied on "
            "every endpoint (default-deny). When false (current behaviour) such "
            "keys may call any API-key endpoint, and a warning is logged."
        ),
    )

    mcp_rate_limit: int = Field(
        default=60,
        validation_alias="MCP_RATE_LIMIT",
    )
    mcp_log_tools_enabled: bool = Field(
        default=True,
        validation_alias="MCP_LOG_TOOLS_ENABLED",
        description=(
            "Enable the audit-log and application-log MCP tools "
            "(search_audit_logs, get_audit_log, get_application_logs). "
            "Set to false to hide these tools from MCP clients."
        ),
    )
    mcp_log_max_lines: int = Field(
        default=500,
        validation_alias="MCP_LOG_MAX_LINES",
        ge=1,
        description=(
            "Maximum number of log lines that get_application_logs may return "
            "in a single call. Capped at this value even when the caller requests more."
        ),
    )

    # Matrix.org Chat Integration
    matrix_enabled: bool = Field(default=False, validation_alias="MATRIX_ENABLED")
    matrix_homeserver_url: str | None = Field(
        default=None, validation_alias="MATRIX_HOMESERVER_URL"
    )
    matrix_server_name: str | None = Field(
        default=None, validation_alias="MATRIX_SERVER_NAME"
    )
    matrix_bot_user_id: str | None = Field(
        default=None, validation_alias="MATRIX_BOT_USER_ID"
    )
    matrix_bot_access_token: str | None = Field(
        default=None, validation_alias="MATRIX_BOT_ACCESS_TOKEN"
    )
    matrix_device_id: str | None = Field(
        default=None, validation_alias="MATRIX_DEVICE_ID"
    )
    matrix_is_self_hosted: bool = Field(
        default=False, validation_alias="MATRIX_IS_SELF_HOSTED"
    )
    matrix_admin_access_token: str | None = Field(
        default=None, validation_alias="MATRIX_ADMIN_ACCESS_TOKEN"
    )
    matrix_default_room_preset: str = Field(
        default="private_chat", validation_alias="MATRIX_DEFAULT_ROOM_PRESET"
    )
    matrix_e2ee_enabled: bool = Field(
        default=False, validation_alias="MATRIX_E2EE_ENABLED"
    )
    matrix_invite_domain: str | None = Field(
        default=None, validation_alias="MATRIX_INVITE_DOMAIN"
    )
    ai_agent_name: str = Field(default="Sophia", validation_alias="AI_AGENT_NAME")

    matrixbot_ai_waiting_assistant_enabled: bool = Field(
        default=False, validation_alias="MATRIXBOT_AI_WAITING_ASSISTANT_ENABLED"
    )
    matrixbot_ai_ollama_enabled: bool = Field(
        default=False, validation_alias="MATRIXBOT_AI_OLLAMA_ENABLED"
    )
    matrixbot_ai_ollama_url: str | None = Field(
        default=None, validation_alias="MATRIXBOT_AI_OLLAMA_URL"
    )
    matrixbot_ai_ollama_model: str | None = Field(
        default=None, validation_alias="MATRIXBOT_AI_OLLAMA_MODEL"
    )
    matrixbot_ai_ollama_provider: str = Field(
        default="ollama", validation_alias="MATRIXBOT_AI_OLLAMA_PROVIDER"
    )
    matrixbot_ai_ollama_api_key: str | None = Field(
        default=None, validation_alias="MATRIXBOT_AI_OLLAMA_API_KEY"
    )
    # AI troubleshooting agent (tray endpoint log collection + local LLM).
    # Dedicated LLM settings so the troubleshooter can use a different model /
    # endpoint / key than the Matrix-bot AI waiting assistant above. When none
    # of these are set, build_troubleshoot_llm_config() falls back to the
    # MATRIXBOT_AI_OLLAMA_* values.
    troubleshoot_llm_base_url: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_LLM_BASE_URL"
    )
    troubleshoot_llm_model: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_LLM_MODEL"
    )
    troubleshoot_llm_api_key: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_LLM_API_KEY"
    )
    # RMM findings: a platform-wide analysis of RMM data for abnormalities.
    # Dedicated LLM settings; when none are set the troubleshooter's LLM
    # (build_troubleshoot_llm_config) is used.
    findings_enabled: bool = Field(default=True, validation_alias="FINDINGS_ENABLED")
    findings_ai_enabled: bool = Field(default=True, validation_alias="FINDINGS_AI_ENABLED")
    findings_interval_hours: int = Field(
        default=6, ge=1, le=168, validation_alias="FINDINGS_INTERVAL_HOURS"
    )
    findings_baseline_days: int = Field(
        default=7, ge=2, le=30, validation_alias="FINDINGS_BASELINE_DAYS"
    )
    findings_llm_base_url: str | None = Field(
        default=None, validation_alias="FINDINGS_LLM_BASE_URL"
    )
    findings_llm_model: str | None = Field(
        default=None, validation_alias="FINDINGS_LLM_MODEL"
    )
    findings_llm_api_key: str | None = Field(
        default=None, validation_alias="FINDINGS_LLM_API_KEY"
    )
    findings_llm_max_prompt_chars: int = Field(
        default=60_000, ge=8_000, le=2_000_000, validation_alias="FINDINGS_LLM_MAX_PROMPT_CHARS"
    )
    # Marketing Assistant: writes marketing page sections from websites an
    # admin lists for the page. Dedicated LLM settings; when none are set the
    # troubleshooter's LLM (build_troubleshoot_llm_config) is used.
    marketing_assistant_llm_base_url: str | None = Field(
        default=None, validation_alias="MARKETING_ASSISTANT_LLM_BASE_URL"
    )
    marketing_assistant_llm_model: str | None = Field(
        default=None, validation_alias="MARKETING_ASSISTANT_LLM_MODEL"
    )
    marketing_assistant_llm_api_key: str | None = Field(
        default=None, validation_alias="MARKETING_ASSISTANT_LLM_API_KEY"
    )
    marketing_assistant_max_sources: int = Field(
        default=10, ge=1, le=25, validation_alias="MARKETING_ASSISTANT_MAX_SOURCES"
    )
    marketing_assistant_max_images: int = Field(
        default=6, ge=0, le=12, validation_alias="MARKETING_ASSISTANT_MAX_IMAGES"
    )
    marketing_assistant_min_sources_per_claim: int = Field(
        default=1, ge=1, le=5, validation_alias="MARKETING_ASSISTANT_MIN_SOURCES_PER_CLAIM"
    )
    # Optional public web search for the multi-stage troubleshooter. Off by
    # default: when enabled, generic (LLM-written, no customer details) search
    # terms are sent to the configured search provider and the top public
    # pages are read for troubleshooting steps.
    troubleshoot_web_search_enabled: bool = Field(
        default=False, validation_alias="TROUBLESHOOT_WEB_SEARCH_ENABLED"
    )
    troubleshoot_web_search_provider: str = Field(
        default="searxng", validation_alias="TROUBLESHOOT_WEB_SEARCH_PROVIDER"
    )
    troubleshoot_web_search_url: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_WEB_SEARCH_URL"
    )
    troubleshoot_web_search_api_key: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_WEB_SEARCH_API_KEY"
    )
    troubleshoot_web_search_max_pages: int = Field(
        default=3, validation_alias="TROUBLESHOOT_WEB_SEARCH_MAX_PAGES", ge=1, le=5
    )
    # Extra folders the troubleshooter may read log files from, on top of the
    # built-in list, separated by ";". The tray agent re-checks each one.
    troubleshoot_log_folders_windows: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_LOG_FOLDERS_WINDOWS"
    )
    troubleshoot_log_folders_macos: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_LOG_FOLDERS_MACOS"
    )
    # Extra Windows event log channels the troubleshooter and health check may
    # read, on top of the built-in list, separated by ";". Channels approved on
    # /admin/required-logs are added too. The tray agent re-checks each name.
    troubleshoot_event_logs_windows: str | None = Field(
        default=None, validation_alias="TROUBLESHOOT_EVENT_LOGS_WINDOWS"
    )
    # Health check (AI): on physical Windows hardware the tray agent may install
    # the PawnIO driver for the length of the check to read hardware sensors
    # (CPU/GPU/motherboard temperatures, fans, voltages), removing it again
    # straight afterwards. Set to false to never install it.
    health_check_pawnio_enabled: bool = Field(
        default=True, validation_alias="HEALTH_CHECK_PAWNIO_ENABLED"
    )
    # Health check (AI): every computer with the RMM agent runs one health
    # check a month at a random day and time. Set to false to run them only
    # when a technician asks.
    health_check_monthly_enabled: bool = Field(
        default=True, validation_alias="HEALTH_CHECK_MONTHLY_ENABLED"
    )
    matrixbot_ai_response_delay_minutes: int = Field(
        default=5, validation_alias="MATRIXBOT_AI_RESPONSE_DELAY_MINUTES", ge=1
    )
    matrixbot_ai_max_responses: int = Field(
        default=2, validation_alias="MATRIXBOT_AI_MAX_RESPONSES", ge=0
    )
    matrixbot_ai_idle_close_minutes: int = Field(
        default=10, validation_alias="MATRIXBOT_AI_IDLE_CLOSE_MINUTES", ge=1
    )
    matrixbot_ai_kb_confidence_threshold: float = Field(
        default=50.0,
        validation_alias="MATRIXBOT_AI_KB_CONFIDENCE_THRESHOLD",
        ge=0,
        le=100,
    )
    matrixbot_ai_queue_retry_minutes: int = Field(
        default=5, validation_alias="MATRIXBOT_AI_QUEUE_RETRY_MINUTES", ge=1
    )
    matrixbot_ai_queue_timeout_minutes: int = Field(
        default=60, validation_alias="MATRIXBOT_AI_QUEUE_TIMEOUT_MINUTES", ge=1
    )
    matrixbot_ai_concurrency_limit: int = Field(
        default=4, validation_alias="MATRIXBOT_AI_CONCURRENCY_LIMIT", ge=1, le=25
    )
    matrixbot_ai_provider_concurrency_limit: int = Field(
        default=2,
        validation_alias="MATRIXBOT_AI_PROVIDER_CONCURRENCY_LIMIT",
        ge=1,
        le=25,
    )
    matrixbot_ai_show_match_tags: bool = Field(
        default=True, validation_alias="MATRIXBOT_AI_SHOW_MATCH_TAGS"
    )
    ntfy_chat_new_enabled: bool = Field(
        default=False, validation_alias="NTFY_CHAT_NEW_ENABLED"
    )
    ntfy_chat_reply_enabled: bool = Field(
        default=False, validation_alias="NTFY_CHAT_REPLY_ENABLED"
    )

    # IP Whitelisting Configuration
    ip_whitelist_enabled: bool = Field(
        default=False,
        validation_alias="IP_WHITELIST_ENABLED",
    )
    ip_whitelist: str = Field(
        default="",
        validation_alias="IP_WHITELIST",
    )
    ip_whitelist_admin_only: bool = Field(
        default=True,
        validation_alias="IP_WHITELIST_ADMIN_ONLY",
    )
    # Trusted networks for staff and configuration pages. When set, only
    # these IPs/CIDR ranges can open the paths listed in
    # app.security.trusted_networks.DEFAULT_RESTRICTED_PATHS (plus
    # TRUSTED_IP_EXTRA_PATHS, minus TRUSTED_IP_EXEMPT_PATHS). Empty = allow all.
    trusted_ips: str = Field(
        default="",
        validation_alias="TRUSTED_IPS",
    )
    trusted_ip_extra_paths: str = Field(
        default="",
        validation_alias="TRUSTED_IP_EXTRA_PATHS",
    )
    trusted_ip_exempt_paths: str = Field(
        default="",
        validation_alias="TRUSTED_IP_EXEMPT_PATHS",
    )
    honeypot_enabled: bool = Field(
        default=True,
        validation_alias="HONEYPOT_ENABLED",
        description=(
            "Log requests for paths the portal does not serve as HONEYPOT TRAP "
            "or HONEYPOT PROBE lines so the bundled Fail2ban jails can block "
            "scanning bots with iptables."
        ),
    )

    # Comma-separated list of trusted proxy IP/CIDR ranges. When set, the
    # application will honour ``X-Forwarded-For`` and ``X-Real-IP`` headers
    # only when the direct peer is one of these addresses. When empty, proxy
    # headers are ignored and the direct socket peer is used as the client IP.
    trusted_proxies: str = Field(
        default="",
        validation_alias="TRUSTED_PROXIES",
    )

    # Optional traefik/whoami-compatible endpoint hosted by the server owner.
    # Tray agents call it over IPv4 and IPv6 to discover their network's WAN
    # addresses (falling back to icanhazip.com), and network scanners use it
    # for the scanned network's WAN address.
    wan_ip_source_url: AnyHttpUrl | None = Field(
        default=None,
        validation_alias="WAN_IP_SOURCE_URL",
    )
    wan_ip_source_field: str = Field(
        default="X-Forwarded-For",
        validation_alias="WAN_IP_SOURCE_FIELD",
        min_length=1,
    )

    # Shodan integration. The key and the plan's monthly limits live in the
    # environment; on/off switches and address rules live on /admin/shodan.
    shodan_api_key: str | None = Field(default=None, validation_alias="SHODAN_API_KEY")
    shodan_base_url: str = Field(default="https://api.shodan.io", validation_alias="SHODAN_BASE_URL")
    shodan_monthly_query_credits: int = Field(
        default=100,
        ge=0,
        validation_alias="SHODAN_MONTHLY_QUERY_CREDITS",
        description="Host lookups MyPortal may make each calendar month (one credit per lookup).",
    )
    shodan_monthly_scan_credits: int = Field(
        default=0,
        ge=0,
        validation_alias="SHODAN_MONTHLY_SCAN_CREDITS",
        description="On-demand rescans MyPortal may request each month (one scan credit per address).",
    )
    shodan_monitored_ip_limit: int = Field(
        default=16,
        ge=0,
        validation_alias="SHODAN_MONITORED_IP_LIMIT",
        description="Most company addresses kept on the monthly scan schedule.",
    )
    shodan_reserve_percent: int = Field(
        default=10,
        ge=0,
        le=90,
        validation_alias="SHODAN_RESERVE_PERCENT",
        description="Share of monthly credits the schedule never uses, kept for manual checks and new addresses.",
    )
    shodan_fail2ban_monthly_limit: int = Field(
        default=0,
        ge=0,
        validation_alias="SHODAN_FAIL2BAN_MONTHLY_LIMIT",
        description="Most credits Fail2ban reputation checks may use each month; 0 shares whatever the schedule leaves.",
    )
    shodan_cache_days: int = Field(
        default=7,
        ge=1,
        le=31,
        validation_alias="SHODAN_CACHE_DAYS",
        description="Days a Fail2ban reputation result is reused before it is looked up again.",
    )

    # Huntress integration. Credentials are kept in environment variables so the
    # module exposes only an enable/disable toggle in the modules admin UI.
    huntress_api_key: str | None = Field(
        default=None,
        validation_alias="HUNTRESS_API_KEY",
    )
    huntress_api_secret: str | None = Field(
        default=None,
        validation_alias="HUNTRESS_API_SECRET",
    )
    huntress_base_url: str = Field(
        default="https://api.huntress.io/v1",
        validation_alias="HUNTRESS_BASE_URL",
    )
    # Curricula / Huntress Managed SAT API. Kept separate from the Huntress
    # partner API because Managed SAT is served from Curricula's API host.
    curricula_api_key: str | None = Field(
        default=None,
        validation_alias="CURRICULA_API_KEY",
    )
    curricula_api_secret: str | None = Field(
        default=None,
        validation_alias="CURRICULA_API_SECRET",
    )
    curricula_base_url: str = Field(
        default="https://mycurricula.com/api/v1",
        validation_alias="CURRICULA_BASE_URL",
    )
    # Asset warranty lookup. Each vendor's free warranty interface is used
    # only when its credentials are set; Lenovo's public support-site lookup
    # needs none. The module is enabled from Admin -> Modules.
    warranty_lookup_dell_client_id: str | None = Field(
        default=None,
        validation_alias="WARRANTY_LOOKUP_DELL_CLIENT_ID",
    )
    warranty_lookup_dell_client_secret: str | None = Field(
        default=None,
        validation_alias="WARRANTY_LOOKUP_DELL_CLIENT_SECRET",
    )
    warranty_lookup_hp_api_key: str | None = Field(
        default=None,
        validation_alias="WARRANTY_LOOKUP_HP_API_KEY",
    )
    warranty_lookup_hp_api_secret: str | None = Field(
        default=None,
        validation_alias="WARRANTY_LOOKUP_HP_API_SECRET",
    )
    warranty_lookup_lenovo_client_id: str | None = Field(
        default=None,
        validation_alias="WARRANTY_LOOKUP_LENOVO_CLIENT_ID",
    )
    warranty_lookup_refresh_days: int = Field(
        default=30,
        ge=1,
        validation_alias="WARRANTY_LOOKUP_REFRESH_DAYS",
    )
    warranty_lookup_batch_size: int = Field(
        default=200,
        ge=1,
        validation_alias="WARRANTY_LOOKUP_BATCH_SIZE",
    )
    # GitHub integration (used for fetching the latest tray MSI on startup)
    github_token: str | None = Field(
        default=None,
        validation_alias="GITHUB_TOKEN",
    )
    github_tray_msi_repo: str = Field(
        default="bradhawkins85/MyPortal",
        validation_alias="GITHUB_TRAY_MSI_REPO",
    )
    # RustDesk server settings (RustDesk > Settings > Network > Export), applied
    # to a device each time a technician starts a RustDesk session.
    rustdesk_cfg: str = Field(default="", validation_alias="RUSTDESK_CFG")
    # RustDesk client options (``--option <key> <value>``) applied with the
    # server config, as semicolon-separated ``key=value`` pairs.
    rustdesk_options: str = Field(default="", validation_alias="RUSTDESK_OPTIONS")
    # Optional RustDesk installer (.exe for Windows) used when a device does not
    # have RustDesk yet. When blank, use the latest stable GitHub release.
    rustdesk_installer_url: str = Field(default="", validation_alias="RUSTDESK_INSTALLER_URL")
    # The same for Macs (a .dmg holding RustDesk.app).
    rustdesk_macos_installer_url: str = Field(default="", validation_alias="RUSTDESK_MACOS_INSTALLER_URL")
    # Minutes the RustDesk service may run with no technician connected before
    # the RMM agent stops it (and sets it to start manually). 0 never stops it.
    rustdesk_idle_stop_minutes: int = Field(
        default=60, ge=0, le=10080, validation_alias="RUSTDESK_IDLE_STOP_MINUTES"
    )
    # MeshCentral (Scripts > Remote control). One MeshCentral server per deployment,
    # so these are global like RUSTDESK_CFG. When a technician starts a MeshCentral
    # session, the RMM agent installs the MeshCentral agent into a device group
    # named after the device's company, so the device lands in its company's group
    # rather than one shared group. MESHCENTRAL_SERVER_URL is the site address,
    # MESHCENTRAL_USERNAME the user technicians sign in as, and
    # MESHCENTRAL_LOGIN_TOKEN_KEY the long hex printed by
    # `node node_modules/meshcentral --logintokenkey` on the server.
    meshcentral_server_url: str = Field(default="", validation_alias="MESHCENTRAL_SERVER_URL")
    meshcentral_username: str = Field(default="", validation_alias="MESHCENTRAL_USERNAME")
    meshcentral_login_token_key: str = Field(default="", validation_alias="MESHCENTRAL_LOGIN_TOKEN_KEY")

    @model_validator(mode="after")
    def _enforce_production_secret_strength(self) -> "Settings":
        """Refuse to boot with weak or placeholder secrets.

        The checks apply in every environment (including an unset
        ``ENVIRONMENT``, ``staging`` and so on) and are skipped only when
        ``ENVIRONMENT`` is *explicitly* set to ``development`` or ``test`` so
        local work and the test suite are not disrupted. Relying on the
        ``development`` default no longer bypasses the check. The same
        validation is applied to ``SESSION_SECRET`` and ``TOTP_ENCRYPTION_KEY``
        because both are used for authenticated encryption / signing.
        """

        environment = (self.environment or "").strip().lower()
        explicitly_set = "environment" in self.model_fields_set
        if explicitly_set and environment in _SECRET_CHECK_EXEMPT_ENVIRONMENTS:
            return self

        errors: list[str] = []
        for name, value in (
            ("SESSION_SECRET", self.secret_key),
            ("TOTP_ENCRYPTION_KEY", self.totp_encryption_key),
        ):
            weak, reason = _is_weak_secret(value)
            if weak:
                errors.append(f"{name} {reason}")

        # Feature-gated secrets: only required when the related feature is on.
        if self.mcp_enabled:
            weak, reason = _is_weak_secret(self.mcp_token)
            if weak:
                errors.append(f"MCP_TOKEN {reason} (required when MCP_ENABLED=true)")

        if errors:
            raise ValueError(
                f"Refusing to start (ENVIRONMENT={environment or 'unset'}) with weak secrets: "
                + "; ".join(errors)
                + ". Generate strong values with "
                + '`python -c "import secrets; print(secrets.token_urlsafe(48))"` '
                + "and update your .env file."
            )
        return self

    @field_validator(
        "smtp_use_tls",
        "enable_csrf",
        "enable_auto_refresh",
        "force_env_module_settings",
        "disable_caching",
        "bcp_enabled",
        "enable_hsts",
        "hsts_include_subdomains",
        "hsts_preload",
        "mcp_enabled",
        "mcp_readonly",
        "mcp_log_tools_enabled",
        "ip_whitelist_enabled",
        "ip_whitelist_admin_only",
        "honeypot_enabled",
        "matrix_enabled",
        "matrix_is_self_hosted",
        "matrix_e2ee_enabled",
        "matrixbot_ai_waiting_assistant_enabled",
        "matrixbot_ai_ollama_enabled",
        "matrixbot_ai_show_match_tags",
        mode="before",
    )
    @classmethod
    def _strip_inline_comments(cls, value: bool | str) -> bool | str:
        """Strip inline comments from boolean fields in environment variables.

        Environment files may contain inline comments like:
            IP_WHITELIST_ADMIN_ONLY=true  # admin routes only

        This validator removes the comment portion to allow proper boolean parsing.
        """
        if isinstance(value, str):
            # Split on '#' and take the first part, then strip whitespace
            value = value.split("#")[0].strip()
        return value

    @field_validator("asset_type_mode", mode="before")
    @classmethod
    def _normalize_asset_type_mode(cls, value: str | None) -> str:
        """Validate ASSET_TYPE_MODE, treating an empty value as "auto"."""

        normalized = str(value or "").split("#")[0].strip().lower() or "auto"
        if normalized not in {"auto", "custom", "manual"}:
            raise ValueError("ASSET_TYPE_MODE must be one of: auto, custom, manual")
        return normalized

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: str | None) -> str | None:
        """Normalize optional LOG_LEVEL values from environment files."""

        if value is None:
            return None
        if isinstance(value, str):
            normalized = value.split("#")[0].strip().upper()
            if normalized == "":
                return None
            allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
            if normalized not in allowed:
                allowed_values = ", ".join(sorted(allowed))
                raise ValueError(f"LOG_LEVEL must be one of: {allowed_values}")
            return normalized
        return value

    @field_validator(
        "app_log_path",
        "fail2ban_log_path",
        "fail2ban_status_path",
        "error_log_path",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none_for_paths(
        cls, value: Path | str | None
    ) -> Path | str | None:
        """Coerce blank path environment variables to ``None`` so file sinks can be disabled."""

        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("wan_ip_source_url", mode="before")
    @classmethod
    def _default_wan_ip_source_scheme(cls, value: Any) -> Any:
        """Accept a bare host such as ``whoami.mydomain.com`` as an https URL."""

        if isinstance(value, str):
            value = value.strip()
            if value and "://" not in value:
                return "https://" + value
        return value

    @field_validator(
        "syncro_webhook_url",
        "verify_webhook_url",
        "portal_url",
        "gitea_webhook_url",
        "licenses_webhook_url",
        "shop_webhook_url",
        "sms_endpoint",
        "stock_feed_url",
        "wan_ip_source_url",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:  # type: ignore[override]
        """Coerce blank environment variables to ``None`` so optional URLs stay optional."""

        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("allowed_origins", "passkey_allowed_origins")
    @classmethod
    def _validate_allowed_origins(cls, value: str) -> str:
        """Validate comma-separated origins and reject wildcard origins."""

        if not value.strip():
            return value

        url_adapter = TypeAdapter(AnyHttpUrl)
        origins = [origin.strip() for origin in value.split(",") if origin.strip()]

        for origin in origins:
            if origin == "*":
                raise ValueError("ALLOWED_ORIGINS cannot include wildcard '*'.")
            try:
                url_adapter.validate_python(origin)
            except (
                ValidationError
            ) as exc:  # pragma: no cover - exercised in settings construction
                raise ValueError(
                    f"Invalid CORS origin in ALLOWED_ORIGINS: {origin}"
                ) from exc

        return value

    def passkey_allowed_origin_list(self) -> list[str]:
        origins = [
            origin.strip()
            for origin in self.passkey_allowed_origins.split(",")
            if origin.strip()
        ]
        if origins:
            return origins
        if self.portal_url:
            from urllib.parse import urlsplit

            parts = urlsplit(self.portal_url.unicode_string())
            if parts.scheme and parts.netloc:
                return [f"{parts.scheme}://{parts.netloc}"]
        return ["http://localhost:8000"]

    @field_validator(
        "essential8_compliance_marketing_url",
        "bcp_compliance_marketing_url",
        mode="before",
    )
    @classmethod
    def _validate_marketing_help_url(cls, value: str) -> str:
        """Allow only safe relative paths or absolute HTTP(S) marketing URLs.

        Rules:
        - Accept `/path` style links such as `/marketing/essential8`.
        - Accept absolute HTTP(S) URLs.
        - Reject script/data schemes and protocol-relative values (`//...`).
        """

        if not isinstance(value, str):
            raise ValueError("Marketing URL must be a string.")

        normalised = value.strip()
        if not normalised:
            raise ValueError("Marketing URL cannot be empty.")

        lowered = normalised.lower()
        if lowered.startswith(("javascript:", "data:", "vbscript:")):
            raise ValueError("Marketing URL must not use script/data schemes.")

        if normalised.startswith("//"):
            raise ValueError("Marketing URL must not be protocol-relative.")

        if normalised.startswith("/"):
            return normalised

        candidate = normalised.replace(
            "{element}", _MARKETING_ELEMENT_PLACEHOLDER_SAMPLE
        )
        try:
            TypeAdapter(AnyHttpUrl).validate_python(candidate)
        except ValidationError as exc:
            raise ValueError(
                "Marketing URL must be a relative path or absolute HTTP(S) URL."
            ) from exc
        return normalised

    def is_production(self) -> bool:
        """Return True when the application is running in production mode."""

        return (self.environment or "").strip().lower() == "production"

    def hsts_effective(self) -> bool:
        """Whether the HSTS header should be sent.

        Defaults to ``True`` in production and to the explicit ``enable_hsts``
        setting everywhere else. Operators can still force-disable HSTS in
        production by setting ``ENABLE_HSTS=false``.
        """

        if self.enable_hsts:
            return True
        # In production, default to on unless explicitly disabled. We detect
        # an explicit disable by checking whether the raw env var was set.
        import os

        raw = os.environ.get("ENABLE_HSTS")
        if self.is_production() and (raw is None or raw.strip() == ""):
            return True
        return self.enable_hsts

    def trusted_proxy_networks(self) -> list[Any]:
        """Parse the TRUSTED_PROXIES setting into a list of ``ip_network`` objects."""

        from ipaddress import ip_network

        entries: list[Any] = []
        for entry in self.trusted_proxies.split(","):
            value = entry.strip()
            if not value:
                continue
            try:
                entries.append(ip_network(value, strict=False))
            except ValueError:  # pragma: no cover - logged in middleware layer
                continue
        return entries

    model_config = SettingsConfigDict(
        env_file=(Path(__file__).resolve().parent.parent.parent / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


class TemplatesConfig(BaseModel):
    """Configuration for templating and theming."""

    static_path: Path = Path(__file__).resolve().parent.parent / "static"
    template_path: Path = Path(__file__).resolve().parent.parent / "templates"
    theme_name: str = "default"


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_templates_config() -> TemplatesConfig:
    return TemplatesConfig()
