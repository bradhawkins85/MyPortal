"""Security headers middleware for MyPortal application.

This middleware adds security headers to all HTTP responses to protect against
common web vulnerabilities including XSS, clickjacking, and MIME-sniffing attacks.
"""
from __future__ import annotations

from contextlib import suppress
import re
from typing import Awaitable, Callable, Iterable
from urllib.parse import urlparse

from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings
from app.security.csp_nonce import end_nonce, get_nonce, start_nonce

#: MyPortal is a private portal: no page, file or API response belongs in a
#: search index. Routes that already set a stricter value keep it.
ROBOTS_TAG = "noindex, nofollow"


class SecurityHeadersMiddleware:
    """Add security headers to all HTTP responses.
    
    Headers added:
    - Content-Security-Policy: Restrict resource loading to same origin
    - X-Frame-Options: Prevent clickjacking attacks
    - X-Content-Type-Options: Prevent MIME-sniffing attacks
    - Referrer-Policy: Control referrer information leakage
    - Permissions-Policy: Disable sensitive browser features
    - Strict-Transport-Security: Enforce HTTPS connections (when TLS is enabled)
    - X-Robots-Tag: Keep every response out of search indexes (also sent on
      exempt paths such as static files and uploads)
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        exempt_paths: Iterable[str] | None = None,
        get_extra_script_sources: Callable[[], Awaitable[list[str]]] | None = None,
        get_extra_connect_sources: Callable[[], Awaitable[list[str]]] | None = None,
    ) -> None:
        self.app = app
        self.exempt_paths = tuple(exempt_paths or ())
        self._settings = get_settings()
        self._get_extra_script_sources = get_extra_script_sources
        self._get_extra_connect_sources = get_extra_connect_sources

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Exempted paths (e.g., static files) skip the page security headers
        # but are still kept out of search indexes.
        if any(scope.get("path", "").startswith(prefix) for prefix in self.exempt_paths):
            async def send_with_robots_tag(message: Message) -> None:
                if message["type"] == "http.response.start":
                    MutableHeaders(scope=message).setdefault("X-Robots-Tag", ROBOTS_TAG)
                await send(message)

            await self.app(scope, receive, send_with_robots_tag)
            return

        request = Request(scope)
        nonce_token = start_nonce()

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                await self._apply_headers(request, MutableHeaders(scope=message))
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            end_nonce(nonce_token)

    async def _apply_headers(self, request: Request, headers: MutableHeaders) -> None:
        path = request.url.path
        # Only custom form pages need microphone access and local audio previews.
        is_custom_form = bool(re.fullmatch(r"/(?:public/)?forms/[^/]+/?", path))
        # Email signatures commonly link logos hosted on a company website;
        # the editor and previews must be able to show them.
        is_signature_page = path == "/m365/signatures" or path.startswith("/m365/signatures/")

        # Get validated portal URL once for reuse in multiple CSP directives
        validated_portal_url = None
        if self._settings.portal_url:
            portal_url = str(self._settings.portal_url).rstrip("/")
            if self._is_valid_csp_source(portal_url):
                validated_portal_url = portal_url

        # Build script-src directive with dynamic sources.
        # Inline scripts run only with this response's nonce; templates add it
        # with ``nonce="{{ csp_nonce }}"``. Attributes such as ``onclick`` never
        # run: use the data attributes in ``static/js/page_actions.js``.
        script_sources = [
            "'self'",
            f"'nonce-{get_nonce()}'",
            "https://cal.com",
            "https://app.cal.com",
            "https://static.cloudflareinsights.com",
            "https://www.google.com",
            "https://www.gstatic.com",
        ]

        # Add extra script sources (e.g., Plausible analytics)
        if self._get_extra_script_sources:
            with suppress(Exception):
                extra_sources = await self._get_extra_script_sources()
                for source in extra_sources:
                    if source and self._is_valid_csp_source(source):
                        script_sources.append(source)

        # Build connect-src directive
        connect_sources = ["'self'", "https://cal.com", "https://app.cal.com"]

        frame_sources = [
            "'self'", "https://cal.com", "https://app.cal.com", "https://www.google.com"
        ]

        # Add portal URL to connect-src to support fetch() API calls from JavaScript
        # This is needed because forms on pages like cart.html use fetch() instead of
        # native form submission, and fetch() is governed by connect-src not form-action
        if validated_portal_url:
            connect_sources.append(validated_portal_url)

        # Add extra connect sources (e.g., analytics APIs)
        if self._get_extra_connect_sources:
            with suppress(Exception):
                extra_sources = await self._get_extra_connect_sources()
                for source in extra_sources:
                    if source and self._is_valid_csp_source(source):
                        connect_sources.append(source)
        
        form_action_sources = ["'self'"]
        if validated_portal_url:
            form_action_sources.append(validated_portal_url)
        
        # Content-Security-Policy: Restrict resource loading to same origin
        # Allow 'unsafe-inline' for styles that are inline in templates
        # htmx and the portal's other core dependencies are served from this
        # application's static assets and are covered by 'self'. External
        # sources below support optional integrations and analytics only.
        csp_directives = [
            "default-src 'self'",
            f"script-src {' '.join(script_sources)}",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob:" + (" https:" if is_signature_page else ""),
            "font-src 'self' data:",
            f"connect-src {' '.join(connect_sources)}",
            f"frame-src {' '.join(frame_sources)}",
            "frame-ancestors 'none'",
            "base-uri 'self'",
            f"form-action {' '.join(form_action_sources)}",
        ]
        csp = "; ".join(csp_directives)
        if is_custom_form:
            csp += "; media-src 'self' blob:"
        headers["Content-Security-Policy"] = csp

        # X-Frame-Options: Prevent the page from being embedded in iframes
        headers["X-Frame-Options"] = "DENY"

        # X-Content-Type-Options: Prevent MIME-sniffing
        headers["X-Content-Type-Options"] = "nosniff"

        # Referrer-Policy: Control referrer information sent with requests
        headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

        # Permissions-Policy: Disable sensitive browser features
        permissions = [
            "geolocation=()",
            "microphone=(self)" if is_custom_form else "microphone=()",
            "camera=()",
            "payment=()",
            "usb=()",
            "magnetometer=()",
            "gyroscope=()",
            "accelerometer=()",
        ]
        headers["Permissions-Policy"] = ", ".join(permissions)

        # Strict-Transport-Security: Enforce HTTPS.
        # Sends HSTS when either ``ENABLE_HSTS=true`` is configured OR the
        # application is running in production (unless explicitly disabled).
        # The header is only emitted over HTTPS so unencrypted connections
        # are not told to upgrade (which would create an MITM opportunity).
        should_send_hsts = (
            self._settings.hsts_effective()
            and self._is_request_https(request)
        )
        if should_send_hsts:
            # Covering subdomains and joining the browsers' preload list also
            # affect sites MyPortal does not run, and the preload list is slow
            # to leave, so both are opt-in.
            hsts_value = "max-age=31536000"
            if self._settings.hsts_include_subdomains or self._settings.hsts_preload:
                hsts_value += "; includeSubDomains"
            if self._settings.hsts_preload:
                hsts_value += "; preload"
            headers["Strict-Transport-Security"] = hsts_value

        # X-XSS-Protection: Legacy header for older browsers
        # Modern browsers use CSP instead, but this provides defense in depth
        headers["X-XSS-Protection"] = "1; mode=block"

        # X-Robots-Tag: Keep the private portal out of search indexes
        headers.setdefault("X-Robots-Tag", ROBOTS_TAG)

    def _is_request_https(self, request: Request) -> bool:
        """Return True when the incoming request is (or was proxied as) HTTPS.

        Honours ``X-Forwarded-Proto`` because production deployments terminate
        TLS at a reverse proxy and forward plain HTTP to the ASGI server.
        """

        try:
            if (request.url.scheme or "").lower() == "https":
                return True
            forwarded = request.headers.get("x-forwarded-proto", "")
            return forwarded.split(",")[0].strip().lower() == "https"
        except Exception:  # pragma: no cover - defensive
            return False

    def _is_valid_csp_source(self, source: str) -> bool:
        """Validate that a CSP source is safe to include.
        
        This prevents CSP injection attacks by ensuring the source:
        - Is a valid HTTP or HTTPS URL
        - Contains no whitespace or special characters that could break CSP
        - Matches expected URL format
        
        Args:
            source: The CSP source to validate (e.g., "https://example.com")
            
        Returns:
            True if the source is valid and safe, False otherwise
        """
        if not source or not isinstance(source, str):
            return False
        
        # Remove whitespace
        source = source.strip()
        
        # Check for characters that could break CSP or enable injection
        if any(char in source for char in [" ", ";", "'", '"', "\n", "\r", "\t"]):
            return False
        
        # Must be HTTP or HTTPS URL
        if not (source.startswith("https://") or source.startswith("http://")):
            return False
        
        try:
            parsed = urlparse(source)
            # Must have a valid netloc (domain)
            if not parsed.netloc:
                return False
            # Domain must be valid (alphanumeric, dots, hyphens, optional port)
            # Note: underscores are not allowed in RFC-compliant domain names
            if not re.match(r"^[a-zA-Z0-9.-]+(?::\d+)?$", parsed.netloc):
                return False
            return True
        except Exception:
            return False
