"""Pages leave out template indentation, and API limits return to Redis."""

import sqlite3
from pathlib import Path

import pytest
from jinja2 import DictLoader, Environment
from redis.exceptions import RedisError

from app.core.database import Database
from app.core.template_whitespace import StripIndentation, strip_indentation
from app.services import rate_limit_store, solidtime, syncro

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def test_indentation_goes_but_line_breaks_and_words_stay():
    source = "<p>\n      one\n\t two  three\n</p>\n"
    assert strip_indentation(source) == "<p>\none\ntwo  three\n</p>\n"


@pytest.mark.parametrize("tag", ["pre", "textarea", "script", "style"])
def test_whitespace_that_is_content_is_kept(tag):
    block = f'<{tag} class="x">\n    a\n        b\n    </{tag}>'
    assert strip_indentation(f"<div>\n    {block}\n    <b>x</b>\n</div>") == f"<div>\n{block}\n<b>x</b>\n</div>"


def test_only_html_templates_change():
    env = Environment(
        loader=DictLoader({"a.html": "<i>\n  {{ x }}</i>", "a.txt": "-\n  {{ x }}"}),
        extensions=[StripIndentation],
        autoescape=True,
    )
    assert env.get_template("a.html").render(x="  kept ") == "<i>\n  kept </i>"
    assert env.get_template("a.txt").render(x="y") == "-\n  y"


def test_the_portal_uses_it():
    from app.main import templates

    assert any(isinstance(extension, StripIndentation) for extension in templates.env.extensions.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("module", [syncro, solidtime])
async def test_api_limiters_return_to_redis_after_an_outage(monkeypatch, module):
    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    asked = []
    failing = [True]

    async def acquire_slot(*_args, **_kwargs):
        asked.append(1)
        if failing[0]:
            raise RedisError("down")
        return True, None

    monkeypatch.setattr(rate_limit_store, "acquire_slot", acquire_slot)
    limiter = module.AsyncRateLimiter(limit=5, interval=60, redis_client=object(), namespace="t")

    await limiter.acquire()
    await limiter.acquire()
    assert len(asked) == 1
    clock[0] += 31
    failing[0] = False
    await limiter.acquire()
    assert len(asked) == 2 and len(limiter._events) == 2


def test_index_changes_also_run_on_sqlite():
    database = Database()
    connection = sqlite3.connect(":memory:")
    for table, columns in {
        "email_blocklist": "email",
        "reporting_queries": "slug",
        "subscription_categories": "name",
        "tag_exclusions": "tag_slug",
        "notifications": "user_id, read_at, created_at, id",
        "tickets": "merged_into_ticket_id, status",
        "webhook_events": "updated_at",
        "staff": "email",
    }.items():
        connection.execute(f"CREATE TABLE {table} ({columns})")
    connection.execute("CREATE INDEX idx_notifications_user_id ON notifications (user_id)")

    for name in ("661_performance_indexes", "662_staff_email_index", "663_drop_duplicate_indexes"):
        sql = (MIGRATIONS / f"{name}.sql").read_text()
        for _ in range(2):
            for statement in database._split_sql_statements(database._adapt_sql_for_sqlite(sql)):
                connection.execute(statement)

    indexes = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_notifications_user_id" not in indexes
    assert {"idx_notifications_user_read", "idx_staff_email"} <= indexes
