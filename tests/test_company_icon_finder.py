"""Finding a company's icon on its own website."""

import asyncio
import functools
import sqlite3
import struct
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image, ImageDraw

from app.api.routes import companies as companies_api
from app.core.database import db
from app.features.client_onboarding import routes
from app.repositories import companies as company_repo
from app.repositories import company_logos as logos_repo
from app.services import company_icon_finder as finder
from app.services import company_logo_files, company_logos, outbound_url_guard, unifi_talk_contact_sync

MIGRATIONS = [Path("migrations/681_company_logos.sql"), Path("migrations/682_company_icon_searches.sql")]


def _icon(size=(180, 180), fmt="PNG", color=(200, 0, 0, 255), background=(0, 0, 0, 0)) -> bytes:
    image = Image.new("RGBA", size, background)
    ImageDraw.Draw(image).ellipse((2, 2, size[0] - 3, size[1] - 3), fill=color)
    out = BytesIO()
    if fmt == "ICO":
        image.save(out, fmt, sizes=[size])
    else:
        (image if fmt == "PNG" else image.convert("RGB")).save(out, fmt)
    return out.getvalue()


class _Database:
    """The repository's real SQL on an in-memory SQLite database."""

    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            "CREATE TABLE companies (id INTEGER PRIMARY KEY, archived INT, pending_approval INT);"
            "CREATE TABLE staff (id INTEGER PRIMARY KEY, email TEXT);"
            "CREATE TABLE company_site_profiles (address_id INT, company_id INT, primary_contact_staff_id INT);"
            "CREATE TABLE unifi_talk_contact_links (staff_id INT);"
        )
        for path in MIGRATIONS:
            sql = "\n".join(line for line in path.read_text().splitlines() if not line.startswith("--"))
            sql = db._adapt_sql_for_sqlite(sql).replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN")
            for statement in db._split_sql_statements(sql):
                self.connection.execute(statement)

    def _run(self, sql, params=None):
        values = tuple(str(value) if hasattr(value, "isoformat") else value for value in params or ())
        return self.connection.execute(sql.replace("%s", "?"), values)

    async def execute(self, sql, params=None):
        self._run(sql, params)

    async def execute_rowcount(self, sql, params=None):
        return self._run(sql, params).rowcount

    async def fetch_one(self, sql, params=None):
        return self._run(sql, params).fetchone()

    async def fetch_all(self, sql, params=None):
        return self._run(sql, params).fetchall()


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Company 7 (acme.com) and a set of fake websites, ``{url: (status, body)}``."""
    data = _Database()
    data.connection.execute("INSERT INTO companies VALUES (7, 0, 0)")
    companies = {7: {"id": 7, "archived": 0, "pending_approval": 0, "email_domains": ["acme.com"]}}
    sites: dict[str, tuple] = {}
    asked: list[str] = []
    addresses: dict[str, str] = {}
    syncs: list[bool] = []

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        asked.append(url)
        if url not in sites:
            if any(site.startswith(f"{request.url.scheme}://{request.url.host}/") for site in sites):
                return httpx.Response(404)
            raise httpx.ConnectError("no such site")
        code, body = sites[url]
        if code in (301, 302):
            return httpx.Response(code, headers={"location": body})
        return httpx.Response(code, content=body)

    async def get_company(company_id):
        return companies.get(company_id)

    monkeypatch.setattr(
        finder.httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    )
    monkeypatch.setattr(
        outbound_url_guard,
        "_resolve",
        lambda host: [host if host[0].isdigit() else addresses.get(host, "93.184.216.34")],
    )
    monkeypatch.setattr(company_repo, "get_company_by_id", get_company)
    monkeypatch.setattr(logos_repo, "db", data)
    monkeypatch.setattr(company_logo_files, "ROOT", tmp_path)
    monkeypatch.setattr(unifi_talk_contact_sync, "request_sync", lambda: syncs.append(True))

    class World:
        pass

    w = World()
    w.db, w.companies, w.sites, w.asked = data, companies, sites, asked
    w.addresses, w.syncs, w.root = addresses, syncs, tmp_path
    return w


@pytest.mark.asyncio
async def test_phone_icon_is_preferred_and_reaches_talk(world):
    world.sites.update({
        "https://acme.com/": (200, b'<base href="/a/"><link rel="shortcut icon" href="small.ico" sizes="16x16">'
                                   b'<link rel="icon" type="image/svg+xml" href="logo.svg">'
                                   b'<link rel="apple-touch-icon" sizes="180x180" href="phone.png">'),
        "https://acme.com/a/phone.png": (200, _icon()),
        "https://acme.com/a/small.ico": (200, _icon((16, 16), "ICO")),
    })
    assert await finder.find_icon(7) == "found"
    icon = await logos_repo.get(7, "icon")
    assert (icon["width"], icon["source_host"]) == (180, "acme.com")
    assert company_logo_files.logo_path(icon).is_file()
    assert world.syncs == [True]
    assert world.asked == ["https://acme.com/", "https://acme.com/a/phone.png"]
    assert await finder.find_icon(7) == "skipped"  # it has an icon now


@pytest.mark.asyncio
@pytest.mark.parametrize(("size", "fmt"), [((64, 64), "ICO"), ((64, 64), "GIF"), ((64, 64), "JPEG")])
async def test_favicon_on_www_is_used_when_the_page_declares_nothing(world, size, fmt):
    world.sites.update({
        "https://www.acme.com/": (403, b"no robots"),
        "https://www.acme.com/favicon.ico": (200, _icon(size, fmt)),
    })
    assert await finder.find_icon(7) == "found"
    assert (await logos_repo.get(7, "icon"))["source_host"] == "www.acme.com"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        _icon((32, 32), "ICO"),
        _icon((400, 100)),
        _icon(color=(255, 255, 255, 255)),  # white on transparent: invisible in Talk
        Image.new("L", (1, 1)).tobytes(),
        b"<html>Not found</html>",
        _icon()[:300],
        b"\0" * (2 * 1024 * 1024 + 1),
    ],
    ids=["small", "wide", "white", "junk", "html", "cut-off", "too-large"],
)
async def test_unsuitable_icons_are_not_saved(world, body):
    world.sites.update({"https://acme.com/": (200, b""), "https://acme.com/favicon.ico": (200, body)})
    assert await finder.find_icon(7) == "none"
    assert await logos_repo.get(7, "icon") is None
    assert not list(world.root.rglob("*.png")) and world.syncs == []


@pytest.mark.parametrize("kind", ["png", "bitmap"])
def test_ico_holding_a_huge_image_is_refused_before_it_is_unpacked(monkeypatch, kind):
    if kind == "png":
        image = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 13000, 13000)
    else:
        image = struct.pack("<IiiHHI", 40, 13000, -26000, 1, 32, 0)
    ico = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 64, 64, 0, 0, 1, 32, len(image), 22) + image
    monkeypatch.setattr(company_logo_files.Image, "open", lambda *a, **k: pytest.fail("opened"))
    assert company_logo_files.website_icon_edge(ico) is None


@pytest.mark.asyncio
async def test_other_peoples_logos_are_not_used(world):
    icon = _icon()
    world.sites.update({
        "https://acme.com/": (301, "https://www.facebook.com/acme"),
        "https://www.facebook.com/acme": (200, b""),
        "https://www.facebook.com/favicon.ico": (200, icon),
        "https://www.acme.com/": (200, b""),
        "https://www.acme.com/favicon.ico": (302, "https://www.acme.com/wp-includes/images/w-logo-blue-white-bg.png"),
        "https://www.acme.com/wp-includes/images/w-logo-blue-white-bg.png": (200, icon),
    })
    assert await finder.find_icon(7) == "none"


@pytest.mark.asyncio
async def test_internal_addresses_are_never_requested(world):
    icon = _icon()
    world.addresses.update({"acme.com": "10.0.0.5", "intranet.acme.com": "192.168.1.1"})
    world.sites.update({
        "https://acme.com/": (200, b""),
        "https://acme.com/favicon.ico": (200, icon),
        "https://www.acme.com/": (200, b'<link rel="icon" href="http://169.254.169.254/icon.png">'
                                       b'<link rel="icon" href="https://intranet.acme.com/icon.png">'),
        "https://www.acme.com/favicon.ico": (302, "http://127.0.0.1/icon.png"),
        "http://169.254.169.254/icon.png": (200, icon),
        "https://intranet.acme.com/icon.png": (200, icon),
        "http://127.0.0.1/icon.png": (200, icon),
    })
    assert await finder.find_icon(7) == "none"
    assert {httpx.URL(url).host for url in world.asked} == {"www.acme.com"}


def test_personal_and_invalid_domains_are_not_searched():
    assert finder.searchable_domains([
        "gmail.com", "Yahoo.com.au", "live.com.au", "bigpond.net.au", "me.com", "acme.onmicrosoft.com",
        "localhost", "10.0.0.1/x", "", "Acme.com", "acme.com", "homeme.com",
    ]) == ["acme.com", "homeme.com"]


@pytest.mark.asyncio
async def test_onboarded_client_uses_its_site_contacts_domains(world):
    world.companies[7]["email_domains"] = []
    assert await finder.find_icon(7, force=True) == "no_domains"
    world.db.connection.executescript(
        "INSERT INTO staff VALUES (1, 'owner@gmail.com'), (2, 'office@acme.com'), (3, 'billing@accountant.com');"
        "INSERT INTO company_site_profiles VALUES (10, 7, 1), (11, 7, 2);"
    )
    world.sites.update({"https://acme.com/": (200, b""), "https://acme.com/favicon.ico": (200, _icon())})
    world.companies[7]["pending_approval"] = 1
    assert await finder.find_icon(7) == "skipped"
    world.companies[7]["pending_approval"] = 0
    assert await finder.find_icon(7) == "found"


@pytest.mark.asyncio
async def test_searches_again_only_after_30_days_or_a_new_domain(world):
    assert await finder.find_icon(7) == "none"
    assert await finder.find_icon(7) == "skipped"
    assert await finder.find_icon(7, force=True) == "none"
    world.companies[7]["email_domains"] = ["acme.com", "acme.net"]
    assert await finder.find_icon(7) == "none"
    world.db.connection.execute("UPDATE company_icon_searches SET searched_at = '2020-01-01 00:00:00'")
    assert await finder.find_icon(7) == "none"
    assert await finder.find_icon(7) == "skipped"


@pytest.mark.asyncio
async def test_removed_icon_stays_removed_until_someone_asks(world):
    world.sites.update({"https://acme.com/": (200, b""), "https://acme.com/favicon.ico": (200, _icon())})
    assert await finder.find_icon(7) == "found"
    assert await finder.find_icon(7, force=True) == "found"  # replaces the found one
    assert len(list(world.root.rglob("*.png"))) == 1
    assert await company_logos.remove_logo(7, "icon") is True
    world.companies[7]["email_domains"] = ["acme.com", "acme.net"]
    assert await finder.find_icon(7) == "skipped"
    assert await logos_repo.list_companies_missing_icon() == []
    assert await finder.find_icon(7, force=True) == "found"


@pytest.mark.asyncio
async def test_uploaded_icon_is_never_replaced(world, monkeypatch):
    uploaded = {"storage_name": "mine.png", "width": 9, "height": 9, "size_bytes": 9, "content_hash": "h"}
    await logos_repo.save(7, "icon", **uploaded, uploaded_by=1)
    assert await finder.find_icon(7, force=True) == "skipped" and world.asked == []

    # Uploaded while the search was running, over nothing and over a found icon.
    await logos_repo.delete(7, "icon")
    for found_first in (False, True):
        if found_first:
            await logos_repo.delete(7, "icon")
            assert await logos_repo.save_found_icon(7, replacing=None, source_host="acme.com", **uploaded)

        async def search(_domains):
            await logos_repo.save(7, "icon", **uploaded, uploaded_by=1)
            return _icon(), "acme.com"

        monkeypatch.setattr(finder, "_search", search)
        assert await finder.find_icon(7, force=True) == "skipped"
        icon = await logos_repo.get(7, "icon")
        assert (icon["storage_name"], icon["source_host"]) == ("mine.png", None)
        assert not list(world.root.rglob("*.png"))


@pytest.mark.asyncio
async def test_nightly_search_covers_active_companies_and_survives_errors(world, monkeypatch):
    world.db.connection.execute("INSERT INTO companies VALUES (8, 1, 0), (9, 0, 1), (10, 0, 0), (11, NULL, NULL)")
    searched = []

    async def find_icon(company_id):
        searched.append(company_id)
        if company_id == 7:
            raise RuntimeError("boom")
        return "found"

    monkeypatch.setattr(finder, "find_icon", find_icon)
    assert (await finder.find_missing_icons())["found"] == 2
    assert searched == [7, 10, 11]


@pytest.mark.asyncio
async def test_slow_site_is_given_up_on(world, monkeypatch):
    monkeypatch.setattr(finder, "_SEARCH_SECONDS", 0.01)
    monkeypatch.setattr(finder, "_search", lambda _domains: asyncio.sleep(5))
    assert await finder.find_icon(7) == "none"


@pytest.mark.asyncio
async def test_api_reports_why_no_icon_was_saved(world, monkeypatch):
    records = []

    async def record(**values):
        records.append(values["action"])

    monkeypatch.setattr(companies_api.audit_service, "record", record)
    with pytest.raises(HTTPException) as caught:
        await companies_api.find_company_icon(7, None, None, {"id": 1})
    assert caught.value.status_code == 404 and "Upload one" in caught.value.detail and records == []
    world.sites.update({"https://acme.com/": (200, b""), "https://acme.com/favicon.ico": (200, _icon())})
    assert (await companies_api.find_company_icon(7, None, None, {"id": 1}))["source_host"] == "acme.com"
    assert records == ["company.logo.find"]
    await logos_repo.save(7, "icon", storage_name="m.png", width=9, height=9, size_bytes=9, content_hash="h", uploaded_by=1)
    with pytest.raises(HTTPException) as caught:
        await companies_api.find_company_icon(7, None, None, {"id": 1})
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_approving_an_onboarded_client_starts_a_search(monkeypatch):
    requested = []

    async def yes(*_args, **_kwargs):
        return True

    async def admin(_request):
        return {"id": 1}, None

    monkeypatch.setattr(routes, "_main", lambda: type("M", (), {"_require_super_admin_page": staticmethod(admin)}))
    monkeypatch.setattr(routes.onboarding_service, "approve_company", yes)
    monkeypatch.setattr(routes.audit_service, "record", yes)
    monkeypatch.setattr(finder, "request_search", requested.append)
    await routes.admin_approve_onboarded_company(7, None)
    assert requested == [7]


def test_migration_is_repeatable_and_the_nightly_job_is_scheduled():
    sql = MIGRATIONS[1].read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "ADD COLUMN IF NOT EXISTS source_host" in sql
    assert "CREATE TABLE IF NOT EXISTS company_icon_searches" in sql
    assert 'id="company-icon-search"' in Path("app/services/scheduler.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_large_home_page_is_read_as_far_as_the_limit(world):
    world.sites.update({
        "https://acme.com/": (200, b'<link rel="icon" href="/logo.png">' + b" " * (2 * 1024 * 1024)),
        "https://acme.com/logo.png": (200, _icon()),
    })
    assert await finder.find_icon(7) == "found"
