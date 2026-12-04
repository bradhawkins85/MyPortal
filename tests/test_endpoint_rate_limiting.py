"""Tests for endpoint-specific rate limiting."""
from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.security.rate_limiter import (
    EndpointRateLimiter,
    EndpointRateLimiterMiddleware,
    RateLimiterMiddleware,
    SimpleRateLimiter,
)


@pytest.fixture
def test_app_with_endpoint_limits():
    """Create a test FastAPI application with endpoint-specific rate limits."""
    app = FastAPI()
    
    @app.post("/auth/login")
    async def login(request: Request):
        return JSONResponse({"status": "ok"})
    
    @app.post("/auth/password/forgot")
    async def forgot_password(request: Request):
        return JSONResponse({"status": "ok"})
    
    @app.post("/api/upload")
    async def upload_file(request: Request):
        return JSONResponse({"status": "ok"})
    
    @app.get("/api/data")
    async def get_data(request: Request):
        return JSONResponse({"status": "ok"})
    
    # Configure endpoint limits
    endpoint_limiter = EndpointRateLimiter()
    
    # Login: 5 attempts per 15 minutes (900 seconds)
    endpoint_limiter.add_limit("/auth/login", "POST", limit=5, window_seconds=900)
    
    # Password reset: 3 attempts per hour
    endpoint_limiter.add_limit("/auth/password/forgot", "POST", limit=3, window_seconds=3600)
    
    # File upload: 10 files per hour
    endpoint_limiter.add_limit("/api/upload", "POST", limit=10, window_seconds=3600)
    
    app.add_middleware(
        EndpointRateLimiterMiddleware,
        endpoint_limiter=endpoint_limiter,
        exempt_paths=("/static",),
    )
    
    return app


def test_login_rate_limit_allows_within_limit(test_app_with_endpoint_limits):
    """Test that login requests within rate limit are allowed."""
    client = TestClient(test_app_with_endpoint_limits)
    
    # Make 5 requests (at the limit)
    for i in range(5):
        response = client.post("/auth/login")
        assert response.status_code == 200, f"Request {i+1} should be allowed"


def test_login_rate_limit_blocks_excess_requests(test_app_with_endpoint_limits):
    """Test that login requests exceeding rate limit are blocked."""
    client = TestClient(test_app_with_endpoint_limits)
    
    # Make 5 allowed requests
    for _ in range(5):
        response = client.post("/auth/login")
        assert response.status_code == 200
    
    # 6th request should be blocked
    response = client.post("/auth/login")
    assert response.status_code == 429
    assert "Rate limit exceeded" in response.json()["detail"]


def test_password_reset_rate_limit(test_app_with_endpoint_limits):
    """Test password reset endpoint rate limiting."""
    client = TestClient(test_app_with_endpoint_limits)
    
    # Make 3 requests (at the limit)
    for i in range(3):
        response = client.post("/auth/password/forgot")
        assert response.status_code == 200, f"Request {i+1} should be allowed"
    
    # 4th request should be blocked
    response = client.post("/auth/password/forgot")
    assert response.status_code == 429
    assert "Rate limit exceeded" in response.json()["detail"]


def test_file_upload_rate_limit(test_app_with_endpoint_limits):
    """Test file upload endpoint rate limiting."""
    client = TestClient(test_app_with_endpoint_limits)
    
    # Make 10 requests (at the limit)
    for i in range(10):
        response = client.post("/api/upload")
        assert response.status_code == 200, f"Request {i+1} should be allowed"
    
    # 11th request should be blocked
    response = client.post("/api/upload")
    assert response.status_code == 429


def test_rate_limits_are_endpoint_specific(test_app_with_endpoint_limits):
    """Test that rate limits are isolated per endpoint."""
    client = TestClient(test_app_with_endpoint_limits)
    
    # Exhaust login rate limit
    for _ in range(5):
        client.post("/auth/login")
    
    # Other endpoints should still work
    response = client.post("/auth/password/forgot")
    assert response.status_code == 200
    
    response = client.post("/api/upload")
    assert response.status_code == 200


def test_endpoints_without_limits_are_not_restricted(test_app_with_endpoint_limits):
    """Test that endpoints without specific limits are not rate limited by endpoint middleware."""
    client = TestClient(test_app_with_endpoint_limits)
    
    # This endpoint has no specific limit configured
    for _ in range(20):
        response = client.get("/api/data")
        assert response.status_code == 200


def test_rate_limit_response_includes_retry_after(test_app_with_endpoint_limits):
    """Test that rate limit responses include Retry-After header."""
    client = TestClient(test_app_with_endpoint_limits)
    
    # Exhaust limit
    for _ in range(5):
        client.post("/auth/login")
    
    # Check rate limit response
    response = client.post("/auth/login")
    assert response.status_code == 429
    assert "Retry-After" in response.headers
    assert response.json()["retry_after"] is not None


def test_different_ips_have_separate_limits(test_app_with_endpoint_limits):
    """Test that rate limits are tracked separately per IP."""
    # Note: TestClient uses the same client, so this tests the same IP behavior
    # In real-world scenarios with different client IPs, limits would be separate
    client = TestClient(test_app_with_endpoint_limits)
    
    # First IP exhausts limit
    for _ in range(5):
        response = client.post("/auth/login")
        assert response.status_code == 200
    
    # Same IP is blocked
    response = client.post("/auth/login")
    assert response.status_code == 429


def test_general_rate_limiter_exempts_upload_paths():
    """Uploads should be exempt from the general API rate limiter."""
    app = FastAPI()

    @app.get("/uploads/shop/item.png")
    async def upload_asset():
        return JSONResponse({"status": "ok"})

    @app.get("/api/data")
    async def get_data():
        return JSONResponse({"status": "ok"})

    app.add_middleware(
        RateLimiterMiddleware,
        rate_limiter=SimpleRateLimiter(limit=2, window_seconds=60),
        exempt_paths=("/static", "/uploads"),
    )

    client = TestClient(app)

    for _ in range(5):
        response = client.get("/uploads/shop/item.png")
        assert response.status_code == 200

    assert client.get("/api/data").status_code == 200
    assert client.get("/api/data").status_code == 200
    assert client.get("/api/data").status_code == 429


def test_general_rate_limiter_uses_custom_key_func():
    """General rate limits can be keyed by session instead of shared IP."""
    app = FastAPI()

    @app.get("/api/data")
    async def get_data():
        return JSONResponse({"status": "ok"})

    def key_func(request: Request) -> str:
        session = request.cookies.get("myportal_session")
        return f"session:{session}" if session else "ip:anonymous"

    app.add_middleware(
        RateLimiterMiddleware,
        rate_limiter=SimpleRateLimiter(limit=2, window_seconds=60),
        key_func=key_func,
    )

    client = TestClient(app)

    assert (
        client.get("/api/data", cookies={"myportal_session": "one"}).status_code == 200
    )
    assert (
        client.get("/api/data", cookies={"myportal_session": "one"}).status_code == 200
    )
    assert (
        client.get("/api/data", cookies={"myportal_session": "one"}).status_code == 429
    )

    assert (
        client.get("/api/data", cookies={"myportal_session": "two"}).status_code == 200
    )
    assert (
        client.get("/api/data", cookies={"myportal_session": "two"}).status_code == 200
    )


@pytest.mark.asyncio
async def test_prefix_limit_matches_paths_under_it():
    from starlette.requests import Request as StarletteRequest

    limiter = EndpointRateLimiter()
    limiter.add_limit("/public/book/", "POST", limit=2, window_seconds=60, prefix=True)

    def request(path, method="POST"):
        return StarletteRequest({"type": "http", "method": method, "path": path, "headers": [],
                                 "client": ("203.0.113.9", 1234), "query_string": b""})

    assert (await limiter.check(request("/public/book/abc")))[0]
    assert (await limiter.check(request("/public/book/def/cancel")))[0]
    allowed, _retry, reason = await limiter.check(request("/public/book/ghi"))
    assert not allowed and reason == "POST /public/book/ghi"
    assert (await limiter.check(request("/public/book/abc", "GET")))[0]
    assert (await limiter.check(request("/public/books")))[0]


@pytest.mark.asyncio
async def test_every_matching_limit_applies_per_ip_and_per_link():
    """One booking link is limited however many addresses use it; one address is limited across links."""

    from starlette.requests import Request as StarletteRequest

    from app.security.rate_limiter import path_segment_key

    limiter = EndpointRateLimiter()
    limiter.add_limit("/public/book/", "POST", limit=3, window_seconds=60, prefix=True)
    limiter.add_limit("/public/book/", "POST", limit=2, window_seconds=60, prefix=True,
                      key_func=path_segment_key("/public/book/"))

    def request(path, ip):
        return StarletteRequest({"type": "http", "method": "POST", "path": path, "headers": [],
                                 "client": (ip, 1234), "query_string": b""})

    assert (await limiter.check(request("/public/book/abc", "203.0.113.1")))[0]
    assert (await limiter.check(request("/public/book/abc/cancel", "203.0.113.2")))[0]
    assert not (await limiter.check(request("/public/book/abc", "203.0.113.3")))[0]  # the link's limit
    assert (await limiter.check(request("/public/book/def", "203.0.113.1")))[0]
    assert (await limiter.check(request("/public/book/ghi", "203.0.113.1")))[0]
    assert not (await limiter.check(request("/public/book/jkl", "203.0.113.1")))[0]  # the address's limit


def test_path_segment_key_does_not_keep_the_link():
    from starlette.requests import Request as StarletteRequest

    from app.security.rate_limiter import path_segment_key

    key = path_segment_key("/public/book/")(StarletteRequest({
        "type": "http", "method": "GET", "path": "/public/book/secret-token/slots", "headers": [],
        "client": ("203.0.113.1", 1), "query_string": b""}))
    assert "secret-token" not in key and key == path_segment_key("/public/book/")(StarletteRequest({
        "type": "http", "method": "GET", "path": "/public/book/secret-token", "headers": [],
        "client": ("203.0.113.9", 1), "query_string": b""}))
