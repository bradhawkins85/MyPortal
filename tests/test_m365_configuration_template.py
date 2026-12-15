from pathlib import Path

from jinja2 import Environment, FileSystemLoader


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = ROOT / "app" / "templates" / "m365" / "index.html"


def test_m365_configuration_template_compiles() -> None:
    environment = Environment(loader=FileSystemLoader(ROOT / "app" / "templates"))

    environment.get_template("m365/index.html")


def test_m365_configuration_uses_the_settings_workspace() -> None:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")

    assert "data-ae-workspace" in source and "asset_edit_sections.js" in source
    for key in ("overview", "setup", "credentials", "provisioning", "permissions", "sync", "signatures"):
        assert f'data-ae-section="{key}"' in source, key
    assert "Connection overview" in source
    assert "Guided tenant setup" in source
    assert "Advanced provisioning credentials" in source
    assert "Verify and activate connection" in source
    assert 'action="/m365/connection/complete"' in source
    assert "Successful sync jobs do not complete this setup step" in source
    assert source.count("{{ credential.tenant_id") == 1
    assert source.count("{{ credential.client_id") == 1


def test_m365_sensitive_actions_retain_csrf_and_safe_secret_fields() -> None:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")

    assert source.count('name="_csrf"') >= 4
    assert source.count('autocomplete="new-password"') == 2
    assert 'rel="noopener noreferrer"' in source
    assert "Delete stored Microsoft 365 credentials?" in source


def test_confirm_tenant_uses_navigation_for_oauth_redirect() -> None:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")
    partial = (TEMPLATE_PATH.parent / "_discovered_tenant.html").read_text(encoding="utf-8")

    assert '{% include "m365/_discovered_tenant.html" %}' in source
    expected_link = 'href="/m365/provision?tenant_id={{ discovered_tenant.tenant_id | urlencode }}"'
    assert expected_link in partial
    assert 'action="/m365/provision"' not in source + partial
    # The tenant is shown from the signed hand-off, never from the raw URL.
    assert "request.query_params.get('m365_discovered_tenant')" not in source


def test_guided_setup_has_three_steps_with_completion_ticks() -> None:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")

    # Reviewing diagnostics before consent always failed, so it is not a step.
    assert "Review access" not in source
    assert 'step_top(1, "Confirm tenant", tenant_done)' in source
    assert 'step_top(2, "Grant consent", consent_done, needs_repair)' in source
    assert 'step_top(3, "Verify and activate", activate_done, needs_repair)' in source
    assert "m365-step--done" in source and "Completed" in source
    assert "{% set consent_done = has_credentials and consent_granted and not needs_repair %}" in source


def test_guided_setup_steps_leave_completed_while_connection_needs_repair() -> None:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")

    # A degraded connection shows the repair banner, so consent and activation
    # must not read as completed until it is repaired.
    assert "{% set needs_repair = connection_health.state == 'degraded' %}" in source
    assert (
        "{% set activate_done = connection_health.state == 'healthy' "
        "and not connection_health.has_pending_candidate %}"
    ) in source
    assert "m365-step--repair" in source and "Needs repair" in source


def test_diagnostics_is_linked_from_the_workspace_nav_not_the_sidebar() -> None:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")
    base = (ROOT / "app" / "templates" / "base.html").read_text(encoding="utf-8")

    signatures = source.index('("signatures", "Signatures", "", true)')
    diagnostics = source.index('("diagnostics", "Diagnostics", "", is_super_admin, "/m365/diagnostics")')
    assert signatures < diagnostics
    # A page link carries no data-ae-link, so the workspace JS lets it navigate.
    assert '<a class="ce-nav__link" href="{{ item[4] }}">' in source
    assert 'href="/m365/diagnostics"' not in base
