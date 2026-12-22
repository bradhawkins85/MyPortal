from __future__ import annotations

from contextlib import suppress
from importlib import import_module
import ipaddress
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.logging import log_error, log_info
from app.repositories import webhook_events as webhook_repo
from app.services import automation_dispatch
from app.services.monitored_http import (
    MONITOR_BODY_LIMIT,
    sanitise_body,
    sanitise_headers,
    sanitise_url,
)
from app.services.outbound_url_guard import redirect_guard_hooks

_STAFF_WORKFLOW_RESUME_SOURCE = "staff_workflow_http_post"
# Saved with every queued webhook: the automations that led to it. Records of
# other requests (API calls, email, AI) don't have it and are not deliveries.
_AUTOMATION_CHAIN_KEY = "automation_chain"

_MAX_BACKOFF_SECONDS = 3600
_SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
    "api-key",
    "x-access-token",
}
_SENSITIVE_RESPONSE_HEADERS = {"set-cookie", "set-cookie2"}
# Transport headers describe the original connection and body encoding.  httpx
# recomputes them for the replayed request; replaying a stale ``Content-Length``
# against a different body fails with "Too little data for declared Content-Length".
_TRANSPORT_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
}


class WebhookNotReplayableError(Exception):
    """Raised when a stored event no longer holds the request that was sent."""


def _exceeded_provider_context(response_body: Any) -> bool:
    """Return whether a stored failure says the input exceeded the model context.

    llama.cpp reports ``exceed_context_size_error``; an identical replay can never
    succeed, so it is refused rather than recorded as another failed attempt.
    """
    if isinstance(response_body, (str, bytes)):
        try:
            response_body = json.loads(response_body)
        except (TypeError, ValueError):
            return False
    error = response_body.get("error") if isinstance(response_body, Mapping) else None
    return isinstance(error, Mapping) and error.get("type") == "exceed_context_size_error"


def replay_blocker(event: Mapping[str, Any]) -> str | None:
    """Explain why ``event`` cannot be resent, or return ``None`` when it can.

    Monitored requests keep at most :data:`MONITOR_BODY_LIMIT` characters of the
    body and redact sensitive fields, so a large request (such as an AI prompt)
    is stored as a shortened copy.  Resending that copy would deliver a broken
    request, so these events are refused with an explanation instead.
    """

    metadata = event.get("metadata")
    if isinstance(metadata, Mapping) and metadata.get("replayable") is False:
        return (
            "This request was recorded for monitoring only: its body was shortened "
            "or redacted when stored, so it cannot be resent. Run the feature that "
            "made the request again instead."
        )
    if _exceeded_provider_context(event.get("response_body")):
        return (
            "The server rejected this request because its input is larger than the "
            "model's context size. Resending the same input fails the same way. Run "
            "the feature that made the request again (for embeddings, rebuild the "
            "RAG index) so the input is split into smaller pieces."
        )
    payload = event.get("payload")
    if isinstance(payload, Mapping) and payload.get("redacted") is True:
        return (
            "The text sent to the AI model is not stored, so this request cannot be "
            "resent. Run the feature that made the request again instead."
        )
    if isinstance(payload, str) and len(payload) >= MONITOR_BODY_LIMIT and payload.endswith("..."):
        return (
            f"This request body was larger than {MONITOR_BODY_LIMIT:,} characters and "
            "only a shortened copy was stored, so it cannot be resent. Run the "
            "feature that made the request again instead."
        )
    return None


def _truncate(value: str | None, *, limit: int = 4000) -> str | None:
    if value is None:
        return None
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def _redact_headers(headers: Mapping[str, Any] | None, *, sensitive: set[str]) -> dict[str, Any] | None:
    if not headers:
        return None
    result: dict[str, Any] = {}
    for key, value in headers.items():
        lower_key = str(key).lower()
        if lower_key in sensitive:
            result[str(key)] = "***REDACTED***"
        else:
            result[str(key)] = str(value)
    return result


def _prepare_request_body(payload: Any) -> Any:
    if payload is None:
        return None
    if isinstance(payload, bytes):
        return _truncate(payload.decode(errors="replace"))
    if isinstance(payload, str):
        return _truncate(payload)
    return payload


def _sanitise_payload(payload: Any) -> Any:
    """Apply the shared redaction and size limit to legacy manual events."""
    if payload is None:
        return None
    if isinstance(payload, bytes):
        return sanitise_body(payload)
    if isinstance(payload, str):
        return sanitise_body(payload)
    try:
        return sanitise_body(json.dumps(payload, default=str), "application/json")
    except (TypeError, ValueError):
        return sanitise_body(str(payload))


def _sanitise_text_body(payload: str | None) -> str | None:
    value = sanitise_body(payload)
    if value is None or isinstance(value, str):
        return value
    return _truncate(json.dumps(value, default=str))


async def _apply_event_deletion_rules(event: dict[str, Any]) -> None:
    """Evaluate event-triggered policies after a result has been persisted."""
    webhook_deletion_rules = import_module("app.services.webhook_deletion_rules")
    try:
        await webhook_deletion_rules.apply_event_rules(event)
    except Exception as exc:  # pragma: no cover - monitoring must not break delivery
        log_error("Webhook deletion rule evaluation failed", event_id=event.get("id"), error=str(exc))


def _normalise_ip(value: Any) -> str | None:
    text = str(value or "").strip().strip('"')
    if not text:
        return None
    if text.lower().startswith("for="):
        text = text[4:].strip().strip('"')
    if ";" in text:
        text = text.split(";", 1)[0].strip()
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    with suppress(ValueError):
        return str(ipaddress.ip_address(text))
    if text.count(":") == 1:
        host, port = text.rsplit(":", 1)
        if port.isdigit():
            try:
                return str(ipaddress.ip_address(host))
            except ValueError:
                return None
    return None


def _extract_source_ip(headers: Mapping[str, Any] | None) -> str | None:
    if not headers:
        return None
    for key in (
        "cf-connecting-ip",
        "true-client-ip",
        "x-forwarded-for",
        "forwarded",
        "x-real-ip",
        "x-client-ip",
    ):
        value = next(
            (header_value for header_name, header_value in headers.items() if str(header_name).lower() == key),
            None,
        )
        if value is None:
            continue
        if key in {"x-forwarded-for", "forwarded"}:
            for part in str(value).split(","):
                candidate = _normalise_ip(part)
                if candidate:
                    return candidate
            continue
        candidate = _normalise_ip(value)
        if candidate:
            return candidate
    return None


def _normalize_source_url(url: str) -> str:
    """Upgrade ``http://`` to ``https://`` for public (non-local) hosts.

    Reverse proxies such as Traefik and Cloudflare terminate TLS and forward
    requests to uvicorn over plain HTTP.  ``str(request.url)`` therefore
    returns ``http://`` even when the original client connected over HTTPS.
    Storing that ``http://`` URL as the ``target_url`` for an incoming webhook
    means that any later retry will POST to ``http://``, hit the proxy's
    HTTP→HTTPS redirect (301/308), and fail because httpx does not follow
    redirects by default.

    This helper normalises the scheme to ``https`` for any host that is not
    ``localhost``, ``127.0.0.1``, ``::1``, or a ``.local`` name.
    """
    try:
        parts = urlsplit(url)
        if parts.scheme != "http":
            return url
        hostname = (parts.hostname or "").lower()
        is_local = (
            hostname in {"localhost", "127.0.0.1", "::1"}
            or hostname.endswith(".local")
        )
        if is_local:
            return url
        # Reconstruct netloc explicitly: strip port 80 (the default HTTP port)
        # since it should not be carried to the HTTPS URL; preserve other ports.
        port = parts.port
        netloc = f"{hostname}:{port}" if port and port != 80 else hostname
        return urlunsplit(("https", netloc, parts.path, parts.query, parts.fragment))
    except (TypeError, ValueError) as exc:
        log_error(
            "Failed to normalize webhook source URL; preserving original URL",
            source_url=sanitise_url(str(url)),
            error=type(exc).__name__,
        )
        return url


async def enqueue_event(
    *,
    name: str,
    target_url: str,
    payload: Any = None,
    headers: dict[str, str] | None = None,
    max_attempts: int = 3,
    backoff_seconds: int = 300,
    attempt_immediately: bool = True,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event = await webhook_repo.create_event(
        name=name,
        target_url=target_url,
        headers=headers,
        payload=payload,
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
        direction="outgoing",
        metadata={**(metadata or {}), _AUTOMATION_CHAIN_KEY: list(automation_dispatch.automation_chain.get())},
    )
    if attempt_immediately and event.get("id"):
        event_id = int(event["id"])
        await webhook_repo.mark_in_progress(event_id)
        await _attempt_event(event)
        refreshed = await webhook_repo.get_event(event_id)
        if refreshed:
            return refreshed
    return event


async def create_manual_event(
    *,
    name: str,
    target_url: str,
    payload: Any = None,
    headers: dict[str, str] | None = None,
    max_attempts: int = 1,
    backoff_seconds: int = 0,
) -> dict[str, Any]:
    """Create a webhook event handled outside the automatic dispatcher.

    Manual events are marked ``in_progress`` immediately so the background
    webhook monitor does not attempt delivery before the caller records a
    success or failure outcome.  This mirrors the behaviour of
    :func:`enqueue_event` without triggering outbound HTTP retries.
    """

    safe_headers = sanitise_headers(headers)
    safe_payload = _sanitise_payload(payload)
    event = await webhook_repo.create_event(
        name=name,
        target_url=sanitise_url(target_url),
        headers=safe_headers,
        payload=safe_payload,
        max_attempts=max(1, max_attempts),
        backoff_seconds=max(0, backoff_seconds),
        direction="outgoing",
    )
    if not event or event.get("id") is None:
        return event
    event_id = int(event["id"])
    await webhook_repo.mark_in_progress(event_id)
    refreshed = await webhook_repo.get_event(event_id)
    return refreshed or event


async def record_manual_success(
    event_id: int,
    *,
    attempt_number: int,
    response_status: int | None,
    response_body: str | None,
    request_headers: Mapping[str, Any] | None = None,
    request_body: Any = None,
    response_headers: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a successful delivery outcome for an externally handled event."""

    await webhook_repo.record_attempt(
        event_id=event_id,
        attempt_number=attempt_number,
        status="succeeded",
        response_status=response_status,
        response_body=_sanitise_text_body(response_body),
        error_message=None,
        request_headers=sanitise_headers(request_headers),
        request_body=_sanitise_payload(request_body),
        response_headers=sanitise_headers(response_headers),
    )
    await webhook_repo.mark_event_completed(
        event_id,
        attempt_number=attempt_number,
        response_status=response_status,
        response_body=_sanitise_text_body(response_body),
    )
    refreshed = await webhook_repo.get_event(event_id)
    result = refreshed or {"id": event_id, "status": "succeeded"}
    await _apply_event_deletion_rules(result)
    return result


async def record_manual_failure(
    event_id: int,
    *,
    attempt_number: int,
    status: str,
    error_message: str | None,
    response_status: int | None,
    response_body: str | None,
    request_headers: Mapping[str, Any] | None = None,
    request_body: Any = None,
    response_headers: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a failed delivery outcome for an externally handled event."""

    await webhook_repo.record_attempt(
        event_id=event_id,
        attempt_number=attempt_number,
        status=status,
        response_status=response_status,
        response_body=_sanitise_text_body(response_body),
        error_message=error_message,
        request_headers=sanitise_headers(request_headers),
        request_body=_sanitise_payload(request_body),
        response_headers=sanitise_headers(response_headers),
    )
    await webhook_repo.mark_event_failed(
        event_id,
        attempt_number=attempt_number,
        error_message=error_message,
        response_status=response_status,
        response_body=_sanitise_text_body(response_body),
    )
    refreshed = await webhook_repo.get_event(event_id)
    result = refreshed or {"id": event_id, "status": "failed", "last_error": error_message}
    await _apply_event_deletion_rules(result)
    return result


async def log_incoming_webhook(
    *,
    name: str,
    source_url: str,
    payload: Any = None,
    headers: dict[str, str] | None = None,
    source_ip: str | None = None,
    response_status: int | None = None,
    response_body: str | None = None,
    error_message: str | None = None,
    method: str | None = None,
    integration: str | None = None,
) -> dict[str, Any]:
    """Log an incoming webhook request for monitoring and troubleshooting.
    
    Args:
        name: Descriptive name for the webhook (e.g., "SMTP2Go Email Delivered")
        source_url: The URL/endpoint that received the webhook
        payload: The request body/payload received
        headers: The request headers received (sensitive headers will be redacted)
        response_status: HTTP status code returned to the caller
        response_body: Response body returned to the caller
        error_message: Any error that occurred while processing
    
    Returns:
        The created webhook event record
    """
    # Endpoint-specific legacy logging enriches the central middleware context
    # instead of creating a second event for the same request.
    current_context = import_module("app.services.incoming_webhooks").current_context

    monitor_context = current_context()
    if monitor_context is not None:
        monitor_context.name = name
        monitor_context.response_status = response_status
        monitor_context.response_body = response_body
        monitor_context.error_message = error_message
        return {"status": "captured", "direction": "incoming"}

    # Create the event as 'succeeded' or 'failed' immediately since incoming webhooks
    # are already processed (not queued for delivery)
    status = "succeeded" if error_message is None else "failed"

    # Normalise the source URL: reverse proxies (Traefik, Cloudflare) forward
    # requests to uvicorn over plain HTTP, so str(request.url) yields http://
    # even for public HTTPS endpoints. Storing the normalised https:// URL
    # ensures that any manual retry does not hit the proxy's HTTP→HTTPS redirect
    # (301/308) and fail.
    normalised_source_url = sanitise_url(_normalize_source_url(source_url))

    # Redact sensitive headers before storing anywhere
    safe_headers = sanitise_headers(headers)
    safe_payload = _sanitise_payload(payload)
    safe_response_body = _sanitise_text_body(response_body)
    resolved_source_ip = _normalise_ip(source_ip) or _extract_source_ip(safe_headers)
    metadata = {
        key: value for key, value in {
            "source_ip": resolved_source_ip,
            "http_method": method,
            "integration": integration,
        }.items() if value
    } or None

    event = await webhook_repo.create_event(
        name=name,
        target_url=normalised_source_url,  # For incoming, this is where we received it
        headers=safe_headers,
        payload=safe_payload,
        max_attempts=1,
        backoff_seconds=0,
        direction="incoming",
        source_url=normalised_source_url,
        metadata=metadata,
    )
    
    if not event or event.get("id") is None:
        return event
    
    event_id = int(event["id"])
    
    # Record the attempt with all details
    request_body = _prepare_request_body(safe_payload)
    
    await webhook_repo.record_attempt(
        event_id=event_id,
        attempt_number=1,
        status=status,
        response_status=response_status,
        response_body=safe_response_body,
        error_message=_truncate(error_message),
        request_headers=safe_headers,
        request_body=request_body,
        response_headers=None,  # We don't typically track our own response headers
    )
    
    # Mark the event as completed or failed
    if status == "succeeded":
        await webhook_repo.mark_event_completed(
            event_id,
            attempt_number=1,
            response_status=response_status,
            response_body=safe_response_body,
        )
        log_info("Incoming webhook logged", event_id=event_id, name=name, source_url=source_url)
    else:
        await webhook_repo.mark_event_failed(
            event_id,
            attempt_number=1,
            error_message=_truncate(error_message),
            response_status=response_status,
            response_body=safe_response_body,
        )
        log_error("Incoming webhook failed", event_id=event_id, name=name, error=error_message)
    
    refreshed = await webhook_repo.get_event(event_id)
    result = refreshed or event
    await _apply_event_deletion_rules(result)
    return result


async def process_pending_events(limit: int = 10) -> None:
    events = await webhook_repo.list_due_events(limit=limit)
    for event in events:
        try:
            await webhook_repo.mark_in_progress(int(event["id"]))
            await _attempt_event(event)
            refreshed = await webhook_repo.get_event(int(event["id"]))
            if refreshed:
                await _apply_event_deletion_rules(refreshed)
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error("Failed to process webhook event", event_id=event.get("id"), error=str(exc))


async def purge_completed_events(*, retention: timedelta = timedelta(hours=24)) -> int:
    if retention.total_seconds() <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - retention
    deleted = await webhook_repo.delete_succeeded_before(cutoff)
    if deleted:
        log_info("Purged delivered webhook events", count=deleted)
    return deleted


async def fail_stalled_events(*, timeout_seconds: int = 600) -> int:
    """Mark webhook events that have been in_progress for too long as failed.
    
    Args:
        timeout_seconds: Maximum time a webhook can be in_progress (default: 600 = 10 minutes)
    
    Returns:
        Number of events marked as failed
    """
    events = await webhook_repo.list_stalled_events(timeout_seconds=timeout_seconds)
    if not events:
        return 0
    
    failed_count = 0
    for event in events:
        event_id = int(event["id"])
        attempt_number = int(event.get("attempt_count") or 0) + 1
        error_message = f"Webhook task timed out after {timeout_seconds} seconds"
        
        try:
            await webhook_repo.record_attempt(
                event_id=event_id,
                attempt_number=attempt_number,
                status="timeout",
                response_status=None,
                response_body=None,
                error_message=error_message,
            )
            await webhook_repo.mark_event_failed(
                event_id=event_id,
                attempt_number=attempt_number,
                error_message=error_message,
                response_status=None,
                response_body=None,
            )
            log_error(
                "Webhook event timed out",
                event_id=event_id,
                timeout_seconds=timeout_seconds,
                name=event.get("name"),
            )
            failed_count += 1
            await _report_failure_to_staff_workflow(
                event_id=int(event_id), event=event, error_message=error_message
            )
        except Exception as exc:  # pragma: no cover - defensive logging
            log_error(
                "Failed to mark stalled webhook event as failed",
                event_id=event_id,
                error=str(exc),
            )
    
    if failed_count:
        log_info("Failed stalled webhook events", count=failed_count)
    
    return failed_count


async def force_retry(event_id: int) -> dict[str, Any] | None:
    event = await webhook_repo.get_event(event_id)
    if not event:
        return None
    reason = replay_blocker(event)
    if reason:
        raise WebhookNotReplayableError(reason)
    await webhook_repo.force_retry(event_id)
    event = await webhook_repo.get_event(event_id)
    if not event:
        return None
    await _attempt_event(event)
    return await webhook_repo.get_event(event_id)


_OLLAMA_EVENT_PREFIX = "module.ollama."


async def _prepare_ollama_retry(
    headers: dict[str, str], payload: Any
) -> tuple[dict[str, str], Any]:
    """Rebuild a replayable request for an Ollama/OpenAI/llama.cpp module event.

    Older events wrapped the provider body as ``{"request_body": body}`` and the
    stored ``Authorization`` header is always redacted, so replaying the stored
    values verbatim produces an invalid request (e.g. "model name is missing").
    """

    if (
        isinstance(payload, Mapping)
        and set(payload.keys()) == {"request_body"}
        and isinstance(payload["request_body"], Mapping)
    ):
        payload = dict(payload["request_body"])
    auth_key = next((k for k in headers if k.lower() == "authorization"), None)
    if auth_key is not None:
        headers.pop(auth_key)
        api_key = ""
        with suppress(Exception):
            settings = await import_module("app.services.modules").get_module_settings(
                "ollama"
            )
            api_key = str((settings or {}).get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    return headers, payload


async def _attempt_event(event: dict[str, Any]) -> None:
    event_id = int(event["id"])
    attempt = int(event.get("attempt_count") or 0) + 1
    max_attempts = int(event.get("max_attempts") or 1)
    backoff_seconds = int(event.get("backoff_seconds") or 300)
    headers = {
        str(key): str(value)
        for key, value in (event.get("headers") or {}).items()
        if str(key).lower() not in _TRANSPORT_HEADERS
    }
    payload = event.get("payload")
    if str(event.get("name") or "").startswith(_OLLAMA_EVENT_PREFIX):
        headers, payload = await _prepare_ollama_retry(headers, payload)
    safe_headers = _redact_headers(headers, sensitive=_SENSITIVE_HEADERS)
    request_body = _prepare_request_body(payload)
    log_info(
        "Delivering webhook",
        event_id=event_id,
        attempt=attempt,
        url=sanitise_url(str(event.get("target_url") or "")),
    )
    response_status: int | None = None
    response_body: str | None = None
    response_headers: dict[str, Any] | None = None
    error_message: str | None = None
    timeout: httpx.Timeout | float = 10.0
    if str(event.get("name") or "").startswith(_OLLAMA_EVENT_PREFIX):
        with suppress(Exception):
            timeout = import_module("app.services.modules").ollama_request_timeout()
    try:
        # Every hop (initial request and each redirect) is re-validated so a
        # webhook target cannot bounce the server to loopback/link-local or
        # cloud metadata addresses.  Private LAN targets remain allowed because
        # webhook destinations are configured by administrators.
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            event_hooks=redirect_guard_hooks(),
        ) as client:
            response = await client.post(
                str(event["target_url"]),
                json=payload,
                headers=headers,
            )
        response_status = response.status_code
        response_body = _truncate(response.text)
        response_headers = _redact_headers(response.headers, sensitive=_SENSITIVE_RESPONSE_HEADERS)
        success = 200 <= response.status_code < 300
        status_text = "succeeded" if success else "failed"
        await webhook_repo.record_attempt(
            event_id=event_id,
            attempt_number=attempt,
            status=status_text,
            response_status=response_status,
            response_body=response_body,
            error_message=None if success else f"HTTP {response.status_code}",
            request_headers=safe_headers,
            request_body=request_body,
            response_headers=response_headers,
        )
        if success:
            await webhook_repo.mark_event_completed(
                event_id,
                attempt_number=attempt,
                response_status=response_status,
                response_body=response_body,
            )
            log_info("Webhook delivered", event_id=event_id, status=response_status)
            await _after_delivery(event, attempt=attempt, response_status=response_status)
            return
        error_message = f"Unexpected status {response.status_code}"
    except Exception as exc:  # pragma: no cover - network safety
        # httpx timeouts stringify to "", which left failed attempts with no
        # visible reason; fall back to the exception type.
        error_message = str(exc).strip() or type(exc).__name__
        await webhook_repo.record_attempt(
            event_id=event_id,
            attempt_number=attempt,
            status="error",
            response_status=response_status,
            response_body=response_body,
            error_message=error_message,
            request_headers=safe_headers,
            request_body=request_body,
            response_headers=response_headers,
        )

    if attempt >= max_attempts:
        await webhook_repo.mark_event_failed(
            event_id,
            attempt_number=attempt,
            error_message=error_message,
            response_status=response_status,
            response_body=response_body,
        )
        log_error("Webhook delivery failed", event_id=event_id, error=error_message)
        await _report_failure_to_staff_workflow(
            event_id=event_id, event=event, error_message=error_message
        )
        return

    next_attempt = _calculate_next_attempt(backoff_seconds, attempt)
    await webhook_repo.schedule_retry(
        event_id,
        attempt_number=attempt,
        next_attempt_at=next_attempt,
        error_message=error_message,
        response_status=response_status,
        response_body=response_body,
    )
    log_info(
        "Webhook scheduled for retry",
        event_id=event_id,
        attempt=attempt,
        next_attempt=next_attempt.isoformat(),
        reason=error_message,
    )


def _calculate_next_attempt(backoff_seconds: int, attempt: int) -> datetime:
    delay = min(backoff_seconds * (2 ** (attempt - 1)), _MAX_BACKOFF_SECONDS)
    return datetime.now(timezone.utc) + timedelta(seconds=delay)


async def _after_delivery(event: dict[str, Any], *, attempt: int, response_status: int) -> None:
    """Carry on whatever waited for this webhook, then start "Webhook delivered" automations."""

    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    chain = metadata.get(_AUTOMATION_CHAIN_KEY)
    # The scheduler may deliver this long after it was queued, so the chain comes from the event.
    with automation_dispatch.continue_chain(chain or ()):
        await _resume_staff_workflow_after_delivery(event_id=int(event["id"]), event=event)
        if chain is None:
            return
        try:
            await automation_dispatch.handle_event("webhook.delivered", {
                # Headers and the reply are left out: they can hold keys and passwords.
                "webhook": {
                    "id": int(event["id"]),
                    "name": event.get("name"),
                    "target_url": sanitise_url(str(event.get("target_url") or "")),
                    "payload": _sanitise_payload(event.get("payload")),
                    "response_status": response_status,
                    "attempts": attempt,
                },
            })
        except Exception as exc:  # noqa: BLE001 - the webhook has been delivered
            log_error("Failed to run webhook delivered automations", event_id=event.get("id"), error=str(exc))


async def _resume_staff_workflow_after_delivery(*, event_id: int, event: dict[str, Any]) -> None:
    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    if metadata.get("resume_source") != _STAFF_WORKFLOW_RESUME_SOURCE:
        return
    try:
        workflow_service = import_module("app.services.staff_onboarding_workflows")

        await workflow_service.resume_paused_workflow_execution(
            execution_id=int(metadata["execution_id"]),
            initiated_by_user_id=None,
            delivered_step=str(metadata.get("step_name") or "") or None,
        )
    except Exception as exc:  # pragma: no cover - defensive scheduler safety
        log_error(
            "Failed to resume staff workflow after webhook delivery",
            event_id=event_id,
            execution_id=metadata.get("execution_id"),
            error=str(exc),
        )


async def _report_failure_to_staff_workflow(
    *, event_id: int, event: dict[str, Any], error_message: str | None
) -> None:
    """Tell a staff workflow waiting on this event that it was given up on."""
    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    if metadata.get("resume_source") != _STAFF_WORKFLOW_RESUME_SOURCE:
        return
    try:
        workflow_service = import_module("app.services.staff_onboarding_workflows")
        await workflow_service.report_webhook_delivery_failure(
            execution_id=int(metadata["execution_id"]),
            step_name=str(metadata.get("step_name") or ""),
            error_message=error_message,
        )
    except Exception as exc:  # pragma: no cover - defensive scheduler safety
        log_error(
            "Failed to report webhook delivery failure to staff workflow",
            event_id=event_id,
            execution_id=metadata.get("execution_id"),
            error=str(exc),
        )
