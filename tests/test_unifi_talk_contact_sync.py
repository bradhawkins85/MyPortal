"""Tests for syncing MyPortal staff to the Unifi Talk contact directory."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.services import unifi_talk_api

from app.repositories import staff_phone_numbers as staff_phone_numbers_repo
from app.repositories import unifi_talk_contact_links as links_repo
from app.services import unifi_talk_contact_sync as sync

SETTINGS = {
    "console_url": "https://172.16.254.254",
    "console_username": "portal",
    "console_password": "secret",
}


def _staff(staff_id, first="Bob", last="Down", mobile="0400 000 000", **extra):
    return {
        "id": staff_id,
        "first_name": first,
        "last_name": last,
        "email": extra.get("email", f"{first.lower()}@example.com"),
        "mobile_phone": mobile,
        "landline_phone": extra.get("landline"),
        "job_title": extra.get("title", "Owner"),
        "company_name": extra.get("company", "Down Under"),
    }


class FakeConsole:
    """Talk console behaving like the captured web UI requests."""

    def __init__(self, contacts=None, *, echo_created=True):
        self.contacts = list(contacts or [])
        self.echo_created = echo_created
        self.requests: list[tuple[str, str, object]] = []
        self._next_id = 600

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        if path == "/api/auth/login":
            return httpx.Response(
                200,
                headers={"set-cookie": "TOKEN=t; Path=/", "x-updated-csrf-token": "csrf"},
            )
        assert request.headers["x-csrf-token"] == "csrf"
        self.requests.append((request.method, path, body))
        if request.method == "GET" and path == "/proxy/talk/api/contacts":
            return httpx.Response(200, json=self.contacts)
        if request.method == "POST" and path == "/proxy/talk/api/contacts":
            created = []
            for item in body["contacts"]:
                self._next_id += 1
                contact = {
                    "id": self._next_id,
                    "uuid": f"uuid-{self._next_id}",
                    "first_name": item["first_name"],
                    "last_name": item["last_name"],
                    "email": item["email"],
                    "phone_numbers": item["numbers"],
                }
                self.contacts.append(contact)
                created.append(contact)
            return httpx.Response(200, json=created if self.echo_created else {})
        if request.method == "PUT" and path.startswith("/proxy/talk/api/contact/"):
            return httpx.Response(200, json={})
        if request.method == "POST" and path == "/proxy/talk/api/contact/delete":
            self.contacts = [c for c in self.contacts if c["uuid"] not in body["ids"]]
            return httpx.Response(200, json={})
        return httpx.Response(404)


@pytest.fixture
def store(monkeypatch):
    """In-memory stand-in for the staff and link tables."""

    state = {"staff": [], "links": {}, "phone_numbers": {}}

    async def list_grouped_by_staff():
        return {k: [dict(r) for r in v] for k, v in state["phone_numbers"].items()}

    monkeypatch.setattr(staff_phone_numbers_repo, "list_grouped_by_staff", list_grouped_by_staff)

    async def list_syncable_staff():
        return [dict(row) for row in state["staff"]]

    async def list_links():
        return [dict(link) for link in state["links"].values()]

    async def save_link(*, staff_id, talk_id, talk_uuid, content_hash, keep_as_ex_staff=None):
        if keep_as_ex_staff is None:
            keep_as_ex_staff = (state["links"].get(staff_id) or {}).get("keep_as_ex_staff", 0)
        state["links"] = {k: v for k, v in state["links"].items() if v["talk_uuid"] != talk_uuid}
        state["links"][staff_id] = {
            "staff_id": staff_id, "talk_id": talk_id, "talk_uuid": talk_uuid,
            "content_hash": content_hash, "last_error": None,
            "keep_as_ex_staff": keep_as_ex_staff,
        }

    async def set_link_error(staff_id, error):
        if staff_id in state["links"]:
            state["links"][staff_id]["last_error"] = error

    async def delete_links(staff_ids):
        for staff_id in staff_ids:
            state["links"].pop(staff_id, None)

    async def clear_ex_staff_flags_of_enabled_staff():
        state["cleared"] = state.get("cleared", 0) + 1
        enabled = {row["id"] for row in state["staff"] if row.get("enabled", 1)}
        for staff_id, link in state["links"].items():
            if staff_id in enabled:
                link["keep_as_ex_staff"] = 0

    for name, fn in {
        "clear_ex_staff_flags_of_enabled_staff": clear_ex_staff_flags_of_enabled_staff,
        "list_syncable_staff": list_syncable_staff, "list_links": list_links,
        "save_link": save_link, "set_link_error": set_link_error, "delete_links": delete_links,
    }.items():
        monkeypatch.setattr(links_repo, name, fn)
    return state


def test_build_contact_includes_labelled_numbers_after_the_primary():
    staff = _staff(1, mobile="03 9000 0000")
    staff["phone_numbers"] = [
        {"label": "Mobile", "phone": "0400 000 000"},
        {"label": "Desk", "phone": "(03) 9000 0000"},
        {"label": "Home", "phone": "07 5500 0000"},
    ]
    contact = sync.build_contact(staff)
    assert contact["numbers"] == [
        {"did": "+61390000000", "label": "work"},
        {"did": "+61400000000", "label": "mobile"},
        {"did": "+61755000000", "label": "home"},
    ]


@pytest.mark.asyncio
async def test_sync_sends_labelled_numbers_to_talk(store):
    store["staff"].append(_staff(1, mobile="0400 000 000"))
    store["phone_numbers"][1] = [{"id": 3, "staff_id": 1, "label": "Desk", "phone": "03 9000 0000"}]
    console = FakeConsole([])
    summary = await sync.sync_contacts(SETTINGS, dry_run=True, transport=console.transport())
    assert summary["counts"]["create"] == 1


def test_build_contact_uses_e164_numbers_and_skips_staff_without_numbers():
    contact = sync.build_contact(_staff(1, landline="(07) 5500 0000", mobile="0400 000 000"))
    assert contact == {
        "first_name": "Bob", "last_name": "Down", "email": "bob@example.com",
        "organization": "Down Under", "title": "Owner", "contactLists": [],
        "numbers": [
            {"did": "+61400000000", "label": "mobile"},
            {"did": "+61755000000", "label": "work"},
        ],
    }
    assert sync.build_contact(_staff(2, mobile="0400 000 000", landline="+61 400 000 000"))["numbers"] == [
        {"did": "+61400000000", "label": "mobile"}
    ]
    assert sync.build_contact(_staff(3, mobile="", landline=None)) is None


def test_plan_links_existing_talk_contact_instead_of_duplicating():
    talk = [{"id": 1, "uuid": "u1", "first_name": "John", "email": "",
             "phone_numbers": [{"did": "+61400000000", "label": "mobile"}]}]
    actions = sync.plan_sync([_staff(7)], [], talk)
    assert [(a["action"], a["talk"]["uuid"]) for a in actions] == [("link", "u1")]


def test_plan_never_touches_unlinked_talk_contacts():
    talk = [{"id": 9, "uuid": "talk-only", "first_name": "Jane",
             "phone_numbers": [{"did": "+61411111111"}]}]
    actions = sync.plan_sync([], [], talk)
    assert actions == []


def test_plan_skips_unchanged_and_updates_changed():
    staff = _staff(1)
    digest = sync.contact_hash(sync.build_contact(staff))
    talk = [{"id": 5, "uuid": "u5"}]
    same = sync.plan_sync([staff], [{"staff_id": 1, "talk_uuid": "u5", "content_hash": digest}], talk)
    assert same == []
    changed = sync.plan_sync([staff], [{"staff_id": 1, "talk_uuid": "u5", "content_hash": "old"}], talk)
    assert [a["action"] for a in changed] == ["update"]


def test_plan_deletes_linked_contact_of_disabled_staff_and_unlinks_missing():
    links = [
        {"staff_id": 1, "talk_uuid": "u1", "content_hash": "h"},
        {"staff_id": 2, "talk_uuid": "gone", "content_hash": "h"},
    ]
    actions = sync.plan_sync([], links, [{"id": 1, "uuid": "u1"}])
    assert sorted((a["action"], a["staff_id"]) for a in actions) == [("delete", 1), ("unlink", 2)]



def test_build_contact_marks_ex_staff_once():
    ex = {**_staff(1), "enabled": 0}
    assert sync.build_contact(ex)["last_name"] == "Down (Ex Staff)"
    assert sync.build_contact({**ex, "last_name": "Down (ex staff)"})["last_name"] == "Down (ex staff)"
    assert sync.build_contact({**ex, "last_name": ""})["last_name"] == "(Ex Staff)"
    assert sync.build_contact({**_staff(1), "enabled": 1})["last_name"] == "Down"


def test_plan_keeps_ex_staff_linked_as_ex_staff_and_removes_other_disabled_staff():
    kept = {**_staff(1), "enabled": 0}
    dropped = {**_staff(2, first="Jane", mobile="0411 222 333"), "enabled": 0}
    vanished = {**_staff(3, first="Sam", mobile="0422 333 444"), "enabled": 0}
    links = [
        {"staff_id": 1, "talk_uuid": "u1", "content_hash": "h", "keep_as_ex_staff": 1},
        {"staff_id": 2, "talk_uuid": "u2", "content_hash": "h", "keep_as_ex_staff": 0},
        {"staff_id": 3, "talk_uuid": "gone", "content_hash": "h", "keep_as_ex_staff": 1},
    ]
    talk = [{"id": 1, "uuid": "u1"}, {"id": 2, "uuid": "u2"}]

    actions = sync.plan_sync([kept, dropped, vanished], links, talk)

    by_staff = {a["staff_id"]: a for a in actions}
    assert by_staff[1]["action"] == "update"
    assert by_staff[1]["contact"]["last_name"] == "Down (Ex Staff)"
    assert by_staff[2]["action"] == "delete"
    assert by_staff[3]["action"] == "unlink"  # never re-created in Talk
    assert len(actions) == 3


def test_plan_never_creates_or_matches_contacts_for_ex_staff():
    talk = [{"id": 1, "uuid": "u1", "phone_numbers": [{"did": "+61400000000"}]}]
    assert sync.plan_sync([{**_staff(1), "enabled": 0}], [], talk) == []


def test_plan_leaves_kept_ex_staff_without_numbers_in_talk():
    links = [{"staff_id": 1, "talk_uuid": "u1", "content_hash": "h", "keep_as_ex_staff": 1}]
    ex = {**_staff(1, mobile=""), "enabled": 0}
    assert sync.plan_sync([ex], links, [{"id": 1, "uuid": "u1"}]) == []


def test_plan_gives_kept_ex_staff_contact_to_active_staff_sharing_the_number():
    ex = {**_staff(1, last="Down", company="Old Co"), "enabled": 0}
    active = _staff(2, first="Bob", last="Down", company="New Co")  # same mobile
    links = [{"staff_id": 1, "talk_uuid": "u1", "content_hash": "h", "keep_as_ex_staff": 1}]
    talk = [{"id": 1, "uuid": "u1", "phone_numbers": [{"did": "+61400000000"}]}]

    actions = sync.plan_sync([ex, active], links, talk)

    by_staff = {a["staff_id"]: a for a in actions}
    assert by_staff[2]["action"] == "link" and by_staff[2]["talk"]["uuid"] == "u1"
    assert by_staff[2]["contact"]["organization"] == "New Co"
    assert by_staff[2]["contact"]["last_name"] == "Down"  # not tagged (Ex Staff)
    assert by_staff[1]["action"] == "unlink"  # the ex-staff link goes; the contact stays
    assert len(actions) == 2


def test_plan_never_gives_an_enabled_staff_members_contact_to_someone_else():
    # A stale flag on an enabled staff member's link must not free their contact.
    owner = _staff(1)
    other = _staff(2, first="Jane")  # same mobile, no link
    links = [{"staff_id": 1, "talk_uuid": "u1", "content_hash": "h", "keep_as_ex_staff": 1}]
    talk = [{"id": 1, "uuid": "u1", "phone_numbers": [{"did": "+61400000000"}]}]

    actions = sync.plan_sync([owner, other], links, talk)

    assert {a["staff_id"]: a["action"] for a in actions} == {1: "update", 2: "create"}


@pytest.mark.asyncio
async def test_sync_clears_ex_staff_flag_of_re_enabled_staff(store):
    console = FakeConsole([{"id": 1, "uuid": "u1", "first_name": "Bob"}])
    store["staff"] = [{**_staff(1), "enabled": 1}]
    store["links"] = {1: {"staff_id": 1, "talk_id": 1, "talk_uuid": "u1",
                          "content_hash": "stale", "keep_as_ex_staff": 1}}

    await sync.sync_contacts(SETTINGS, dry_run=True, transport=console.transport())
    assert store["links"][1]["keep_as_ex_staff"] == 1  # a preview changes nothing

    await sync.sync_contacts(SETTINGS, transport=console.transport())
    assert store["links"][1]["keep_as_ex_staff"] == 0
    put = next(body for method, path, body in console.requests if method == "PUT")
    assert put["last_name"] == "Down"


@pytest.mark.asyncio
async def test_staff_change_clears_ex_staff_flags_even_with_sync_off(store, monkeypatch):
    import asyncio

    async def skipped(**_kwargs):
        return {"status": "skipped"}

    monkeypatch.setattr(sync, "run_sync", skipped)
    sync.request_sync()
    await asyncio.gather(*list(sync._pending_tasks))
    assert store["cleared"] == 1

@pytest.mark.asyncio
async def test_sync_creates_updates_and_deletes_with_captured_requests(store):
    console = FakeConsole([{"id": 42, "uuid": "old-uuid", "first_name": "Ex"}])
    store["staff"] = [_staff(1), _staff(2, first="Jane", mobile="0411 222 333")]
    store["links"] = {
        2: {"staff_id": 2, "talk_id": 42, "talk_uuid": "old-uuid", "content_hash": "stale"},
        3: {"staff_id": 3, "talk_id": 77, "talk_uuid": "uuid-disabled", "content_hash": "h"},
    }
    console.contacts.append({"id": 77, "uuid": "uuid-disabled", "first_name": "Left"})

    summary = await sync.sync_contacts(SETTINGS, transport=console.transport())

    assert summary["counts"] == {"create": 1, "update": 1, "link": 0, "delete": 1, "unlink": 0}
    assert summary["errors"] == 0
    writes = [(m, p) for m, p, _ in console.requests if m != "GET"]
    assert writes == [
        ("POST", "/proxy/talk/api/contacts"),
        ("PUT", "/proxy/talk/api/contact/42"),
        ("POST", "/proxy/talk/api/contact/delete"),
    ]
    create_body = console.requests[1][2]
    assert create_body["contacts"][0]["id"] == ""
    assert create_body["contacts"][0]["numbers"] == [{"did": "+61400000000", "label": "mobile"}]
    put_body = console.requests[2][2]
    assert put_body["id"] == 42 and put_body["first_name"] == "Jane"
    assert console.requests[3][2] == {"ids": ["uuid-disabled"]}
    assert store["links"][1]["talk_uuid"] == "uuid-601"
    assert store["links"][2]["content_hash"] != "stale"
    assert 3 not in store["links"]


@pytest.mark.asyncio
async def test_sync_finds_created_uuid_when_create_response_is_empty(store):
    console = FakeConsole(echo_created=False)
    store["staff"] = [_staff(1)]

    await sync.sync_contacts(SETTINGS, transport=console.transport())

    assert store["links"][1]["talk_uuid"] == "uuid-601"


@pytest.mark.asyncio
async def test_dry_run_changes_nothing(store):
    console = FakeConsole()
    store["staff"] = [_staff(1)]

    summary = await sync.sync_contacts(SETTINGS, dry_run=True, transport=console.transport())

    assert summary["dry_run"] is True and summary["counts"]["create"] == 1
    assert [m for m, _, _ in console.requests] == ["GET"]
    assert store["links"] == {}


@pytest.mark.asyncio
async def test_one_failing_contact_does_not_stop_the_rest(store):
    console = FakeConsole([{"id": 42, "uuid": "u42"}])
    original = console.handle

    def flaky(request):
        if request.method == "PUT":
            return httpx.Response(500, text="boom")
        return original(request)

    console.handle = flaky
    store["staff"] = [_staff(1), _staff(2, first="Jane", mobile="0411 222 333")]
    store["links"] = {2: {"staff_id": 2, "talk_id": 42, "talk_uuid": "u42", "content_hash": "stale"}}

    summary = await sync.sync_contacts(SETTINGS, transport=console.transport())

    assert summary["errors"] == 1
    assert store["links"][1]["talk_uuid"] == "uuid-601"
    assert "HTTP 500" in store["links"][2]["last_error"]
    assert store["links"][2]["content_hash"] == "stale"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module", "automatic", "expected"),
    [
        ({"enabled": False, "settings": {"contact_sync_enabled": True}}, True, "skipped"),
        ({"enabled": True, "settings": {"contact_sync_enabled": False}}, True, "skipped"),
        ({"enabled": True, "settings": {"contact_sync_enabled": False}}, False, "ok"),
    ],
)
async def test_run_sync_respects_module_and_setting(monkeypatch, module, automatic, expected):
    from app.services import modules as modules_service

    async def fake_get_module(slug, *, redact=True):
        return module

    async def fake_sync(settings, *, dry_run=False, transport=None):
        return {"counts": {}, "errors": 0}

    monkeypatch.setattr(modules_service, "get_module", fake_get_module)
    monkeypatch.setattr(sync, "sync_contacts", fake_sync)

    result = await sync.run_sync(automatic=automatic)

    assert result["status"] == expected


@pytest.mark.asyncio
async def test_staff_changes_request_a_sync(monkeypatch):
    from app.repositories import staff as staff_repo

    calls = []
    executed = []

    async def fake_execute(sql, params=None):
        executed.append(sql)

    monkeypatch.setattr(staff_repo.db, "execute", fake_execute)
    monkeypatch.setattr(sync, "request_sync", lambda **kwargs: calls.append(kwargs))

    await staff_repo.delete_staff(5)
    await staff_repo.set_enabled(5, False)
    await staff_repo.update_mobile_phone(5, "0400 000 000")

    assert len(calls) == 3


def test_contact_links_migration():
    sql = (Path(__file__).parent.parent / "migrations" / "622_unifi_talk_contact_links.sql").read_text()
    assert sql.startswith("-- phase: expand")
    assert "CREATE TABLE IF NOT EXISTS unifi_talk_contact_links" in sql
    assert "staff_id INT NOT NULL UNIQUE" in sql
    assert "talk_uuid VARCHAR(64) NOT NULL UNIQUE" in sql


def test_contact_sync_setting_defaults_off_and_reads_env(monkeypatch):
    from app.services import modules as modules_service

    monkeypatch.delenv("UNIFI_TALK_CONTACT_SYNC_ENABLED", raising=False)
    assert modules_service._coerce_settings("unifi-talk", {}, None)["contact_sync_enabled"] is False
    monkeypatch.setenv("UNIFI_TALK_CONTACT_SYNC_ENABLED", "true")
    assert modules_service._coerce_settings("unifi-talk", {}, None)["contact_sync_enabled"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected_status"),
    [
        ({"status": "ok", "counts": {"create": 1}, "errors": 0}, "succeeded"),
        ({"status": "ok", "counts": {}, "errors": 2}, "failed"),
        ({"status": "skipped", "reason": "off"}, "skipped"),
        ({"status": "busy", "reason": "other worker"}, "skipped"),
    ],
)
async def test_scheduler_runs_contact_sync(monkeypatch, result, expected_status):
    from unittest.mock import AsyncMock, patch

    from app.services.scheduler import SchedulerService

    run = AsyncMock(return_value=result)
    monkeypatch.setattr(sync, "run_sync", run)
    with patch(
        "app.services.scheduler.scheduled_tasks_repo.record_task_run", new_callable=AsyncMock
    ) as record, patch("app.services.scheduler.db.acquire_lock") as lock, patch(
        "app.services.scheduler.module_repo.get_module",
        new_callable=AsyncMock,
        return_value={"slug": "unifi-talk", "enabled": True},
    ):
        lock.return_value.__aenter__.return_value = True
        await SchedulerService()._run_task({"id": 9, "command": "sync_unifi_talk_contacts"})

    run.assert_awaited_once_with()
    assert record.call_args.kwargs["status"] == expected_status


def _route_client(monkeypatch, *, enabled=True):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.dependencies.auth import require_super_admin
    from app.api.routes import unifi_talk as routes
    from app.services import modules as modules_service

    async def fake_get_module(slug, *, redact=True):
        return {"slug": slug, "enabled": enabled, "settings": SETTINGS}

    monkeypatch.setattr(modules_service, "get_module", fake_get_module)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_super_admin] = lambda: {"id": 1}
    return TestClient(app)


def test_preview_route_is_a_dry_run(monkeypatch):
    seen = {}

    async def fake_sync(settings, *, dry_run=False, transport=None):
        seen["dry_run"] = dry_run
        return {"dry_run": dry_run, "counts": {"create": 2}}

    monkeypatch.setattr(sync, "sync_contacts", fake_sync)
    response = _route_client(monkeypatch).get("/api/integration-modules/unifi-talk/contacts/sync-preview")

    assert response.status_code == 200
    assert seen == {"dry_run": True}


def test_sync_route_queues_manual_sync_and_audits(monkeypatch):
    from unittest.mock import AsyncMock

    from app.services import audit as audit_service

    requested = []
    record = AsyncMock()
    monkeypatch.setattr(sync, "request_sync", lambda **kwargs: requested.append(kwargs))
    monkeypatch.setattr(audit_service, "record", record)

    response = _route_client(monkeypatch).post("/api/integration-modules/unifi-talk/contacts/sync")

    assert response.status_code == 202
    assert requested == [{"automatic": False}]
    assert record.call_args.kwargs["action"] == "integration.unifi_talk.contact_sync"


def test_sync_route_unavailable_when_module_disabled(monkeypatch):
    response = _route_client(monkeypatch, enabled=False).post(
        "/api/integration-modules/unifi-talk/contacts/sync"
    )
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_run_sync_holds_database_lock_and_backs_off_when_busy(monkeypatch):
    from contextlib import asynccontextmanager

    from app.services import modules as modules_service

    async def fake_get_module(slug, *, redact=True):
        return {"enabled": True, "settings": {"contact_sync_enabled": True}}

    held = {"acquired": False, "names": []}

    @asynccontextmanager
    async def fake_lock(name, timeout=10):
        held["names"].append(name)
        yield held["acquired"]

    ran = []

    async def fake_sync(settings, *, dry_run=False, transport=None):
        ran.append(dry_run)
        return {"counts": {}, "errors": 0}

    monkeypatch.setattr(modules_service, "get_module", fake_get_module)
    monkeypatch.setattr(sync.db, "acquire_lock", fake_lock)
    monkeypatch.setattr(sync, "sync_contacts", fake_sync)

    assert (await sync.run_sync())["status"] == "busy"
    assert ran == []
    held["acquired"] = True
    assert (await sync.run_sync())["status"] == "ok"
    assert ran == [False]
    assert held["names"] == ["unifi_talk_contact_sync"] * 2


@pytest.fixture(autouse=True)
def _fresh_console_sessions():
    """Each test signs in afresh; reused sessions and back-offs are per worker."""
    unifi_talk_api.reset_session_cache()
    yield
    unifi_talk_api.reset_session_cache()
