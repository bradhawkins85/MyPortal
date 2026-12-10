from __future__ import annotations

import pytest

from app.core.database import db
from app.repositories import phone_contacts


@pytest.fixture
def captured(monkeypatch):
    calls: list[tuple[str, tuple]] = []
    state: dict = {"rows": []}

    async def fake_fetch_all(query, params=()):
        calls.append((query, tuple(params)))
        return state["rows"]

    monkeypatch.setattr(db, "fetch_all", fake_fetch_all)
    return calls, state


def _staff(id_, first, last, mobile, company="Acme"):
    return {"id": id_, "first_name": first, "last_name": last, "email": f"{first}@x.test",
            "mobile_phone": mobile, "company_name": company}


@pytest.mark.asyncio
async def test_name_search_binds_each_word_and_escapes_wildcards(captured):
    calls, state = captured
    state["rows"] = [_staff(1, "Ann", "Lee", "0400 111 222")]
    result = await phone_contacts.search_sms_contacts("ann 50%_off")
    assert result == [{"staff_id": 1, "name": "Ann Lee", "company_name": "Acme", "number": "0400 111 222"}]
    query, params = calls[0]
    assert query.count("?") == len(params)
    assert "s.enabled = 1" in query and "s.mobile_phone <> ''" in query
    assert "ESCAPE '!'" in query
    assert params[:4] == ("%ann%",) * 4
    assert params[4:8] == ("%50!%!_off%",) * 4
    assert params[-1] == phone_contacts.SMS_CONTACT_SEARCH_LIMIT
    assert "ann" not in query and "50" not in query


@pytest.mark.asyncio
async def test_number_search_confirms_digits_in_python(captured):
    calls, state = captured
    state["rows"] = [
        _staff(1, "Ann", "Lee", "+61 400 111 222"),
        _staff(2, "Bob", "Day", "+61 412 000 333"),
    ]
    result = await phone_contacts.search_sms_contacts("0400 111")
    assert [contact["staff_id"] for contact in result] == [1]
    query, params = calls[0]
    assert "s.mobile_phone LIKE ?" in query and query.count("?") == len(params)
    assert params[0] == "%4%0%0%1%1%1%"


@pytest.mark.asyncio
async def test_blank_or_short_search_queries_nothing(captured):
    calls, _ = captured
    assert await phone_contacts.search_sms_contacts("   ") == []
    assert calls == []


@pytest.mark.asyncio
async def test_lookup_by_phones_uses_one_query(captured):
    calls, state = captured
    state["rows"] = [_staff(1, "Ann", "Lee", "0400 111 222"), _staff(2, "", "", "0400 999 888")]
    found = await phone_contacts.find_sms_contacts_by_phones(["+61400111222", "+61400999888", "+61400555666", "12", ""])
    assert found["+61400111222"]["name"] == "Ann Lee"
    assert found["+61400999888"]["name"] == "@x.test"
    assert "+61400555666" not in found and "12" not in found
    assert len(calls) == 1
    query, params = calls[0]
    assert query.count("?") == len(params) == 4
    assert query.count("s.mobile_phone LIKE ?") == 3


@pytest.mark.asyncio
async def test_lookup_without_numbers_skips_the_database(captured):
    calls, _ = captured
    assert await phone_contacts.find_sms_contacts_by_phones([None, "", "123"]) == {}
    assert calls == []
