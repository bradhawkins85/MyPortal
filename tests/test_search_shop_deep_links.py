from pathlib import Path


def test_shop_links_open_the_product_and_package_modals() -> None:
    shop_script = Path("app/static/js/shop.js").read_text(encoding="utf-8")
    packages_script = Path("app/static/js/shop_packages.js").read_text(encoding="utf-8")
    packages_template = Path("app/templates/shop/packages.html").read_text(encoding="utf-8")

    assert "get('product')" in shop_script
    assert "openProductDetails(requestedProductId)" in shop_script
    assert 'id="package-details-modal"' in packages_template
    assert "get('package')" in packages_script
    assert "renderPackageDetails(pkg)" in packages_script
