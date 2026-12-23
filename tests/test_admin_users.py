from pathlib import Path

import pytest

from app.main import app
from app.repositories import users as user_repo


def test_admin_users_routes_are_registered():
    routes = {
        (getattr(route, "path", None), frozenset(getattr(route, "methods", set())))
        for route in app.routes
    }

    assert ("/admin/users", frozenset({"GET"})) in routes
    assert ("/admin/users/{user_id}/{action}", frozenset({"POST"})) in routes


def test_users_sidebar_and_management_table_are_present():
    root = Path(__file__).resolve().parent.parent
    base = (root / "app/templates/base.html").read_text()
    page = (root / "app/templates/admin/users.html").read_text()

    assert 'href="/admin/users"' in base
    assert "{% if is_super_admin %}" in base
    assert "Active MyPortal users" in page
    assert 'action="/admin/users/{{ entry.id }}/deactivate"' in page
    assert 'action="/admin/users/{{ entry.id }}/delete"' in page
    assert "{% include \"partials/csrf.html\" %}" in page


@pytest.fixture
def people(monkeypatch, tmp_path):
    """Run *check* against a small SQLite copy of the tables the page reads."""
    import asyncio

    from app.core.database import Database

    def run(check):
        async def go():
            test_db = Database()
            test_db._use_sqlite = True
            test_db._get_sqlite_path = lambda: tmp_path / "users.db"
            await test_db.connect()
            try:
                for sql in (
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, first_name TEXT, last_name TEXT, "
                    "mobile_phone TEXT, company_id INTEGER, is_super_admin INTEGER, last_login_at TEXT, "
                    "ai_opt_out INTEGER, ai_opt_out_at TEXT, is_active INTEGER)",
                    "CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT)",
                    "CREATE TABLE user_sso_identities (id INTEGER PRIMARY KEY, user_id INTEGER, provider TEXT, upn TEXT)",
                    "INSERT INTO companies VALUES (1, 'Acme'), (2, 'Birch')",
                ):
                    await test_db.execute(sql)
                for number in range(1, 24):
                    # Few distinct values, so most rows tie on every sort.
                    await test_db.execute(
                        "INSERT INTO users (id, email, first_name, last_name, company_id, ai_opt_out, is_active) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (number, f"p{number}@example.com", "Jane" if number % 2 else "Omar", "Doe",
                         1 if number % 3 else None, 1 if number == 4 else None, 0 if number == 23 else 1),
                    )
                await test_db.execute(
                    "INSERT INTO user_sso_identities VALUES (1, 5, 'm365', 'jd@tenant.test'), (2, 6, 'other', 'x@y.test')"
                )
                monkeypatch.setattr(user_repo, "db", test_db)
                await check()
            finally:
                await test_db.disconnect()

        asyncio.run(go())

    return run


def test_user_pages_cover_every_active_account_once(people):
    async def check():
        assert await user_repo.count_active_users_for_admin() == 22
        for sort in user_repo.ACTIVE_USER_SORTS:
            for descending in (True, False):
                seen = []
                for offset in range(0, 25, 5):
                    page = await user_repo.list_active_users_for_admin(
                        limit=5, offset=offset, sort=sort, descending=descending
                    )
                    seen += [row["id"] for row in page]
                assert sorted(seen) == list(range(1, 23)), (sort, descending)
        with pytest.raises(ValueError):
            await user_repo.list_active_users_for_admin(sort="password_hash")

    people(check)


def test_user_filters_agree_with_the_count(people):
    async def check():
        cases = [
            # Words may match different fields.
            ({"search": "jane acme"}, {n for n in range(1, 23) if n % 2 and n % 3}),
            ({"search": "jd@tenant"}, {5}),
            ({"microsoft_linked": True}, {5}),
            ({"microsoft_linked": False}, set(range(1, 23)) - {5}),
            ({"ai_opt_out": True}, {4}),
            ({"ai_opt_out": False}, set(range(1, 23)) - {4}),
            ({"search": "nobody' OR 1=1 --"}, set()),
        ]
        for filters, expected in cases:
            rows = await user_repo.list_active_users_for_admin(**filters)
            assert {row["id"] for row in rows} == expected, filters
            assert await user_repo.count_active_users_for_admin(**filters) == len(expected), filters

    people(check)
