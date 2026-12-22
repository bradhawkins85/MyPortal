import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.core.database import Database


def test_mysql_pool_uses_configured_port():
    database = Database()
    database._use_sqlite = False
    database._settings.database_host = "db.example.test"
    database._settings.database_port = 3307
    database._settings.database_user = "myportal"
    database._settings.database_password = "not-a-real-secret"
    database._settings.database_name = "myportal_test"
    pool = AsyncMock()

    with patch("app.core.database.aiomysql.create_pool", AsyncMock(return_value=pool)) as create_pool:
        asyncio.run(database.connect())

    assert create_pool.await_args.kwargs["port"] == 3307


def test_migrations_use_configured_port():
    database = Database()
    database._use_sqlite = False
    database._settings.database_host = "db.example.test"
    database._settings.database_port = 3307
    database._settings.database_user = "myportal"
    database._settings.database_password = "not-a-real-secret"
    database._settings.database_name = "myportal_test"

    class Reached(Exception):
        """Stops the run once the connection details are known."""

    with patch("app.core.database.aiomysql.connect", AsyncMock(side_effect=Reached)) as connect:
        with pytest.raises(Reached):
            asyncio.run(database.run_migrations())

    assert connect.await_args.kwargs["port"] == 3307
