from __future__ import annotations

from importlib import import_module
from dataclasses import dataclass
from datetime import datetime, timezone
import asyncio
import html
import json
import re
from collections import Counter
from typing import Any, Iterable, Mapping, Sequence

import nh3

from app.core.config import get_settings
from app.core.logging import log_error, log_warning
from app.repositories import knowledge_base as kb_repo
from app.repositories import customer_content_audience as audience_repo
from app.services import ai_learning, company_access
from app.services import ai_consent
from app.services.rag_index import embed_query
from app.services import modules as modules_service
from app.services.ai_prompt_security import UntrustedRecord, build_prompt
from app.services.tagging import (
    apply_tag_text_synonyms,
    filter_helpful_texts,
    get_all_excluded_tags,
    get_preferred_tags,
    get_tag_synonym_map,
    slugify_tag,
)
from app.services.realtime import RefreshNotifier, refresh_notifier
from app.services.knowledge_base_conditionals import (
    get_conditional_companies,
    process_conditionals,
    validate_conditional_syntax,
)

PermissionScope = str

_ALLOWED_TAGS: frozenset[str] = frozenset(
    (
        "a",
        "abbr",
        "blockquote",
        "code",
        "em",
        "strong",
        "ul",
        "ol",
        "li",
        "p",
        "pre",
        "br",
        "h2",
        "h3",
        "h4",
        "table",
        "thead",
        "tbody",
        "tr",
        "th",
        "td",
        "img",
        "kb-if",
    )
)

_ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href", "title", "target"},
    "abbr": {"title"},
    "img": {"src", "alt", "title"},
    "th": {"colspan", "rowspan", "scope"},
    "td": {"colspan", "rowspan", "headers"},
    "kb-if": {"company"},
}

_ALLOWED_PROTOCOLS: frozenset[str] = frozenset(("http", "https", "mailto"))

_TAG_JSON_PATTERN = re.compile(r"\[[^\]]*\]")
_WORD_PATTERN = re.compile(r"[A-Za-z0-9]+")


def _sanitise_html(value: str) -> str:
    return nh3.clean(
        value,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRIBUTES,
        url_schemes=_ALLOWED_PROTOCOLS,
    )


def _combine_sections_html(sections: Sequence[Mapping[str, Any]]) -> str:
    rendered: list[str] = []
    for index, section in enumerate(sections, start=1):
        heading = section.get("heading")
        content = section.get("content") or ""
        heading_html = ""
        if heading:
            heading_html = f"<h2>{html.escape(str(heading))}</h2>"
        rendered.append(
            f'<section class="kb-article__section" data-section-index="{index}">{heading_html}{content}</section>'
        )
    return "".join(rendered)


def _prepare_sections(
    sections: Sequence[Mapping[str, Any]] | None,
    *,
    fallback_content: str | None,
    fallback_title: str | None,
) -> tuple[list[dict[str, Any]], str]:
    prepared: list[dict[str, Any]] = []
    validation_errors: list[str] = []

    if sections:
        for index, section in enumerate(sections, start=1):
            content = section.get("content") or ""
            if not isinstance(content, str):
                content = str(content)

            # Validate conditional syntax before sanitizing
            errors = validate_conditional_syntax(content)
            if errors:
                validation_errors.extend([f"Section {index}: {err}" for err in errors])

            content = _sanitise_html(content)
            heading = section.get("heading")
            heading_text = str(heading).strip() if isinstance(heading, str) else ""
            allowed_company_ids = _normalise_ids(section.get("allowed_company_ids", []))
            if heading_text:
                heading_text = heading_text[:255]
            else:
                heading_text = ""
            prepared.append(
                {
                    "heading": heading_text or None,
                    "content": content,
                    "position": index,
                    "allowed_company_ids": allowed_company_ids,
                }
            )
    if not prepared and fallback_content:
        # Validate fallback content as well
        if fallback_content:
            errors = validate_conditional_syntax(str(fallback_content))
            if errors:
                validation_errors.extend(errors)

        content = _sanitise_html(str(fallback_content))
        heading_text = (fallback_title or "").strip()
        prepared.append(
            {
                "heading": heading_text[:255] or None,
                "content": content,
                "position": 1,
            }
        )

    # Raise an error if there are validation issues
    if validation_errors:
        raise ValueError("Conditional syntax errors: " + "; ".join(validation_errors))

    combined = _combine_sections_html(prepared)
    return prepared, combined


def _extract_sections_sequence(value: Any) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        collected: list[Mapping[str, Any]] = []
        for item in value:
            if isinstance(item, Mapping):
                collected.append(item)
        return collected
    return []


def _render_ai_tag_prompt(
    title: str,
    summary: str | None,
    sections: Sequence[Mapping[str, Any]],
    fallback_content: str,
    preferred_tags: Sequence[str] = (),
) -> str:
    clean_title = title.strip() or "Untitled article"
    clean_summary = (summary or "").strip()
    content_records: list[dict[str, str]] = []
    included = 0
    for section in sections:
        if included >= 6:
            break
        content = section.get("content") or ""
        text_content = nh3.clean(str(content), tags=frozenset())
        text_content = " ".join(text_content.split())
        if not text_content:
            continue
        heading = section.get("heading") or f"Section {included + 1}"
        snippet = text_content[:400]
        content_records.append({"heading": str(heading), "content": snippet})
        included += 1
    if included == 0:
        fallback_text = nh3.clean(str(fallback_content), tags=frozenset())
        fallback_text = " ".join(fallback_text.split())
        if fallback_text:
            content_records.append({"heading": "Article content", "content": fallback_text[:600]})
    records = [UntrustedRecord("kb-article-draft", "knowledge base editor submission", {"title": clean_title, "summary": clean_summary, "sections": content_records}, "Use only to derive topical tags")]
    if preferred_tags:
        records.append(UntrustedRecord("tag-vocabulary", "most-used existing ticket and knowledge base tags", {"preferred_tags": [tag.replace("-", " ") for tag in preferred_tags]}, "Use only as preferred tag values when they match the article"))
    return build_prompt(
        "Classify the article by topic. Generate 5 to 10 concise tags of 1-3 words. "
        "When a tag-vocabulary record is provided, reuse those exact tags whenever one accurately describes the article, "
        "and only create a new tag for a topic none of them cover. "
        "Return exactly a JSON object with a tags array of lowercase strings.",
        records,
    )


def _parse_ai_tag_text(raw: str) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    candidates: list[Any] = []

    def _decode(value: str) -> list[Any] | None:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, Mapping) and set(parsed) == {"tags"}:
            tags = parsed.get("tags")
            if isinstance(tags, list) and all(isinstance(tag, str) for tag in tags):
                return tags
        if isinstance(parsed, list):
            # Legacy provider compatibility; new prompts require {"tags": [...]}.
            return parsed
        return None

    decoded = _decode(text)
    if decoded is None:
        match = _TAG_JSON_PATTERN.search(text)
        if match:
            decoded = _decode(match.group(0))
    if decoded is None:
        stripped_lines = [
            segment.strip(" \t-*#•\u2022") for segment in re.split(r"[,\n;]+", text)
        ]
        decoded = [segment for segment in stripped_lines if segment]
    candidates = decoded if decoded is not None else []

    tags: list[str] = []
    for item in candidates:
        if item is None:
            continue
        tag = str(item).strip().lower()
        if not tag:
            continue
        tag = re.sub(r"\s+", " ", tag)
        tags.append(tag)
    helpful = filter_helpful_texts(tags)
    return helpful[:10]


async def _schedule_article_ai_tags(
    article_id: int,
    title: str,
    summary: str | None,
    sections: Sequence[Mapping[str, Any]],
    combined_content: str,
    *,
    notifier: RefreshNotifier | None = None,
) -> None:
    preferred_tags = await get_preferred_tags()
    prompt = _render_ai_tag_prompt(title, summary, sections, combined_content, preferred_tags)

    async def _apply_result(result: Mapping[str, Any]) -> None:
        if not modules_service.module_result_succeeded(result):
            return
        payload = result.get("response")
        text: str | None = None
        if isinstance(payload, Mapping):
            text = (
                payload.get("response") or payload.get("message") or payload.get("text")
            )
        elif isinstance(payload, str):
            text = payload
        if not text:
            message = result.get("message")
            if isinstance(message, str):
                text = message
        if not text:
            log_error("Knowledge base AI tag generation returned empty response")
            return
        try:
            excluded_slugs = await get_all_excluded_tags()
        except Exception as exc:
            log_error("Knowledge base AI tag exclusion lookup failed", error=str(exc))
            excluded_slugs = set()
        # Parsed tags are display text ("network printer") while exclusions are
        # slugs ("network-printer"), so compare on the slug form.
        synonyms = await get_tag_synonym_map()
        tags = [
            tag
            for tag in apply_tag_text_synonyms(_parse_ai_tag_text(text), synonyms)
            if slugify_tag(tag) not in excluded_slugs
        ]
        if not tags:
            log_error("Knowledge base AI tag parsing yielded no tags")
            return

        # Fetch the current article to get excluded tags
        article = await kb_repo.get_article_by_id(article_id)
        if article:
            excluded_tags = {
                slugify_tag(str(tag)) for tag in article.get("excluded_ai_tags", [])
            }
            manual_tags = {
                slugify_tag(str(tag)) for tag in article.get("manual_ai_tags", [])
            }
            # Filter out article-specific excludes and preserve manual tags separately.
            tags = [
                tag
                for tag in tags
                if slugify_tag(tag) not in excluded_tags
                and slugify_tag(tag) not in manual_tags
            ]

        await kb_repo.update_article(article_id, ai_tags=tags)
        resolved_notifier = notifier or refresh_notifier
        await resolved_notifier.broadcast_refresh(
            reason="knowledge_base:article_tags_refreshed"
        )

    try:
        response = await modules_service.trigger_module(
            "ollama",
            {"prompt": prompt},
            on_complete=_apply_result,
        )
    except ValueError:
        return
    except Exception as exc:  # pragma: no cover - network interaction
        log_error("Knowledge base AI tag generation failed", error=str(exc))
        return

    if str(response.get("status") or "").lower() not in {"queued", "skipped"}:
        # For immediate synchronous completions we still invoke the callback
        await _apply_result(response)


@dataclass(slots=True)
class ArticleAccessContext:
    user: Mapping[str, Any] | None
    user_id: int | None
    is_super_admin: bool
    memberships: dict[int, Mapping[str, Any]]


def _isoformat(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def _normalise_ids(values: Iterable[int]) -> list[int]:
    normalised: list[int] = []
    for value in values:
        try:
            normalised.append(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(set(normalised))


async def build_access_context(user: Mapping[str, Any] | None) -> ArticleAccessContext:
    if not user:
        return ArticleAccessContext(
            user=None, user_id=None, is_super_admin=False, memberships={}
        )
    try:
        user_id = int(user.get("id"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        user_id = None
    memberships: dict[int, Mapping[str, Any]] = {}
    simulated = user.get("simulated_membership")
    if isinstance(simulated, Mapping) and simulated.get("company_id") is not None:
        memberships[int(simulated["company_id"])] = simulated
    if user_id is not None:
        try:
            membership_rows = await company_access.list_accessible_companies(user)
        except Exception as exc:  # pragma: no cover - defensive
            log_error(
                "Failed to list company memberships for knowledge base", error=str(exc)
            )
            membership_rows = []
        for membership in membership_rows:
            company_id = membership.get("company_id")
            try:
                company_id_int = int(company_id)
            except (TypeError, ValueError):
                continue
            memberships.setdefault(company_id_int, membership)
    is_super_admin = bool(user.get("is_super_admin"))
    return ArticleAccessContext(
        user=user,
        user_id=user_id,
        is_super_admin=is_super_admin,
        memberships=memberships,
    )


def _article_visible(article: Mapping[str, Any], context: ArticleAccessContext) -> bool:
    scope = str(article.get("permission_scope") or "anonymous")
    if scope == "anonymous":
        return True
    if context.is_super_admin:
        return True
    if context.user_id is None:
        return False
    if scope == "super_admin":
        return context.is_super_admin
    if scope == "user":
        allowed = _normalise_ids(article.get("allowed_user_ids", []))
        return context.user_id in allowed
    if scope == "company":
        companies = _normalise_ids(article.get("company_ids", []))
        if not companies:
            return bool(context.memberships)
        return any(company_id in context.memberships for company_id in companies)
    if scope == "company_admin":
        admin_companies = _normalise_ids(article.get("company_admin_ids", []))
        if admin_companies:
            return any(
                company_id in context.memberships
                and bool(context.memberships[company_id].get("is_admin"))
                for company_id in admin_companies
            )
        return any(
            bool(membership.get("is_admin"))
            for membership in context.memberships.values()
        )
    return False


def _membership_has_content_permission(membership: Mapping[str, Any], key: str) -> bool:
    permissions = membership.get("menu_permissions") or membership.get("permissions") or {}
    return isinstance(permissions, Mapping) and str(permissions.get(key) or "none") in {"read", "write"}


async def _role_audience_visible(article: Mapping[str, Any], context: ArticleAccessContext) -> bool:
    """Require both the content capability and an explicit per-record grant."""
    if context.is_super_admin:
        return True
    if str(article.get("permission_scope") or "anonymous") in {"anonymous", "user", "super_admin"}:
        return True
    for company_id, membership in context.memberships.items():
        role_id = membership.get("role_id")
        if role_id is None or not _membership_has_content_permission(membership, "content.knowledge_base"):
            continue
        if await audience_repo.role_can_access(company_id, "knowledge_base", int(article["id"]), int(role_id)):
            return True
    return False


def _article_access_metadata(article: Mapping[str, Any]) -> dict[str, Any]:
    """Return index-only fields needed to re-authorise an article later."""
    return {
        "article_permission_scope": str(article.get("permission_scope") or ""),
        "allowed_user_ids": _normalise_ids(article.get("allowed_user_ids", [])),
        "allowed_company_ids": _normalise_ids(article.get("company_ids", [])),
        "company_admin_ids": _normalise_ids(article.get("company_admin_ids", [])),
        "asset_ids": _normalise_ids(article.get("asset_ids", [])),
        "assets": list(article.get("assets") or []),
    }


def _get_primary_company_name(context: ArticleAccessContext) -> str | None:
    """Get the primary company name for the user context.

    Returns the name of the first company in the user's memberships,
    or None if the user has no company memberships.
    """
    if not context.memberships:
        return None

    # Get the first company from memberships
    # Memberships are stored as {company_id: membership_data}
    for membership in context.memberships.values():
        company_name = membership.get("company_name")
        if company_name:
            return str(company_name)

    return None


def _section_visible(
    section: Mapping[str, Any], context: ArticleAccessContext | None
) -> bool:
    """Check if a section is visible to the user based on company permissions.

    Sections without company restrictions are visible to all.
    Sections with company restrictions are only visible to users in those companies.
    """
    allowed_company_ids = section.get("allowed_company_ids", [])

    # If no company restrictions, section is visible to all
    if not allowed_company_ids:
        return True

    # If no context (anonymous user), hide restricted sections
    if not context:
        return False

    # Super admins can see all sections
    if context.is_super_admin:
        return True

    # Check if user is a member of any allowed company
    user_company_ids = set(context.memberships.keys())
    allowed_company_id_set = {
        int(cid) for cid in allowed_company_ids if isinstance(cid, (int, str))
    }

    return bool(user_company_ids & allowed_company_id_set)


def _serialise_article(
    article: Mapping[str, Any],
    *,
    include_content: bool,
    include_permissions: bool,
    context: ArticleAccessContext | None = None,
) -> dict[str, Any]:
    base = {
        "id": int(article.get("id")),
        "slug": str(article.get("slug")),
        "title": str(article.get("title")),
        "summary": article.get("summary"),
        "ai_tags": list(article.get("ai_tags") or []),
        "excluded_ai_tags": list(article.get("excluded_ai_tags") or []),
        "manual_ai_tags": list(article.get("manual_ai_tags") or []),
        "permission_scope": str(article.get("permission_scope")),
        "is_published": bool(article.get("is_published")),
        "lifecycle_status": str(article.get("lifecycle_status") or "draft"),
        "owner_id": article.get("owner_id"),
        "review_due_at": article.get("review_due_at_utc"),
        "review_due_at_iso": _isoformat(article.get("review_due_at_utc")),
        "updated_at": article.get("updated_at_utc"),
        "updated_at_iso": _isoformat(article.get("updated_at_utc")),
        "published_at": article.get("published_at_utc"),
        "published_at_iso": _isoformat(article.get("published_at_utc")),
        "allowed_user_ids": [],
        "allowed_company_ids": [],
        "company_admin_ids": [],
        "sections": [],
        "created_by": article.get("created_by"),
        "created_at": article.get("created_at_utc"),
        "created_at_iso": _isoformat(article.get("created_at_utc")),
    }

    # Determine company name for conditional processing
    company_name = _get_primary_company_name(context) if context else None

    sections_payload = article.get("sections") or []
    serialised_sections: list[dict[str, Any]] = []
    for index, section in enumerate(sections_payload, start=1):
        # Filter sections based on company permissions (unless admin is editing)
        if not include_permissions and not _section_visible(section, context):
            continue

        content = section.get("content") or ""
        heading = section.get("heading")
        section_id = section.get("id")
        allowed_company_ids = section.get("allowed_company_ids", [])

        # Process conditional blocks in section content
        if content and not include_permissions:
            # Only process conditionals for end-user views, not for admin editing
            content = process_conditionals(content, company_name=company_name)

        section_data = {
            "position": section.get("position") or index,
            "heading": heading if isinstance(heading, str) else None,
            "content": content,
        }

        # Include section ID and company IDs for admin views
        if include_permissions:
            section_data["id"] = section_id
            section_data["allowed_company_ids"] = _normalise_ids(allowed_company_ids)

        serialised_sections.append(section_data)
    base["sections"] = serialised_sections
    if include_content:
        article_content = article.get("content")
        if not article_content and serialised_sections:
            article_content = _combine_sections_html(serialised_sections)
        else:
            # Process conditionals in the combined content as well
            if article_content and not include_permissions:
                article_content = process_conditionals(
                    article_content, company_name=company_name
                )
        base["content"] = article_content or ""
    if include_permissions:
        # Collect all companies referenced in conditional blocks across all sections
        all_conditional_companies: set[str] = set()
        for section in sections_payload:
            content = section.get("content") or ""
            if content:
                companies = get_conditional_companies(str(content))
                all_conditional_companies.update(companies)

        # Also check the combined content if it exists
        article_content = article.get("content")
        if article_content:
            companies = get_conditional_companies(str(article_content))
            all_conditional_companies.update(companies)

        base.update(
            {
                "allowed_user_ids": _normalise_ids(article.get("allowed_user_ids", [])),
                "allowed_company_ids": _normalise_ids(article.get("company_ids", [])),
                "company_admin_ids": _normalise_ids(
                    article.get("company_admin_ids", [])
                ),
                "conditional_companies": sorted(all_conditional_companies),
                "asset_ids": _normalise_ids(article.get("asset_ids", [])),
                "assets": list(article.get("assets") or []),
                "attachments": list(article.get("attachments") or []),
            }
        )
    return base


async def list_admin_article_summaries(user: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return the unrestricted catalogue only for a super administrator."""
    if not user.get("is_super_admin"):
        raise PermissionError("Super administrator access is required")
    articles = await kb_repo.list_article_summaries()
    return [
        _serialise_article(article, include_content=False, include_permissions=False)
        for article in articles
    ]


async def list_articles_for_context(
    context: ArticleAccessContext,
    *,
    include_unpublished: bool = False,
    include_permissions: bool = False,
) -> list[dict[str, Any]]:
    articles = await kb_repo.list_articles(include_unpublished=include_unpublished)
    visible: list[dict[str, Any]] = []
    for article in articles:
        lifecycle = article.get("lifecycle_status") or ("published" if article.get("is_published") else "draft")
        publishable = article.get("is_published") and lifecycle == "published"
        if include_unpublished or publishable:
            if ((_article_visible(article, context) and await _role_audience_visible(article, context)) or include_permissions):
                visible.append(
                    _serialise_article(
                        article,
                        include_content=False,
                        include_permissions=include_permissions,
                        context=context,
                    )
                )
        elif include_permissions and context.is_super_admin:
            visible.append(
                _serialise_article(
                    article,
                    include_content=False,
                    include_permissions=True,
                    context=context,
                )
            )
    return visible


async def get_article_by_slug_for_context(
    slug: str,
    context: ArticleAccessContext,
    *,
    include_unpublished: bool = False,
    include_permissions: bool = False,
) -> dict[str, Any] | None:
    article = await kb_repo.get_article_by_slug(slug)
    if not article:
        return None
    if (
        not include_unpublished
        and (
            not article.get("is_published")
            or (article.get("lifecycle_status") or "published") != "published"
        )
        and not context.is_super_admin
    ):
        return None
    if (not _article_visible(article, context) or not await _role_audience_visible(article, context)) and not (
        include_permissions and context.is_super_admin
    ):
        return None
    return _serialise_article(
        article,
        include_content=True,
        include_permissions=include_permissions,
        context=context,
    )


async def create_article(
    payload: Mapping[str, Any],
    *,
    author_id: int | None,
    notifier: RefreshNotifier | None = None,
) -> dict[str, Any]:
    permission_scope = str(payload.get("permission_scope") or "anonymous")
    is_published = bool(payload.get("is_published", False))
    now = datetime.now(timezone.utc)
    published_at = now if is_published else None
    sections_input = _extract_sections_sequence(payload.get("sections"))
    prepared_sections, combined_content = _prepare_sections(
        sections_input,
        fallback_content=payload.get("content"),
        fallback_title=payload.get("title"),
    )
    if not combined_content:
        raise ValueError("At least one section with content is required")
    title_value = str(payload.get("title"))
    summary_value = payload.get("summary")
    created = await kb_repo.create_article(
        slug=str(payload.get("slug")),
        title=title_value,
        summary=summary_value,
        content=combined_content,
        permission_scope=permission_scope,
        is_published=is_published,
        published_at=published_at,
        created_by=author_id,
        ai_tags=None,
        owner_id=payload.get("owner_id") or author_id,
        lifecycle_status=("published" if is_published else str(payload.get("lifecycle_status") or "draft")),
        review_due_at=payload.get("review_due_at"),
    )
    await _sync_relations(created["id"], permission_scope, payload)
    await _sync_role_audience(created["id"], permission_scope, payload)
    await kb_repo.replace_article_sections(created["id"], prepared_sections)
    await kb_repo.replace_article_assets(created["id"], payload.get("asset_ids") or [])
    refreshed = await kb_repo.get_article_by_id(created["id"])
    if not refreshed:
        raise RuntimeError("Failed to load knowledge base article after creation")
    resolved_notifier = notifier or refresh_notifier
    await resolved_notifier.broadcast_refresh(reason="knowledge_base:article_created")
    await _schedule_article_ai_tags(
        created["id"],
        title_value,
        summary_value,
        prepared_sections,
        combined_content,
        notifier=notifier,
    )
    return refreshed


async def update_article(
    article_id: int,
    payload: Mapping[str, Any],
    *,
    notifier: RefreshNotifier | None = None,
    editor_id: int | None = None,
) -> dict[str, Any]:
    current = await kb_repo.get_article_by_id(article_id)
    if not current:
        raise ValueError("Article not found")
    # Capture the complete pre-edit state before destructive section/relation writes.
    await kb_repo.create_article_version(current, created_by=editor_id)
    updates: dict[str, Any] = {}
    if "slug" in payload:
        updates["slug"] = payload.get("slug")
    if "title" in payload:
        updates["title"] = payload.get("title")
    if "summary" in payload:
        updates["summary"] = payload.get("summary")
    sections_update_required = False
    prepared_sections: list[dict[str, Any]] = _extract_sections_sequence(
        current.get("sections")
    )
    if "sections" in payload or "content" in payload or "title" in payload:
        sections_payload = (
            payload.get("sections")
            if "sections" in payload
            else current.get("sections")
        )
        prepared_sections, combined_content = _prepare_sections(
            _extract_sections_sequence(sections_payload),
            fallback_content=(
                payload.get("content")
                if "content" in payload
                else current.get("content")
            ),
            fallback_title=(
                payload.get("title") if "title" in payload else current.get("title")
            ),
        )
        if not combined_content:
            raise ValueError("At least one section with content is required")
        updates["content"] = combined_content
        sections_update_required = True
    if "permission_scope" in payload:
        updates["permission_scope"] = payload.get("permission_scope")
    for field in ("owner_id", "review_due_at", "lifecycle_status"):
        if field in payload:
            updates[field] = payload.get(field)
    published_flag = payload.get("is_published")
    if published_flag is not None:
        updates["is_published"] = bool(published_flag)
        updates["published_at"] = (
            datetime.now(timezone.utc) if updates["is_published"] else None
        )
        updates["lifecycle_status"] = "published" if updates["is_published"] else str(payload.get("lifecycle_status") or "draft")
    title_for_ai_source = updates.get("title", current.get("title"))
    title_for_ai = str(title_for_ai_source) if title_for_ai_source is not None else ""
    summary_for_ai = (
        updates.get("summary") if "summary" in updates else current.get("summary")
    )
    content_for_ai = updates.get("content", current.get("content") or "")
    if updates:
        current = await kb_repo.update_article(article_id, **updates)
    permission_scope = str(current.get("permission_scope"))
    await _sync_relations(article_id, permission_scope, payload)
    await _sync_role_audience(article_id, permission_scope, payload)
    if sections_update_required:
        await kb_repo.replace_article_sections(article_id, prepared_sections)
    if "asset_ids" in payload:
        await kb_repo.replace_article_assets(article_id, payload.get("asset_ids") or [])
    refreshed = await kb_repo.get_article_by_id(article_id)
    if not refreshed:
        raise RuntimeError("Failed to refresh article after update")
    await _schedule_article_ai_tags(
        article_id,
        title_for_ai,
        summary_for_ai,
        prepared_sections,
        str(content_for_ai),
        notifier=notifier,
    )
    resolved_notifier = notifier or refresh_notifier
    await resolved_notifier.broadcast_refresh(reason="knowledge_base:article_updated")
    return refreshed


async def delete_article(
    article_id: int, *, notifier: RefreshNotifier | None = None
) -> None:
    await kb_repo.delete_article(article_id)
    resolved_notifier = notifier or refresh_notifier
    await resolved_notifier.broadcast_refresh(reason="knowledge_base:article_deleted")


async def refresh_article_ai_tags(
    article_id: int, *, notifier: RefreshNotifier | None = None
) -> None:
    """Refresh the AI-generated tags for a knowledge base article."""
    article = await kb_repo.get_article_by_id(article_id)
    if not article:
        return

    title = str(article.get("title", ""))
    summary = article.get("summary")
    sections = article.get("sections", [])
    content = article.get("content", "")

    await _schedule_article_ai_tags(
        article_id,
        title,
        summary,
        sections,
        content,
        notifier=notifier,
    )


async def _sync_relations(
    article_id: int, permission_scope: str, payload: Mapping[str, Any]
) -> None:
    allowed_users = payload.get("allowed_user_ids") or []
    allowed_companies = payload.get("allowed_company_ids") or []
    await kb_repo.replace_article_users(
        article_id, allowed_users if permission_scope == "user" else []
    )
    if permission_scope == "company":
        await kb_repo.replace_article_companies(
            article_id, allowed_companies, require_admin=False
        )
        await kb_repo.replace_article_companies(article_id, [], require_admin=True)
    elif permission_scope == "company_admin":
        await kb_repo.replace_article_companies(
            article_id, allowed_companies, require_admin=True
        )
        await kb_repo.replace_article_companies(article_id, [], require_admin=False)
    else:
        await kb_repo.replace_article_companies(article_id, [], require_admin=False)
        await kb_repo.replace_article_companies(article_id, [], require_admin=True)


async def _sync_role_audience(article_id: int, permission_scope: str, payload: Mapping[str, Any]) -> None:
    """Store an explicit deny-by-default audience for company publications."""
    if "allowed_role_ids" not in payload:
        return
    company_ids = _normalise_ids(payload.get("allowed_company_ids") or [])
    role_ids = _normalise_ids(payload.get("allowed_role_ids") or [])
    if permission_scope not in {"company", "company_admin"}:
        company_ids = []
        role_ids = []
    for company_id in company_ids:
        await audience_repo.replace_roles(company_id, "knowledge_base", article_id, role_ids)


def _build_excerpt(content: str, query: str, summary: str | None) -> str | None:
    lowered = content.lower()
    query_lower = query.lower()
    index = lowered.find(query_lower)
    if index == -1:
        source = summary or content
        if not source:
            return None
        return source[:240].strip()
    start = max(0, index - 160)
    end = min(len(content), index + 160)
    excerpt = content[start:end].strip()
    if start > 0:
        excerpt = "…" + excerpt
    if end < len(content):
        excerpt = excerpt + "…"
    return excerpt


def _render_prompt(query: str, articles: list[Mapping[str, Any]]) -> str:
    records = [UntrustedRecord("kb-query", "authenticated portal user query", query, "Use only to determine which supplied articles answer the question")]
    for article in articles:
        content = " ".join(nh3.clean(str(article.get("content") or ""), tags=frozenset()).split())
        snippet = content[:1000]
        slug = str(article.get("slug") or article.get("id") or "unknown")
        records.append(UntrustedRecord(f"kb:{slug}", "authorized knowledge base article", {"title": article.get("title"), "slug": slug, "summary": article.get("summary"), "content": snippet}, "Use only as evidence for the answer and cite it as [KB:" + slug + "]"))
    return build_prompt("Summarize relevant supplied articles. Cite only supplied records using [KB:slug].", records, task="Provide a concise answer with bullet points when appropriate.")


def _tokenise(text: str) -> list[str]:
    if not text:
        return []
    return _WORD_PATTERN.findall(text.lower())


def _score_article(
    article: Mapping[str, Any], *, query: str, tokens: Sequence[str]
) -> int:
    if not tokens:
        return 0

    haystack_parts: list[str] = []
    title = article.get("title") or ""
    summary = article.get("summary") or ""
    content = article.get("content") or ""
    slug = article.get("slug") or ""
    ai_tags = article.get("ai_tags") or []
    manual_ai_tags = article.get("manual_ai_tags") or []
    sections = article.get("sections") or []

    for value in (title, summary, content, slug):
        if isinstance(value, str):
            haystack_parts.append(value.lower())

    if isinstance(ai_tags, Sequence) and not isinstance(ai_tags, (str, bytes)):
        for tag in ai_tags:
            if isinstance(tag, str):
                haystack_parts.append(tag.lower())

    if isinstance(manual_ai_tags, Sequence) and not isinstance(
        manual_ai_tags, (str, bytes)
    ):
        for tag in manual_ai_tags:
            if isinstance(tag, str):
                haystack_parts.append(tag.lower())

    if isinstance(sections, Sequence) and not isinstance(sections, (str, bytes)):
        for section in sections:
            if isinstance(section, Mapping):
                heading = section.get("heading")
                if isinstance(heading, str):
                    haystack_parts.append(heading.lower())

    haystack_text = " ".join(haystack_parts)
    if not haystack_text:
        return 0

    score = 0
    query_lower = query.lower()

    # Count token occurrences first to determine actual relevance
    haystack_tokens = Counter(_tokenise(haystack_text))
    token_score = 0
    matched_tokens = 0
    for token in tokens:
        occurrences = haystack_tokens.get(token, 0)
        if occurrences:
            token_score += min(occurrences, 3)
            matched_tokens += 1

    # Only apply exact query bonus if there's also good token coverage
    # This prevents articles that just mention a word once from scoring highly
    if query_lower and query_lower in haystack_text:
        # For single-word queries, only add bonus if word appears multiple times (token_score >= 2)
        # For multi-word queries, add bonus if at least half the tokens are present
        if len(tokens) == 1:
            # Single word: only bonus if it appears at least twice
            if token_score >= 2:
                score += max(len(query_lower), 4)
        else:
            # Multi-word: bonus if reasonable token coverage
            # Require matching at least half the query tokens
            if matched_tokens >= (len(tokens) + 1) // 2:
                score += max(len(query_lower), 4)

    score += token_score

    # For multi-word queries, require matching multiple distinct tokens
    # to avoid false positives from common/generic words
    if len(tokens) >= 4 and matched_tokens < 3:
        return 0
    elif len(tokens) == 3 and matched_tokens < 2:
        return 0

    return score


async def list_accessible_search_articles(
    context: ArticleAccessContext,
    *,
    limit: int | None = None,
    include_access_metadata: bool = False,
) -> list[dict[str, Any]]:
    """Return all articles visible to a search user for complete RAG indexing."""

    candidates = await kb_repo.list_articles(include_unpublished=context.is_super_admin)
    visible: list[dict[str, Any]] = []
    for article in candidates:
        if not article.get("is_published") and not context.is_super_admin:
            continue
        if not _article_visible(article, context):
            continue
        authorised = _serialise_article(
            article, include_content=True, include_permissions=False, context=context
        )
        searchable_content = (
            _combine_sections_html(authorised.get("sections") or [])
            if article.get("sections")
            else authorised.get("content") or ""
        )
        content_parts = [
            authorised.get("summary"),
            searchable_content,
            *(section.get("content") for section in authorised.get("sections", [])),
        ]
        excerpt_source = "\n".join(str(part or "") for part in content_parts if part)
        result = {
            "id": int(article.get("id")),
            "slug": str(article.get("slug")),
            "title": str(article.get("title")),
            "summary": article.get("summary"),
            "excerpt": _build_excerpt(excerpt_source, "", article.get("summary")),
            "content": searchable_content,
            "sections": authorised.get("sections") or [],
            "ai_tags": authorised.get("ai_tags") or [],
            "manual_ai_tags": authorised.get("manual_ai_tags") or [],
            "updated_at_iso": _isoformat(article.get("updated_at_utc")),
        }
        if include_access_metadata:
            result.update(_article_access_metadata(article))
        visible.append(result)
        if limit is not None and len(visible) >= limit:
            break
    return visible


# Learning is a nudge; a slow embedding server must not hold up KB search.
_LEARNING_EMBED_TIMEOUT_SECONDS = 3.0


async def _apply_link_learning(
    query: str, scored: list[tuple[float, float, Mapping[str, Any]]], min_score: float
) -> list[tuple[float, float, Mapping[str, Any]]]:
    """Scale keyword scores by technician feedback on similar tickets."""
    lessons = await ai_learning.lessons_or_empty()
    keyed = [lessons.get(("knowledge_base", str(article.get("id")))) for _, _, article in scored]
    if not any(keyed):
        return scored
    try:
        query_embedding = await asyncio.wait_for(embed_query(query), _LEARNING_EMBED_TIMEOUT_SECONDS)
    except Exception as exc:
        log_warning("Could not embed KB search query for AI link lessons", error=str(exc))
        return scored
    now = datetime.now(timezone.utc)
    adjusted: list[tuple[float, float, Mapping[str, Any]]] = []
    for (score, updated_ts, article), article_lessons in zip(scored, keyed):
        if article_lessons:
            adjustment = ai_learning.link_adjustment(article_lessons, query_embedding, now=now)
            score = score * (1 + adjustment / ai_learning.MAX_PENALTY * 0.9)
            if score < min_score:
                continue
        adjusted.append((score, updated_ts, article))
    return adjusted


async def _apply_meaning(
    query: str,
    scored: list[tuple[float, float, Mapping[str, Any]]],
    visible: Mapping[str, Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Combine the word matches with articles that mean the same thing.

    Only articles in ``visible`` can be returned: the reader's own access check
    has already passed for those.
    """

    rag_retrieval = import_module("app.services.rag_retrieval")

    by_words = [article for _, _, article in scored]
    try:
        by_meaning = await asyncio.wait_for(
            rag_retrieval.rank_by_meaning(
                query, "knowledge_base", visible.keys(),
                min_similarity=get_settings().rag_kb_min_similarity,
            ),
            _LEARNING_EMBED_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - word matches are still useful
        log_warning("Knowledge base search by meaning failed", error=type(exc).__name__)
        return by_words
    # Reciprocal rank fusion: a place in either list counts, both count more.
    points: dict[int, float] = {}
    articles: dict[int, Mapping[str, Any]] = {}
    for ranking in (by_words, [visible[source_id] for source_id in by_meaning]):
        for position, article in enumerate(ranking):
            article_id = int(article["id"])
            articles[article_id] = article
            points[article_id] = points.get(article_id, 0.0) + 1 / (60 + position)
    return [articles[key] for key in sorted(points, key=lambda key: points[key], reverse=True)]


async def search_articles(
    query: str,
    context: ArticleAccessContext,
    *,
    limit: int = 8,
    use_ollama: bool = True,
    include_access_metadata: bool = False,
    semantic: bool | None = None,
) -> dict[str, Any]:
    """Search the articles this reader may see.

    ``semantic`` also matches articles by meaning, which sends the query to the
    embedding server. By default that is done for signed-in readers only.
    """

    candidates = await kb_repo.list_articles(include_unpublished=context.is_super_admin)
    readable: dict[str, Mapping[str, Any]] = {}
    tokens = _tokenise(query)
    scored: list[tuple[int, float, Mapping[str, Any]]] = []

    # Minimum score threshold to filter out weakly related articles
    # Articles must have meaningful relevance to be included
    min_score_threshold = 3

    for article in candidates:
        if not article.get("is_published") and not context.is_super_admin:
            continue
        if not _article_visible(article, context):
            continue
        for key in ("id", "slug"):  # either identifies the article in the index
            if article.get(key):
                readable[str(article[key])] = article
        score = _score_article(article, query=query, tokens=tokens)
        if score < min_score_threshold:
            continue
        updated = article.get("updated_at_utc") or article.get("updated_at")
        updated_ts = 0.0
        if isinstance(updated, datetime):
            updated_ts = updated.timestamp()
        scored.append((score, updated_ts, article))

    # Anonymous searches never trigger the outbound embedding call.
    if semantic is None:
        semantic = context.user_id is not None
    if semantic and not await ai_consent.is_ai_allowed_for_user(context.user_id):
        semantic = False
    if semantic:
        scored = await _apply_link_learning(query, scored, min_score_threshold)
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    matches = (
        await _apply_meaning(query, scored, readable)
        if semantic
        else [article for _, _, article in scored]
    )
    visible = [dict(article) for article in matches[:limit]]
    results: list[dict[str, Any]] = []
    for article in visible:
        authorised = _serialise_article(
            article, include_content=True, include_permissions=False, context=context
        )
        searchable_content = (
            _combine_sections_html(authorised.get("sections") or [])
            if article.get("sections")
            else authorised.get("content") or ""
        )
        # Excerpts and AI prompts must only use the permission-filtered,
        # conditional-processed content: raw article content can contain
        # sections or conditional blocks restricted to other companies.
        content = str(searchable_content or "")
        summary = article.get("summary")
        result = {
            "id": int(article.get("id")),
            "slug": str(article.get("slug")),
            "title": str(article.get("title")),
            "summary": summary,
            "excerpt": _build_excerpt(content, query, summary),
            "content": searchable_content,
            "sections": authorised.get("sections") or [],
            "ai_tags": authorised.get("ai_tags") or [],
            "manual_ai_tags": authorised.get("manual_ai_tags") or [],
            "updated_at_iso": _isoformat(article.get("updated_at_utc")),
        }
        if include_access_metadata:
            result.update(_article_access_metadata(article))
        results.append(result)
    ollama_status = "skipped"
    ollama_model: str | None = None
    ollama_summary: str | None = None
    if results and use_ollama:
        prompt = _render_prompt(query, results[:3])
        try:
            response = await modules_service.trigger_module(
                "ollama", {"prompt": prompt}, background=False
            )
        except Exception as exc:  # pragma: no cover - network interaction
            log_error("Knowledge base Ollama search failed", error=str(exc))
            ollama_status = "error"
            ollama_summary = None
        else:
            ollama_status = str(response.get("status") or "unknown")
            ollama_model = response.get("model")
            if modules_service.module_result_succeeded(response):
                payload = response.get("response")
                if isinstance(payload, Mapping):
                    ollama_summary = payload.get("response") or payload.get("message")
                    if not ollama_model:
                        model_candidate = payload.get("model")
                        if isinstance(model_candidate, str):
                            ollama_model = model_candidate
                elif isinstance(payload, str):
                    ollama_summary = payload
    return {
        "results": results,
        "ollama_status": ollama_status,
        "ollama_model": ollama_model,
        "ollama_summary": ollama_summary,
    }
