import asyncio
from pathlib import Path

import pytest

from app.features.receive_sms import routes as receive_sms_routes
from app.services import ticket_sms
from app.services.tickets import _attach_sms_context


def _payload(message: str = "SGVsbG8=", time: str = "15:00") -> receive_sms_routes.ReceiveSMSPayload:
    return receive_sms_routes.ReceiveSMSPayload(
        type="SMSIn", **{"from": "+61400000000"}, name=None, message=message, date="2026-12-08", time=time,
    )


def test_normalise_sms_contact_cleans_and_deduplicates():
    assert ticket_sms.normalise_sms_contact("+61 400 000 000, 0400-111-222 ;+61400000000") == "+61400000000, 0400111222"
    assert ticket_sms.normalise_sms_contact("  ,  ") is None
    assert ticket_sms.normalise_sms_contact(None) is None


def test_normalise_sms_contact_rejects_non_numbers():
    with pytest.raises(ValueError):
        ticket_sms.normalise_sms_contact("0400000000, call me")


def test_numbers_match_national_and_international_forms():
    assert ticket_sms.numbers_match("+61400000000", "0400 000 000")
    assert ticket_sms.numbers_match("61400000000", "61400000000")
    assert not ticket_sms.numbers_match("61400000000", "61400000001")
    assert ticket_sms.sms_contact_has_number("0400111222, 0400000000", "61400000000")


def test_add_number_only_when_missing():
    assert ticket_sms.add_number("0400000000", "61400000000") is None
    assert ticket_sms.add_number("0400111222", "61400000000") == "0400111222, 61400000000"
    assert ticket_sms.add_number(None, "61400000000") == "61400000000"


def test_ticket_context_exposes_sms_fields():
    ticket = {"sms_contact": "+61400000000, 0400111222", "sms_enabled": 1, "external_reference": "sms:61499999999:2026-12-08"}
    _attach_sms_context(ticket)
    assert ticket["sms_enabled"] is True
    assert ticket["sms_numbers"] == ["+61400000000", "0400111222"]
    assert ticket["sms_contact"] == "+61400000000, 0400111222"
    assert ticket["sms"] == {"recipient": "+61400000000", "numbers": ["+61400000000", "0400111222"], "enabled": True}


def test_ticket_context_falls_back_to_external_reference():
    ticket = {"sms_contact": None, "sms_enabled": 0, "external_reference": "sms:61400000000:2026-12-08"}
    _attach_sms_context(ticket)
    assert ticket["sms_enabled"] is False
    assert ticket["sms"]["recipient"] == "61400000000"


def test_find_open_ticket_by_sms_contact_confirms_match(monkeypatch):
    queries = []

    async def fake_fetch_all(query, params):
        queries.append((query, params))
        return [
            {"id": 9, "sms_contact": "0411000000"},
            {"id": 7, "sms_contact": "0400111222, 0400 000 000"},
        ]

    monkeypatch.setattr(ticket_sms.db, "fetch_all", fake_fetch_all)
    assert asyncio.run(ticket_sms.find_open_ticket_id_by_sms_contact("61400000000")) == 7
    assert queries[0][1] == ("%400000000%",)


@pytest.fixture
def unknown_sender(monkeypatch):
    """Inbound SMS from a number with no MyPortal contact, against an in-memory ticket store."""

    store: dict = {"tickets": {}, "replies": [], "ai_calls": 0}

    async def no_contact(_phone):
        return {"requester_id": None, "requester_staff_id": None, "company_id": None}

    async def ai_should_not_run(*_args, **_kwargs):
        store["ai_calls"] += 1
        return {"ticket": None, "reason": "new issue"}

    async def find_by_contact(phone):
        for ticket in store["tickets"].values():
            if ticket["status"] == "open" and ticket_sms.sms_contact_has_number(ticket.get("sms_contact"), phone):
                return ticket
        return None

    async def no_legacy(*_args, **_kwargs):
        return None

    async def fake_create(**kwargs):
        ticket_id = len(store["tickets"]) + 1
        ticket = {"id": ticket_id, "status": "open", "requester_id": None, **kwargs}
        store["tickets"][ticket_id] = ticket
        return ticket

    async def fake_update(ticket_id, **fields):
        store["tickets"][ticket_id].update(fields)
        return store["tickets"][ticket_id]

    async def fake_reply(**kwargs):
        store["replies"].append(kwargs)
        return {"id": len(store["replies"])}

    async def noop(*_args, **_kwargs):
        return None

    async def open_status(_value):
        return "open"

    monkeypatch.setattr(receive_sms_routes, "_find_contact", no_contact)
    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", ai_should_not_run)
    monkeypatch.setattr(receive_sms_routes, "_find_ticket_by_sms_contact", find_by_contact)
    monkeypatch.setattr(receive_sms_routes, "_find_sms_ticket", no_legacy)
    monkeypatch.setattr(receive_sms_routes, "_ensure_sms_link", noop)
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "update_ticket", fake_update)
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "create_reply", fake_reply)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "create_ticket", fake_create)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "resolve_status_or_default", open_status)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "schedule_ticket_ai_refresh", lambda *_a, **_k: None)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_replied_event", noop)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_updated_event", noop)
    return store


def test_unknown_sender_messages_share_one_ticket(unknown_sender):
    async def run():
        results = []
        for time in ("15:00", "15:01", "15:02"):
            results.append(await receive_sms_routes.receive_sms(_payload(time=time), request=None, api_key_record={}))
        return results

    results = asyncio.run(run())

    assert [r["status"] for r in results] == ["created", "appended", "appended"]
    assert {r["ticket_id"] for r in results} == {1}
    assert len(unknown_sender["tickets"]) == 1
    ticket = unknown_sender["tickets"][1]
    assert ticket["sms_contact"] == "61400000000"
    assert ticket["sms_enabled"] is True
    assert len(unknown_sender["replies"]) == 2
    assert unknown_sender["ai_calls"] == 0


def test_unknown_sender_matches_number_added_by_technician(unknown_sender):
    unknown_sender["tickets"][5] = {
        "id": 5, "status": "open", "requester_id": None, "sms_contact": "0400111222, 0400 000 000", "sms_enabled": 0,
    }

    result = asyncio.run(receive_sms_routes.receive_sms(_payload(), request=None, api_key_record={}))

    assert result["status"] == "appended"
    assert result["ticket_id"] == 5
    # The number is already listed, so the technician's settings are left alone.
    assert unknown_sender["tickets"][5]["sms_contact"] == "0400111222, 0400 000 000"
    assert unknown_sender["tickets"][5]["sms_enabled"] == 0


def test_ticket_sms_migration_adds_columns_and_backfills():
    sql = Path("migrations/629_ticket_sms_contact.sql").read_text()
    assert "-- phase: expand" in sql
    assert "ADD COLUMN IF NOT EXISTS sms_contact VARCHAR(255) NULL" in sql
    assert "ADD COLUMN IF NOT EXISTS sms_enabled TINYINT(1) NOT NULL DEFAULT 0" in sql
    assert "FROM sms_ticket_links" in sql


def test_ticket_details_form_has_sms_fields():
    template = Path("app/templates/admin/ticket_detail.html").read_text()
    assert 'name="smsContact"' in template
    assert 'name="smsEnabled"' not in template
    assert "Enable SMS for this ticket" not in template
    assert "smsEnabledPresent" not in template
    flow = Path("app/static/js/automation_flow.js").read_text()
    assert "'ticket.sms_enabled'" in flow
    assert "'ticket.sms_contact'" in flow
