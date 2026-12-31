import asyncio
import re
from types import SimpleNamespace

import pytest

from app.core.database import Database
from app.features.staff import handlers
from app.repositories import staff_custom_fields as staff_custom_fields_repo
from app.repositories import staff_directory, staff_onboarding_workflows
from app.repositories.staff_directory import StaffFilters

SCHEMA = (
    "CREATE TABLE staff (id INTEGER PRIMARY KEY, company_id INTEGER, first_name TEXT, last_name TEXT, email TEXT, "
    "mobile_phone TEXT, department TEXT, job_title TEXT, enabled INTEGER DEFAULT 1, is_ex_staff INTEGER DEFAULT 0, "
    "date_onboarded TEXT, m365_last_sign_in TEXT, onboarding_status TEXT, account_action TEXT, "
    "onboarding_complete INTEGER DEFAULT 0)",
    "CREATE TABLE staff_verification_codes (staff_id INTEGER PRIMARY KEY, code TEXT, admin_name TEXT)",
    "CREATE TABLE staff_phone_numbers (id INTEGER PRIMARY KEY, staff_id INTEGER, phone TEXT)",
    "CREATE TABLE staff_custom_field_values (staff_id INTEGER, field_definition_id INTEGER, value_text TEXT, "
    "value_date TEXT, value_boolean INTEGER)",
    "CREATE TABLE staff_onboarding_workflow_executions (id INTEGER PRIMARY KEY, staff_id INTEGER, state TEXT, "
    "requested_at TEXT, request_batch TEXT, direction TEXT)",
    "CREATE TABLE users (id INTEGER PRIMARY KEY, company_id INTEGER, email TEXT, is_super_admin INTEGER, "
    "last_login_at TEXT)",
)
LOCKER = {"id": 1, "name": "locker", "field_type": "text"}
SALARY = {"id": 2, "name": "salary", "field_type": "text"}
BADGE = {"id": 3, "name": "badge", "field_type": "date"}
KEYS = {"id": 4, "name": "keys", "field_type": "checkbox"}
VISIBLE = {item["name"]: item for item in (LOCKER, BADGE, KEYS)}


@pytest.fixture
def staff_db(monkeypatch, tmp_path):
    def run(check):
        async def go():
            test_db = Database()
            test_db._use_sqlite = True
            test_db._get_sqlite_path = lambda: tmp_path / "staff.db"
            await test_db.connect()

            async def definitions(company_id, **_):
                return [LOCKER, SALARY, BADGE, KEYS]

            async def values(staff_ids):
                marks = ", ".join("?" * len(staff_ids))
                return await test_db.fetch_all(
                    "SELECT * FROM staff_custom_field_values WHERE staff_id IN (" + marks + ")", tuple(staff_ids)
                )

            try:
                for sql in SCHEMA:
                    await test_db.execute(sql)
                for module in (staff_directory, staff_custom_fields_repo, staff_onboarding_workflows):
                    monkeypatch.setattr(module, "db", test_db)
                monkeypatch.setattr("app.repositories.email_match.db", test_db)
                monkeypatch.setattr(staff_custom_fields_repo, "list_field_definitions", definitions)
                monkeypatch.setattr(staff_custom_fields_repo, "_fetch_values", values)
                await check(test_db)
            finally:
                await test_db.disconnect()

        asyncio.run(go())

    return run


async def _add(db, staff_id, **values):
    row = {"id": staff_id, "company_id": 1, "first_name": "Jo", "last_name": "Doe",
           "email": f"p{staff_id}@acme.test", **values}
    await db.execute(
        "INSERT INTO staff (" + ", ".join(row) + ") VALUES (" + ", ".join("?" * len(row)) + ")", tuple(row.values())
    )


async def _ids(filters, **page):
    rows = await staff_directory.list_staff(filters, **page)
    assert await staff_directory.count_staff(filters) == len(rows)
    return {row["id"] for row in rows}


def test_every_member_of_a_large_company_can_be_reached(staff_db):
    """The page used to stop at 200 people without saying so."""

    async def check(db):
        for number in range(1, 251):
            await _add(db, number)
        everyone = StaffFilters(company_id=1, custom_fields=VISIBLE)
        assert await staff_directory.count_staff(everyone) == 250
        sorts = [*staff_directory.STAFF_SORTS, "portal-last-login", "custom-locker", "custom-badge", "custom-keys"]
        for sort in sorts:
            for descending in (True, False):
                seen = []
                for offset in range(0, 251, 50):
                    page = await staff_directory.list_staff(
                        everyone, limit=50, offset=offset, sort=sort, descending=descending
                    )
                    seen += [row["id"] for row in page]
                assert sorted(seen) == list(range(1, 251)), (sort, descending)

    staff_db(check)


def test_filters_choose_the_same_people_as_before(staff_db):
    async def check(db):
        await _add(db, 1, department="Sales", email="Ann@ACME.test")
        await _add(db, 2, department=" sales ", enabled=0)
        await _add(db, 3, is_ex_staff=1)
        await _add(db, 4, email="package_room@acme.test")
        await _add(db, 5, email="bob@other.test")
        await _add(db, 6, email="", account_action="Offboard Requested")
        await _add(db, 7, email="eve@notacme.test", onboarding_status="offboarding_awaiting_approval")
        await _add(db, 8, company_id=2)
        await _add(db, 9, email="not-an-address")

        def pick(**filters):
            return _ids(StaffFilters(company_id=1, **filters))

        assert await pick() == {1, 2, 5, 6, 7, 9}
        assert await pick(include_ex_staff=True) == {1, 2, 3, 4, 5, 6, 7, 9}
        assert await pick(enabled=False) == {2}
        assert await pick(department="SALES") == {1, 2}
        assert await pick(awaiting_offboarding_approval=True) == {6, 7}

    staff_db(check)


def test_search_and_sort_never_reveal_a_restricted_field(staff_db):
    async def check(db):
        await _add(db, 1, first_name="Jane", department="Sales", mobile_phone="0400 111 222")
        await _add(db, 2, first_name="Omar")
        await db.execute("INSERT INTO staff_phone_numbers VALUES (1, 2, '0733 999 888')")
        await db.execute("INSERT INTO staff_custom_field_values VALUES (1, 1, 'Bay-9', NULL, NULL)")
        await db.execute("INSERT INTO staff_custom_field_values VALUES (2, 2, '98000', NULL, NULL)")

        def find(text):
            return _ids(StaffFilters(company_id=1, search=text, custom_fields=VISIBLE))

        assert await find("jane sales") == {1}
        assert await find("0733 999") == {2}
        assert await find("bay-9") == {1}
        assert await find("98000") == set()
        assert await find("x' OR 1=1 --") == set()
        rows = await staff_directory.list_staff(StaffFilters(company_id=1, custom_fields=VISIBLE), sort="custom-locker")
        assert {row["id"]: row["custom_fields"] for row in rows} == {1: {"locker": "Bay-9"}, 2: {}}
        for sort in ("custom-salary", "salary", "locker", "email; DROP TABLE staff"):
            with pytest.raises(ValueError):
                await staff_directory.list_staff(StaffFilters(company_id=1, custom_fields=VISIBLE), sort=sort)

    staff_db(check)


def test_sorting_uses_the_latest_workflow_and_portal_login(staff_db):
    async def check(db):
        for number in (1, 2, 3, 4):
            await _add(db, number)
        runs = (
            # A newer request replaces an older one.
            (1, 1, "zzz", "2026-01-01", None), (2, 1, "approved", "2026-02-01", None),
            # Of two workflows from one request, the failed one needs attention.
            (3, 4, "failed", "2026-03-01", "batch"), (4, 4, "completed", "2026-03-02", "batch"),
            (5, 4, "provisioning", "2026-01-01", "older"),
        )
        for run in runs:
            await db.execute(
                "INSERT INTO staff_onboarding_workflow_executions (id, staff_id, state, requested_at, request_batch) "
                "VALUES (?, ?, ?, ?, ?)", run)
        await db.execute("INSERT INTO users VALUES (1, 1, 'P2@acme.test', 0, '2026-03-01 00:00:00')")
        await db.execute("INSERT INTO users VALUES (2, 9, 'p3@acme.test', 0, '2026-04-01 00:00:00')")
        everyone = StaffFilters(company_id=1)
        rows = await staff_directory.list_staff(everyone, sort="onboarding-workflow")
        assert [row["id"] for row in rows] == [1, 4, 2, 3]
        shown = await staff_onboarding_workflows.list_executions_for_staff_ids([1, 4])
        assert {staff_id: run["state"] for staff_id, run in shown.items()} == {1: "approved", 4: "failed"}
        rows = await staff_directory.list_staff(
            everyone, sort="portal-last-login", descending=True, include_portal_last_login=True
        )
        assert rows[0]["id"] == 2 and rows[0]["portal_last_login_at"].startswith("2026-03-01")
        # Someone else's company login is not this person's.
        assert {row["portal_last_login_at"] for row in rows[1:]} == {None}

    staff_db(check)


def _returns(value):
    async def inner(*args, **kwargs):
        return value

    return inner


@pytest.fixture
def staff_page(monkeypatch):
    seen = {"lists": [], "own_department": None, "members": []}

    def load(*, scope=3, super_admin=False, technician=False, total=120, email_domains=("Acme.test",)):
        user = {"id": 10, "email": "me@acme.test", "company_id": 1, "is_super_admin": super_admin}
        company = {"id": 1, "email_domains": list(email_domains)}
        context = (user, {"menu_permissions": {"menu.staff": "write"}, "staff_permission": scope}, company, scope, 1, None)

        async def count(filters):
            seen["count"] = filters
            return total

        async def rows(filters, **window):
            seen["lists"].append((filters, window))
            return [dict(member) for member in seen["members"]]

        async def own_department(*_):
            return seen["own_department"]

        for target, name, value in (
            (handlers, "_load_staff_context", _returns(context)),
            (handlers, "_get_current_user_staff_department", own_department),
            (handlers, "_get_current_user_staff_job_title", _returns(None)),
            (handlers.main_module, "_is_helpdesk_technician", _returns(technician)),
            (handlers.main_module, "_has_admin_technician_access", _returns(technician)),
            (handlers.staff_field_config_service, "load_effective_company_staff_fields", _returns([])),
            (handlers.staff_custom_fields_repo, "list_field_definitions", _returns([LOCKER])),
            (handlers.staff_directory, "count_staff", count),
            (handlers.staff_directory, "list_staff", rows),
            (handlers.staff_repo, "list_departments", _returns(["Sales"])),
            (handlers.company_repo, "get_company_by_id", _returns(company)),
            (handlers.staff_repo, "list_active_staff_for_offboarding", _returns([])),
            (handlers.m365_service, "get_credentials", _returns(None)),
            (handlers.staff_phone_numbers_repo, "list_for_company", _returns({})),
            (handlers.staff_requests_repo, "list_requests", _returns([])),
        ):
            monkeypatch.setattr(target, name, value)

        async def render(template, request, user, *, extra):
            seen["extra"] = extra

        monkeypatch.setattr(handlers, "_render_template", render)
        return seen

    return load


def _open(**query):
    asyncio.run(handlers.staff_page(SimpleNamespace(), **query))


def test_page_loads_one_page_with_every_filter(staff_page):
    seen = staff_page()
    _open(q="jo & co", enabled="1", department="Sales", page=2, page_size=25, sort="custom-locker", order="desc")

    (filters, window), = seen["lists"]
    assert filters == seen["count"]
    assert (filters.search, filters.enabled, filters.department) == ("jo & co", True, "Sales")
    assert set(filters.custom_fields) == {"locker"}
    assert window == {"limit": 25, "offset": 25, "sort": "custom-locker", "descending": True,
                      "include_portal_last_login": False}
    assert seen["extra"]["staff_list_query"] == (
        "q=jo+%26+co&enabled=1&department=Sales&sort=custom-locker&order=desc&page=2&page_size=25"
    )


ADDRESSES = [
    "Ann@ACME.test ", "", None, "bob@acme.onmicrosoft.com", "eve@notacme.test", "sam@mail.acme.test", "not-an-address",
]


@pytest.mark.parametrize(
    ("email_domains", "outside"),
    [
        # Someone with no address at all is not on another domain.
        (["Acme.test"], ADDRESSES[3:]),
        # With no domains to compare against, nobody stands out.
        ([], []),
    ],
)
def test_page_lists_everyone_and_marks_addresses_outside_the_company(staff_page, email_domains, outside):
    seen = staff_page(email_domains=email_domains)
    seen["members"] = [{"email": email} for email in ADDRESSES]
    _open()
    members = seen["extra"]["staff_members"]
    assert [member["email"] for member in members] == ADDRESSES
    assert [member["email"] for member in members if member["outside_email_domains"]] == outside


def test_template_explains_the_highlight_without_relying_on_colour():
    template = open("app/templates/staff/index.html", encoding="utf-8").read()
    row = template[template.index("{% for member in staff_members %}") :]
    assert "staff-row--outside-domain" in row[: row.index("<td")]
    assert "outside the company" in row[: row.index('data-column="mobile"')]
    assert "selectattr('outside_email_domains')" in template


@pytest.mark.parametrize(("super_admin", "sort"), [(False, "last-name"), (True, "portal-last-login")])
def test_only_super_admins_sort_by_portal_login(staff_page, super_admin, sort):
    seen = staff_page(super_admin=super_admin)
    _open(sort="portal-last-login")
    assert seen["lists"][0][1]["sort"] == sort


def test_department_only_viewers_cannot_ask_for_another_department(staff_page):
    seen = staff_page(scope=1)
    seen["own_department"] = "Sales"
    _open(department="Finance")
    assert [filters.department for filters, _ in seen["lists"]] == ["Sales"]
    assert "department" not in seen["extra"]["staff_filters"]

    seen["lists"].clear()
    seen["own_department"] = None
    _open()
    assert seen["lists"] == [] and seen["extra"]["staff_paging"]["total"] == 0


def test_approvers_see_every_pending_offboarding(staff_page):
    seen = staff_page(technician=True)
    _open(q="nobody", enabled="1")
    pending, window = seen["lists"][1]
    assert pending.awaiting_offboarding_approval and pending.search == "" and pending.enabled is None
    assert "limit" not in window


def test_changing_enabled_returns_to_the_same_page(monkeypatch):
    async def form():
        return {"staffId": "5", "enabled": "1", "list_query": "q=a%26b&page=3&next=//evil.example"}

    context = ({"id": 1, "is_super_admin": True}, None, {"id": 1}, 3, 1, None)
    monkeypatch.setattr(handlers, "_load_staff_context", _returns(context))
    monkeypatch.setattr(handlers.staff_repo, "get_staff_by_id", _returns({"id": 5, "company_id": 1}))
    monkeypatch.setattr(handlers.staff_repo, "set_enabled", _returns(None))
    response = asyncio.run(handlers.set_staff_enabled(SimpleNamespace(form=form)))
    assert response.headers["location"] == "/staff?q=a%26b&page=3"


def test_template_leaves_filtering_and_sorting_to_the_server():
    template = open("app/templates/staff/index.html", encoding="utf-8").read()
    table = template[template.index('id="staff-table"') :]
    table = table[: table.index("</table>")]
    assert "data-table-server-side" in table and "data-sort=" not in table
    for name in ("q", "enabled", "department", "show_ex_staff", "page_size", "sort", "order"):
        assert f'name="{name}"' in template
    # Every heading the server can sort is one the page offers, and the reverse.
    offered = set(re.findall(r'sort_header\("[^"]+", "([^"]+)", staff_sort\)', table))
    assert offered == {*staff_directory.STAFF_SORTS, staff_directory.PORTAL_LAST_LOGIN_SORT}
