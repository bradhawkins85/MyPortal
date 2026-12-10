import pytest

from app.repositories import companies


class _FakeDb:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def execute_returning_lastrowid(self, sql, params):
        self.calls.append((sql, params))
        return 7

    async def execute(self, sql, params=None):
        self.calls.append((sql, params))

    async def fetch_one(self, sql, params=None):
        return {"id": 7, "name": "stored"}

    async def fetch_all(self, sql, params=None):
        return []


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Acme Pty Ltd", "Acme Pty Ltd"),
        ("<b>Acme</b>&nbsp;<i>Pty Ltd</i>", "Acme Pty Ltd"),
        ("​Acme Pty Ltd‎﻿", "Acme Pty Ltd"),
        ("\U0001d400\U0001d41c\U0001d426\U0001d41e Ltd", "Acme Ltd"),
        ("  Acme\r\n\tPty   Ltd  ", "Acme Pty Ltd"),
        ("Smith &amp; Sons", "Smith & Sons"),
        ("Café Ünïcode", "Café Ünïcode"),
    ],
)
def test_plain_text_company_name(raw, expected):
    assert companies.plain_text_company_name(raw) == expected


@pytest.mark.anyio
async def test_create_company_stores_plain_text_name(monkeypatch):
    fake = _FakeDb()
    monkeypatch.setattr(companies, "db", fake)
    await companies.create_company(name="<span style='color:red'>​Acme Ltd</span>")
    sql, params = fake.calls[0]
    assert sql.startswith("INSERT INTO companies")
    assert params[0] == "Acme Ltd"


@pytest.mark.anyio
async def test_update_company_stores_plain_text_name(monkeypatch):
    fake = _FakeDb()
    monkeypatch.setattr(companies, "db", fake)
    await companies.update_company(7, name="\U0001d5d4cme Ltd")
    sql, params = fake.calls[0]
    assert sql.startswith("UPDATE companies SET name = %s")
    assert params == ("Acme Ltd", 7)


@pytest.mark.anyio
async def test_name_of_only_formatting_is_rejected(monkeypatch):
    monkeypatch.setattr(companies, "db", _FakeDb())
    with pytest.raises(ValueError):
        await companies.create_company(name="​<br> ")
