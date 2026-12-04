"""A starting instance waits for MySQL instead of failing while it recovers."""

from pathlib import Path

import pymysql
import pytest

from app.core import database as database_module
from app.core.config import Settings
from app.core.database import Database


def _mysql_database(wait: float = 600) -> Database:
    database = Database()
    database._settings = Settings(_env_file=None, DB_STARTUP_WAIT_SECONDS=wait)
    database._use_sqlite = False
    return database


@pytest.fixture
def no_sleep(monkeypatch):
    pauses = []

    async def sleep(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(database_module.asyncio, "sleep", sleep)
    return pauses


@pytest.mark.asyncio
async def test_retries_until_mysql_finishes_recovery(monkeypatch, no_sleep):
    database = _mysql_database()
    refused = pymysql.err.OperationalError(2003, "Can't connect to MySQL server")
    outcomes = [refused, refused, refused, None]
    disconnects = []

    async def connect():
        error = outcomes.pop(0)
        if error:
            raise error

    async def disconnect():
        disconnects.append(True)

    async def reachable():
        return None

    monkeypatch.setattr(database, "connect", connect)
    monkeypatch.setattr(database, "disconnect", disconnect)
    monkeypatch.setattr(database, "_check_mysql_reachable", reachable)

    await database.connect_when_available()

    assert outcomes == []
    assert no_sleep == [1.0, 2.0, 4.0]
    assert len(disconnects) == 3


@pytest.mark.asyncio
async def test_retries_when_pool_opens_but_server_is_not_answering(monkeypatch, no_sleep):
    database = _mysql_database()
    checks = [ConnectionRefusedError(), None]

    async def connect():
        return None

    async def disconnect():
        return None

    async def reachable():
        error = checks.pop(0)
        if error:
            raise error

    monkeypatch.setattr(database, "connect", connect)
    monkeypatch.setattr(database, "disconnect", disconnect)
    monkeypatch.setattr(database, "_check_mysql_reachable", reachable)

    await database.connect_when_available()

    assert checks == []
    assert no_sleep == [1.0]


@pytest.mark.asyncio
async def test_wrong_credentials_fail_immediately(monkeypatch, no_sleep):
    database = _mysql_database()

    async def connect():
        raise pymysql.err.OperationalError(1045, "Access denied")

    monkeypatch.setattr(database, "connect", connect)

    with pytest.raises(pymysql.err.OperationalError):
        await database.connect_when_available()
    assert no_sleep == []


@pytest.mark.asyncio
async def test_gives_up_after_the_configured_wait(monkeypatch, no_sleep):
    database = _mysql_database(wait=0)

    async def connect():
        raise pymysql.err.OperationalError(2003, "Can't connect to MySQL server")

    async def disconnect():
        return None

    monkeypatch.setattr(database, "connect", connect)
    monkeypatch.setattr(database, "disconnect", disconnect)

    with pytest.raises(pymysql.err.OperationalError):
        await database.connect_when_available()
    assert no_sleep == []


def test_backoff_is_capped_at_ten_seconds(monkeypatch, no_sleep):
    import asyncio

    database = _mysql_database()
    attempts = iter(range(8))

    async def connect():
        if next(attempts) < 7:
            raise pymysql.err.OperationalError(2013, "Lost connection")

    async def noop():
        return None

    monkeypatch.setattr(database, "connect", connect)
    monkeypatch.setattr(database, "disconnect", noop)
    monkeypatch.setattr(database, "_check_mysql_reachable", noop)

    asyncio.run(database.connect_when_available())
    assert no_sleep == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0, 10.0]


def test_startup_waits_for_the_database():
    source = Path(__file__).resolve().parents[1].joinpath("app", "main.py").read_text()
    assert "await db.connect_when_available()" in source


def test_systemd_never_stops_restarting_a_slot():
    unit = Path(__file__).resolve().parents[1].joinpath(
        "deploy", "systemd", "myportal@.service"
    ).read_text()
    unit_section = unit.split("[Service]")[0]
    assert "StartLimitIntervalSec=0" in unit_section


@pytest.mark.asyncio
async def test_real_pool_creation_recovers_after_refused_connections(no_sleep):
    import asyncio
    from unittest.mock import patch

    from tests.test_database_pools import Connection

    database = _mysql_database()
    database._settings = Settings(
        _env_file=None, DB_POOL_MIN_SIZE=1, DB_POOL_MAX_SIZE=2, DB_LOCK_POOL_MAX_SIZE=1,
    )
    refusals = [2, 0]

    async def connect(**kwargs):
        if refusals[0]:
            refusals[0] -= 1
            raise pymysql.err.OperationalError(2003, "Can't connect to MySQL server")
        refusals[1] += 1
        return Connection(asyncio.get_running_loop())

    with patch("aiomysql.pool.connect", side_effect=connect):
        await database.connect_when_available()
        try:
            assert database.is_connected()
            assert no_sleep == [1.0, 2.0]
        finally:
            await database.disconnect()


@pytest.mark.asyncio
async def test_existing_pool_is_not_probed_when_pool_creation_already_connected():
    # Creating a pool with a minimum size already proved the server answers;
    # startup must not borrow a connection from a pool it did not create.
    database = _mysql_database()
    database._settings = Settings(_env_file=None, DB_POOL_MIN_SIZE=1)
    database._pool = object()

    await database.connect_when_available()

    assert database._pool is not None
