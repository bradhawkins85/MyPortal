"""Runs the real index and search code over the versioned question set."""

import asyncio
import json
from unittest.mock import AsyncMock

from scripts import evaluate_ai_search

DATASET = json.loads(evaluate_ai_search.DATASET.read_text())


def _run():
    return asyncio.run(evaluate_ai_search.evaluate(DATASET))


def test_search_finds_the_expected_records_and_leaks_nothing():
    report = _run()
    assert evaluate_ai_search.passed(report, minimum=0.95, minimum_meaning=0.0), report


def test_evaluation_notices_when_access_checks_stop_working(monkeypatch):
    from app.services import rag_retrieval

    async def allow_everything(rows, **_kwargs):
        return list(rows)

    monkeypatch.setattr(rag_retrieval, "_authorise_rows", allow_everything)
    report = _run()
    assert {"other-company-ticket", "internal-note"} <= set(report["leaked"])
    assert not evaluate_ai_search.passed(report, minimum=0.0, minimum_meaning=0.0)


def test_evaluation_notices_company_only_text_in_the_shared_index(monkeypatch):
    from app.services import rag_index

    monkeypatch.setattr(rag_index, "shared_sections", lambda item: list(item.get("sections") or []))
    assert "company-only-section" in _run()["leaked"]


def test_evaluation_notices_when_ranking_breaks(monkeypatch):
    from app.services import rag_retrieval

    monkeypatch.setattr(rag_retrieval, "_score_rows", lambda *_args: [])
    assert _run()["metrics"]["found_in_top_3"] == 0.0


def test_evaluation_leaves_the_application_as_it_was():
    from app.services import rag_index

    before = rag_index.rag_repo.upsert_document
    _run()
    assert rag_index.rag_repo.upsert_document is before
    assert not isinstance(before, AsyncMock)
