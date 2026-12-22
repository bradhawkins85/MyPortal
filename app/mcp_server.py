"""Model Context Protocol (MCP) WebSocket server for authorized agent access.

This module provides a secure, read-only WebSocket endpoint for authorized agents
(e.g., GitHub Copilot) to interact with live application data. All operations are
token-authenticated and rate-limited.

Security Features:
- Disabled by default (requires MCP_ENABLED=true)
- Token authentication required (X-MCP-Token or Authorization header)
- Read-only operations only (no DB writes)
- Whitelist of allowed models
- Fixed list of columns per model
- Tickets and contact details of people who opted out of AI are left out
- Per-connection rate limiting
"""

from __future__ import annotations

import hmac
import json
import re
import time
from collections import deque
from typing import Any
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect, status
from loguru import logger

from app.core.config import get_settings
from app.core.database import db


settings = get_settings()


# Maximum length for SQL identifier names to prevent abuse
_MAX_IDENTIFIER_LENGTH = 128

# Pattern for valid SQL identifiers (alphanumeric and underscore, starting with letter or underscore)
_VALID_IDENTIFIER_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _is_valid_identifier(name: str) -> bool:
    """Validate that a string is a safe SQL identifier.
    
    Only allows alphanumeric characters and underscores, and must start with
    a letter or underscore. This prevents SQL injection through field names.
    
    Args:
        name: The identifier to validate
        
    Returns:
        True if the identifier is safe to use in SQL queries
    """
    if not name or len(name) > _MAX_IDENTIFIER_LENGTH:
        return False
    return _VALID_IDENTIFIER_PATTERN.match(name) is not None


# Only these columns can leave the portal, so a column added to a table later
# stays private until it is listed here. People who opted out of AI, and their
# tickets, never match.
_MCP_MODEL_SELECTS: dict[str, str] = {
    "users": """
        SELECT id, email, first_name, last_name, company_id, is_active
        FROM users
        WHERE COALESCE(ai_opt_out, 0) = 0
    """,
    "tickets": """
        SELECT id, ticket_number, company_id, requester_id, assigned_user_id, subject,
               description, status, priority, category, module_slug,
               external_reference, created_at, updated_at, closed_at
        FROM tickets
        WHERE NOT EXISTS (
            SELECT 1 FROM users opted_out
            WHERE opted_out.ai_opt_out = 1
              AND (
                opted_out.id = tickets.requester_id
                OR LOWER(opted_out.email) = (
                    SELECT LOWER(contact.email) FROM staff contact
                    WHERE contact.id = tickets.requester_staff_id
                )
              )
        )
    """,
    "change_log": """
        SELECT id, guid, occurred_at_utc, change_type, summary
        FROM change_log
        WHERE 1 = 1
    """,
}

# Filter names a client may use, and the condition each one adds.
_MCP_ALLOWED_FILTERS: dict[str, dict[str, str]] = {
    "users": {
        "id": "id = %s",
        "email": "email = %s",
        "company_id": "company_id = %s",
        "is_active": "is_active = %s",
    },
    "tickets": {
        "id": "id = %s",
        "company_id": "company_id = %s",
        "status": "status = %s",
        "priority": "priority = %s",
        "assigned_user_id": "assigned_user_id = %s",
        "assigned_to": "assigned_user_id = %s",
        "requester_email": "requester_id IN (SELECT id FROM users WHERE email = %s)",
        "ticket_number": "ticket_number = %s",
    },
    "change_log": {
        "id": "id = %s",
        "guid": "guid = %s",
        "change_type": "change_type = %s",
        "occurred_at": "occurred_at_utc = %s",
    },
}


def _get_allowed_models() -> set[str]:
    """Parse the configured list and intersect it with the supported MCP models."""
    if not settings.mcp_allowed_models:
        return set(_MCP_MODEL_SELECTS)

    requested_models = {
        model.strip().lower()
        for model in settings.mcp_allowed_models.split(",")
        if model.strip()
    }
    unsupported_models = requested_models - set(_MCP_MODEL_SELECTS)
    if unsupported_models:
        logger.warning(
            "Ignoring unsupported MCP models from configuration: {}",
            ", ".join(sorted(unsupported_models)),
        )
    return requested_models & set(_MCP_MODEL_SELECTS)


def _get_model_select_sql(model: str) -> str:
    """Return the static SELECT query for a supported MCP model."""
    try:
        return _MCP_MODEL_SELECTS[model]
    except KeyError as exc:
        raise ValueError(f"Unsupported model: {model}") from exc


def _get_allowed_filters(model: str) -> dict[str, str]:
    """Return the conditions a client may filter a model by."""
    try:
        return _MCP_ALLOWED_FILTERS[model]
    except KeyError as exc:
        raise ValueError(f"Unsupported model: {model}") from exc


class RateLimiter:
    """Simple sliding window rate limiter for WebSocket connections."""

    def __init__(self, max_requests: int, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests: deque[float] = deque()

    def check_rate_limit(self) -> tuple[bool, str | None]:
        """Check if the rate limit is exceeded.
        
        Returns:
            Tuple of (allowed, error_message)
        """
        now = time.time()
        cutoff = now - self.window_seconds

        # Remove old requests outside the window
        while self.requests and self.requests[0] < cutoff:
            self.requests.popleft()

        if len(self.requests) >= self.max_requests:
            return False, f"Rate limit exceeded: {self.max_requests} requests per {self.window_seconds}s"

        self.requests.append(now)
        return True, None


async def _validate_token(websocket: WebSocket) -> tuple[bool, str | None]:
    """Validate MCP authentication token.
    
    Checks for token in:
    1. X-MCP-Token header
    2. Authorization: Bearer header

    A token in the URL is not accepted: proxies and browsers record URLs.
    
    Returns:
        Tuple of (is_valid, error_message)
    """
    if not settings.mcp_enabled:
        return False, "MCP server is disabled"

    if not settings.mcp_token:
        return False, "MCP server is not configured (missing MCP_TOKEN)"

    token = websocket.headers.get("x-mcp-token")
    if not token:
        scheme, _, credentials = websocket.headers.get("authorization", "").partition(" ")
        token = credentials.strip() if scheme.lower() == "bearer" else None

    if not token:
        return False, "Missing authentication token"

    if not hmac.compare_digest(
        token.encode("utf-8"), str(settings.mcp_token).encode("utf-8")
    ):
        return False, "Invalid authentication token"

    return True, None


async def _handle_list_action(
    model: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handle list action for a model.
    
    Params:
        limit: Maximum number of records (default 50, max 100)
        offset: Offset for pagination (default 0)
        filters: Dict of field=value equality filters
    """
    try:
        limit = int(params.get("limit", 50))
        offset = int(params.get("offset", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("Pagination parameters must be integers") from exc
    if limit < 0 or offset < 0:
        raise ValueError("Pagination parameters must be non-negative")
    limit = min(limit, 100)

    filters = params.get("filters", {})
    if filters is None:
        filters = {}
    if not isinstance(filters, dict):
        raise ValueError("Filters must be an object of field/value pairs")

    select_sql = _get_model_select_sql(model)
    allowed_filters = _get_allowed_filters(model)

    # Build SQL query
    where_clauses = []
    where_params = []
    
    for field, value in filters.items():
        # Validate field name to prevent SQL injection
        if not _is_valid_identifier(field):
            raise ValueError(f"Invalid filter field name: {field}")
        condition = allowed_filters.get(field)
        if condition is None:
            raise ValueError(f"Filter field '{field}' is not allowed for model '{model}'")
        # Simple equality filter only for security
        where_clauses.append(condition)
        where_params.append(value)

    sql = " AND ".join([select_sql, *where_clauses]) + " ORDER BY id LIMIT %s OFFSET %s"
    where_params.extend([limit, offset])

    try:
        records = await db.fetch_all(sql, tuple(where_params))
    except Exception as exc:
        logger.exception("MCP list query failed for model {}", model)
        raise ValueError("Query failed") from exc
    data = [dict(record) for record in records]
    return {"data": data, "count": len(data), "limit": limit, "offset": offset}


async def _handle_get_action(
    model: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handle get action for a single record by ID.
    
    Params:
        id: Record ID (required)
    """
    record_id = params.get("id")
    if not record_id:
        raise ValueError("Missing required parameter: id")

    sql = _get_model_select_sql(model) + " AND id = %s"
    try:
        record = await db.fetch_one(sql, (record_id,))
    except Exception as exc:
        logger.exception("MCP get query failed for model {}", model)
        raise ValueError("Query failed") from exc
    if not record:
        raise ValueError(f"Record not found: {model} id={record_id}")
    return {"data": dict(record)}


async def _handle_query_action(
    model: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Handle query action (similar to list but more expressive).
    
    Params:
        filters: Dict of field=value equality filters
        limit: Maximum number of records (default 50, max 100)
        offset: Offset for pagination (default 0)
    """
    # Query is essentially the same as list for security
    return await _handle_list_action(model, params)


async def _process_request(message: dict[str, Any]) -> dict[str, Any]:
    """Process an MCP request message.
    
    Expected message format:
    {
        "id": "client-generated-id",
        "action": "list|get|query",
        "model": "users|tickets|...",
        "params": {...}
    }
    
    Returns response with same id and status field.
    """
    request_id = message.get("id", str(uuid4()))
    action = message.get("action", "").lower()
    model = message.get("model", "").lower()
    params = message.get("params", {})

    # Validate model is allowed
    allowed_models = _get_allowed_models()
    if model not in allowed_models:
        return {
            "id": request_id,
            "status": "error",
            "error": f"Model '{model}' not allowed. Allowed models: {', '.join(sorted(allowed_models))}",
        }

    # Check read-only mode for write operations
    if settings.mcp_readonly and action not in {"list", "get", "query"}:
        return {
            "id": request_id,
            "status": "error",
            "error": f"Write operations not allowed in read-only mode: {action}",
        }

    # Handle supported actions
    try:
        if action == "list":
            result = await _handle_list_action(model, params)
        elif action == "get":
            result = await _handle_get_action(model, params)
        elif action == "query":
            result = await _handle_query_action(model, params)
        else:
            return {
                "id": request_id,
                "status": "error",
                "error": f"Unsupported action: {action}. Supported: list, get, query",
            }

        return {
            "id": request_id,
            "status": "ok",
            **result,
        }
    except ValueError as e:
        return {
            "id": request_id,
            "status": "error",
            "error": str(e),
        }
    except Exception as e:
        logger.exception(f"Unexpected error processing MCP request: {e}")
        return {
            "id": request_id,
            "status": "error",
            "error": "Internal server error",
        }


async def handle_mcp_connection(websocket: WebSocket) -> None:
    """Handle an MCP WebSocket connection.
    
    This is the main entry point for MCP WebSocket connections.
    It validates authentication, enforces rate limits, and processes requests.
    """
    # Validate token before accepting connection
    is_valid, error_msg = await _validate_token(websocket)
    if not is_valid:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=error_msg or "Unauthorized")
        logger.warning(f"MCP connection rejected: {error_msg}")
        return

    # Accept the connection
    await websocket.accept()
    logger.info("MCP WebSocket connection established")

    # Initialize rate limiter for this connection
    rate_limiter = RateLimiter(
        max_requests=settings.mcp_rate_limit,
        window_seconds=60,
    )

    try:
        while True:
            # Receive message
            message_text = await websocket.receive_text()
            
            # Check rate limit
            allowed, rate_error = rate_limiter.check_rate_limit()
            if not allowed:
                response = {
                    "id": None,
                    "status": "error",
                    "error": rate_error,
                }
                await websocket.send_json(response)
                # Close connection after rate limit violation
                await websocket.close(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason="Rate limit exceeded"
                )
                logger.warning(f"MCP connection closed: {rate_error}")
                break

            # Parse JSON message
            try:
                message = json.loads(message_text)
            except json.JSONDecodeError:
                response = {
                    "id": None,
                    "status": "error",
                    "error": "Invalid JSON message",
                }
                await websocket.send_json(response)
                continue

            # Process request
            response = await _process_request(message)
            
            # Send response
            await websocket.send_json(response)

    except WebSocketDisconnect:
        logger.info("MCP WebSocket connection closed by client")
    except Exception as e:
        logger.exception(f"Unexpected error in MCP WebSocket handler: {e}")
        try:
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR, reason="Internal server error")
        except Exception as close_error:
            logger.debug(f"MCP WebSocket close skipped after handler failure: {close_error}")
