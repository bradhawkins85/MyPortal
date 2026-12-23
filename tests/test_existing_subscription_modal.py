from pathlib import Path


TEMPLATE = Path("app/templates/subscriptions/index.html").read_text(encoding="utf-8")
SCRIPT = Path("app/static/js/customer_subscriptions.js").read_text(encoding="utf-8")


def test_super_admin_existing_subscription_action_is_on_portal_page():
    action_block = TEMPLATE[
        TEMPLATE.index("{% block header_actions %}") : TEMPLATE.index(
            "{% endblock %}", TEMPLATE.index("{% block header_actions %}")
        )
    ]

    assert "{% if is_super_admin %}" in action_block
    assert "data-open-existing-subscription" in action_block
    assert "Add existing subscription" in action_block


def test_existing_subscription_modal_has_all_api_fields():
    modal_start = TEMPLATE.index('id="existing-subscription-dialog"')
    modal = TEMPLATE[modal_start : TEMPLATE.index("</form>", modal_start)]

    for field in ("customerId", "productId", "startDate", "quantity", "autoRenew"):
        assert f'name="{field}"' in modal
    assert "creation_products" in modal


def test_existing_subscription_modal_uses_active_company():
    modal_start = TEMPLATE.index('id="existing-subscription-dialog"')
    modal = TEMPLATE[modal_start : TEMPLATE.index("</form>", modal_start)]

    assert "creation_companies" not in modal
    assert 'id="existing-customer"' not in modal
    assert 'type="hidden" name="customerId" value="{{ company.id' in modal
    assert "company.name" in modal


def test_existing_subscription_modal_calls_existing_api_with_csrf():
    assert "fetch('/api/v1/subscriptions'" in SCRIPT
    assert "'X-CSRF-Token': csrfToken || ''" in SCRIPT
    assert "credentials: 'include'" in SCRIPT
    assert "showExistingErrors" in SCRIPT
    assert "Subscription added." in SCRIPT
