"""The ticket AI card is provider-neutral and uses theme tokens."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "app/templates/admin/ticket_detail.html").read_text()
CSS = (ROOT / "app/static/css/app.css").read_text()


def test_ai_card_copy_does_not_name_a_specific_provider():
    assert "Ollama module logs" not in TEMPLATE
    assert "Ollama did not return" not in TEMPLATE
    assert "Enable the Ollama integration module" not in TEMPLATE
    assert "The AI model could not generate a summary." in TEMPLATE
    assert "The AI model could not generate tags." in TEMPLATE


def test_ai_card_links_super_admins_to_failed_requests():
    assert TEMPLATE.count('{% if is_super_admin %} <a href="/admin/llm-usage">See failed AI requests</a>.{% endif %}') == 2


def test_ai_card_updated_line_uses_theme_tokens():
    assert "ai_date_color_map" not in TEMPLATE
    assert "#bbf7d0" not in TEMPLATE
    assert "#fecaca" not in TEMPLATE
    assert "ticket-ai-updated ticket-ai-updated--{{ ai_updated_variants.get(ai_status_lower, 'neutral') }}" in TEMPLATE
    assert ".card__subtitle.ticket-ai-updated--success {\n  color: var(--color-success);" in CSS
    assert ".card__subtitle.ticket-ai-updated--danger {\n  color: var(--color-danger);" in CSS
