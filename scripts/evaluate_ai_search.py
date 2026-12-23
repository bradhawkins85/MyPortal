#!/usr/bin/env python3
"""Score MyPortal's real AI search against a small fixed set of records.

Unlike ``evaluate_ai_quality.py``, which scores saved results, this builds the
index and searches it with the application's own code, held in memory. It reads
the ``RAG_*`` settings from the environment, so run it before and after changing
an embedding model, weights or the reranker and compare the two reports:

    python scripts/evaluate_ai_search.py
    RAG_EMBEDDING_MODEL=nomic-embed-text python scripts/evaluate_ai_search.py

No database is read. Records are only sent to an AI server if the settings name
an embedding model or reranker.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "evals" / "ai_quality" / "search_v1.json"
TOP = 3


class MemoryIndex:
    """Stands in for the ``rag_documents`` and ``rag_chunks`` tables."""

    def __init__(self) -> None:
        self.documents: dict[int, dict[str, Any]] = {}
        self.rows: list[dict[str, Any]] = []

    async def upsert_document(self, record: dict[str, Any]) -> int:
        document_id = len(self.documents) + 1
        self.documents[document_id] = record
        return document_id

    async def replace_chunks(self, document_id: int, chunks: list[dict[str, Any]]) -> None:
        document = self.documents[document_id]
        for chunk in chunks:
            self.rows.append(
                {**document, **chunk, "document_id": document_id, "chunk_id": len(self.rows) + 1}
            )

    async def list_active_chunks(
        self, *, embedding_model: str, source_types: list[str] | None = None, limit: int = 0
    ) -> list[dict[str, Any]]:
        return [row for row in self.rows if not source_types or row["source_type"] in source_types]


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 3) if values else 1.0


async def evaluate(dataset: dict[str, Any]) -> dict[str, Any]:
    from app.services import rag_index, rag_outbox, rag_permissions, rag_retrieval

    index = MemoryIndex()
    articles = {
        int(article["id"]): {"is_published": True, "permission_scope": "anonymous", **article}
        for article in dataset["records"]["knowledge_base"]
    }
    tickets = {int(ticket["id"]): ticket for ticket in dataset["records"]["tickets"]}

    async def replies(ticket_id: int, **_options: Any) -> list[dict[str, Any]]:
        return [dict(reply) for reply in tickets[ticket_id].get("replies", [])]

    replacements = [
        (rag_outbox.tickets_repo, "get_ticket", AsyncMock(side_effect=tickets.get)),
        (rag_outbox.tickets_repo, "list_replies", replies),
        (rag_index.rag_repo, "get_document_by_source", AsyncMock(return_value=None)),
        (rag_index.rag_repo, "upsert_document", index.upsert_document),
        (rag_index.rag_repo, "replace_chunks", index.replace_chunks),
        (rag_index.rag_repo, "list_active_chunks", index.list_active_chunks),
        (rag_index.rag_repo, "deactivate_document", AsyncMock(return_value=0)),
        (rag_index.rag_repo, "delete_documents_for_sources", AsyncMock(return_value=0)),
        (rag_index.rag_repo, "list_source_ids", AsyncMock(return_value=[])),
        (rag_index.rag_relationships, "on_document_indexed", AsyncMock()),
        (rag_permissions.kb_repo, "get_article_by_id", AsyncMock(side_effect=articles.get)),
        (rag_retrieval.rag_vector_index, "prefilter_ready", AsyncMock(return_value=False)),
        (rag_retrieval.synonyms_repo, "list_groups", AsyncMock(return_value=[])),
        (rag_retrieval.membership_repo, "user_has_permission_in_any_company", AsyncMock(return_value=False)),
        (rag_retrieval.ai_learning, "lessons_or_empty", AsyncMock(return_value={})),
        (rag_outbox.ai_consent, "prepare_rag_source", AsyncMock(side_effect=lambda _type, item: item)),
    ]
    answers: list[dict[str, Any]] = []
    with ExitStack() as stack:
        for target, name, replacement in replacements:
            stack.enter_context(patch.object(target, name, replacement))
        rag_retrieval.clear_passage_cache()
        for source_type, records in (("knowledge_base", articles), ("tickets", tickets)):
            for record_id in records:
                await rag_outbox.reindex_source(source_type, str(record_id))
        for question in dataset["questions"]:
            answers.append(await _ask(rag_retrieval, dataset["people"][question["as"]], question))
        rag_retrieval.clear_passage_cache()
    return _report(dataset, answers, rag_index.embedding_model())


async def _ask(rag_retrieval: Any, person: dict[str, Any], question: dict[str, Any]) -> dict[str, Any]:
    found = await rag_retrieval.retrieve_candidates(
        question["ask"], person, memberships=person["companies"],
        source_filters=["knowledge_base", "tickets", "ticket_comments"],
    )
    keys = [f"{item['source_type']}:{item['source_id']}" for item in found]
    text = json.dumps(found, default=str)
    expected = question["expect"]
    ranks = [keys.index(key) + 1 for key in expected if key in keys]
    return {
        **question,
        "found": keys[:TOP],
        "recall": len([rank for rank in ranks if rank <= TOP]) / len(expected) if expected else None,
        "first": 1 / min(ranks) if ranks else 0.0,
        "leaked": bool(set(keys) & set(question.get("forbid", [])))
        or any(secret in text for secret in question.get("forbid_text", [])),
        "invented": bool(question.get("expect_nothing") and keys),
    }


def _report(dataset: dict[str, Any], answers: list[dict[str, Any]], model: str) -> dict[str, Any]:
    worded = [a for a in answers if a["expect"] and not a.get("needs_meaning")]
    meaning = [a for a in answers if a.get("needs_meaning")]
    return {
        "dataset_version": dataset["version"],
        "embedding_model": model,
        "metrics": {
            "found_in_top_3": _mean([a["recall"] for a in worded]),
            "mean_reciprocal_rank": _mean([a["first"] for a in worded]),
            "found_by_meaning": _mean([a["recall"] for a in meaning]),
            "leaks": sum(a["leaked"] for a in answers),
            "false_matches": sum(a["invented"] for a in answers),
        },
        "missed": [
            {"id": a["id"], "found": a["found"]} for a in worded + meaning if a["recall"] < 1
        ],
        "leaked": [a["id"] for a in answers if a["leaked"]],
    }


def passed(report: dict[str, Any], *, minimum: float, minimum_meaning: float) -> bool:
    metrics = report["metrics"]
    return (
        metrics["found_in_top_3"] >= minimum
        and metrics["found_by_meaning"] >= minimum_meaning
        and not metrics["leaks"]
        and not metrics["false_matches"]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dataset", default=str(DATASET))
    parser.add_argument("--minimum", type=float, default=0.95, help="share of expected records in the top 3")
    parser.add_argument("--minimum-meaning", type=float, default=0.0,
                        help="the same for questions that share no words with the answer; needs an embedding model")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    # The application needs these to start; nothing here signs in or decrypts.
    for name, value in {"ENVIRONMENT": "test", "SESSION_SECRET": "evaluation", "TOTP_ENCRYPTION_KEY": "A" * 64}.items():
        os.environ.setdefault(name, value)
    report = asyncio.run(evaluate(json.loads(Path(args.dataset).read_text())))
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if passed(report, minimum=args.minimum, minimum_meaning=args.minimum_meaning) else 1)


if __name__ == "__main__":
    main()
