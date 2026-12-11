"""Tests for reviewing Unifi Talk contacts that are not linked to staff."""
from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.services import unifi_talk_api

from app.repositories import companies as companies_repo
from app.repositories import company_phone_numbers as company_phone_numbers_repo
from app.repositories import staff as staff_repo
from app.repositories import staff_phone_numbers as staff_phone_numbers_repo
from app.repositories import unifi_talk_contact_links as links_repo
from app.services import audit as audit_service
from app.services import unifi_talk_contact_review as review
from app.services import unifi_talk_contact_sync as sync
from tests.test_unifi_talk_contact_sync import SETTINGS, FakeConsole

TALK = [
    {
        "id": 11, "uuid": "u-linked", "first_name": "Linked", "last_name": "Person",
        "email": "", "organization": "Acme", "title": "",
        "phone_numbers": [{"did": "+61400000001", "label": "mobile"}],
    },
    {
        "id": 12, "uuid": "u-bob", "first_name": "Bob", "last_name": "Down",
        "email": "bob@acme.example", "organization": "acme", "title": "Owner",
        "phone_numbers": [
            {"did": "+61400000002", "label": "mobile"},
            {"did": "+61755000000", "label": "work"},
        ],
    },
    {
        "id": 13, "uuid": "u-stranger", "first_name": "Sam", "last_name": "Stranger",
        "email": "", "organization": "Unknown Pty", "title": "",
        "phone_numbers": [{"did": "+61400000009", "label": "mobile"}],
    },
]

STAFF = [
    {
        "id": 5, "company_id": 1, "first_name": "Bob", "last_name": "Down",
        "email": "", "mobile_phone": "0400 000 002", "landline_phone": None,
        "job_title": "", "company_name": "Acme", "talk_uuid": None,
    },
    {
        "id": 6, "company_id": 1, "first_name": "Linked", "last_name": "Person",
        "email": "linked@acme.example", "mobile_phone": "0400 000 001", "landline_phone": None,
        "job_title": "", "company_name": "Acme", "talk_uuid": "u-linked",
    },
]


@pytest.fixture
def env(monkeypatch):
    state = {
        "links": {"u-linked": {"staff_id": 6, "talk_id": 11, "talk_uuid": "u-linked"}},
        "filled": [], "created": [], "landlines": [], "synced": 0, "paused": 0,
        "companies": [{"id": 1, "name": "Acme"}, {"id": 2, "name": "Other"}],
        "company_phones": [], "added_phones": [], "ex_staff": [],
        "staff_numbers": {}, "added_staff_numbers": [],
    }
    console = FakeConsole([dict(c) for c in TALK])

    async def list_links():
        return list(state["links"].values())

    async def get_link_by_uuid(uuid):
        return state["links"].get(uuid)

    async def save_link(*, staff_id, talk_id, talk_uuid, content_hash, keep_as_ex_staff=None):
        state["links"][talk_uuid] = {
            "staff_id": staff_id, "talk_id": talk_id, "talk_uuid": talk_uuid,
            "keep_as_ex_staff": keep_as_ex_staff,
        }

    async def list_link_candidates():
        return [dict(p) for p in STAFF + state["ex_staff"]]

    async def list_companies():
        return [dict(c) for c in state["companies"]]

    async def get_company_by_id(company_id):
        return next((dict(c) for c in state["companies"] if c["id"] == company_id), None)

    async def list_all_phones():
        return [dict(row) for row in state["company_phones"]]

    async def list_phones_for_company(company_id):
        return [dict(row) for row in state["company_phones"] if row["company_id"] == company_id]

    async def create_phone(company_id, *, label, phone):
        row = {"id": 50 + len(state["added_phones"]), "company_id": company_id, "label": label, "phone": phone}
        state["added_phones"].append(row)
        return row

    async def get_staff_by_id(staff_id):
        person = next((dict(p) for p in STAFF + state["ex_staff"] if p["id"] == staff_id), None)
        if person:
            person.setdefault("enabled", 1)
        return person

    async def fill_blank_contact_fields(staff_id, values):
        state["filled"].append((staff_id, values))
        return [k for k, v in values.items() if v]

    async def list_staff_by_email(email):
        return [{"company_id": 2, "email": "taken@acme.example"}] if email == "taken@acme.example" else []

    async def create_staff(**kwargs):
        state["created"].append(kwargs)
        return {"id": 100 + len(state["created"]), **kwargs}

    async def update_landline_phone(staff_id, number):
        state["landlines"].append((staff_id, number))

    async def list_staff_numbers(staff_id):
        return [dict(r) for r in state["staff_numbers"].get(staff_id, [])]

    async def list_grouped_staff_numbers():
        return {k: [dict(r) for r in v] for k, v in state["staff_numbers"].items()}

    async def create_staff_number(staff_id, *, label, phone):
        row = {"id": 70 + len(state["added_staff_numbers"]), "staff_id": staff_id, "label": label, "phone": phone}
        state["added_staff_numbers"].append(row)
        state["staff_numbers"].setdefault(staff_id, []).append(row)
        return row

    @asynccontextmanager
    async def paused(**_kwargs):
        state["paused"] += 1
        yield

    def request_sync(**_kwargs):
        state["synced"] += 1

    for target, name, fn in [
        (links_repo, "list_links", list_links),
        (links_repo, "get_link_by_uuid", get_link_by_uuid),
        (links_repo, "save_link", save_link),
        (links_repo, "list_link_candidates", list_link_candidates),
        (companies_repo, "list_companies", list_companies),
        (companies_repo, "get_company_by_id", get_company_by_id),
        (company_phone_numbers_repo, "list_all", list_all_phones),
        (company_phone_numbers_repo, "list_for_company", list_phones_for_company),
        (company_phone_numbers_repo, "create", create_phone),
        (staff_repo, "get_staff_by_id", get_staff_by_id),
        (staff_repo, "fill_blank_contact_fields", fill_blank_contact_fields),
        (staff_repo, "list_staff_by_email", list_staff_by_email),
        (staff_repo, "create_staff", create_staff),
        (staff_repo, "update_landline_phone", update_landline_phone),
        (staff_phone_numbers_repo, "list_for_staff", list_staff_numbers),
        (staff_phone_numbers_repo, "list_grouped_by_staff", list_grouped_staff_numbers),
        (staff_phone_numbers_repo, "create", create_staff_number),
        (sync, "paused", paused),
        (sync, "request_sync", request_sync),
    ]:
        monkeypatch.setattr(target, name, fn)
    state["audit"] = AsyncMock()
    monkeypatch.setattr(audit_service, "log_action", state["audit"])
    state["console"] = console
    return state


def _deleted(console):
    return [body for method, path, body in console.requests if path.endswith("/contact/delete")]


@pytest.mark.asyncio
async def test_load_review_lists_only_unmatched_contacts_with_suggestions(env):
    result = await review.load_review(SETTINGS, transport=env["console"].transport())

    assert [c["uuid"] for c in result["contacts"]] == ["u-bob", "u-stranger"]
    bob, stranger = result["contacts"]
    assert bob["suggested_staff_id"] == 5
    assert bob["suggested_company_id"] == 1  # Organization match ignores case
    assert bob["mobile"] == "+61400000002" and bob["landline"] == "+61755000000"
    assert stranger["suggested_staff_id"] is None and stranger["suggested_company_id"] is None
    assert result["counts"] == {
        "talk": 3, "linked": 1, "company_lines": 0, "unmatched": 2, "suggested": 1,
    }
    assert {p["id"]: p["linked"] for p in result["staff"]} == {5: False, 6: True}


@pytest.mark.asyncio
async def test_company_matches_primary_phone_before_organization(env):
    env["companies"][1]["phone"] = "(07) 5500 0000"  # Bob's work number, Organization says Acme

    result = await review.load_review(SETTINGS, transport=env["console"].transport())

    bob = next(c for c in result["contacts"] if c["uuid"] == "u-bob")
    assert bob["suggested_company_id"] == 2
    assert bob["suggested_company_reason"] == "phone"


@pytest.mark.asyncio
async def test_company_matches_additional_phone_numbers(env):
    env["company_phones"].append({"id": 9, "company_id": 2, "label": "Reception", "phone": "07 5500 0000"})

    result = await review.load_review(SETTINGS, transport=env["console"].transport())

    bob = next(c for c in result["contacts"] if c["uuid"] == "u-bob")
    assert bob["suggested_company_id"] == 2
    assert bob["suggested_company_name"] == "Other"
    assert bob["suggested_company_reason"] == "phone"
    stranger = next(c for c in result["contacts"] if c["uuid"] == "u-stranger")
    assert stranger["suggested_company_id"] is None


@pytest.mark.asyncio
async def test_contacts_whose_numbers_are_all_company_numbers_are_not_listed(env):
    # Sam's only number is Other's reception line, so the contact is that company's line.
    env["company_phones"].append({"id": 9, "company_id": 2, "label": "Reception", "phone": "0400 000 009"})
    # Bob's work number is Acme's main line, but his mobile is his own.
    env["companies"][0]["phone"] = "07 5500 0000"

    result = await review.load_review(SETTINGS, transport=env["console"].transport())

    assert [c["uuid"] for c in result["contacts"]] == ["u-bob"]
    assert result["counts"]["company_lines"] == 1
    assert result["counts"]["unmatched"] == 1


@pytest.mark.asyncio
async def test_add_suggested_skips_company_phone_contacts(env):
    env["company_phones"].append({"id": 9, "company_id": 2, "label": "Reception", "phone": "+61400000009"})

    result = await review.add_suggested(
        SETTINGS, talk_uuids=["u-stranger"], user_id=1, transport=env["console"].transport(),
    )

    assert result == {"added": [], "skipped": ["Sam Stranger"]}
    assert env["created"] == []


@pytest.mark.asyncio
async def test_add_suggested_uses_phone_matched_company(env):
    # Bob's work number is Other's main line; his mobile keeps him listed as a person.
    env["companies"][1]["phone"] = "+61755000000"

    result = await review.add_suggested(
        SETTINGS, talk_uuids=["u-bob"], user_id=1, transport=env["console"].transport(),
    )

    assert result == {"added": ["Bob Down"], "skipped": []}
    assert env["created"][0]["company_id"] == 2


@pytest.mark.asyncio
async def test_add_company_phone_saves_contact_number_with_label(env):
    result = await review.add_company_phone(
        SETTINGS, talk_uuid="u-bob", company_id=1, number="+61755000000", label=" Reception ",
        user_id=1, transport=env["console"].transport(),
    )

    assert env["added_phones"] == [
        {"id": 50, "company_id": 1, "label": "Reception", "phone": "+61755000000"}
    ]
    assert result["company"]["name"] == "Acme"
    env["audit"].assert_awaited_once()
    assert env["audit"].await_args.kwargs["action"] == "company.phone_number_added_from_unifi_talk"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"label": "  "}, "Enter a label"),
        ({"label": "x" * 101}, "100 characters"),
        ({"company_id": 99}, "Choose the company"),
        ({"number": "+61499999999"}, "one of the contact's"),
        ({"talk_uuid": "u-gone"}, "no longer exists"),
    ],
)
async def test_add_company_phone_refuses_bad_input(env, kwargs, message):
    args = {"talk_uuid": "u-bob", "company_id": 1, "number": "+61755000000", "label": "Reception"}
    args.update(kwargs)
    with pytest.raises(review.ContactReviewError, match=message):
        await review.add_company_phone(SETTINGS, user_id=1, transport=env["console"].transport(), **args)
    assert env["added_phones"] == []


@pytest.mark.asyncio
async def test_add_company_phone_refuses_number_the_company_already_has(env):
    env["companies"][0]["phone"] = "07 5500 0000"
    with pytest.raises(review.ContactReviewError, match="already has"):
        await review.add_company_phone(
            SETTINGS, talk_uuid="u-bob", company_id=1, number="+61755000000", label="Main",
            user_id=1, transport=env["console"].transport(),
        )
    env["company_phones"].append({"id": 9, "company_id": 2, "label": "Main", "phone": "+61755000000"})
    with pytest.raises(review.ContactReviewError, match="already has"):
        await review.add_company_phone(
            SETTINGS, talk_uuid="u-bob", company_id=2, number="+61755000000", label="Main",
            user_id=1, transport=env["console"].transport(),
        )
    assert env["added_phones"] == []


@pytest.mark.asyncio
async def test_link_fills_blank_fields_and_links_without_fingerprint(env):
    result = await review.link_contact(
        SETTINGS, talk_uuid="u-bob", staff_id=5, user_id=1, transport=env["console"].transport()
    )

    staff_id, values = env["filled"][0]
    assert staff_id == 5
    assert values == {
        "mobile_phone": "+61400000002", "landline_phone": "+61755000000",
        "email": "bob@acme.example", "job_title": "Owner",
    }
    assert env["links"]["u-bob"]["staff_id"] == 5
    assert result["staff"]["id"] == 5
    assert env["paused"] == 1 and env["synced"] == 1
    assert env["audit"].call_args.kwargs["action"] == "staff.unifi_talk_contact_linked"
    assert _deleted(env["console"]) == []


@pytest.mark.asyncio
async def test_link_adds_talk_numbers_instead_of_replacing_the_mobile(env):
    result = await review.link_contact(
        SETTINGS, talk_uuid="u-bob", staff_id=5, user_id=1, transport=env["console"].transport()
    )

    # Bob's mobile matches Talk's, so it is kept as the primary "Mobile" entry
    # and only Talk's work number is new.
    assert [(r["label"], r["phone"]) for r in env["added_staff_numbers"]] == [
        ("Mobile", "0400 000 002"),
        ("Work", "+61755000000"),
    ]
    assert "phone_numbers" in result["filled"]


@pytest.mark.asyncio
async def test_link_keeps_a_different_mobile_and_adds_talks(env, monkeypatch):
    env["staff_numbers"][5] = [{"id": 1, "staff_id": 5, "label": "Mobile", "phone": "0400 999 999"}]
    person = dict(STAFF[0], mobile_phone="0400 999 999", enabled=1)
    monkeypatch.setattr(staff_repo, "get_staff_by_id", AsyncMock(return_value=person))

    await review.link_contact(
        SETTINGS, talk_uuid="u-bob", staff_id=5, user_id=1, transport=env["console"].transport()
    )

    assert [(r["label"], r["phone"]) for r in env["added_staff_numbers"]] == [
        ("Mobile", "+61400000002"),
        ("Work", "+61755000000"),
    ]
    # Only a blank primary is filled; fill_blank_contact_fields keeps an existing one.
    assert env["filled"][-1] == (5, {"mobile_phone": "+61400000002"})


@pytest.mark.asyncio
async def test_link_refuses_already_linked_or_missing_contact(env):
    transport = env["console"].transport()
    with pytest.raises(review.ContactReviewError, match="already linked"):
        await review.link_contact(SETTINGS, talk_uuid="u-linked", staff_id=5, user_id=1, transport=transport)
    with pytest.raises(review.ContactReviewError, match="no longer exists"):
        await review.link_contact(SETTINGS, talk_uuid="u-gone", staff_id=5, user_id=1, transport=transport)
    with pytest.raises(review.ContactReviewError, match="Choose the staff member"):
        await review.link_contact(SETTINGS, talk_uuid="u-bob", staff_id=999, user_id=1, transport=transport)
    assert env["filled"] == []


EX_STAFF = {
    "id": 8, "company_id": 2, "first_name": "Sam", "last_name": "Stranger",
    "email": "", "mobile_phone": "0400 000 009", "landline_phone": None,
    "job_title": "", "company_name": "Other", "talk_uuid": None, "enabled": 0,
}


@pytest.mark.asyncio
async def test_ex_staff_are_only_suggested_when_included(env):
    env["ex_staff"].append(dict(EX_STAFF))
    transport = env["console"].transport()

    without = await review.load_review(SETTINGS, transport=transport)
    stranger = next(c for c in without["contacts"] if c["uuid"] == "u-stranger")
    assert stranger["suggested_staff_id"] is None
    assert without["include_ex_staff"] is False
    # Ex-staff are still offered to the link editor, flagged as ex-staff.
    assert {p["id"]: p["ex_staff"] for p in without["staff"]} == {5: False, 6: False, 8: True}

    included = await review.load_review(SETTINGS, include_ex_staff=True, transport=transport)
    stranger = next(c for c in included["contacts"] if c["uuid"] == "u-stranger")
    assert stranger["suggested_staff_id"] == 8
    assert stranger["suggested_staff_ex"] is True
    assert included["counts"]["suggested"] == 2


@pytest.mark.asyncio
async def test_enabled_staff_are_suggested_before_ex_staff(env):
    env["ex_staff"].append({**EX_STAFF, "id": 9, "mobile_phone": "0400 000 002"})  # Bob's mobile too

    result = await review.load_review(SETTINGS, include_ex_staff=True, transport=env["console"].transport())

    bob = next(c for c in result["contacts"] if c["uuid"] == "u-bob")
    assert bob["suggested_staff_id"] == 5 and bob["suggested_staff_ex"] is False


@pytest.mark.asyncio
async def test_link_to_ex_staff_needs_permission_and_keeps_contact(env):
    env["ex_staff"].append(dict(EX_STAFF))
    transport = env["console"].transport()

    with pytest.raises(review.ContactReviewError, match="Include ex-staff"):
        await review.link_contact(SETTINGS, talk_uuid="u-stranger", staff_id=8, user_id=1, transport=transport)
    assert "u-stranger" not in env["links"] and env["filled"] == []

    result = await review.link_contact(
        SETTINGS, talk_uuid="u-stranger", staff_id=8, user_id=1, allow_ex_staff=True,
        transport=transport,
    )

    assert result["ex_staff"] is True
    assert env["links"]["u-stranger"]["staff_id"] == 8
    assert env["links"]["u-stranger"]["keep_as_ex_staff"] is True
    assert env["audit"].call_args.kwargs["metadata"]["ex_staff"] is True
    assert _deleted(env["console"]) == []


@pytest.mark.asyncio
async def test_link_to_enabled_staff_is_not_kept_as_ex_staff(env):
    await review.link_contact(
        SETTINGS, talk_uuid="u-bob", staff_id=5, user_id=1, allow_ex_staff=True,
        transport=env["console"].transport(),
    )
    assert env["links"]["u-bob"]["keep_as_ex_staff"] is False


def _view(uuid, mobile, email=""):
    return review.contact_view({
        "uuid": uuid, "id": 1, "first_name": uuid, "last_name": "", "email": email,
        "phone_numbers": [{"did": mobile, "label": "mobile"}],
    })


def test_ex_staff_plan_prefers_active_staff_sharing_the_number():
    staff = [
        {**EX_STAFF, "id": 8, "mobile_phone": "0400 000 009"},
        {**EX_STAFF, "id": 9, "mobile_phone": "0400 000 002", "company_name": "Old Co"},
        {**STAFF[0], "company_name": "New Co"},  # Bob, active, also 0400 000 002
        {**EX_STAFF, "id": 10, "mobile_phone": "0400 000 001"},
        {**STAFF[1]},  # active and already linked, also 0400 000 001
        {**EX_STAFF, "id": 11, "mobile_phone": "0400 000 077", "talk_uuid": "elsewhere"},
    ]
    views = [
        _view("ex-only", "+61400000009"),
        _view("shared", "+61400000002"),
        _view("active-linked", "+61400000001"),
        _view("ex-linked", "+61400000077"),
        _view("nobody", "+61400000099"),
        _view("ex-again", "+61400000009"),  # Sam is already taken by "ex-only"
    ]

    plan = review.plan_ex_staff_links(views, staff)

    assert [(i["talk_uuid"], i["staff_id"], i["ex_staff"]) for i in plan] == [
        ("ex-only", 8, True),
        ("shared", 5, False),
    ]
    assert plan[1]["staff_label"] == "Bob Down (New Co)"


@pytest.mark.asyncio
async def test_link_ex_staff_contacts_links_the_plan_in_one_go(env):
    env["ex_staff"].append(dict(EX_STAFF))  # Sam, matches u-stranger
    env["ex_staff"].append({**EX_STAFF, "id": 9, "first_name": "Old", "mobile_phone": "0400 000 002"})

    result = await review.link_ex_staff_contacts(
        SETTINGS, user_id=1, transport=env["console"].transport()
    )

    assert result == {"ex_staff": 1, "active": 1}
    assert env["links"]["u-stranger"]["staff_id"] == 8
    assert env["links"]["u-stranger"]["keep_as_ex_staff"] is True
    assert env["links"]["u-bob"]["staff_id"] == 5  # shared with active Bob
    assert env["links"]["u-bob"]["keep_as_ex_staff"] is False
    assert env["paused"] == 1 and env["synced"] == 1
    metadata = [call.kwargs["metadata"] for call in env["audit"].call_args_list]
    assert all(m["backfill"] for m in metadata) and len(metadata) == 2
    assert _deleted(env["console"]) == []


@pytest.mark.asyncio
async def test_load_review_lists_the_ex_staff_plan(env):
    env["ex_staff"].append(dict(EX_STAFF))

    result = await review.load_review(SETTINGS, transport=env["console"].transport())

    assert [(i["talk_uuid"], i["ex_staff"]) for i in result["ex_staff_plan"]] == [("u-stranger", True)]


@pytest.mark.asyncio
async def test_link_ex_staff_contacts_with_nothing_to_do(env):
    result = await review.link_ex_staff_contacts(
        SETTINGS, user_id=1, transport=env["console"].transport()
    )
    assert result == {"ex_staff": 0, "active": 0}
    assert env["paused"] == 0 and env["synced"] == 0

@pytest.mark.asyncio
async def test_link_reports_a_running_sync(env, monkeypatch):
    @asynccontextmanager
    async def busy(**_kwargs):
        raise sync.ContactSyncBusy("A contact sync is running; try again in a moment.")
        yield  # pragma: no cover

    monkeypatch.setattr(sync, "paused", busy)
    with pytest.raises(review.ContactReviewError, match="sync is running"):
        await review.link_contact(
            SETTINGS, talk_uuid="u-bob", staff_id=5, user_id=1, transport=env["console"].transport()
        )
    assert "u-bob" not in env["links"]


@pytest.mark.asyncio
async def test_add_creates_approved_staff_from_talk_and_links(env):
    created = await review.add_contact(
        SETTINGS, talk_uuid="u-stranger", company_id=2,
        fields={"last_name": "Stranger-Smith", "email": "Sam@Unknown.example"},
        user_id=1, transport=env["console"].transport(),
    )

    kwargs = env["created"][0]
    assert kwargs["company_id"] == 2
    assert kwargs["first_name"] == "Sam" and kwargs["last_name"] == "Stranger-Smith"
    assert kwargs["email"] == "sam@unknown.example"
    assert kwargs["mobile_phone"] == "+61400000009"
    assert kwargs["approval_status"] == "approved" and kwargs["enabled"] is True
    assert kwargs["source"] == "unifi_talk"
    assert env["links"]["u-stranger"]["staff_id"] == created["id"]
    assert env["audit"].call_args.kwargs["action"] == "staff.created_from_unifi_talk"
    assert env["synced"] == 1


@pytest.mark.asyncio
async def test_add_refuses_duplicate_email_in_company_and_unknown_company(env):
    transport = env["console"].transport()
    with pytest.raises(review.ContactReviewError, match="already a staff member"):
        await review.add_contact(
            SETTINGS, talk_uuid="u-stranger", company_id=2,
            fields={"email": "taken@acme.example"}, user_id=1, transport=transport,
        )
    with pytest.raises(review.ContactReviewError, match="company"):
        await review.add_contact(
            SETTINGS, talk_uuid="u-stranger", company_id=99, fields={}, user_id=1, transport=transport,
        )
    assert env["created"] == []


@pytest.mark.asyncio
async def test_add_suggested_only_adds_contacts_whose_organization_matches(env):
    result = await review.add_suggested(
        SETTINGS, talk_uuids=["u-bob", "u-stranger", "u-linked"], user_id=1,
        transport=env["console"].transport(),
    )

    assert result == {"added": ["Bob Down"], "skipped": ["Sam Stranger", "Linked Person"]}
    assert env["created"][0]["company_id"] == 1
    assert env["landlines"] == [(101, "+61755000000")]


@pytest.mark.asyncio
async def test_remove_deletes_only_unlinked_contacts_that_still_exist(env):
    removed = await review.remove_contacts(
        SETTINGS, talk_uuids=["u-stranger", "u-linked", "u-gone"], user_id=1,
        transport=env["console"].transport(),
    )

    assert removed == 1
    assert _deleted(env["console"]) == [{"ids": ["u-stranger"]}]
    assert env["audit"].call_args.kwargs["metadata"]["talk_uuids"] == ["u-stranger"]


@pytest.mark.asyncio
async def test_remove_refuses_linked_contacts_only(env):
    with pytest.raises(review.ContactReviewError, match="Linked contacts"):
        await review.remove_contacts(
            SETTINGS, talk_uuids=["u-linked"], user_id=1, transport=env["console"].transport()
        )
    assert _deleted(env["console"]) == []


# ---- Page -----------------------------------------------------------------


@pytest.fixture
def page(monkeypatch):
    import app.main as main_module
    from app.core.database import db
    from app.main import scheduler_service
    from app.services import modules as modules_service

    for target, name in [(db, "connect"), (db, "disconnect"), (db, "run_migrations"),
                         (scheduler_service, "start"), (scheduler_service, "stop")]:
        monkeypatch.setattr(target, name, AsyncMock(return_value=None))
    monkeypatch.setattr(main_module.settings, "enable_csrf", False)

    state = {"enabled": True, "super_admin": False}

    async def fake_helpdesk(request):
        return {"id": 1, "email": "tech@example.com", "is_super_admin": state["super_admin"]}, None

    async def fake_get_module(slug, *, redact=True):
        return {"slug": slug, "enabled": state["enabled"], "settings": SETTINGS}

    async def base_context(request, user, *, extra=None):
        context = await main_module._build_public_context(request, extra=extra)
        context.update(
            current_user=user, user=user, is_super_admin=bool(user.get("is_super_admin")),
            is_helpdesk_technician=True,
            has_admin_access=True, menu_access={}, current_path=request.url.path,
            module_enabled={"unifi-talk": state["enabled"]},
        )
        return context

    monkeypatch.setattr(main_module, "_build_base_context", base_context)
    monkeypatch.setattr(main_module, "_require_helpdesk_page", fake_helpdesk)
    monkeypatch.setattr(modules_service, "get_module", fake_get_module)
    return state


def test_page_lists_unmatched_contacts_with_actions(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    async def fake_load(settings, *, include_ex_staff=False, transport=None):
        return {
            "contacts": [{
                "uuid": "u-bob", "id": 12, "first_name": "Bob", "last_name": "Down",
                "name": "Bob Down", "email": "bob@acme.example", "organization": "Acme",
                "title": "Owner", "numbers": [{"did": "+61400000002", "label": "mobile"}],
                "mobile": "+61400000002", "landline": "", "updated_at": None,
                "suggested_staff_id": 5, "suggested_staff_label": "Bob Down (Acme)",
                "suggested_company_id": 1, "suggested_company_name": "Acme",
            }],
            "counts": {"talk": 2, "linked": 1, "unmatched": 1, "suggested": 1},
            "staff": [{"id": 5, "company_id": 1, "label": "Bob Down (Acme)", "email": "",
                       "mobile": "", "landline": "", "job_title": "", "linked": False}],
            "companies": [{"id": 1, "name": "Acme"}],
        }

    monkeypatch.setattr(review, "load_review", fake_load)
    with TestClient(app) as client:
        response = client.get("/talk-contacts")

    assert response.status_code == 200
    text = response.text
    assert "Unmatched contacts" in text
    assert "Staff: Bob Down (Acme)" in text
    assert 'action="/talk-contacts/link"' in text
    assert 'action="/talk-contacts/add"' in text
    assert 'formaction="/talk-contacts/remove"' in text
    assert 'action="/talk-contacts/add-company-phone"' not in text  # super admins only
    assert 'id="tcr-data"' in text
    assert 'href="/talk-contacts" aria-current="page"' in text
    # Sorting, column filters and the search box come from the shared table script.
    assert "/static/js/tables.js" in text
    assert 'data-table-id="talk-contacts"' in text
    assert 'data-table-filter="talk-contacts"' in text


def test_page_shows_talk_error(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import unifi_talk_api

    async def failing(settings, *, include_ex_staff=False, transport=None):
        raise unifi_talk_api.UnifiTalkAPIError("The Unifi console rejected the sign-in")

    monkeypatch.setattr(review, "load_review", failing)
    with TestClient(app) as client:
        response = client.get("/talk-contacts")

    assert response.status_code == 200
    assert "Unifi Talk could not be read" in response.text
    assert "rejected the sign-in" in response.text


def test_page_not_found_when_module_disabled(page):
    from fastapi.testclient import TestClient

    from app.main import app

    page["enabled"] = False
    with TestClient(app) as client:
        assert client.get("/talk-contacts").status_code == 404


def test_link_post_flashes_result(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    calls = []

    async def fake_link(settings, *, talk_uuid, staff_id, user_id, allow_ex_staff=False):
        calls.append((talk_uuid, staff_id, user_id, allow_ex_staff))
        return {"staff": {"first_name": "Bob", "last_name": "Down", "company_name": "Acme"},
                "filled": ["email"]}

    monkeypatch.setattr(review, "link_contact", fake_link)
    with TestClient(app, follow_redirects=False) as client:
        ok = client.post("/talk-contacts/link", data={"talk_uuid": "u-bob", "staff_id": "5"})
        missing = client.post("/talk-contacts/link", data={"talk_uuid": "u-bob"})

    assert ok.status_code == 303 and ok.headers["location"].startswith("/talk-contacts")
    assert calls == [("u-bob", 5, 1, False)]
    assert missing.status_code == 303


def test_page_includes_ex_staff_when_asked(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    seen = []

    async def fake_load(settings, *, include_ex_staff=False, transport=None):
        seen.append(include_ex_staff)
        return {
            "include_ex_staff": include_ex_staff,
            "contacts": [{
                "uuid": "u-sam", "id": 13, "first_name": "Sam", "last_name": "Stranger",
                "name": "Sam Stranger", "email": "", "organization": "", "title": "",
                "numbers": [{"did": "+61400000009", "label": "mobile"}],
                "mobile": "+61400000009", "landline": "", "updated_at": None,
                "suggested_staff_id": 8 if include_ex_staff else None,
                "suggested_staff_label": "Sam Stranger (Other)" if include_ex_staff else "",
                "suggested_staff_ex": include_ex_staff,
                "suggested_company_id": None, "suggested_company_name": "",
            }],
            "counts": {"talk": 1, "linked": 0, "unmatched": 1, "suggested": int(include_ex_staff)},
            "staff": [
                {"id": 5, "company_id": 1, "label": "Bob Down (Acme)", "email": "", "mobile": "",
                 "landline": "", "job_title": "", "linked": False, "ex_staff": False},
                {"id": 8, "company_id": 2, "label": "Sam Stranger (Other)", "email": "", "mobile": "",
                 "landline": "", "job_title": "", "linked": False, "ex_staff": True},
            ],
            "companies": [{"id": 1, "name": "Acme"}],
        }

    monkeypatch.setattr(review, "load_review", fake_load)
    with TestClient(app) as client:
        plain = client.get("/talk-contacts").text
        included = client.get("/talk-contacts?include_ex_staff=1").text

    assert seen == [False, True]
    assert 'name="include_ex_staff" value="1" data-tcr-ex-staff-page' in plain  # unticked
    assert 'name="allow_ex_staff"' in plain
    assert '<option value="8" data-tcr-ex-staff>Sam Stranger (Other) — ex-staff</option>' in plain
    assert 'type="hidden" name="include_ex_staff"' not in plain
    assert "Ex-staff: Sam Stranger (Other)" not in plain

    assert "Ex-staff: Sam Stranger (Other)" in included
    assert 'value="1" checked data-tcr-ex-staff-page' in included
    assert 'value="1" checked data-tcr-allow-ex-staff' in included
    assert '<input type="hidden" name="include_ex_staff" value="1">' in included


def test_link_post_passes_ex_staff_choice_and_keeps_page_option(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    calls = []

    async def fake_link(settings, *, talk_uuid, staff_id, user_id, allow_ex_staff=False):
        calls.append(allow_ex_staff)
        return {"staff": {"first_name": "Sam", "last_name": "Stranger", "company_name": "Other"},
                "filled": [], "ex_staff": True}

    monkeypatch.setattr(review, "link_contact", fake_link)
    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/talk-contacts/link", data={
            "talk_uuid": "u-sam", "staff_id": "8", "allow_ex_staff": "1", "include_ex_staff": "1",
        })

    assert calls == [True]
    assert response.status_code == 303
    assert response.headers["location"].startswith("/talk-contacts?include_ex_staff=1")

def test_page_offers_to_link_contacts_matching_ex_staff(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    async def fake_load(settings, *, include_ex_staff=False, transport=None):
        return {
            "include_ex_staff": include_ex_staff,
            "contacts": [{
                "uuid": "u-sam", "id": 13, "first_name": "Sam", "last_name": "Stranger",
                "name": "Sam Stranger", "email": "", "organization": "", "title": "",
                "numbers": [{"did": "+61400000009", "label": "mobile"}],
                "mobile": "+61400000009", "landline": "", "updated_at": None,
                "suggested_staff_id": None, "suggested_staff_label": "",
                "suggested_company_id": None, "suggested_company_name": "",
            }],
            "ex_staff_plan": [
                {"talk_uuid": "u-sam", "name": "Sam Stranger", "staff_id": 8,
                 "staff_label": "Sam Stranger (Other)", "ex_staff": True},
                {"talk_uuid": "u-bob", "name": "Bob Down", "staff_id": 5,
                 "staff_label": "Bob Down (New Co)", "ex_staff": False},
            ],
            "counts": {"talk": 2, "linked": 0, "unmatched": 2, "suggested": 0},
            "staff": [],
            "companies": [],
        }

    monkeypatch.setattr(review, "load_review", fake_load)
    with TestClient(app) as client:
        text = client.get("/talk-contacts").text

    assert "2 contacts match people who have left" in text
    assert 'id="tcr-ex-plan-modal"' in text
    assert 'action="/talk-contacts/link-ex-staff"' in text
    assert "Bob Down (New Co)" in text and "Active staff" in text
    assert "Link 2 contacts" in text


def test_link_ex_staff_post_reports_what_was_linked(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    async def fake_backfill(settings, *, user_id):
        return {"ex_staff": 3, "active": 1}

    monkeypatch.setattr(review, "link_ex_staff_contacts", fake_backfill)
    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/talk-contacts/link-ex-staff", data={"include_ex_staff": "1"})

    assert response.status_code == 303
    assert response.headers["location"].startswith("/talk-contacts?include_ex_staff=1")

def test_page_offers_add_number_to_company_to_super_admins(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    async def fake_load(settings, *, include_ex_staff=False, transport=None):
        return {
            "contacts": [{
                "uuid": "u-rec", "id": 14, "first_name": "Acme", "last_name": "Reception",
                "name": "Acme Reception", "email": "", "organization": "", "title": "",
                "numbers": [{"did": "+61755000000", "label": "work"}],
                "mobile": "", "landline": "+61755000000", "updated_at": None,
                "suggested_staff_id": None, "suggested_staff_label": "",
                "suggested_company_id": 1, "suggested_company_name": "Acme",
                "suggested_company_reason": "phone",
            }],
            "counts": {"talk": 1, "linked": 0, "unmatched": 1, "suggested": 0},
            "staff": [],
            "companies": [{"id": 1, "name": "Acme"}],
        }

    page["super_admin"] = True
    monkeypatch.setattr(review, "load_review", fake_load)
    with TestClient(app) as client:
        response = client.get("/talk-contacts")

    assert response.status_code == 200
    text = response.text
    assert 'action="/talk-contacts/add-company-phone"' in text
    assert 'data-tcr-open="company-phone"' in text
    assert 'name="label"' in text
    assert "Shares a phone number with this company" in text


def test_add_company_phone_post_requires_super_admin(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    calls = []

    async def fake_add(settings, *, talk_uuid, company_id, number, label, user_id):
        calls.append((talk_uuid, company_id, number, label, user_id))
        return {"company": {"name": "Acme"},
                "phone_number": {"phone": number, "label": label}}

    monkeypatch.setattr(review, "add_company_phone", fake_add)
    data = {"talk_uuid": "u-bob", "company_id": "1", "number": "+61755000000", "label": "Reception"}
    with TestClient(app, follow_redirects=False) as client:
        denied = client.post("/talk-contacts/add-company-phone", data=data)
        page["super_admin"] = True
        ok = client.post("/talk-contacts/add-company-phone", data=data)

    assert denied.status_code == 403
    assert ok.status_code == 303 and ok.headers["location"].startswith("/talk-contacts")
    assert calls == [("u-bob", 1, "+61755000000", "Reception", 1)]


def test_remove_post_passes_every_selected_contact(page, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    calls = []

    async def fake_remove(settings, *, talk_uuids, user_id):
        calls.append(talk_uuids)
        return len(talk_uuids)

    monkeypatch.setattr(review, "remove_contacts", fake_remove)
    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/talk-contacts/remove", data={"talk_uuid": ["a", "b"]})

    assert response.status_code == 303
    assert calls == [["a", "b"]]


@pytest.mark.asyncio
async def test_fill_blank_contact_fields_only_updates_empty_fields(monkeypatch):
    from app.core.database import db

    executed = []
    requested = []

    async def fake_get(staff_id):
        return {"id": staff_id, "mobile_phone": "+61400000002", "landline_phone": "",
                "email": None, "job_title": "Boss"}

    async def fake_execute(sql, params):
        executed.append((sql, params))

    monkeypatch.setattr(staff_repo, "get_staff_by_id", fake_get)
    monkeypatch.setattr(db, "execute", fake_execute)
    monkeypatch.setattr(sync, "request_sync", lambda **kw: requested.append(kw))

    filled = await staff_repo.fill_blank_contact_fields(5, {
        "mobile_phone": "+61499999999", "landline_phone": "+61755000000",
        "email": "bob@acme.example", "job_title": "Owner",
    })

    assert filled == ["landline_phone", "email"]
    assert [params for _, params in executed] == [("+61755000000", 5), ("bob@acme.example", 5)]
    assert all("IS NULL OR" in sql for sql, _ in executed)
    assert requested == [{}]


@pytest.fixture(autouse=True)
def _fresh_console_sessions():
    """Each test signs in afresh; reused sessions and back-offs are per worker."""
    unifi_talk_api.reset_session_cache()
    yield
    unifi_talk_api.reset_session_cache()
