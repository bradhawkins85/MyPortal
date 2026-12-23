"""Tests for security headers middleware."""
from __future__ import annotations

import os
import re
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.security.security_headers import SecurityHeadersMiddleware


async def _mock_extra_sources_none():
    """Mock function that returns no extra sources."""
    return []


async def _mock_extra_sources_plausible():
    """Mock function that returns a Plausible analytics source."""
    return ["https://plausible.example.com"]


async def _mock_extra_sources_invalid():
    """Mock function that returns invalid sources that should be filtered."""
    return [
        "https://valid.example.com",
        "http://valid-http.example.com",  # HTTP is allowed
        "https://invalid with spaces.com",  # Spaces not allowed
        "javascript:alert(1)",  # JavaScript protocol not allowed
        "",  # Empty string
    ]


@pytest.fixture
def test_app():
    """Create a test FastAPI application with security headers middleware."""
    app = FastAPI()
    
    @app.get("/test")
    async def test_endpoint(request: Request):
        return JSONResponse({"status": "ok"})
    
    @app.get("/static/test.css")
    async def static_endpoint(request: Request):
        return JSONResponse({"status": "ok"})

    @app.get("/forms/{slug}")
    async def form_endpoint(slug: str):
        return JSONResponse({"slug": slug})

    @app.get("/m365/{rest:path}")
    async def m365_endpoint(rest: str):
        return JSONResponse({"path": rest})
    
    # Add middleware (note: middleware is applied in reverse order)
    app.add_middleware(SecurityHeadersMiddleware, exempt_paths=("/static",))
    
    return app


@pytest.mark.parametrize("path, allowed", [
    ("/forms/support", True),
    ("/forms/support/", True),
    ("/test", False),
    ("/forms", False),
    ("/forms/support/submit", False),
    ("/admin/custom-forms", False),
])
def test_microphone_and_blob_audio_are_scoped_to_custom_form_pages(test_app, path, allowed):
    response = TestClient(test_app).get(path)
    permissions = response.headers["Permissions-Policy"]
    assert ("microphone=(self)" in permissions) is allowed
    assert ("microphone=()" in permissions) is not allowed
    assert ("media-src 'self' blob:" in response.headers["Content-Security-Policy"]) is allowed
    assert "camera=()" in permissions


@pytest.mark.parametrize("path, allowed", [
    ("/m365/signatures", True),
    ("/m365/signatures/new", True),
    ("/m365/signatures/12/edit", True),
    ("/m365/signatures-other", False),
    ("/m365/mailboxes", False),
    ("/test", False),
])
def test_remote_https_images_are_scoped_to_signature_pages(test_app, path, allowed):
    csp = TestClient(test_app).get(path).headers["Content-Security-Policy"]
    img_src = next(part for part in csp.split("; ") if part.startswith("img-src"))
    assert ("https:" in img_src.split()) is allowed


@pytest.fixture
def test_app_with_plausible():
    """Create a test FastAPI application with Plausible analytics configured."""
    app = FastAPI()
    
    @app.get("/test")
    async def test_endpoint(request: Request):
        return JSONResponse({"status": "ok"})
    
    # Add middleware with Plausible source
    app.add_middleware(
        SecurityHeadersMiddleware,
        exempt_paths=("/static",),
        get_extra_script_sources=_mock_extra_sources_plausible,
        get_extra_connect_sources=_mock_extra_sources_plausible,
    )
    
    return app


@pytest.fixture
def test_app_with_invalid_sources():
    """Create a test FastAPI application with invalid sources to test filtering."""
    app = FastAPI()
    
    @app.get("/test")
    async def test_endpoint(request: Request):
        return JSONResponse({"status": "ok"})
    
    # Add middleware with mixed valid/invalid sources
    app.add_middleware(
        SecurityHeadersMiddleware,
        exempt_paths=("/static",),
        get_extra_script_sources=_mock_extra_sources_invalid,
    )
    
    return app


def test_security_headers_added_to_response(test_app):
    """Test that all required security headers are added to responses."""
    client = TestClient(test_app)
    response = client.get("/test")
    
    # Check that all required headers are present
    assert "Content-Security-Policy" in response.headers
    assert "X-Frame-Options" in response.headers
    assert "X-Content-Type-Options" in response.headers
    assert "Referrer-Policy" in response.headers
    assert "Permissions-Policy" in response.headers
    assert "X-XSS-Protection" in response.headers


def test_csp_header_configuration(test_app):
    """Test Content-Security-Policy header is properly configured."""
    client = TestClient(test_app)
    response = client.get("/test")
    
    csp = response.headers["Content-Security-Policy"]
    
    # Check key CSP directives
    assert "default-src 'self'" in csp
    assert "connect-src 'self' https://cal.com https://app.cal.com" in csp
    assert "frame-ancestors 'none'" in csp
    assert "frame-src 'self' https://cal.com https://app.cal.com" in csp
    assert "base-uri 'self'" in csp
    assert "form-action 'self'" in csp
    # Core portal JavaScript is self-hosted; only integration sources remain.
    assert re.search(
        r"script-src 'self' 'nonce-[\w-]{22,}' https://cal\.com https://app\.cal\.com "
        r"https://static\.cloudflareinsights\.com",
        csp,
    )
    assert "https://unpkg.com" not in csp
    # unsafe-eval must not be present (removed to harden CSP)
    assert "'unsafe-eval'" not in csp


def test_x_frame_options_deny(test_app):
    """Test X-Frame-Options header prevents clickjacking."""
    client = TestClient(test_app)
    response = client.get("/test")
    
    assert response.headers["X-Frame-Options"] == "DENY"


def test_x_content_type_options_nosniff(test_app):
    """Test X-Content-Type-Options prevents MIME-sniffing."""
    client = TestClient(test_app)
    response = client.get("/test")
    
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_referrer_policy_configured(test_app):
    """Test Referrer-Policy is properly configured."""
    client = TestClient(test_app)
    response = client.get("/test")
    
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_permissions_policy_disables_features(test_app):
    """Test Permissions-Policy disables sensitive browser features."""
    client = TestClient(test_app)
    response = client.get("/test")
    
    permissions = response.headers["Permissions-Policy"]
    
    # Check that sensitive features are disabled
    assert "geolocation=()" in permissions
    assert "microphone=()" in permissions
    assert "camera=()" in permissions


def test_hsts_header_not_added_over_http(test_app):
    """Test HSTS header is not added for HTTP requests."""
    client = TestClient(test_app)
    
    with patch.dict(os.environ, {"ENABLE_HSTS": "true"}):
        # Force settings reload
        from app.core.config import get_settings
        get_settings.cache_clear()
        
        response = client.get("/test")
        
        # HSTS should not be present over HTTP (TestClient uses http by default)
        assert "Strict-Transport-Security" not in response.headers


def test_security_headers_exempt_for_static_files(test_app):
    """Test that static files are exempt from security headers."""
    client = TestClient(test_app)
    response = client.get("/static/test.css")
    
    # Static files should not have security headers applied
    # They should still return 200 but without the security headers
    assert response.status_code == 200
    # Verify exemption works - static files won't have all the headers
    # (In production, static files would be served by a different mechanism)


def test_xss_protection_header_present(test_app):
    """Test X-XSS-Protection header for legacy browser support."""
    client = TestClient(test_app)
    response = client.get("/test")
    
    assert response.headers["X-XSS-Protection"] == "1; mode=block"


def test_csp_with_plausible_analytics(test_app_with_plausible):
    """Test that Plausible analytics source is added to CSP."""
    client = TestClient(test_app_with_plausible)
    response = client.get("/test")

    csp = response.headers["Content-Security-Policy"]

    # Check that Plausible domain is included in script-src
    assert "https://plausible.example.com" in csp
    # Plausible should also be allowed for connect-src
    assert (
        "connect-src 'self' https://cal.com https://app.cal.com https://plausible.example.com"
        in csp
    )
    # Check that default sources are still present
    assert "'self'" in csp
    assert "'unsafe-inline'" in csp
    assert "'unsafe-eval'" not in csp
    assert "https://unpkg.com" not in csp


def test_csp_filters_invalid_sources(test_app_with_invalid_sources):
    """Test that invalid CSP sources are filtered out."""
    client = TestClient(test_app_with_invalid_sources)
    response = client.get("/test")
    
    csp = response.headers["Content-Security-Policy"]
    
    # Valid HTTPS source should be included
    assert "https://valid.example.com" in csp
    # Valid HTTP source should also be included
    assert "http://valid-http.example.com" in csp
    # Invalid sources should NOT be included
    assert "invalid with spaces" not in csp
    assert "javascript:" not in csp


def test_form_action_allows_portal_url():
    """Test that form-action allows configured portal URL."""
    with patch.dict(os.environ, {"PORTAL_URL": "https://portal.example.com"}):
        from app.core.config import get_settings
        get_settings.cache_clear()

        app = FastAPI()

        @app.get("/test")
        async def test_endpoint(request: Request):
            return JSONResponse({"status": "ok"})

        app.add_middleware(SecurityHeadersMiddleware, exempt_paths=("/static",))
        client = TestClient(app)
        response = client.get("/test")

        csp = response.headers["Content-Security-Policy"]
        assert "form-action 'self' https://portal.example.com" in csp

        get_settings.cache_clear()


def test_connect_src_includes_portal_url():
    """Test that connect-src includes configured portal URL for fetch() API calls."""
    with patch.dict(os.environ, {"PORTAL_URL": "https://portal.example.com"}):
        from app.core.config import get_settings
        get_settings.cache_clear()

        app = FastAPI()

        @app.get("/test")
        async def test_endpoint(request: Request):
            return JSONResponse({"status": "ok"})

        app.add_middleware(SecurityHeadersMiddleware, exempt_paths=("/static",))
        client = TestClient(app)
        response = client.get("/test")

        csp = response.headers["Content-Security-Policy"]
        # Portal URL should be in connect-src to allow fetch() calls from JavaScript
        assert "connect-src 'self' https://cal.com https://app.cal.com https://portal.example.com" in csp

        get_settings.cache_clear()


def test_csp_source_validation():
    """Test the _is_valid_csp_source method directly."""
    from app.security.security_headers import SecurityHeadersMiddleware
    
    # Create a mock app for testing
    class MockApp:
        pass
    
    middleware = SecurityHeadersMiddleware(MockApp())
    
    # Valid sources (both HTTPS and HTTP)
    assert middleware._is_valid_csp_source("https://example.com") is True
    assert middleware._is_valid_csp_source("https://subdomain.example.com") is True
    assert middleware._is_valid_csp_source("https://example.com:8080") is True
    assert middleware._is_valid_csp_source("https://example-with-dash.com") is True
    assert middleware._is_valid_csp_source("http://example.com") is True  # HTTP is allowed
    assert middleware._is_valid_csp_source("http://localhost:8000") is True  # HTTP localhost is allowed
    
    # Invalid sources
    assert middleware._is_valid_csp_source("https://example.com with spaces") is False
    assert middleware._is_valid_csp_source("https://example.com;") is False
    assert middleware._is_valid_csp_source("https://example.com'") is False
    assert middleware._is_valid_csp_source("javascript:alert(1)") is False
    assert middleware._is_valid_csp_source("ftp://example.com") is False  # Only HTTP/HTTPS allowed
    assert middleware._is_valid_csp_source("") is False
    assert middleware._is_valid_csp_source(None) is False


def test_robots_tag_keeps_pages_out_of_search_indexes(test_app):
    """Every page carries a noindex X-Robots-Tag."""
    client = TestClient(test_app)
    response = client.get("/test")

    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"


def test_robots_tag_sent_on_exempt_static_paths(test_app):
    """Exempt paths (static files, uploads) are still kept out of indexes."""
    client = TestClient(test_app)
    response = client.get("/static/test.css")

    assert response.status_code == 200
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert "Content-Security-Policy" not in response.headers


def test_robots_tag_keeps_stricter_route_value():
    """A route's own stricter X-Robots-Tag is not overwritten."""
    app = FastAPI()
    strict = "noindex, nofollow, noarchive, nosnippet"

    @app.get("/share")
    async def share():
        return JSONResponse({"status": "ok"}, headers={"X-Robots-Tag": strict})

    @app.get("/static/share.pdf")
    async def static_share():
        return JSONResponse({"status": "ok"}, headers={"X-Robots-Tag": strict})

    app.add_middleware(SecurityHeadersMiddleware, exempt_paths=("/static",))
    client = TestClient(app)

    assert client.get("/share").headers["X-Robots-Tag"] == strict
    assert client.get("/static/share.pdf").headers["X-Robots-Tag"] == strict


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, "max-age=31536000"),
        ({"HSTS_INCLUDE_SUBDOMAINS": "true"}, "max-age=31536000; includeSubDomains"),
        # The preload list only takes sites that also cover their subdomains.
        ({"HSTS_PRELOAD": "true"}, "max-age=31536000; includeSubDomains; preload"),
    ],
)
@pytest.mark.parametrize("environment", ["production", "development"])
def test_hsts_only_covers_other_sites_when_asked(environment, extra, expected):
    from app.core.config import Settings

    env = {
        "SESSION_SECRET": "xK9-qLw3_ZtR7vBn2MfY8pHd5cJg4sQa6eUo1iXy",
        "TOTP_ENCRYPTION_KEY": "Pw4_nVb8-TzE2rGk6HmC9xLf3sYd7qJu5aRo0iWe",
        "ENVIRONMENT": environment,
        "ENABLE_HSTS": "true",
        "PORTAL_URL": "https://portal.example.com",
        **extra,
    }
    with patch.dict(os.environ, env):
        settings = Settings(_env_file=None)
    app = FastAPI()
    with patch("app.security.security_headers.get_settings", return_value=settings):
        app.add_middleware(SecurityHeadersMiddleware)
        response = TestClient(app, base_url="https://portal.example.com").get("/missing")
    assert response.headers["Strict-Transport-Security"] == expected
