"""AI executive summaries for the company overview report."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import report_summaries as summaries

REPORT = SimpleNamespace(rows=[
    {"type": "divider", "title": "Security"},
    {"title": "Devices", "columns": [
        {"display": "stat", "name": "Assets synced", "value": 42, "suffix": ""},
        {"display": "stat", "name": "Broken", "error": "SQL error"},
        {"display": "table", "title": "Top mailboxes", "result": {
            "columns": ["mailbox", "size_gb"], "row_count": 20,
            "rows": [{"mailbox": f"user{i}@example.com", "size_gb": i} for i in range(20)]}},
    ]},
])


def test_report_figures_are_compact_and_skip_errors():
    figures = summaries.report_figures(REPORT)
    assert figures[0] == {"section": "Devices", "title": "Assets synced", "value": 42}
    assert figures[1]["title"] == "Top mailboxes" and figures[1]["row_count"] == 20
    assert len(figures[1]["rows"]) == summaries.MAX_ROWS_PER_CELL
    assert len(figures) == 2
    assert figures[1]["rows"][0]["mailbox"] == "[email]"


def test_parse_summary_trims_lists():
    parsed = summaries.parse_summary(json.dumps({
        "summary": " All good. ", "highlights": ["a", " ", "b"], "recommendations": [f"r{i}" for i in range(9)]}))
    assert parsed == {"summary": "All good.", "highlights": ["a", "b"], "recommendations": ["r0", "r1", "r2", "r3", "r4"]}
    with pytest.raises(ValueError):
        summaries.parse_summary('{"summary": "", "highlights": [], "recommendations": []}')


@pytest.mark.anyio
async def test_write_summary_stores_result(monkeypatch):
    from app.services import modules as modules_service

    saved, prompts = [], []

    async def trigger(slug, payload, *, background=True, on_complete=None):
        prompts.append(payload)
        return {"status": "succeeded", "model": "m", "response": {"response": json.dumps(
            {"summary": "Healthy.", "highlights": ["42 devices synced"], "recommendations": ["Archive large mailboxes"]})}}

    monkeypatch.setattr(modules_service, "trigger_module", trigger)
    monkeypatch.setattr(summaries.summaries_repo, "save", AsyncMock(side_effect=lambda cid, **kw: saved.append((cid, kw))))

    result = await summaries.write_summary(4, {"name": "Acme"}, REPORT, user_id=8)

    assert result["summary"] == "Healthy."
    assert saved == [(4, {"summary": "Healthy.", "highlights": ["42 devices synced"],
                          "recommendations": ["Archive large mailboxes"], "model": "m", "user_id": 8})]
    assert prompts[0]["usage_feature"] == "report_summaries"
    assert '"Assets synced"' in prompts[0]["prompt"]


@pytest.mark.anyio
async def test_empty_report_is_not_sent(monkeypatch):
    from app.services import modules as modules_service

    monkeypatch.setattr(modules_service, "trigger_module", AsyncMock())
    with pytest.raises(summaries.SummaryError) as caught:
        await summaries.write_summary(4, {}, SimpleNamespace(rows=[]), user_id=8)
    assert summaries.message_for(caught.value.code) == "The report has no figures to summarise yet."
    modules_service.trigger_module.assert_not_called()


def test_report_page_and_pdf_show_summary():
    page = Path("app/templates/reports/index.html").read_text(encoding="utf-8")
    assert 'action="/reports/company-overview/summary"' in page
    assert "report_summary.recommendations" in page
    pdf = Path("app/templates/reports/pdf.html").read_text(encoding="utf-8")
    assert "Executive summary" in pdf


@pytest.mark.anyio
async def test_only_report_designers_can_write(monkeypatch):
    from fastapi import HTTPException

    from app.features.reports import handlers

    async def context(request):
        return {"id": 8, "is_super_admin": False}, {"is_admin": False}, {"name": "Acme"}, 4, None

    monkeypatch.setattr(handlers, "_load_report_context", context)
    with pytest.raises(HTTPException) as caught:
        await handlers.company_overview_report_summary_write(SimpleNamespace())
    assert caught.value.status_code == 403
