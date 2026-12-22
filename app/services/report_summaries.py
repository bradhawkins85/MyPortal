"""AI executive summaries for the company overview report (QBR writer).

A report designer clicks *Write summary* on the company overview report. The
figures the report shows right now (each cell's title and its value, or the
first rows of its table) go to the configured language model (the shared AI
module) as an untrusted record, and it writes a short plain-English summary for
the customer, up to five highlights and up to five recommendations. The latest
summary is stored per company and shown above the report and in its PDF until
it is rewritten or removed.

The model only sees what the report already shows to that company, with
email addresses replaced.
"""

from __future__ import annotations

from typing import Any, Mapping

from app.repositories import company_report_summaries as summaries_repo
from app.services import ai_json
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object

FEATURE = "report_summaries"
MAX_ROWS_PER_CELL = 8
MAX_CELLS = 40
MAX_SUMMARY = 1500
MAX_ITEMS = 5
MAX_ITEM = 300


class SummaryError(Exception):
    """No summary could be written; ``code`` picks the message to show."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


MESSAGES = {
    "empty": "The report has no figures to summarise yet.",
    "model_failed": "The AI model could not write a summary.",
    "invalid_answer": "The AI model returned an unusable summary. Try again.",
}


def message_for(code: str) -> str:
    return MESSAGES.get(code, "The summary could not be written.")


def _short(value: Any, limit: int = 120) -> Any:
    """A bounded value with email addresses replaced, so no address reaches the AI."""

    from app.repositories.ai_quality import _redact_emails

    if isinstance(value, (int, float)) or value is None:
        return value
    return _redact_emails(str(value)[: limit * 2])[:limit]


def report_figures(report: Any) -> list[dict[str, Any]]:
    """The report's cells as compact figures for the prompt."""

    figures: list[dict[str, Any]] = []
    for row in getattr(report, "rows", None) or []:
        if row.get("type") == "divider":
            continue
        for cell in row.get("columns") or []:
            if cell.get("error"):
                continue
            title = str(cell.get("title") or cell.get("name") or "")[:120]
            figure: dict[str, Any] = {"section": str(row.get("title") or "")[:120], "title": title}
            if cell.get("display") == "stat":
                figure["value"] = _short(cell.get("value"))
                if cell.get("suffix"):
                    figure["suffix"] = _short(cell.get("suffix"), 20)
            elif cell.get("display") == "stat_strip":
                figure["values"] = {
                    str(item.get("label"))[:60]: _short(item.get("value"))
                    for item in (cell.get("stat_strip_data") or [])[:10]
                }
            else:
                result = cell.get("result") or {}
                columns = [str(column) for column in (result.get("columns") or [])][:8]
                figure["row_count"] = result.get("row_count", len(result.get("rows") or []))
                figure["rows"] = [
                    {column: _short(item.get(column), 80) for column in columns}
                    for item in (result.get("rows") or [])[:MAX_ROWS_PER_CELL]
                ]
            figures.append(figure)
            if len(figures) >= MAX_CELLS:
                return figures
    return figures


def build_summary_prompt(company_name: str, figures: list[dict[str, Any]]) -> str:
    return build_prompt(
        "Write an executive summary of an IT managed-services overview report for "
        "the customer's management, as their IT provider. Use only the figures in "
        "the report record; never invent numbers. Plain English, no jargon, no "
        "personal names or email addresses. summary: two or three short "
        f"paragraphs (under {MAX_SUMMARY} characters) on overall health and what "
        f"changed. highlights: up to {MAX_ITEMS} short positive points. "
        f"recommendations: up to {MAX_ITEMS} short, specific next steps the "
        "customer could approve, each tied to a figure.",
        [
            UntrustedRecord(
                "report",
                "company overview report figures",
                {"company": str(company_name or "")[:120], "figures": figures},
                "Use only as the facts to summarise",
            )
        ],
        task=(
            'Return only a JSON object: {"summary": string, "highlights": [string, ...], '
            '"recommendations": [string, ...]}.'
        ),
    )


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def parse_summary(response: Any) -> dict[str, Any]:
    from app.services import modules as modules_service

    parsed = validate_object(
        modules_service._ai_response_object(response, {"summary", "highlights", "recommendations"}),
        {
            "summary": lambda value: isinstance(value, str) and bool(value.strip()),
            "highlights": _string_list,
            "recommendations": _string_list,
        },
    )

    def _items(values: list[str]) -> list[str]:
        return [item.strip()[:MAX_ITEM] for item in values if item.strip()][:MAX_ITEMS]

    return {
        "summary": parsed["summary"].strip()[:MAX_SUMMARY],
        "highlights": _items(parsed["highlights"]),
        "recommendations": _items(parsed["recommendations"]),
    }


async def write_summary(company_id: int, company: Mapping[str, Any], report: Any, *, user_id: int | None) -> dict[str, Any]:
    figures = report_figures(report)
    if not figures:
        raise SummaryError("empty")
    try:
        result, summary = await ai_json.ask(
            {
                "prompt": build_summary_prompt(str(company.get("name") or ""), figures),
                "temperature": 0.3,
                "max_tokens": 1200,
                "usage_feature": FEATURE,
            },
            parse_summary,
            schema=ai_json.shape(
                summary=ai_json.STRING, highlights=ai_json.STRINGS, recommendations=ai_json.STRINGS
            ),
        )
    except ai_json.InvalidAnswer as exc:
        raise SummaryError("invalid_answer") from exc
    if summary is None:
        raise SummaryError("model_failed")
    model = str(result.get("model") or "")[:191] or None
    await summaries_repo.save(company_id, **summary, model=model, user_id=user_id)
    return {**summary, "model": model}


async def latest(company_id: int) -> dict[str, Any] | None:
    try:
        return await summaries_repo.get(company_id)
    except Exception:  # the report still renders without its summary
        return None


async def remove(company_id: int) -> None:
    await summaries_repo.delete(company_id)
