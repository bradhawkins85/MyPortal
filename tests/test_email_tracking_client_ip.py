"""Open and click records use the same address rules as the rest of the portal."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import email_tracking as routes


@pytest.mark.parametrize(
    "path",
    ["/api/email-tracking/pixel/abc.gif", "/api/email-tracking/click?tid=abc&token=t"],
)
def test_a_forged_forwarded_address_is_not_recorded(monkeypatch, path):
    record = AsyncMock()
    monkeypatch.setattr(routes.email_tracking, "record_tracking_event", record)
    monkeypatch.setattr(
        routes.email_tracking, "resolve_click_destination", lambda **_: "https://example.com/"
    )
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app, client=("203.0.113.9", 1234), follow_redirects=False)
    client.get(path, headers={"X-Forwarded-For": "198.51.100.1"})
    assert record.await_args.kwargs["ip_address"] == "203.0.113.9"
