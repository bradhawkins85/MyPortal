"""Tests for storing SMTP2Go webhook events without ticket reply linkage."""

from datetime import datetime

import pytest


@pytest.mark.asyncio
async def test_process_webhook_event_records_without_ticket_reply(monkeypatch):
    """Ensure webhook events are saved even when no ticket reply matches."""
    from app.services import smtp2go

    class DummyDB:
        def __init__(self):
            self.fetch_one_calls = []
            self.execute_calls = []

        async def fetch_one(self, query, params):
            self.fetch_one_calls.append({"query": query, "params": params})
            return None  # Simulate missing ticket reply

        async def execute_returning_lastrowid(self, query, params):
            self.execute_calls.append({"query": query, "params": params})
            return len(self.execute_calls)

    db_stub = DummyDB()
    monkeypatch.setattr(smtp2go, "db", db_stub)

    event_data = {
        "email_id": "missing-message-id",
        "event": "delivered",
        "recipient": "user@example.com",
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "user_agent": "pytest",
        "ip": "203.0.113.10",
    }

    result = await smtp2go.process_webhook_event("delivered", event_data)

    # Should create an email_tracking_events row with the fallback tracking ID
    assert result is not None
    assert result["tracking_id"] == "missing-message-id"
    assert len(db_stub.execute_calls) == 1

    insert_params = db_stub.execute_calls[0]["params"]
    assert insert_params["tracking_id"] == "missing-message-id"
    assert insert_params["event_type"] == "delivered"
    assert insert_params["smtp2go_data"] is not None


@pytest.mark.asyncio
async def test_process_webhook_event_uses_message_id_when_email_id_missing(monkeypatch):
    """Ensure webhook processing uses Message-Id when email_id is absent."""
    from app.services import smtp2go

    class DummyDB:
        def __init__(self):
            self.fetch_one_calls = []
            self.execute_calls = []

        async def fetch_one(self, query, params):
            self.fetch_one_calls.append({"query": query, "params": params})
            return None  # No matching ticket reply

        async def execute_returning_lastrowid(self, query, params):
            self.execute_calls.append({"query": query, "params": params})
            return len(self.execute_calls)

    db_stub = DummyDB()
    monkeypatch.setattr(smtp2go, "db", db_stub)

    event_data = {
        "Message-Id": "<mail.1392590358.22776@example.org>",
        "event": "bounce",
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }

    result = await smtp2go.process_webhook_event("bounce", event_data)

    assert result is not None
    assert result["tracking_id"] == "<mail.1392590358.22776@example.org>"
    assert db_stub.execute_calls, "Expected insert to be executed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "stored"),
    [("unsubscribe", "unsubscribe"), ("Resubscribe", "resubscribe"), (None, "unknown"), (" ", "unknown"), (7, "7")],
)
async def test_event_with_an_unrecognised_name_is_only_recorded(monkeypatch, sent, stored):
    """It is filed with the reply it belongs to, and changes nothing else."""
    from app.services import email_recipients, smtp2go

    class DummyDB:
        inserts: list[dict] = []

        async def fetch_one(self, query, params):
            return {"id": 5, "email_tracking_id": "reply-track"}

        async def execute_returning_lastrowid(self, query, params):
            self.inserts.append(params)
            return 31

        async def execute(self, query, params):
            raise AssertionError("An unrecognised event must not change the reply")

    async def update_recipient_event(**_kwargs):
        raise AssertionError("An unrecognised event must not change a recipient")

    db_stub = DummyDB()
    db_stub.inserts = []
    monkeypatch.setattr(smtp2go, "db", db_stub)
    monkeypatch.setattr(email_recipients, "update_recipient_event", update_recipient_event)
    event = {"event": sent, "email_id": "mail-1", "rcpt": "user@example.com"}

    result = await smtp2go.process_webhook_event(sent, event)

    assert result is not None
    assert (result["id"], result["event_type"]) == (31, stored)
    assert [(row["tracking_id"], row["event_type"]) for row in db_stub.inserts] == [("reply-track", stored)]
    assert db_stub.inserts[0]["smtp2go_data"] is not None


@pytest.mark.asyncio
async def test_fallback_uses_the_same_names_as_normal_processing(monkeypatch):
    from app.services import smtp2go

    names = []

    async def insert(_query, params):
        names.append(params["event_type"])
        return 1

    monkeypatch.setattr(smtp2go.db, "execute_returning_lastrowid", insert)
    for sent in ("opened", "spam_complaint", "x" * 80):
        await smtp2go.record_raw_webhook_event(sent, {"event": sent, "email_id": "mail-1"})

    assert names == ["open", "spam", "x" * 50]
