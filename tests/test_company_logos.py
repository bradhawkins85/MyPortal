"""Company banner and icon images: validation, storage, access and the edit page."""

import sqlite3
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile
from PIL import Image, ImageFile
from starlette.datastructures import Headers

from app.api.routes import companies as companies_api
from app.core.database import db
from app.repositories import company_logos as logos_repo
from app.repositories import user_companies as user_company_repo
from app.services import company_logo_files, company_logos, unifi_talk_contact_sync

MIGRATION = Path("migrations/681_company_logos.sql")


def _image(size=(400, 200), fmt="PNG", mode="RGBA", color=(255, 0, 0, 255)) -> bytes:
    out = BytesIO()
    Image.new(mode, size, color[: len(mode)]).save(out, fmt)
    return out.getvalue()


def _upload(data: bytes, name="logo.png", content_type="image/png") -> UploadFile:
    return UploadFile(BytesIO(data), filename=name, headers=Headers({"content-type": content_type}))


@pytest.fixture
def store(monkeypatch, tmp_path):
    rows: dict[tuple[int, str], dict] = {}
    syncs: list[bool] = []

    async def get(company_id, kind):
        return rows.get((company_id, kind))

    async def save(company_id, kind, **values):
        rows[(company_id, kind)] = {"company_id": company_id, "kind": kind, **values}
        return rows[(company_id, kind)]

    async def delete(company_id, kind):
        rows.pop((company_id, kind), None)

    async def mark_icon_removed(company_id):
        removed.append(company_id)

    removed: list[int] = []
    for name, fn in {"get": get, "save": save, "delete": delete, "mark_icon_removed": mark_icon_removed}.items():
        monkeypatch.setattr(logos_repo, name, fn)
    monkeypatch.setattr(company_logo_files, "ROOT", tmp_path)
    monkeypatch.setattr(unifi_talk_contact_sync, "request_sync", lambda: syncs.append(True))
    return {"rows": rows, "syncs": syncs, "root": tmp_path, "removed": removed}


@pytest.mark.asyncio
async def test_icon_is_padded_to_a_square_without_cropping(store):
    row = await company_logos.save_logo(7, "icon", _upload(_image((400, 200))), user_id=1)
    assert (row["width"], row["height"]) == (400, 400)
    with Image.open(company_logo_files.logo_path(row)) as image:
        assert image.format == "PNG"
        assert image.getpixel((200, 10))[3] == 0  # padding is transparent
        assert image.getpixel((0, 200)) == (255, 0, 0, 255)
        assert image.getpixel((399, 200)) == (255, 0, 0, 255)
    assert store["syncs"] == [True]


@pytest.mark.asyncio
async def test_banner_keeps_its_shape_and_does_not_sync_talk(store):
    row = await company_logos.save_logo(7, "banner", _upload(_image((3200, 800), "JPEG", "RGB")), user_id=1)
    assert (row["width"], row["height"]) == (1600, 400)
    assert store["syncs"] == []


@pytest.mark.asyncio
async def test_replacing_and_removing_delete_the_old_file(store):
    first = await company_logos.save_logo(7, "icon", _upload(_image()), user_id=1)
    old = company_logo_files.logo_path(first)
    second = await company_logos.save_logo(7, "icon", _upload(_image((50, 50))), user_id=1)
    assert not old.exists() and company_logo_files.logo_path(second).exists()
    assert await company_logos.remove_logo(7, "icon") is True
    assert not list(store["root"].rglob("*.png"))
    assert await company_logos.remove_logo(7, "icon") is False
    assert store["removed"] == [7]
    assert store["syncs"] == [True, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", 415),
        (b"", 415),
        (_image()[:60], 415),
        (_image(fmt="GIF", mode="RGB"), 415),
        (_image((8, 8)), 400),
        (_image((9000, 9000), mode="L", color=(0,)), 413),
        (b"x" * (5 * 1024 * 1024 + 1), 413),
    ],
)
async def test_unsuitable_files_are_refused(store, data, code):
    with pytest.raises(HTTPException) as caught:
        await company_logos.save_logo(7, "icon", _upload(data), user_id=1)
    assert caught.value.status_code == code
    assert store["rows"] == {} and not list(store["root"].rglob("*.png"))


@pytest.mark.asyncio
async def test_trailing_active_content_is_not_kept(store):
    payload = _image() + b"<script>alert(1)</script>"
    row = await company_logos.save_logo(7, "icon", _upload(payload, "x.html", "text/html"), user_id=1)
    assert b"<script>" not in company_logo_files.logo_path(row).read_bytes()


@pytest.mark.asyncio
async def test_talk_picture_is_300px_and_flattened_on_white(store):
    row = await company_logos.save_logo(7, "icon", _upload(_image((400, 200))), user_id=1)
    with Image.open(BytesIO(await company_logo_files.talk_picture(7, row["storage_name"]))) as image:
        assert (image.format, image.mode, image.size) == ("PNG", "RGB", (300, 300))
        assert image.getpixel((150, 5)) == (255, 255, 255)
        assert image.getpixel((150, 150)) == (255, 0, 0)


def test_stored_names_cannot_leave_the_company_folder():
    for name in ("../8/icon-a.png", "/etc/passwd", ""):
        with pytest.raises(HTTPException):
            company_logo_files.logo_path({"company_id": 7, "storage_name": name})


@pytest.mark.asyncio
async def test_only_people_with_access_to_the_company_see_its_logo(store, monkeypatch):
    await company_logos.save_logo(7, "icon", _upload(_image()), user_id=1)

    async def get_user_company(user_id, company_id):
        return {"company_id": 7} if (user_id, company_id) == (2, 7) else None

    monkeypatch.setattr(user_company_repo, "get_user_company", get_user_company)

    async def fetch(user, kind="icon"):
        return await companies_api.get_company_logo(7, kind, None, user)

    for user in ({"id": 1, "is_super_admin": True}, {"id": 2}):
        response = await fetch(user)
        assert response.media_type == "image/png"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"].startswith("private")
    for args in (({"id": 3},), ({"id": 2}, "banner")):
        with pytest.raises(HTTPException) as caught:
            await fetch(*args)
        assert caught.value.status_code == 404


def test_migration_runs_twice_on_sqlite_and_allows_one_image_per_kind():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE companies (id INTEGER PRIMARY KEY)")
    for statement in db._split_sql_statements(
        db._adapt_sql_for_sqlite(sql.split("ALTER TABLE", 1)[0]) * 2
    ):
        connection.execute(statement)
    insert = (
        "INSERT INTO company_logos (company_id, kind, storage_name, width, height, size_bytes, content_hash) "
        "VALUES (1, ?, 'a', 1, 1, 1, 'h')"
    )
    connection.execute(insert, ("icon",))
    connection.execute(insert, ("banner",))
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(insert, ("icon",))
    for column in ("avatar_hash", "avatar_filename"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql


def test_routes_are_registered():
    import app.main  # noqa: F401  (resolves the handlers' late imports)
    from app.features.companies.admin_routes import router as admin_router

    paths = {
        (route.path, method)
        for router in (admin_router, companies_api.router)
        for route in router.routes
        for method in getattr(route, "methods", ())
    }
    assert {
        ("/admin/companies/{company_id}/logos/{kind}", "POST"),
        ("/admin/companies/{company_id}/logos/{kind}/delete", "POST"),
        ("/admin/companies/{company_id}/logos/icon/find", "POST"),
        ("/api/companies/{company_id}/logos/icon/find", "POST"),
        ("/api/companies/{company_id}/logos", "GET"),
        ("/api/companies/{company_id}/logos/{kind}", "GET"),
        ("/api/companies/{company_id}/logos/{kind}", "PUT"),
        ("/api/companies/{company_id}/logos/{kind}", "DELETE"),
    } <= paths


def test_icon_macro_shows_the_image_or_the_initials():
    from jinja2 import Environment, FileSystemLoader

    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
    macro = env.get_template("macros/company_logo.html").module.company_icon
    assert ">AW<" in macro({"id": 7, "name": "Acme Widgets Pty"}, None)
    html = macro({"id": 7, "name": "Acme"}, {"content_hash": "abc"})
    assert 'src="/api/companies/7/logos/icon?v=abc"' in html


def _photo(fmt: str) -> bytes:
    out = BytesIO()
    Image.effect_noise((300, 300), 80).convert("RGB").save(out, fmt)
    return out.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("tolerant", [False, True], ids=["strict", "after-weasyprint"])
@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
async def test_cut_off_images_are_refused_even_once_weasyprint_is_loaded(store, monkeypatch, fmt, tolerant):
    # WeasyPrint sets this for the whole process when it is first imported.
    monkeypatch.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", tolerant)
    photo = _photo(fmt)
    for length in (60, len(photo) // 2, len(photo) - 20):
        with pytest.raises(HTTPException) as caught:
            await company_logos.save_logo(7, "icon", _upload(photo[:length]), user_id=1)
        assert caught.value.status_code == 415
    assert await company_logos.save_logo(7, "icon", _upload(photo), user_id=1)
