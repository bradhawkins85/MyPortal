import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.features.receive_sms import routes as receive_sms_routes
from app.repositories import phone_contacts
from app.services import ai_ticket_matching
from app.services import call_recordings as call_recordings_service


def _ai_result(payload: dict) -> dict:
    return {"status": "succeeded", "response": json.dumps(payload)}


CANDIDATES = [
    {"id": 10, "ticket_number": 1010, "subject": "Printer jammed", "status": "open", "requester_id": 5},
    {"id": 20, "ticket_number": 1020, "subject": "New laptop", "status": "pending", "requester_id": 5},
]


@pytest.fixture
def no_reply_lookup(monkeypatch):
    async def fake_excerpt(_ticket_id):
        return ""

    monkeypatch.setattr(ai_ticket_matching, "_latest_reply_excerpt", fake_excerpt)


# --- shared matching service -------------------------------------------------


def test_validated_ticket_id_only_accepts_offered_candidates():
    assert ai_ticket_matching._validated_ticket_id(10, CANDIDATES) == 10
    assert ai_ticket_matching._validated_ticket_id("#20", CANDIDATES) == 20
    assert ai_ticket_matching._validated_ticket_id(99, CANDIDATES) is None
    assert ai_ticket_matching._validated_ticket_id(None, CANDIDATES) is None
    assert ai_ticket_matching._validated_ticket_id(True, CANDIDATES) is None
    assert ai_ticket_matching._validated_ticket_id("abc", CANDIDATES) is None


def test_validated_tasks_trims_dedupes_and_caps():
    tasks = ai_ticket_matching._validated_tasks(
        ["Order toner", "order toner", "  ", 5, *[f"Task {i}" for i in range(10)]]
    )
    assert tasks[0] == "Order toner"
    assert len(tasks) == ai_ticket_matching.MAX_TASKS
    assert ai_ticket_matching._validated_tasks("not a list") == []


def test_match_sms_to_ticket_returns_choice(monkeypatch, no_reply_lookup):
    captured = {}

    async def fake_trigger(slug, payload, background=True):
        captured["slug"] = slug
        captured["prompt"] = payload["prompt"]
        return _ai_result({"ticket_id": 10, "reason": "Follow-up about the printer"})

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    decision = asyncio.run(ai_ticket_matching.match_sms_to_ticket("Still jammed", CANDIDATES))

    assert decision == {"ticket_id": 10, "reason": "Follow-up about the printer"}
    assert captured["slug"] == "ollama"
    assert "BEGIN_UNTRUSTED_RECORDS" in captured["prompt"]


def test_match_sms_to_ticket_rejects_unoffered_ticket(monkeypatch, no_reply_lookup):
    async def fake_trigger(*_args, **_kwargs):
        return _ai_result({"ticket_id": 999, "reason": "made up"})

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    decision = asyncio.run(ai_ticket_matching.match_sms_to_ticket("hello", CANDIDATES))

    assert decision is None


@pytest.mark.parametrize("answer", ["ticket-20", "Ticket 20", "#20", "1020", "#1020", 20])
def test_validated_ticket_id_accepts_label_and_ticket_number(answer):
    assert ai_ticket_matching._validated_ticket_id(answer, CANDIDATES) == 20


def test_validated_ticket_id_prefers_id_over_colliding_ticket_number():
    candidates = [{"id": 20, "ticket_number": 5}, {"id": 30, "ticket_number": 20}]
    assert ai_ticket_matching._validated_ticket_id("20", candidates) == 20


@pytest.mark.parametrize("answer", [None, "null", "none", ""])
def test_match_sms_to_ticket_null_answer_starts_new_ticket(monkeypatch, no_reply_lookup, answer):
    async def fake_trigger(*_args, **_kwargs):
        return _ai_result({"ticket_id": answer, "reason": "Different issue"})

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    decision = asyncio.run(ai_ticket_matching.match_sms_to_ticket("hello", CANDIDATES))

    assert decision == {"ticket_id": None, "reason": "Different issue"}


def test_match_sms_to_ticket_accepts_record_label(monkeypatch, no_reply_lookup):
    async def fake_trigger(*_args, **_kwargs):
        return _ai_result({"ticket_id": "ticket-10", "reason": "Same printer"})

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    decision = asyncio.run(ai_ticket_matching.match_sms_to_ticket("Still jammed", CANDIDATES))

    assert decision["ticket_id"] == 10


def test_match_sms_to_ticket_returns_none_when_ai_unusable(monkeypatch, no_reply_lookup):
    async def fake_trigger(*_args, **_kwargs):
        return {"status": "failed"}

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)

    assert asyncio.run(ai_ticket_matching.match_sms_to_ticket("hello", CANDIDATES)) is None


def test_find_candidates_dedupes_and_skips_opted_out(monkeypatch):
    async def by_requester(_requester_id):
        return [dict(CANDIDATES[0]), dict(CANDIDATES[1])]

    async def by_sms(_phone):
        return [dict(CANDIDATES[0]), {"id": 30, "status": "Closed"}]

    async def allowed(ticket):
        return ticket["id"] != 20

    monkeypatch.setattr(ai_ticket_matching, "_open_tickets_for_requester", by_requester)
    monkeypatch.setattr(ai_ticket_matching, "_open_tickets_for_sms_number", by_sms)
    monkeypatch.setattr(ai_ticket_matching.ai_consent, "is_ai_allowed_for_ticket", allowed)

    found = asyncio.run(
        ai_ticket_matching.find_open_ticket_candidates(requester_id=5, sms_phone_normalized="61400")
    )

    assert [ticket["id"] for ticket in found] == [10]


def test_candidate_queries_bind_values_and_exclude_closed(monkeypatch):
    queries = []

    async def fake_fetch_all(sql, params):
        queries.append((sql, params))
        return []

    monkeypatch.setattr(ai_ticket_matching.db, "fetch_all", fake_fetch_all)

    asyncio.run(
        ai_ticket_matching.find_open_ticket_candidates(
            requester_id=1, requester_staff_id=2, sms_phone_normalized="614", company_id=3
        )
    )

    assert [params for _sql, params in queries] == [(1,), (2,), ("614",), (3,)]
    for sql, _params in queries:
        assert "NOT IN ('closed', 'resolved')" in sql
        assert "%s" in sql


# --- inbound SMS -------------------------------------------------------------


def _sms_payload(message: str = "U3RpbGwgamFtbWVk") -> receive_sms_routes.ReceiveSMSPayload:
    return receive_sms_routes.ReceiveSMSPayload(
        type="SMSIn", **{"from": "+61 400 123 456"}, name="Customer", message=message,
        date="2026-06-16", time="15:00",
    )


@pytest.fixture
def sms_route(monkeypatch):
    calls: dict = {"replies": [], "created": [], "links": [], "legacy_lookup": 0}

    async def fake_contact(_phone):
        return {"requester_id": 5, "requester_staff_id": None, "company_id": 7}

    async def fake_legacy(*_args, **_kwargs):
        calls["legacy_lookup"] += 1
        return None

    async def fake_reply(**kwargs):
        calls["replies"].append(kwargs)
        return {"id": 1}

    async def fake_create(**kwargs):
        calls["created"].append(kwargs)
        return {"id": 77, "requester_id": 5, "status": "open"}

    async def fake_link(ticket_id, *_args):
        calls["links"].append(ticket_id)

    async def fake_status(_value):
        return "open"

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(receive_sms_routes, "_find_contact", fake_contact)
    monkeypatch.setattr(receive_sms_routes, "_find_sms_ticket", fake_legacy)
    monkeypatch.setattr(receive_sms_routes, "_ensure_sms_link", fake_link)
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "create_reply", fake_reply)

    async def fake_update(ticket_id, **fields):
        calls.setdefault("updates", []).append((ticket_id, fields))
        return {"id": ticket_id, "status": "open", **fields}

    monkeypatch.setattr(receive_sms_routes.tickets_repo, "update_ticket", fake_update)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "create_ticket", fake_create)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "resolve_status_or_default", fake_status)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "schedule_ticket_ai_refresh", lambda *_a, **_k: None)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_replied_event", noop)
    monkeypatch.setattr(receive_sms_routes.tickets_service, "emit_ticket_updated_event", noop)
    return calls


def test_sms_appended_to_ai_selected_open_ticket(monkeypatch, sms_route):
    async def fake_select(*_args, **_kwargs):
        return {"ticket": {"id": 20, "requester_id": 5, "status": "open"}, "reason": "Same laptop order"}

    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", fake_select)

    result = asyncio.run(receive_sms_routes.receive_sms(_sms_payload(), request=None, api_key_record={}))

    assert result["status"] == "appended"
    assert result["ticket_id"] == 20
    assert result["ai_matched"] is True
    assert sms_route["replies"][0]["ticket_id"] == 20
    assert sms_route["links"] == [20]
    assert sms_route["legacy_lookup"] == 0
    assert sms_route["created"] == []


def test_sms_unrelated_to_open_tickets_starts_new_ticket(monkeypatch, sms_route):
    async def fake_select(*_args, **_kwargs):
        return {"ticket": None, "reason": "New issue"}

    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", fake_select)

    result = asyncio.run(receive_sms_routes.receive_sms(_sms_payload(), request=None, api_key_record={}))

    assert result["status"] == "created"
    assert result["ticket_id"] == 77
    assert result["ai_matched"] is False
    assert sms_route["legacy_lookup"] == 0
    assert sms_route["links"] == [77]


def test_sms_falls_back_to_sender_threading_without_ai(monkeypatch, sms_route):
    async def fake_select(*_args, **_kwargs):
        return None

    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", fake_select)

    result = asyncio.run(receive_sms_routes.receive_sms(_sms_payload(), request=None, api_key_record={}))

    assert sms_route["legacy_lookup"] == 1
    assert "ai_matched" not in result


def test_ai_select_skips_when_disabled_or_opted_out(monkeypatch):
    async def never(*_args, **_kwargs):
        raise AssertionError("should not look up candidates")

    monkeypatch.setattr(ai_ticket_matching, "find_open_ticket_candidates", never)

    monkeypatch.setenv("RECEIVE_SMS_AI_TICKET_MATCHING", "false")
    assert asyncio.run(receive_sms_routes._ai_select_sms_ticket("hi", "614", {"requester_id": 5}, None)) is None

    monkeypatch.setenv("RECEIVE_SMS_AI_TICKET_MATCHING", "true")

    async def opted_out(_user_id):
        return False

    monkeypatch.setattr(receive_sms_routes.ai_consent, "is_ai_allowed_for_user", opted_out)
    assert asyncio.run(receive_sms_routes._ai_select_sms_ticket("hi", "614", {"requester_id": 5}, None)) is None


def test_ai_select_uses_sender_tickets(monkeypatch):
    async def allowed(_value):
        return True

    async def candidates(**kwargs):
        assert kwargs == {"requester_id": 5, "requester_staff_id": None, "sms_phone_normalized": "614"}
        return CANDIDATES

    async def match(_message, _candidates, sender_name=None):
        return {"ticket_id": 10, "reason": "printer"}

    async def get_ticket(ticket_id):
        return {"id": ticket_id, "status": "open"}

    monkeypatch.setenv("RECEIVE_SMS_AI_TICKET_MATCHING", "true")
    monkeypatch.setattr(receive_sms_routes.ai_consent, "is_ai_allowed_for_user", allowed)
    monkeypatch.setattr(ai_ticket_matching, "find_open_ticket_candidates", candidates)
    monkeypatch.setattr(ai_ticket_matching, "match_sms_to_ticket", match)
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "get_ticket", get_ticket)

    choice = asyncio.run(
        receive_sms_routes._ai_select_sms_ticket("jammed", "614", {"requester_id": 5, "requester_staff_id": None}, "C")
    )

    assert choice == {"ticket": {"id": 10, "status": "open"}, "reason": "printer"}


# --- call recordings ---------------------------------------------------------


@pytest.fixture
def call_env(monkeypatch):
    from app.repositories import ticket_tasks as ticket_tasks_repo
    from app.repositories import tickets as tickets_repo
    from app.services import tickets as tickets_service

    state: dict = {
        "recording": {
            "id": 3, "transcription": "Customer says printer still jams. I'll order a fuser.",
            "transcription_status": "completed", "linked_ticket_id": None, "ai_match_status": None,
            "phone_number": "+61400123456", "caller_staff_id": 8, "caller_first_name": "Sam",
            "call_date": datetime(2026, 6, 16, 3, 0, tzinfo=timezone.utc), "duration_seconds": 125,
        },
        "replies": [], "tasks": [], "links": [], "results": [], "events": 0,
        "matched_ticket_ids": [],
    }

    async def get_recording(_recording_id):
        return dict(state["recording"])

    async def set_result(recording_id, *, status, reason=None, ticket_id=None):
        state["results"].append((recording_id, status, reason))
        state["matched_ticket_ids"].append(ticket_id)

    async def link(recording_id, ticket_id):
        state["links"].append((recording_id, ticket_id))

    async def contact(_recording):
        return {"requester_id": None, "requester_staff_id": 8, "company_id": 4}

    async def consent(_recording):
        return True

    async def candidates(**kwargs):
        state["candidate_args"] = kwargs
        return CANDIDATES

    async def reply(**kwargs):
        state["replies"].append(kwargs)
        return {"id": 50}

    async def list_tasks(_ticket_id):
        return [{"task_name": "Order a fuser", "sort_order": 2}]

    async def create_task(**kwargs):
        state["tasks"].append(kwargs)
        return kwargs

    async def get_ticket(ticket_id):
        return {"id": ticket_id}

    async def emit(*_args, **_kwargs):
        state["events"] += 1

    monkeypatch.setattr(call_recordings_service.call_recordings_repo, "get_call_recording_by_id", get_recording)
    monkeypatch.setattr(call_recordings_service.call_recordings_repo, "set_ai_match_result", set_result)
    monkeypatch.setattr(call_recordings_service.call_recordings_repo, "link_recording_to_ticket", link)
    monkeypatch.setattr(call_recordings_service, "_call_contact", contact)
    monkeypatch.setattr(call_recordings_service.ai_consent, "is_ai_allowed_for_call", consent)
    monkeypatch.setattr(ai_ticket_matching, "find_open_ticket_candidates", candidates)
    monkeypatch.setattr(tickets_repo, "create_reply", reply)
    monkeypatch.setattr(tickets_repo, "get_ticket", get_ticket)
    monkeypatch.setattr(ticket_tasks_repo, "list_tasks", list_tasks)
    monkeypatch.setattr(ticket_tasks_repo, "create_task", create_task)
    monkeypatch.setattr(tickets_service, "emit_ticket_updated_event", emit)
    monkeypatch.setattr(tickets_service, "schedule_ticket_ai_refresh", lambda *_a, **_k: None)
    return state


def test_call_recording_filed_into_matching_ticket_with_tasks(monkeypatch, call_env):
    async def analyse(_transcript, _candidates, call_context=None):
        return {
            "ticket_id": 10, "reason": "Printer jam follow-up",
            "notes": "Printer still jams <b>after</b> cleaning.",
            "tasks": ["Order a fuser", "Book onsite visit"],
        }

    monkeypatch.setattr(ai_ticket_matching, "analyse_call_for_ticket", analyse)

    result = asyncio.run(call_recordings_service.file_recording_to_open_ticket(3))

    assert result["status"] == "matched"
    assert result["ticket_id"] == 10
    assert result["tasks_added"] == ["Book onsite visit"]
    assert call_env["candidate_args"] == {"requester_id": None, "requester_staff_id": 8, "company_id": 4}
    reply = call_env["replies"][0]
    assert reply["ticket_id"] == 10
    assert reply["is_internal"] is True
    assert "&lt;b&gt;after&lt;/b&gt;" in reply["body"]
    assert "2026-06-16 03:00 UTC" in reply["body"]
    assert call_env["links"] == [(3, 10)]
    assert call_env["tasks"] == [{"ticket_id": 10, "task_name": "Book onsite visit", "sort_order": 3}]
    assert call_env["results"][-1][1] == "matched"
    assert call_env["matched_ticket_ids"][-1] == 10
    assert call_env["events"] == 1
    assert reply["minutes_spent"] == 3
    assert reply["labour_type_id"] is None


@pytest.mark.parametrize(
    ("recording", "expected"),
    [
        ({"duration_seconds": 1}, 1),
        ({"duration_seconds": 60}, 1),
        ({"duration_seconds": 61}, 2),
        ({"duration_seconds": 125, "minutes_spent": 1}, 3),
        ({"duration_seconds": None, "minutes_spent": 4}, 4),
        ({"duration_seconds": 0}, None),
        ({}, None),
    ],
)
def test_call_minutes_spent_rounds_up_to_whole_minute(recording, expected):
    assert call_recordings_service._call_minutes_spent(recording) == expected


def test_call_recording_entry_uses_recording_labour_type(monkeypatch, call_env):
    async def analyse(_transcript, _candidates, call_context=None):
        return {"ticket_id": 10, "reason": "Follow-up", "notes": "Notes", "tasks": []}

    monkeypatch.setattr(ai_ticket_matching, "analyse_call_for_ticket", analyse)
    call_env["recording"]["labour_type_id"] = 6

    asyncio.run(call_recordings_service.file_recording_to_open_ticket(3))

    assert call_env["replies"][0]["labour_type_id"] == 6


def test_call_recording_without_match_writes_nothing(monkeypatch, call_env):
    async def analyse(*_args, **_kwargs):
        return {"ticket_id": None, "reason": "New topic", "notes": "x", "tasks": ["y"]}

    monkeypatch.setattr(ai_ticket_matching, "analyse_call_for_ticket", analyse)

    result = asyncio.run(call_recordings_service.file_recording_to_open_ticket(3))

    assert result["status"] == "no_match"
    assert call_env["matched_ticket_ids"] == [None]
    assert call_env["replies"] == [] and call_env["tasks"] == [] and call_env["links"] == []


def test_call_recording_already_processed_is_not_rerun(call_env):
    call_env["recording"]["ai_match_status"] = "no_match"

    result = asyncio.run(call_recordings_service.file_recording_to_open_ticket(3))

    assert result["status"] == "no_match"
    assert call_env["results"] == []


def test_call_recording_opted_out_is_not_sent_to_ai(monkeypatch, call_env):
    async def opted_out(_recording):
        return False

    async def analyse(*_args, **_kwargs):
        raise AssertionError("AI must not be called")

    monkeypatch.setattr(call_recordings_service.ai_consent, "is_ai_allowed_for_call", opted_out)
    monkeypatch.setattr(ai_ticket_matching, "analyse_call_for_ticket", analyse)

    result = asyncio.run(call_recordings_service.file_recording_to_open_ticket(3))

    assert result["status"] == "opted_out"


def test_auto_file_recording_respects_toggle_and_swallows_errors(monkeypatch, call_env):
    monkeypatch.setenv("CALL_RECORDINGS_AI_TICKET_MATCHING", "false")
    assert asyncio.run(call_recordings_service.auto_file_recording(3)) is None
    assert call_env["results"] == []

    monkeypatch.setenv("CALL_RECORDINGS_AI_TICKET_MATCHING", "true")

    async def boom(*_args, **_kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(ai_ticket_matching, "analyse_call_for_ticket", boom)

    assert asyncio.run(call_recordings_service.auto_file_recording(3)) is None
    assert call_env["results"][-1][1] == "failed"


def test_process_queue_files_recording_after_transcription(monkeypatch):
    async def queued(**_kwargs):
        return [{"id": 3}]

    async def transcribe(_recording_id, force=False):
        return {"id": 3, "transcription_status": "completed"}

    async def auto_file(_recording_id):
        return {"status": "matched", "ticket_id": 10}

    monkeypatch.setattr(call_recordings_service.call_recordings_repo, "list_call_recordings", queued)
    monkeypatch.setattr(call_recordings_service, "transcribe_recording", transcribe)
    monkeypatch.setattr(call_recordings_service, "auto_file_recording", auto_file)

    result = asyncio.run(call_recordings_service.process_queued_transcriptions())

    assert result["ai_ticket_match"] == "matched"
    assert result["ticket_id"] == 10


# --- migration ---------------------------------------------------------------


def test_migration_relaxes_sms_link_key_and_adds_call_match_columns():
    sql = (Path(__file__).parent.parent / "migrations" / "607_ai_sms_call_ticket_matching.sql").read_text()

    assert sql.startswith("-- phase: expand")
    assert "DROP INDEX IF EXISTS uq_sms_ticket_links_sender_day ON sms_ticket_links" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_sms_ticket_links_sender_day" in sql
    assert "ADD COLUMN IF NOT EXISTS ai_match_status" in sql
    assert "ADD COLUMN IF NOT EXISTS ai_match_reason" in sql
    assert "ADD COLUMN IF NOT EXISTS ai_matched_at" in sql


# --- call contact lookup across number formats -------------------------------


def test_phone_match_variants_cover_international_and_national_forms():
    from app.core.phone_utils import phone_match_variants

    assert phone_match_variants("+61400000000") == ["61400000000", "0400000000"]
    assert phone_match_variants("0400 000 000") == ["0400000000", "61400000000"]
    assert phone_match_variants("") == []


def test_call_contact_matches_user_stored_in_national_format(monkeypatch):
    async def no_staff(_phone):
        return None

    monkeypatch.setattr(
        phone_contacts, "db", _PhoneDB(users=[{"id": 5, "company_id": 4, "mobile_phone": "0400\u00a0000\u00a0000"}])
    )
    monkeypatch.setattr(call_recordings_service.call_recordings_repo, "lookup_staff_contact_by_phone", no_staff)

    contact = asyncio.run(call_recordings_service._call_contact({"phone_number": "+61400000000"}))

    assert contact == {"requester_id": 5, "requester_staff_id": None, "company_id": 4}


def test_call_contact_falls_back_to_staff_lookup_by_phone(monkeypatch):
    async def no_user(_phone):
        return None

    async def staff_lookup(phone):
        assert phone == "+61400000000"
        return 8

    async def staff_company(staff_id):
        assert staff_id == 8
        return 4

    monkeypatch.setattr(phone_contacts, "find_user_by_phone", no_user)
    monkeypatch.setattr(call_recordings_service.call_recordings_repo, "lookup_staff_contact_by_phone", staff_lookup)
    monkeypatch.setattr(call_recordings_service.call_recordings_repo, "get_staff_company_id", staff_company)

    contact = asyncio.run(call_recordings_service._call_contact({"phone_number": "+61400000000"}))

    assert contact == {"requester_id": None, "requester_staff_id": 8, "company_id": 4}


class _PhoneDB:
    """Fake DB applying the lookup's LIKE pattern the way MySQL would."""

    def __init__(self, users=(), staff=()):
        self.tables = {"users": list(users), "staff": list(staff)}
        self.calls: list = []

    @staticmethod
    def _like(value, pattern):
        import re as _re

        regex = "".join(".*" if ch == "%" else _re.escape(ch) for ch in pattern)
        return value is not None and _re.fullmatch(regex, value, flags=_re.DOTALL) is not None

    async def fetch_all(self, sql, params):
        self.calls.append((sql, params))
        table = "users" if "FROM users" in sql else "staff"
        assert sql.count("%s") == len(params)
        columns = ("mobile_phone",) if table == "users" else ("mobile_phone", "landline_phone")
        return [
            row for row in self.tables[table]
            if any(self._like(row.get(column), params[0]) for column in columns)
        ]


@pytest.mark.parametrize(
    "stored",
    [
        "0400 000 000",
        "0400\u00a0000\u00a0000",
        "0400\u2009000\u2009000",
        "\u200b0400-000-000",
        "+61 400 000 000",
        "+61 (0) 400 000 000",
        "+61400000000",
        "61400000000",
    ],
)
def test_sms_contact_matches_user_mobile_in_any_format(monkeypatch, stored):
    monkeypatch.setattr(phone_contacts, "db", _PhoneDB(users=[{"id": 9, "company_id": 4, "mobile_phone": stored}]))

    contact = asyncio.run(receive_sms_routes._find_contact("+61400000000"))

    assert contact == {"requester_id": 9, "requester_staff_id": None, "company_id": 4}


@pytest.mark.parametrize("column", ["mobile_phone", "landline_phone"])
def test_sms_contact_matches_staff_mobile_or_landline_with_company(monkeypatch, column):
    row = {"id": 3, "company_id": 6, "mobile_phone": None, "landline_phone": None, column: "0400\u00a0000\u00a0000"}
    monkeypatch.setattr(phone_contacts, "db", _PhoneDB(staff=[row]))

    contact = asyncio.run(receive_sms_routes._find_contact("+61400000000"))

    assert contact == {"requester_id": None, "requester_staff_id": 3, "company_id": 6}


def test_sms_contact_prefers_full_number_over_national_suffix(monkeypatch):
    staff = [
        {"id": 1, "company_id": 1, "mobile_phone": "+44 7400 000 000", "landline_phone": None},
        {"id": 2, "company_id": 2, "mobile_phone": "0400 000 000", "landline_phone": None},
    ]
    monkeypatch.setattr(phone_contacts, "db", _PhoneDB(staff=staff))

    contact = asyncio.run(receive_sms_routes._find_contact("+61400000000"))

    assert contact["requester_staff_id"] == 2


def test_sms_contact_unknown_number_has_no_requester(monkeypatch):
    fake_db = _PhoneDB(
        users=[{"id": 2, "company_id": 1, "mobile_phone": "0411 111 111"}],
        staff=[{"id": 5, "company_id": 1, "mobile_phone": "0400 000 001", "landline_phone": None}],
    )
    monkeypatch.setattr(phone_contacts, "db", fake_db)

    contact = asyncio.run(receive_sms_routes._find_contact("+61400000000"))

    assert contact == {"requester_id": None, "requester_staff_id": None, "company_id": None}
    assert [params for _sql, params in fake_db.calls] == [("%4%0%0%0%0%0%0%0%0",), ("%4%0%0%0%0%0%0%0%0", "%4%0%0%0%0%0%0%0%0")]


def test_sms_contact_short_sender_skips_lookup(monkeypatch):
    fake_db = _PhoneDB()
    monkeypatch.setattr(phone_contacts, "db", fake_db)

    contact = asyncio.run(receive_sms_routes._find_contact("12345"))

    assert contact == {"requester_id": None, "requester_staff_id": None, "company_id": None}
    assert fake_db.calls == []


def test_sms_appended_to_unlinked_ticket_links_contact(monkeypatch, sms_route):
    async def fake_select(*_args, **_kwargs):
        return None

    async def fake_legacy(*_args, **_kwargs):
        return {"id": 31, "requester_id": None, "requester_staff_id": None, "company_id": None, "status": "open"}

    updates = []

    async def fake_update(ticket_id, **fields):
        updates.append((ticket_id, fields))
        return {"id": ticket_id, "status": "open", **fields}

    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", fake_select)
    monkeypatch.setattr(receive_sms_routes, "_find_sms_ticket", fake_legacy)
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "update_ticket", fake_update)

    result = asyncio.run(receive_sms_routes.receive_sms(_sms_payload(), request=None, api_key_record={}))

    assert result == {"status": "appended", "ticket_id": 31, "sms_date": "2026-06-16"}
    assert updates == [
        (31, {"requester_id": 5, "company_id": 7}),
        (31, {"sms_contact": "61400123456", "sms_enabled": 1}),
    ]
    assert sms_route["replies"][0]["author_id"] == 5


def test_sms_appended_to_linked_ticket_keeps_requester(monkeypatch, sms_route):
    async def fake_select(*_args, **_kwargs):
        return {
            "ticket": {"id": 20, "requester_id": 8, "company_id": 2, "status": "open", "sms_contact": "0400 123 456"},
            "reason": "Same issue",
        }

    async def fail_update(*_args, **_kwargs):
        raise AssertionError("ticket already linked")

    monkeypatch.setattr(receive_sms_routes, "_ai_select_sms_ticket", fake_select)
    monkeypatch.setattr(receive_sms_routes.tickets_repo, "update_ticket", fail_update)

    result = asyncio.run(receive_sms_routes.receive_sms(_sms_payload(), request=None, api_key_record={}))

    assert result["ticket_id"] == 20


def test_sms_matching_requests_redacted_monitoring(monkeypatch, no_reply_lookup):
    seen = {}

    async def fake_trigger(slug, payload, **kwargs):
        seen.update(payload)
        return {"status": "succeeded", "response": {"response": '{"ticket_id": null, "reason": "x"}'}}

    monkeypatch.setattr(ai_ticket_matching.modules_service, "trigger_module", fake_trigger)
    asyncio.run(ai_ticket_matching.match_sms_to_ticket("hello", [{"id": 1, "subject": "s"}]))
    assert seen["monitor_redacted"] is True


def test_ai_matched_sms_log_has_no_reason_and_route_omits_ai_reason(monkeypatch):
    logged = {}

    async def allowed(contact):
        return True

    async def candidates(**kwargs):
        return [{"id": 1}]

    async def decision(*args, **kwargs):
        return {"ticket_id": None, "reason": "PRIVATE-REASON"}

    monkeypatch.setattr(receive_sms_routes, "ai_sms_matching_enabled", lambda: True)
    monkeypatch.setattr(receive_sms_routes, "_ai_allowed_for_contact", allowed)
    monkeypatch.setattr(receive_sms_routes.ai_ticket_matching, "find_open_ticket_candidates", candidates)
    monkeypatch.setattr(receive_sms_routes.ai_ticket_matching, "match_sms_to_ticket", decision)
    monkeypatch.setattr(receive_sms_routes, "log_info", lambda *a, **kw: logged.update(kw))
    asyncio.run(receive_sms_routes._ai_select_sms_ticket("hi", "0400", {"requester_id": 1}, None))
    assert "reason" not in logged and "PRIVATE-REASON" not in str(logged)
    assert "ai_reason" not in Path(receive_sms_routes.__file__).read_text()


def test_attachment_value_error_logs_type_name_only(monkeypatch):
    logged = {}

    async def bad_save(*args, **kwargs):
        raise ValueError("secret-file-name.pdf is bad")

    monkeypatch.setattr(receive_sms_routes.ticket_attachments, "save_file_bytes", bad_save)
    monkeypatch.setattr(receive_sms_routes, "log_warning", lambda *a, **kw: logged.update(kw))
    att = type("A", (), {"data": b"x", "content_type": "image/png", "filename": "secret-file-name.pdf", "name": "secret-file-name.pdf"})()
    msg = type("M", (), {"attachments": [att], "from_number": "+61400000001"})()
    asyncio.run(receive_sms_routes._save_attachments(1, msg))
    assert logged["error"] == "ValueError"
    assert "secret" not in str(logged)
