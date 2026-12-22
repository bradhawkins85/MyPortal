"""Answer a request while it is still being written.

On the portal's new-request form the requester can ask for help before sending.
One AI call reads the draft, the knowledge base articles this person may open
and the names of the forms they may use, and returns a short answer that cites
those articles, the form made for this request, and what the draft is missing.
An answer that cites no article it was given is thrown away.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from app.core.logging import log_error
from app.repositories import forms as forms_repo
from app.repositories import knowledge_base as kb_repo
from app.repositories import service_catalog as catalog_repo
from app.services import ai_consent, ai_json, ticket_deflection
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object
from app.services.knowledge_base_conditionals import shared_content

FEATURE = "ticket_form_help"
MAX_QUESTIONS = 3
_NOTHING: dict[str, Any] = {"answer": "", "sources": [], "questions": [], "form": None}


async def _articles(suggestions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The full text of the suggested articles, without sections for some companies only."""

    found = []
    for item in suggestions:
        if item.get("type") != "knowledge_base":
            continue
        article = await kb_repo.get_article_by_id(int(item["id"]))
        if article and article.get("is_published"):
            text = ticket_deflection.plain_text(shared_content(article), 3500)
            if text:
                found.append({"title": item["title"], "url": item["url"], "text": text})
    return found


async def _forms(user: Mapping[str, Any]) -> list[dict[str, str]]:
    """The forms and catalog requests this person can open."""

    from app.services.component_availability import get_component_availability

    found = [
        {"title": str(form["name"]), "about": str(form.get("description") or "")[:200], "url": f"/forms/{form['slug']}"}
        for form in await forms_repo.list_forms_for_user(int(user["id"]), is_super_admin=bool(user.get("is_super_admin")))
    ]
    if get_component_availability().feature_pack_available("service_catalog"):
        found += [
            {"title": str(item["name"]), "about": str(item.get("description") or "")[:200], "url": f"/service-catalog/{item['id']}"}
            for item in await catalog_repo.list_items(enabled_only=True)
        ]
    return found[:40]


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def build_help_prompt(draft: str, articles: Sequence[Mapping[str, Any]], forms: Sequence[Mapping[str, str]]) -> str:
    records = [UntrustedRecord("draft", "request being written", {"text": draft}, "Use to understand what the person needs")]
    records += [
        UntrustedRecord(f"A{number}", "knowledge base article", {"title": article["title"], "text": article["text"]}, "Use as the only source for the answer")
        for number, article in enumerate(articles, start=1)
    ]
    records += [
        UntrustedRecord(f"F{number}", "form the person can use", {"title": form["title"], "about": form["about"]}, "Choose one only when it is made for this request")
        for number, form in enumerate(forms, start=1)
    ]
    return build_prompt(
        "Someone is writing a request to their IT support provider. Help them before they send it. answer: if the articles solve "
        "the problem, give the steps in plain English in under 120 words; use only what the articles say, and leave it empty when "
        "they do not solve it. Never suggest anything that could lose data. articles: the ids of the articles used. form: the id of "
        "a form made for exactly this request, otherwise empty. questions: up to three short questions whose answers a technician "
        "will need and the draft does not give, such as which computer, the exact message or who is affected. Ask for no "
        "passwords. Leave questions empty when the draft is clear.",
        records,
        task='Return only a JSON object: {"answer": string, "articles": ["A1", ...], "form": string, "questions": [string, ...]}.',
    )


def parse_help(response: Any, articles: Sequence[Mapping[str, Any]], forms: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    from app.services import modules as modules_service

    parsed = validate_object(
        modules_service._ai_response_object(response, {"answer", "articles", "form", "questions"}),
        {"answer": lambda value: isinstance(value, str), "articles": _strings,
         "form": lambda value: value is None or isinstance(value, str), "questions": _strings},
    )
    by_id = {f"A{number}": article for number, article in enumerate(articles, start=1)}
    used = [by_id[name] for name in dict.fromkeys(parsed["articles"]) if name in by_id]
    form = {f"F{number}": item for number, item in enumerate(forms, start=1)}.get(str(parsed["form"] or ""))
    return {
        "answer": parsed["answer"].strip()[:1500] if used else "",
        "sources": [{"title": article["title"], "url": article["url"]} for article in used] if parsed["answer"].strip() else [],
        "questions": [item.strip()[:200] for item in parsed["questions"] if item.strip()][:MAX_QUESTIONS],
        "form": {"title": form["title"], "url": form["url"]} if form else None,
    }


async def is_available(user: Mapping[str, Any]) -> bool:
    """Whether the form should offer help: AI is switched on and this person allows it."""

    from app.services import modules as modules_service

    try:
        module = await modules_service.get_module("ollama")
        return bool(module and module.get("enabled")) and await ai_consent.is_ai_allowed_for_user(user.get("id"))
    except Exception as exc:  # the page must open without it
        log_error("Could not check whether request help is available", error=str(exc))
        return False


async def help_with_draft(
    subject: str, description: str, user: Mapping[str, Any], suggestions: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Return ``{answer, sources, questions, form}``; empty values when there is nothing useful."""

    draft = ticket_deflection.build_query(subject, description)
    if len(draft) < ticket_deflection.MIN_QUERY_LENGTH:
        return dict(_NOTHING)
    if ai_consent.is_opted_out_record(user) or not await ai_consent.is_ai_allowed_for_user(user.get("id")):
        return dict(_NOTHING)
    articles, forms = await _articles(suggestions), await _forms(user)
    try:
        _, found = await ai_json.ask(
            {"prompt": build_help_prompt(draft, articles, forms), "temperature": 0.2, "max_tokens": 700, "usage_feature": FEATURE},
            lambda response: parse_help(response, articles, forms),
            schema=ai_json.shape(answer=ai_json.STRING, articles=ai_json.STRINGS, form=ai_json.STRING, questions=ai_json.STRINGS),
        )
    except Exception as exc:  # the form must keep working without it
        log_error("Help for a new request could not be written", error=str(exc))
        return dict(_NOTHING)
    return found or dict(_NOTHING)
