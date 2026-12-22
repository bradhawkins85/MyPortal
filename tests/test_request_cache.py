"""Repeated reads are reused within one page load and nowhere else."""

import asyncio

import pytest

from app.core import request_cache


def _counted():
    calls = []

    @request_cache.cached_per_request
    async def load(key, *, extra=None):
        calls.append(key)
        return {"key": key, "tags": [len(calls)]}

    return load, calls


async def _during_request(handler, method="GET"):
    result = {}

    async def app(scope, receive, send):
        result["value"] = await handler()

    await request_cache.RequestCacheMiddleware(app)({"type": "http", "method": method}, None, None)
    return result["value"]


@pytest.mark.asyncio
async def test_repeat_reads_in_one_page_load_run_once():
    load, calls = _counted()

    async def handler():
        first = await load(1)
        first["tags"].append("changed by the caller")
        return await load(1), await load(2)

    again, other = await _during_request(handler)
    assert again == {"key": 1, "tags": [1]}
    assert other["key"] == 2
    assert calls == [1, 2]


@pytest.mark.asyncio
async def test_nothing_is_shared_between_requests_or_kept_for_writes():
    load, calls = _counted()

    async def handler():
        await load(1)
        await load(1)

    await _during_request(handler)
    await _during_request(handler)
    assert len(calls) == 2
    await _during_request(handler, method="POST")
    assert len(calls) == 4
    await handler()
    assert len(calls) == 6


@pytest.mark.asyncio
async def test_a_write_forgets_earlier_reads_and_reads_that_overlap_it():
    load, calls = _counted()
    release = asyncio.Event()

    @request_cache.cached_per_request
    async def slow():
        calls.append("slow")
        await release.wait()
        return "old"

    @request_cache.cleared_after
    async def write():
        raise RuntimeError("failed part way")

    async def handler():
        await load(1)
        overlapping = asyncio.create_task(slow())
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            await write()
        release.set()
        await overlapping
        await load(1)
        await slow()

    await _during_request(handler)
    assert calls == [1, "slow", 1, "slow"]


@pytest.mark.asyncio
async def test_entries_expire_so_long_polls_see_changes(monkeypatch):
    load, calls = _counted()
    now = [100.0]
    monkeypatch.setattr(request_cache.time, "monotonic", lambda: now[0])

    async def handler():
        await load(1)
        now[0] += request_cache.MAX_AGE_SECONDS
        await load(1)

    await _during_request(handler)
    assert calls == [1, 1]


@pytest.mark.asyncio
async def test_background_task_does_not_use_a_finished_requests_cache():
    load, calls = _counted()
    done = asyncio.Event()
    tasks = []

    async def background():
        await done.wait()
        await load(1)
        await load(1)

    async def handler():
        await load(1)
        tasks.append(asyncio.create_task(background()))

    await _during_request(handler)
    done.set()
    await tasks[0]
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_database_writes_clear_the_cache(tmp_path, monkeypatch):
    from app.core.database import Database

    database = Database()
    database._use_sqlite = True
    monkeypatch.setattr(database, "_get_sqlite_path", lambda: tmp_path / "cache.db")
    await database.connect()
    try:
        await database.execute("CREATE TABLE things (name TEXT)")

        @request_cache.cached_per_request
        async def names():
            return [row["name"] for row in await database.fetch_all("SELECT name FROM things")]

        async def handler():
            seen = [await names()]
            await database.execute("INSERT INTO things (name) VALUES (?)", ("one",))
            seen.append(await names())
            async with database.acquire() as conn:
                await conn.execute("INSERT INTO things (name) VALUES ('two')")
            seen.append(await names())
            return seen

        assert await _during_request(handler) == [[], ["one"], ["one", "two"]]
    finally:
        await database.disconnect()


@pytest.mark.anyio
async def test_queries_still_borrow_through_acquire(monkeypatch):
    """Tests and tools replace ``acquire``; queries must not go around it."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.core.database import Database

    database = Database()
    database._use_sqlite = False
    borrowed = []

    class Cursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, *_args):
            return None

        async def fetchall(self):
            return [{"id": 1}]

    @asynccontextmanager
    async def acquire():
        borrowed.append(1)
        yield SimpleNamespace(cursor=lambda *_args: Cursor())

    monkeypatch.setattr(database, "acquire", acquire)

    assert await database.fetch_all("SELECT 1") == [{"id": 1}]
    assert borrowed == [1]
