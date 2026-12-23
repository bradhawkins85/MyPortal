"""Tests for the subscriptions page view."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.core.database import db
from app.main import app, scheduler_service


@pytest.fixture(autouse=True)
def mock_startup(monkeypatch):
    async def fake_connect():
        return None

    async def fake_disconnect():
        return None

    async def fake_run_migrations():
        return None

    async def fake_start():
        return None

    async def fake_stop():
        return None

    async def fake_change_log_sync():
        return None

    async def fake_ensure_modules():
        return None

    async def fake_refresh_automations():
        return None

    async def fake_run_system_update(*, force_restart: bool = False):
        return None

    monkeypatch.setattr(db, "connect", fake_connect)
    monkeypatch.setattr(db, "disconnect", fake_disconnect)
    monkeypatch.setattr(db, "run_migrations", fake_run_migrations)
    monkeypatch.setattr(main_module.change_log_service, "sync_change_log_sources", fake_change_log_sync)
    monkeypatch.setattr(main_module.modules_service, "ensure_default_modules", fake_ensure_modules)
    monkeypatch.setattr(main_module.automations_service, "refresh_all_schedules", fake_refresh_automations)
    monkeypatch.setattr(scheduler_service, "start", fake_start)
    monkeypatch.setattr(scheduler_service, "stop", fake_stop)
    monkeypatch.setattr(scheduler_service, "run_system_update", fake_run_system_update)


@pytest.fixture(autouse=True)
def recurring_items(monkeypatch):
    """Recurring invoice items returned for the subscription end-date lookup."""
    items: list[dict] = []

    async def fake_list_items_for_company_ids(company_ids):
        return items

    from app.repositories import company_recurring_invoice_items as recurring_items_repo

    monkeypatch.setattr(
        recurring_items_repo,
        "list_items_for_company_ids",
        fake_list_items_for_company_ids,
    )
    return items


@pytest.fixture
def authorized_user_context(monkeypatch):
    """User with both can_manage_licenses and can_access_cart permissions."""
    user = {"id": 1, "email": "admin@example.com", "is_super_admin": False, "company_id": 10}
    membership = {
        "company_id": 10,
        "is_admin": True,
        "can_manage_licenses": True,
        "can_access_cart": True,
    }
    company = {"id": 10, "name": "Test Company"}

    async def fake_require_user(request):
        return user, None

    async def fake_get_user_company(user_id, company_id):
        return membership

    async def fake_get_company(company_id):
        return company

    async def fake_list_subscriptions(**kwargs):
        return [
            {
                "id": "sub-1",
                "customer_id": 10,
                "product_id": 1,
                "product_name": "Product A",
                "subscription_category_id": 1,
                "category_name": "Software",
                "start_date": date(2025, 1, 1),
                "end_date": date.today() + timedelta(days=14),
                "quantity": 5,
                "unit_price": "10.00",
                "prorated_price": None,
                "status": "active",
                "auto_renew": False,
                "created_at": None,
                "updated_at": None,
            }
        ]

    async def fake_pending_changes(subscription_ids):
        return {"sub-1": [{"id": "chg-1", "change_type": "decrease", "quantity_change": 1}]}

    async def fake_build_base_context(request, current_user, *, extra=None):
        context = {
            "request": request,
            "app_name": "MyPortal",
            "current_year": 2025,
            "current_user": current_user,
            "available_companies": [],
            "active_company": None,
            "active_company_id": membership["company_id"],
            "active_membership": membership,
            "csrf_token": "csrf-token",
            "cart_summary": {"item_count": 0, "total_quantity": 0, "subtotal": 0},
            "notification_unread_count": 0,
            "plausible_config": {"enabled": False},
            "module_enabled": {},
        }
        if extra:
            context.update(extra)
        return context

    monkeypatch.setattr(main_module, "_require_authenticated_user", fake_require_user)
    monkeypatch.setattr(main_module, "_build_base_context", fake_build_base_context)
    monkeypatch.setattr(main_module.user_company_repo, "get_user_company", fake_get_user_company)
    monkeypatch.setattr(main_module.company_repo, "get_company_by_id", fake_get_company)

    # Mock the subscriptions repository
    from app.repositories import subscriptions as subscriptions_repo
    from app.repositories import subscription_change_requests as change_requests_repo
    monkeypatch.setattr(subscriptions_repo, "list_subscriptions", fake_list_subscriptions)
    monkeypatch.setattr(
        change_requests_repo,
        "list_pending_changes_for_subscriptions",
        fake_pending_changes,
    )

    yield


@pytest.fixture
def super_admin_user_context(monkeypatch):
    """Super admin user context."""
    user = {"id": 1, "email": "superadmin@example.com", "is_super_admin": True, "company_id": 10}
    membership = {
        "company_id": 10,
        "is_admin": True,
        "can_manage_licenses": True,
        "can_access_cart": True,
    }
    company = {"id": 10, "name": "Test Company"}

    async def fake_require_user(request):
        return user, None

    async def fake_get_user_company(user_id, company_id):
        return membership

    async def fake_get_company(company_id):
        return company

    async def fake_list_subscriptions(**kwargs):
        return [
            {
                "id": "sub-1",
                "customer_id": 10,
                "product_id": 1,
                "product_name": "Product A",
                "subscription_category_id": 1,
                "category_name": "Software",
                "start_date": date(2025, 1, 1),
                "end_date": date.today() + timedelta(days=14),
                "quantity": 5,
                "unit_price": "10.00",
                "prorated_price": None,
                "status": "active",
                "auto_renew": False,
                "created_at": None,
                "updated_at": None,
            }
        ]

    async def fake_pending_changes(subscription_ids):
        return {"sub-1": [{"id": "chg-1", "change_type": "decrease", "quantity_change": 1}]}

    async def fake_build_base_context(request, current_user, *, extra=None):
        context = {
            "request": request,
            "app_name": "MyPortal",
            "current_year": 2025,
            "current_user": current_user,
            "available_companies": [],
            "active_company": None,
            "active_company_id": membership["company_id"],
            "active_membership": membership,
            "csrf_token": "csrf-token",
            "cart_summary": {"item_count": 0, "total_quantity": 0, "subtotal": 0},
            "notification_unread_count": 0,
            "plausible_config": {"enabled": False},
            "module_enabled": {},
        }
        if extra:
            context.update(extra)
        return context

    monkeypatch.setattr(main_module, "_require_authenticated_user", fake_require_user)
    monkeypatch.setattr(main_module, "_build_base_context", fake_build_base_context)
    monkeypatch.setattr(main_module.user_company_repo, "get_user_company", fake_get_user_company)
    monkeypatch.setattr(main_module.company_repo, "get_company_by_id", fake_get_company)

    # Mock the subscriptions repository
    from app.repositories import subscriptions as subscriptions_repo
    from app.repositories import subscription_change_requests as change_requests_repo
    monkeypatch.setattr(subscriptions_repo, "list_subscriptions", fake_list_subscriptions)
    monkeypatch.setattr(
        change_requests_repo,
        "list_pending_changes_for_subscriptions",
        fake_pending_changes,
    )

    yield


@pytest.fixture
def unauthorized_user_context(monkeypatch):
    """User without required permissions."""
    user = {"id": 2, "email": "user@example.com", "is_super_admin": False, "company_id": 10}
    membership = {
        "company_id": 10,
        "is_admin": False,
        "can_manage_licenses": False,
        "can_access_cart": False,
    }

    async def fake_require_user(request):
        return user, None

    async def fake_get_user_company(user_id, company_id):
        return membership

    async def fake_build_base_context(request, current_user, *, extra=None):
        context = {
            "request": request,
            "app_name": "MyPortal",
            "current_year": 2025,
            "current_user": current_user,
            "available_companies": [],
            "active_company": None,
            "active_company_id": membership["company_id"],
            "active_membership": membership,
            "csrf_token": "csrf-token",
            "cart_summary": {"item_count": 0, "total_quantity": 0, "subtotal": 0},
            "notification_unread_count": 0,
            "plausible_config": {"enabled": False},
            "module_enabled": {},
        }
        if extra:
            context.update(extra)
        return context

    monkeypatch.setattr(main_module, "_require_authenticated_user", fake_require_user)
    monkeypatch.setattr(main_module, "_build_base_context", fake_build_base_context)
    monkeypatch.setattr(main_module.user_company_repo, "get_user_company", fake_get_user_company)

    yield


def test_subscriptions_page_requires_both_permissions(authorized_user_context):
    """Test that subscriptions page renders with proper permissions."""
    with TestClient(app) as client:
        response = client.get("/subscriptions")

    assert response.status_code == 200
    html = response.text
    assert "All subscriptions" in html
    assert "Product A" in html
    # Check for the new button text (we changed from "Request change" to "Add licenses" and "Request decrease")
    assert ("Add licences" in html or "Request fewer licences" in html)


def test_subscriptions_page_shows_dollar_sign_for_unit_price(authorized_user_context):
    """Test that subscriptions page displays unit price with dollar sign, not pound or euro symbols."""
    with TestClient(app) as client:
        response = client.get("/subscriptions")

    assert response.status_code == 200
    html = response.text
    # Check that the unit price is displayed with a dollar sign
    assert "$10.00" in html or ">$10.00<" in html
    # Ensure pound and euro symbols are not used for unit price
    assert "£10.00" not in html
    assert "€10.00" not in html


def test_subscriptions_page_redirects_without_permissions(unauthorized_user_context):
    """Test that subscriptions page redirects users without permissions."""
    with TestClient(app) as client:
        response = client.get("/subscriptions", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_subscriptions_menu_item_shown_with_permissions(authorized_user_context, monkeypatch):
    """Test that subscriptions menu item appears for authorized users."""
    # Mock database calls needed for home page
    async def fake_overview(request, current_user):
        return {"unread_notifications": 0}
    
    monkeypatch.setattr(main_module, "_build_consolidated_overview", fake_overview)
    
    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    html = response.text
    assert 'href="/subscriptions"' in html
    assert "Subscriptions" in html


def test_subscriptions_menu_item_hidden_without_permissions(unauthorized_user_context, monkeypatch):
    """Test that subscriptions menu item is hidden for unauthorized users."""
    # Mock database calls needed for home page
    async def fake_overview(request, current_user):
        return {"unread_notifications": 0}
    
    monkeypatch.setattr(main_module, "_build_consolidated_overview", fake_overview)
    
    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    html = response.text
    assert 'href="/subscriptions"' not in html


def test_subscriptions_page_shows_delete_button_for_super_admin(super_admin_user_context):
    """Test that super admins see a delete button on the subscriptions page."""
    with TestClient(app) as client:
        response = client.get("/subscriptions")

    assert response.status_code == 200
    html = response.text
    assert 'data-subscription-delete="sub-1"' in html
    assert "Delete" in html


def test_subscriptions_page_hides_delete_button_for_regular_admin(authorized_user_context):
    """Test that regular admins do not see a delete button on the subscriptions page."""
    with TestClient(app) as client:
        response = client.get("/subscriptions")

    assert response.status_code == 200
    html = response.text
    assert 'data-subscription-delete=' not in html


def test_subscriptions_page_shows_forecast_and_risk_summary(authorized_user_context):
    with TestClient(app) as client:
        response = client.get("/subscriptions")

    assert response.status_code == 200
    html = response.text
    assert "Renewal forecast" in html
    assert "Projected 90-day renewal revenue" in html
    assert "Accounts needing attention" in html
    assert 'class="stat-strip"' in html
    assert html.count('class="stat-strip__stat ') == 4
    assert 'class="stat-cards"' not in html
    assert "High risk" in html
    assert "Pending decrease requests indicate a planned contraction." in html


def _categorised_subscription(sub_id, name, **overrides):
    base = {
        "id": sub_id,
        "customer_id": 10,
        "product_id": 1,
        "product_name": name,
        "subscription_category_id": None,
        "category_name": None,
        "product_category_id": None,
        "product_category_name": None,
        "start_date": date(2025, 1, 1),
        "end_date": date.today() + timedelta(days=200),
        "quantity": 1,
        "unit_price": "10.00",
        "prorated_price": None,
        "status": "active",
        "auto_renew": True,
        "created_at": None,
        "updated_at": None,
    }
    base.update(overrides)
    return base


@pytest.fixture
def categorised_subscriptions(authorized_user_context, monkeypatch):
    from app.repositories import subscriptions as subscriptions_repo

    subs = [
        _categorised_subscription(
            "sub-m365", "Microsoft 365 Business",
            product_category_id=2, product_category_name="Microsoft 365",
            subscription_category_id=2, category_name="Microsoft 365",
        ),
        # Product now sits in Security; the stale category on the
        # subscription row must not decide where it is listed.
        _categorised_subscription(
            "sub-edr", "Endpoint Protection",
            product_category_id=3, product_category_name="Security",
            subscription_category_id=2, category_name="Microsoft 365",
        ),
        _categorised_subscription(
            "sub-ext", "External Backup",
            subscription_category_id=3, category_name="Security",
        ),
        _categorised_subscription("sub-none", "Loose Licence"),
    ]

    async def fake_list_subscriptions(**kwargs):
        return [dict(sub) for sub in subs]

    async def fake_pending_changes(subscription_ids):
        return {}

    from app.repositories import subscription_change_requests as change_requests_repo

    monkeypatch.setattr(subscriptions_repo, "list_subscriptions", fake_list_subscriptions)
    monkeypatch.setattr(
        change_requests_repo, "list_pending_changes_for_subscriptions", fake_pending_changes
    )
    yield


def test_subscriptions_page_lists_category_subpages(categorised_subscriptions):
    with TestClient(app) as client:
        response = client.get("/subscriptions")

    assert response.status_code == 200
    html = response.text
    assert 'aria-label="Subscription categories"' in html
    assert 'href="/subscriptions?category=2"' in html
    assert 'href="/subscriptions?category=3"' in html
    assert 'href="/subscriptions?category=uncategorised"' in html
    # All subscriptions are shown on the overview page.
    for name in ("Microsoft 365 Business", "Endpoint Protection", "External Backup", "Loose Licence"):
        assert name in html
    # Categories sort by name, with Uncategorised last.
    assert html.index(">Microsoft 365</span>") < html.index(">Security</span>") < html.index(">Uncategorised</span>")


def test_subscriptions_category_subpage_uses_product_category(categorised_subscriptions):
    with TestClient(app) as client:
        response = client.get("/subscriptions?category=3")

    assert response.status_code == 200
    html = response.text
    assert "Endpoint Protection" in html
    assert "External Backup" in html
    assert "Microsoft 365 Business" not in html
    assert "Loose Licence" not in html
    assert 'id="subscription-list-heading">Security</h2>' in html
    assert 'href="/subscriptions?category=3" aria-current="page"' in html


def test_subscriptions_uncategorised_subpage(categorised_subscriptions):
    with TestClient(app) as client:
        response = client.get("/subscriptions?category=uncategorised")

    assert response.status_code == 200
    html = response.text
    assert "Loose Licence" in html
    assert "Endpoint Protection" not in html


def test_subscriptions_unknown_category_redirects_to_all(categorised_subscriptions):
    with TestClient(app) as client:
        response = client.get("/subscriptions?category=999", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/subscriptions"


def _end_date_cell(html: str) -> str:
    marker = 'data-column="end_date"'
    start = html.index(marker)
    return html[start : html.index("</td>", start)]


def test_subscriptions_page_shows_end_date_set_on_recurring_item(
    authorized_user_context, recurring_items
):
    recurring_items.append(
        {"company_id": 10, "product_code": "SKU-A", "active": 1, "end_date": date(2027, 3, 31)}
    )
    from app.repositories import subscriptions as subscriptions_repo

    original = subscriptions_repo.list_subscriptions

    async def with_sku(**kwargs):
        rows = await original(**kwargs)
        return [{**row, "product_sku": "sku-a ", "auto_renew": True} for row in rows]

    subscriptions_repo.list_subscriptions = with_sku
    try:
        with TestClient(app) as client:
            response = client.get("/subscriptions")
    finally:
        subscriptions_repo.list_subscriptions = original

    assert response.status_code == 200
    assert "2027-03-31" in _end_date_cell(response.text)
