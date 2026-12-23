"""The shop stays light enough to browse over a slow connection."""

import asyncio
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader
from PIL import Image
from starlette.requests import Request

from app import main
from app.core.config import get_settings
from app.features.shop import handlers
from app.repositories import subscription_categories as subscription_categories_repo
from app.security.cache_control import CacheControlMiddleware
from app.services import product_images

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"


def _picture(path: Path, size=(1600, 1200), mode="RGB", **options) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    noise = Image.effect_noise(size, 80).convert(mode)
    noise.save(path, **options)
    return path


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    root = tmp_path / "private_uploads"
    monkeypatch.setattr(main, "_private_uploads_path", root)
    monkeypatch.setattr(main, "_require_authenticated_user", AsyncMock(
        return_value=({"id": 1, "company_id": 5}, None)))
    access = AsyncMock()
    monkeypatch.setattr(main, "_require_shop_image_access", access)
    return root, access


@pytest.mark.asyncio
@pytest.mark.parametrize("name,mode", [("a.jpg", "RGB"), ("b.png", "RGBA"), ("c.png", "P"), ("d.gif", "P"), ("e.jpg", "CMYK")])
async def test_thumbnail_is_small_and_reused(uploads, name, mode):
    root, _ = uploads
    original = _picture(root / "shop" / name, mode=mode)

    response = await main.serve_private_upload(f"shop/{name}", request=None, size="thumb")

    assert response.media_type == "image/webp"
    assert response.headers["cache-control"] == "private, max-age=86400"
    assert response.headers["x-content-type-options"] == "nosniff"
    thumbnail = Path(response.path)
    with Image.open(thumbnail) as image:
        assert image.size == (400, 300)
    assert thumbnail.stat().st_size < original.stat().st_size / 5
    made = thumbnail.stat().st_mtime_ns
    again = await main.serve_private_upload(f"shop/{name}", request=None, size="thumb")
    assert Path(again.path).stat().st_mtime_ns == made
    assert [entry.name for entry in thumbnail.parent.iterdir()] == [thumbnail.name]


@pytest.mark.asyncio
async def test_full_picture_is_unchanged(uploads):
    root, _ = uploads
    original = _picture(root / "shop" / "a.jpg")
    response = await main.serve_private_upload("shop/a.jpg", request=None)
    assert Path(response.path) == original
    assert response.media_type == "image/jpeg"


@pytest.mark.asyncio
async def test_thumbnail_needs_the_same_access(uploads):
    root, access = uploads
    _picture(root / "shop" / "a.jpg")
    await main.serve_private_upload("shop/a.jpg", request=None, size="thumb")
    access.side_effect = HTTPException(status_code=404)
    with pytest.raises(HTTPException):
        await main.serve_private_upload("shop/a.jpg", request=None, size="thumb")
    stored = next((root / "shop-thumbnails").iterdir())
    with pytest.raises(HTTPException) as error:
        await main.serve_private_upload(f"shop-thumbnails/{stored.name}", request=None)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_unreadable_and_tiny_pictures_use_the_original(uploads):
    root, _ = uploads
    broken = root / "shop" / "broken.jpg"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not a picture" * 5000)
    tiny = _picture(root / "shop" / "tiny.png", size=(40, 40))
    for path in (broken, tiny):
        response = await main.serve_private_upload(f"shop/{path.name}", request=None, size="thumb")
        assert Path(response.path) == path


@pytest.mark.asyncio
async def test_simultaneous_requests_all_get_a_whole_thumbnail(uploads):
    root, _ = uploads
    original = _picture(root / "shop" / "a.png")
    paths = await asyncio.gather(*(product_images.thumbnail(original, root) for _ in range(8)))
    assert len(set(paths)) == 1
    with Image.open(BytesIO(paths[0].read_bytes())) as image:
        image.load()


def test_browser_keeps_product_pictures_but_shared_caches_do_not(monkeypatch):
    monkeypatch.setenv("DISABLE_CACHING", "true")
    get_settings.cache_clear()
    try:
        app = FastAPI()
        app.add_middleware(CacheControlMiddleware, private_cache_paths=("/uploads/shop/",))

        def answer(value):
            async def endpoint():
                from starlette.responses import Response
                return Response("x", headers={"Cache-Control": value} if value else {})
            return endpoint

        app.get("/uploads/shop/a.jpg")(answer("private, max-age=86400"))
        app.get("/uploads/shop/public.jpg")(answer("public, max-age=86400"))
        app.get("/uploads/shop/none.jpg")(answer(None))
        app.get("/other")(answer("private, max-age=86400"))
        client = TestClient(app)
        assert client.get("/uploads/shop/a.jpg").headers["cache-control"] == "private, max-age=86400"
        for path in ("/uploads/shop/public.jpg", "/uploads/shop/none.jpg", "/uploads/shop/missing", "/other"):
            assert "no-store" in client.get(path).headers["cache-control"], path
    finally:
        get_settings.cache_clear()


def test_portal_lets_browsers_keep_product_pictures():
    options = next(item.kwargs for item in main.app.user_middleware if item.cls is CacheControlMiddleware)
    assert options["private_cache_paths"] == ("/uploads/shop/",)


def test_lists_use_thumbnails():
    macros = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True).get_template(
        "partials/product_image.html").module
    assert str(macros.thumbnail_url("/uploads/shop/a.jpg")) == "/uploads/shop/a.jpg?size=thumb"
    assert str(macros.thumbnail_url("https://example.com/a.jpg")) == "https://example.com/a.jpg"
    assert str(macros.thumbnail_url("uploads/shop/a.jpg")) == "uploads/shop/a.jpg"
    for name in ("shop/index.html", "shop/cart.html", "admin/shop.html", "admin/shop_optional_accessories.html"):
        source = (TEMPLATES / name).read_text()
        assert 'src="{{ thumbnail_url(' in source, name
        assert "image_url }}\" alt" not in source, name


def test_page_carries_no_second_copy_of_the_catalogue():
    assert "products | tojson" not in (TEMPLATES / "shop/index.html").read_text()


@pytest.mark.asyncio
async def test_front_page_reads_the_catalogue_once(monkeypatch):
    monkeypatch.setattr(main, "_load_company_section_context", AsyncMock(
        return_value=({"id": 9}, {}, {"id": 5, "is_vip": 0}, 5, None)))
    monkeypatch.setattr(main.shop_repo, "list_categories", AsyncMock(
        return_value=[{"id": 1, "name": "Docks", "children": []}]))
    listing = AsyncMock(return_value=[
        {"id": 1, "name": "Dock", "price": "10.00", "vip_price": None, "category_id": 1, "image_url": "/uploads/shop/a.jpg"}])
    monkeypatch.setattr(main.shop_repo, "list_products_summary", listing)
    monkeypatch.setattr(main.shop_service, "is_price_below_dbp_threshold", lambda *a, **k: False)
    monkeypatch.setattr(main.subscriptions_repo, "get_active_subscription_product_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(subscription_categories_repo, "list_categories", AsyncMock(return_value=[]))
    render = AsyncMock(return_value="ok")
    monkeypatch.setattr(main, "_render_template", render)

    await handlers.shop_page(Request({"type": "http", "method": "GET", "path": "/shop", "headers": []}), page=1, page_size=2)

    assert listing.await_count == 1
    extra = render.await_args.kwargs["extra"]
    assert [card["image_url"] for card in extra["category_cards"]] == ["/uploads/shop/a.jpg"]


def _paged_shop(monkeypatch, count=120):
    monkeypatch.setattr(main, "_load_company_section_context", AsyncMock(
        return_value=({"id": 9}, {}, {"id": 5, "is_vip": 0}, 5, None)))
    monkeypatch.setattr(main.shop_repo, "list_categories", AsyncMock(
        return_value=[{"id": 7, "name": "Docks", "children": []}]))
    monkeypatch.setattr(main.shop_repo, "get_category_descendants", AsyncMock(return_value=[7]))
    monkeypatch.setattr(main.shop_repo, "list_products_summary", AsyncMock(return_value=[
        {"id": n, "name": f"Dock {n:03d}", "price": "10.00", "vip_price": None, "category_id": 7, "stock": 3}
        for n in range(1, count + 1)]))
    monkeypatch.setattr(main.shop_service, "is_price_below_dbp_threshold", lambda *a, **k: False)
    monkeypatch.setattr(main.subscriptions_repo, "get_active_subscription_product_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(subscription_categories_repo, "list_categories", AsyncMock(return_value=[]))
    render = AsyncMock(return_value="ok")
    monkeypatch.setattr(main, "_render_template", render)
    return render


@pytest.mark.asyncio
async def test_long_lists_are_paged_and_links_keep_the_view(monkeypatch):
    render = _paged_shop(monkeypatch)
    request = Request({"type": "http", "method": "GET", "path": "/shop", "headers": []})

    seen = []
    for number in (1, 2, 3):
        await handlers.shop_page(request, category="7", q="dock & co", show_out_of_stock=True, page=number)
        extra = render.await_args.kwargs["extra"]
        seen += [product["id"] for product in extra["products"]]
    assert extra["total_pages"] == 3
    assert seen == list(range(1, 121))
    assert extra["paging_url"] == "?category=7&q=dock+%26+co&showOutOfStock=1"

    await handlers.shop_page(request, category="subscriptions", subscription_type=4, show_out_of_stock=False)
    assert render.await_args.kwargs["extra"]["paging_url"] == "?category=subscriptions&subscriptionType=4"
    await handlers.shop_page(request, q="dock", show_out_of_stock=False, page_size=24)
    assert render.await_args.kwargs["extra"]["paging_url"] == "?q=dock&pageSize=24"


def test_shop_shows_page_links_only_for_product_lists():
    source = (TEMPLATES / "shop/index.html").read_text()
    links = source.index("{{ pagination(page, total_pages, base_url=paging_url) }}")
    assert source.index("{% for product in products %}") < links
    assert source.index("shop-card-grid--categories") < source.index("{% for product in products %}")


@pytest.mark.asyncio
async def test_subscriptions_link_lists_subscriptions(monkeypatch):
    render = _paged_shop(monkeypatch, count=2)
    main.shop_repo.list_products_summary.return_value += [
        {"id": 10 + n, "name": f"Plan {n}", "price": 0, "stock": 0, "category_id": None,
         "subscription_category_id": n, "price_monthly_commitment": "12.00"} for n in (1, 2)]
    request = Request({"type": "http", "method": "GET", "path": "/shop", "headers": []})

    await handlers.shop_page(request, category="subscriptions", subscription_type=None)
    extra = render.await_args.kwargs["extra"]
    assert extra["showing_category_cards"] is False
    assert [product["id"] for product in extra["products"]] == [11, 12]
    assert extra["total_count"] == 2

    await handlers.shop_page(request, category="subscriptions", subscription_type=2)
    assert [product["id"] for product in render.await_args.kwargs["extra"]["products"]] == [12]
