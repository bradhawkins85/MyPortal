from __future__ import annotations

import logging
import tempfile
from importlib import import_module
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from loguru import logger

TRAY_HEARTBEAT_PATH = "/api/tray/heartbeat"


# Context variables that carry per-request state into every log line emitted
# while handling that request. Set by the request logging middleware (and any
# other entry point such as scheduled tasks).
_request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)
_user_id_ctx: ContextVar[int | None] = ContextVar("user_id", default=None)
_route_ctx: ContextVar[str | None] = ContextVar("route", default=None)
_client_ip_ctx: ContextVar[str | None] = ContextVar("client_ip", default=None)
# (impersonator user id, impersonated user id) while an administrator is
# signed in as someone else. Set whenever a browser session is loaded.
_impersonation_ctx: ContextVar[tuple[int, int] | None] = ContextVar("impersonation", default=None)


def set_request_context(
    *,
    request_id: str | None = None,
    user_id: int | None = None,
    route: str | None = None,
    client_ip: str | None = None,
) -> dict[str, Any]:
    """Set per-request context vars and return reset tokens for later restore.

    The returned dict can be passed to :func:`reset_request_context` to undo
    only the keys that were actually set. This makes the helper safe to call
    multiple times during a request without leaking state across requests.
    """

    tokens: dict[str, Any] = {}
    if request_id is not None:
        tokens["request_id"] = _request_id_ctx.set(request_id)
    if user_id is not None:
        tokens["user_id"] = _user_id_ctx.set(user_id)
    if route is not None:
        tokens["route"] = _route_ctx.set(route)
    if client_ip is not None:
        tokens["client_ip"] = _client_ip_ctx.set(client_ip)
    return tokens


def reset_request_context(tokens: dict[str, Any]) -> None:
    """Reset context vars previously set via :func:`set_request_context`."""

    for key, token in tokens.items():
        try:
            if key == "request_id":
                _request_id_ctx.reset(token)
            elif key == "user_id":
                _user_id_ctx.reset(token)
            elif key == "route":
                _route_ctx.reset(token)
            elif key == "client_ip":
                _client_ip_ctx.reset(token)
        except (LookupError, ValueError):  # pragma: no cover - defensive
            continue


def get_request_context() -> dict[str, Any]:
    """Return a snapshot of the current request context for logs/audit."""

    snapshot: dict[str, Any] = {}
    request_id = _request_id_ctx.get()
    if request_id:
        snapshot["request_id"] = request_id
    user_id = _user_id_ctx.get()
    if user_id is not None:
        snapshot["user_id"] = user_id
    route = _route_ctx.get()
    if route:
        snapshot["route"] = route
    client_ip = _client_ip_ctx.get()
    if client_ip:
        snapshot["client_ip"] = client_ip
    return snapshot


def set_impersonation_context(impersonator_user_id: int | None, impersonated_user_id: int) -> None:
    """Record who is behind the current session, or clear it for an ordinary one."""

    _impersonation_ctx.set(
        None if impersonator_user_id is None else (impersonator_user_id, impersonated_user_id)
    )


def get_impersonation_context() -> tuple[int, int] | None:
    """Return ``(impersonator user id, impersonated user id)``, if impersonating."""

    return _impersonation_ctx.get()


@contextmanager
def detached_request_context() -> Iterator[None]:
    """Run unattended work without the identity of the request that set it up.

    asyncio timers copy the context they were created in, so a job scheduled
    during a request would otherwise be logged and audited as that person.
    """

    variables: tuple[ContextVar[Any], ...] = (
        _request_id_ctx, _user_id_ctx, _route_ctx, _client_ip_ctx, _impersonation_ctx,
    )
    tokens = [(variable, variable.set(None)) for variable in variables]
    try:
        yield
    finally:
        for variable, token in tokens:
            variable.reset(token)


def _infer_feature_from_record(record: dict[str, Any]) -> str:
    """Best-effort feature pack name for logs emitted from app.features modules."""

    module_name = str(record.get("name") or "")
    prefix = "app.features."
    if module_name.startswith(prefix):
        remainder = module_name[len(prefix) :]
        feature = remainder.split(".", 1)[0].strip()
        if feature:
            return feature
    return "-"


def configure_logging() -> None:
    get_settings = import_module("app.core.config").get_settings

    logger.remove()
    console_log_format = (
        "{time:YYYY-MM-DDTHH:mm:ss.SSSZ} | {level} | "
        "{extra[request_id]} | {extra[user_id]} | {extra[feature]} | {message}\n{exception}"
    )
    file_log_format = (
        "{time:YYYY-MM-DDTHH:mm:ss.SSSZ} | {level} | "
        "{extra[request_id]} | {extra[user_id]} | {extra[feature]} | {message}"
    )

    # Default extras keep the format string safe even when context is missing.
    logger.configure(extra={"request_id": "-", "user_id": "-", "feature": "-"})

    def _prepare_record(record: dict[str, Any]) -> None:
        record.setdefault("extra", {})
        record["extra"].setdefault("request_id", "-")
        record["extra"].setdefault("user_id", "-")
        if record["extra"].get("feature") in (None, "", "-"):
            record["extra"]["feature"] = _infer_feature_from_record(record)

    def _format_console_record(record: dict[str, Any]) -> str:  # pragma: no cover - thin shim
        _prepare_record(record)
        return console_log_format

    def _format_file_record(record: dict[str, Any]) -> str:  # pragma: no cover - thin shim
        _prepare_record(record)
        record["message"] = str(record["message"]).replace("\r", "\\r").replace("\n", "\\n")
        return file_log_format + "\n"

    settings = get_settings()
    log_level = settings.log_level or ("DEBUG" if settings.verbose_logging else "INFO")

    # Traceback locals can contain full user records, password hashes and
    # integration credentials. Keep the ordinary traceback, without expanding
    # locals or the unrelated caller stack on every application error.
    logger.add(
        sink=lambda msg: print(msg, end=""), format=_format_console_record,
        level=log_level, diagnose=False, backtrace=False,
    )
    _configure_uvicorn_logging(log_level=log_level, verbose=settings.verbose_logging)

    file_sinks: dict[Path, tuple[str, str]] = {}
    for setting, level, label in (
        ("app_log_path", log_level, "APP LOG FILE DISABLED"),
        ("fail2ban_log_path", "INFO", "AUTH LOG FILE DISABLED"),
        ("error_log_path", "WARNING", "ERROR LOG FILE DISABLED"),
    ):
        path = getattr(settings, setting, None)
        if not path:
            continue
        path = path.expanduser().resolve()
        # One sink per file: two sinks on the same path duplicate every line
        # (Fail2ban then counts each failed sign-in twice) and race on rotation.
        existing = file_sinks.get(path)
        if existing is not None and _level_no(existing[0]) <= _level_no(level):
            continue
        file_sinks[path] = (level, existing[1] if existing else label)

    if not file_sinks:
        return
    options = _file_sink_options(settings)
    for path, (level, label) in file_sinks.items():
        if not _ensure_log_path(path):
            continue
        try:
            logger.add(
                str(path),
                format=_format_file_record,
                level=level,
                encoding="utf-8",
                enqueue=True,
                diagnose=False,
                backtrace=False,
                **options,
            )
        except Exception as exc:  # pragma: no cover - defensive logging setup
            logger.warning(f"{label} - unable to open file path={path} error={exc}")


_FILE_SINK_OPTIONS = ("rotation", "retention", "compression")


def _file_sink_options(settings: Any) -> dict[str, Any]:
    """Return the LOG_ROTATION/RETENTION/COMPRESSION values loguru accepts.

    Loguru refuses a whole file sink when any one of these is invalid (for
    example ``LOG_COMPRESSION=00:00``), which would silently stop the app,
    Fail2ban and error log files. Each value is checked on its own against a
    throwaway file, and only a rejected one is dropped, with a warning.
    """

    options: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as probe_dir:
        probe_path = str(Path(probe_dir) / "probe.log")
        for name in _FILE_SINK_OPTIONS:
            value = _coerce_optional(getattr(settings, f"log_{name}", None))
            if value is None:
                continue
            try:
                handler_id = logger.add(probe_path, delay=True, **{name: value})
            except (TypeError, ValueError) as exc:
                logger.warning(f"LOG_{name.upper()} IGNORED - invalid value={value!r} error={exc}")
                continue
            logger.remove(handler_id)
            options[name] = value
    return options


def _level_no(level: str) -> int:
    try:
        return logger.level(str(level).upper()).no
    except ValueError:  # pragma: no cover - unknown level names sort last
        return 0


class _UvicornHeartbeatAccessFilter(logging.Filter):
    """Hide noisy tray heartbeat access logs unless verbose logging is enabled."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:  # pragma: no cover - defensive logging hook
            rendered = str(getattr(record, "msg", ""))
        return TRAY_HEARTBEAT_PATH not in rendered


class _UvicornQuerySecretFilter(logging.Filter):
    """Redact secret query-string values (``?token=``) from access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn.access args: (client_addr, method, full_path, http_version, status)
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
            from app.core.log_redaction import redact_url_query

            record.args = args[:2] + (redact_url_query(args[2]),) + args[3:]
        return True


def _configure_uvicorn_access_logging(*, verbose: bool) -> None:
    """Apply endpoint-specific filtering to uvicorn's own access logger."""

    access_logger = logging.getLogger("uvicorn.access")
    access_logger.filters = [
        existing
        for existing in access_logger.filters
        if not isinstance(existing, (_UvicornHeartbeatAccessFilter, _UvicornQuerySecretFilter))
    ]
    access_logger.addFilter(_UvicornQuerySecretFilter())
    if not verbose:
        access_logger.addFilter(_UvicornHeartbeatAccessFilter())


def _configure_uvicorn_logging(*, log_level: str, verbose: bool) -> None:
    """Keep Uvicorn and its WebSocket implementation at the configured level."""

    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "websockets.server"):
        logging.getLogger(logger_name).setLevel(log_level)
    _configure_uvicorn_access_logging(verbose=verbose)


def _coerce_optional(value: Any) -> Any:
    """Treat empty strings as 'not configured' for loguru's add() kwargs."""

    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def _sanitize_log_value(value: Any) -> Any:
    if isinstance(value, datetime):
        target = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return target.astimezone(timezone.utc).isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        if value == value.to_integral():
            return int(value)
        return float(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _sanitize_log_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_sanitize_log_value(item) for item in value]
    if isinstance(value, Exception):
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _sanitize_log_meta(meta: dict[str, Any]) -> dict[str, Any]:
    return {key: _sanitize_log_value(value) for key, value in meta.items()}


def _format_meta(meta: dict[str, Any]) -> str:
    return " ".join(f"{key}={meta[key]}" for key in sorted(meta))


def _merge_with_context(meta: dict[str, Any]) -> dict[str, Any]:
    """Merge explicit metadata with the active request context.

    Explicit metadata always wins over context values so that callers can
    override (for example, log on behalf of a different user).
    """

    merged = dict(get_request_context())
    merged.update(meta)
    return merged


def _log_with_meta(level: str, message: str, **meta: Any) -> None:
    enriched_meta = _merge_with_context(meta)
    sanitized_meta = _sanitize_log_meta(enriched_meta)
    if sanitized_meta:
        logger.bind(**sanitized_meta).log(level, f"{message} | {_format_meta(sanitized_meta)}")
    else:
        logger.log(level, message)


def log_error(
    message: str,
    *,
    exc: Exception | None = None,
    include_traceback: bool = False,
    **meta: Any,
) -> None:
    exc_info = bool(meta.pop("exc_info", False))
    include_exception = exc is not None
    include_traceback = include_traceback or exc_info or include_exception
    enriched_meta = _merge_with_context(meta)
    sanitized_meta = _sanitize_log_meta(enriched_meta)

    if exc is not None and "error_type" not in sanitized_meta:
        sanitized_meta["error_type"] = type(exc).__name__

    rendered_message = message
    if sanitized_meta:
        rendered_message = f"{message} | {_format_meta(sanitized_meta)}"

    logger_instance = logger.bind(**sanitized_meta) if sanitized_meta else logger
    if exc is not None:
        logger_instance.opt(exception=exc).error(rendered_message)
        return
    if include_traceback:
        logger_instance.exception(rendered_message)
        return
    logger_instance.error(rendered_message)


def log_info(message: str, **meta: Any) -> None:
    _log_with_meta("INFO", message, **meta)


def log_warning(message: str, **meta: Any) -> None:
    _log_with_meta("WARNING", message, **meta)


def log_debug(message: str, **meta: Any) -> None:
    _log_with_meta("DEBUG", message, **meta)


def _ensure_log_path(path: Path) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(
            f"AUTH LOG FILE DISABLED - unable to create directory path={path.parent} "
            f"error={exc}"
        )
        return False
    return True


def log_audit_event(
    event_type: str,
    action: str,
    *,
    user_id: int | None = None,
    user_email: str | None = None,
    entity_type: str | None = None,
    entity_id: int | None = None,
    ip_address: str | None = None,
    **extra_meta,
) -> None:
    """
    Log an audit event to disk in a consistent format for external tools.

    This function writes audit events to the disk-based log file configured
    via FAIL2BAN_LOG_PATH. Events are logged in a structured format compatible
    with tools like Fail2ban or SIEM platforms.

    Format: ``{event_type} {action} | user_id={...} entity_type={...} entity_id={...} ip={...} [extra_meta]``

    Args:
        event_type: Category of the event (e.g., "API OPERATION", "BCP ACTION")
        action: Specific action performed (e.g., "create", "update", "delete")
        user_id: ID of the user performing the action
        user_email: Email of the user performing the action
        entity_type: Type of entity being acted upon (e.g., "risk", "objective")
        entity_id: ID of the entity being acted upon
        ip_address: IP address of the client
        **extra_meta: Additional metadata to include in the log entry
    """
    parts = [event_type, action]
    meta: dict[str, Any] = {}

    if user_id is not None:
        meta["user_id"] = user_id
    if user_email:
        meta["user_email"] = user_email
    if entity_type:
        meta["entity_type"] = entity_type
    if entity_id is not None:
        meta["entity_id"] = entity_id
    if ip_address:
        meta["ip"] = ip_address

    # Add any extra metadata
    meta.update(extra_meta)
    # Auto-merge contextual fields (request_id, route, ...) so that disk audit
    # log lines can be correlated back to server log entries.
    meta = _merge_with_context(meta)
    sanitized_meta = _sanitize_log_meta(meta)

    message = " ".join(parts)
    if sanitized_meta:
        message = f"{message} | {_format_meta(sanitized_meta)}"
        logger.bind(**sanitized_meta).info(message)
    else:
        logger.info(message)
