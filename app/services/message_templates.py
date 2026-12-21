from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from html import escape as html_escape
from threading import RLock
from typing import Any, Mapping

from loguru import logger
from redis.exceptions import RedisError

from app.repositories import message_templates as template_repo
from app.services.redis import get_redis_client


@dataclass(slots=True)
class MessageTemplate:
    id: int
    slug: str
    name: str
    description: str | None
    content_type: str
    content: str
    created_at: datetime | None
    updated_at: datetime | None


_SLUG_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,118}[a-z0-9])?$")
_CONTENT_TYPE_MAP = {
    "text": "text/plain",
    "plain": "text/plain",
    "text/plain": "text/plain",
    "html": "text/html",
    "text/html": "text/html",
}

_CACHE_LOCK = RLock()
_TEMPLATE_CACHE: dict[str, MessageTemplate] = {}
_REDIS_CACHE_KEY = "message-templates:records"
_CACHE_FINGERPRINT: tuple[Any, ...] | None = None



_TOKEN_PATTERN = re.compile(r"{{\s*([a-zA-Z0-9_.-]+)\s*}}")


def _project_sequence_field(value: Sequence[Any], field: str) -> str | None:
    projected: list[str] = []
    for item in value:
        item_value: Any = None
        if isinstance(item, Mapping):
            item_value = item.get(field)
        elif not isinstance(item, (str, bytes, bytearray)):
            item_value = getattr(item, field, None)
        if item_value is None:
            continue
        rendered = str(item_value).strip()
        if rendered:
            projected.append(rendered)
    if not projected:
        return None
    return ", ".join(projected)


def _resolve_context_value(context: Mapping[str, Any], path: str) -> Any:
    current: Any = context
    for part in path.split("."):
        if isinstance(current, Mapping):
            current = current.get(part)
        elif isinstance(current, Sequence) and not isinstance(current, (str, bytes, bytearray)):
            try:
                index = int(part)
            except (TypeError, ValueError):
                current = _project_sequence_field(current, part)
            else:
                current = current[index] if 0 <= index < len(current) else None
        else:
            current = getattr(current, part, None)
        if current is None:
            return ""
    return current


class _ContextTokens:
    """Token lookup for block conditions: holiday tokens, then context paths."""

    __slots__ = ("_context", "_holiday_tokens")

    def __init__(self, context: Mapping[str, Any], holiday_tokens: Mapping[str, Any]) -> None:
        self._context = context
        self._holiday_tokens = holiday_tokens

    def get(self, key: Any, default: Any = None) -> Any:
        if key in self._holiday_tokens:
            return self._holiday_tokens[key]
        if not isinstance(key, str):
            return default
        value = _resolve_context_value(self._context, key)
        if value not in (None, ""):
            return value
        # A known context field that is blank or missing is false, not its name.
        first = key.split(".", 1)[0]
        if isinstance(self._context, Mapping) and first in self._context:
            return ""
        return default


def _holiday_tokens() -> dict[str, Any]:
    from app.services import conditional_expressions, holidays

    tokens: dict[str, Any] = dict(holidays.holiday_tokens())
    tokens[conditional_expressions.HOLIDAY_NAMES_KEY] = [
        str(record.get("name") or "") for record in holidays.active_holidays()
    ]
    return tokens


def render_content(content: str, context: Mapping[str, Any], *, escape_html: bool = False) -> str:
    """Render ``{{if …}}`` blocks and ``{{ dotted.path }}`` tokens using the supplied context."""

    from app.services import conditional_expressions

    holiday_tokens = _holiday_tokens()
    content = conditional_expressions.process_blocks(
        content, _ContextTokens(context, holiday_tokens)
    )

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        value = _resolve_context_value(context, name)
        if value in (None, "") and name.startswith("holiday"):
            value = holiday_tokens.get(name, "")
        rendered = "" if value is None else str(value)
        return html_escape(rendered, quote=True) if escape_html else rendered

    return _TOKEN_PATTERN.sub(replace, content)


async def with_tray_deployment_url(content: str, context: Mapping[str, Any]) -> Mapping[str, Any]:
    """Add the company's tray deployment URL to ``context`` when ``content`` uses it.

    The URL needs a database lookup, so it is only resolved for content that
    references ``{{ tray.deploymentUrl }}`` or one of its aliases.
    """

    from app.services import dynamic_variables, tray_deployment

    if not any(
        match.group(1).lower() in dynamic_variables.TRAY_DEPLOYMENT_URL_VARIABLES
        for match in _TOKEN_PATTERN.finditer(content or "")
    ):
        return context
    url = await tray_deployment.company_deployment_url(
        dynamic_variables._extract_company_id(context, None)
    )
    existing = context.get("tray")
    tray = dict(existing) if isinstance(existing, Mapping) else {}
    tray.update({"deploymentUrl": url, "deployment_url": url})
    return {**context, "tray": tray, "tray_deployment_url": url, "TRAY_DEPLOYMENT_URL": url}


async def render_template_content(
    slug: str,
    context: Mapping[str, Any],
    *,
    default_content: str,
    default_content_type: str = "text/html",
) -> tuple[str, str]:
    """Render a stored message template or a caller-provided default."""

    from app.services import holidays

    await holidays.ensure_cache_current()
    template = await get_template_by_slug(slug)
    content = str((template or {}).get("content") or default_content)
    content_type = _normalise_content_type((template or {}).get("content_type") or default_content_type)
    context = await with_tray_deployment_url(content, context)
    return render_content(content, context, escape_html=content_type == "text/html"), content_type


def _normalise_slug(slug: str) -> str:
    candidate = slug.strip().lower().replace(" ", "-")
    if not _SLUG_PATTERN.fullmatch(candidate):
        raise ValueError(
            "Slug must contain only lowercase letters, numbers, dots, hyphens, or underscores"
        )
    return candidate


def _build_clone_slug_candidate(source_slug: str, index: int | None = None) -> str:
    suffix = "-copy" if index is None else f"-copy-{index}"
    max_base_length = 120 - len(suffix)
    base = source_slug[:max_base_length].rstrip("._-")
    return f"{base}{suffix}"


async def _generate_clone_slug(source_slug: str) -> str:
    candidate = _build_clone_slug_candidate(source_slug)
    if not await template_repo.get_template_by_slug(candidate):
        return candidate
    for index in range(2, 1000):
        candidate = _build_clone_slug_candidate(source_slug, index)
        if not await template_repo.get_template_by_slug(candidate):
            return candidate
    raise ValueError("Unable to generate a unique clone slug")


def _normalise_content_type(content_type: str | None) -> str:
    if not content_type:
        return "text/plain"
    candidate = content_type.strip().lower()
    return _CONTENT_TYPE_MAP.get(candidate, "text/plain")


def _coerce_template(record: Mapping[str, Any]) -> MessageTemplate:
    slug = _normalise_slug(str(record.get("slug") or ""))
    content_type = _normalise_content_type(record.get("content_type"))
    description = record.get("description")
    if description is not None and not isinstance(description, str):
        description = str(description)
    created_at = record.get("created_at")
    updated_at = record.get("updated_at")
    if isinstance(created_at, str):
        try:
            created_at = datetime.fromisoformat(created_at)
        except ValueError:
            created_at = None
    if isinstance(updated_at, str):
        try:
            updated_at = datetime.fromisoformat(updated_at)
        except ValueError:
            updated_at = None
    if created_at is not None and not isinstance(created_at, datetime):
        created_at = None
    if updated_at is not None and not isinstance(updated_at, datetime):
        updated_at = None
    return MessageTemplate(
        id=int(record.get("id") or 0),
        slug=slug,
        name=str(record.get("name") or slug),
        description=description,
        content_type=content_type,
        content=str(record.get("content") or ""),
        created_at=created_at,
        updated_at=updated_at,
    )


def _to_dict(template: MessageTemplate) -> dict[str, Any]:
    return asdict(template)


def _json_default(value: Any) -> str:
    """Encode cache values that have a stable JSON representation."""

    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")


def _set_cache(records: list[MessageTemplate]) -> None:
    with _CACHE_LOCK:
        _TEMPLATE_CACHE.clear()
        for template in records:
            _TEMPLATE_CACHE[template.slug] = template


async def _persist_cache_to_redis(records: list[MessageTemplate]) -> None:
    client = get_redis_client()
    if not client:
        return
    payload = [_to_dict(template) for template in records]
    try:
        await client.set(_REDIS_CACHE_KEY, json.dumps(payload, default=_json_default))
    except RedisError as exc:
        logger.warning("Failed to persist message template cache to Redis", error=str(exc))


async def _load_cache_from_redis() -> bool:
    client = get_redis_client()
    if not client:
        return False
    try:
        cached = await client.get(_REDIS_CACHE_KEY)
    except RedisError as exc:
        logger.warning("Failed to load message template cache from Redis", error=str(exc))
        return False
    if not cached:
        return False
    try:
        records = json.loads(cached)
    except (TypeError, ValueError):
        return False
    if not isinstance(records, list):
        return False
    templates: list[MessageTemplate] = []
    for record in records:
        if isinstance(record, Mapping):
            templates.append(_coerce_template(record))
    _set_cache(templates)
    return True


async def preload_cache() -> None:
    if await _load_cache_from_redis():
        logger.debug("Loaded message templates from Redis cache")
        return
    await refresh_cache()


async def refresh_cache() -> None:
    """Reload the in-memory template cache from the database."""

    global _CACHE_FINGERPRINT

    logger.debug("Refreshing message template cache")
    try:
        fingerprint: tuple[Any, ...] | None = await template_repo.get_templates_fingerprint()
    except Exception as exc:  # pragma: no cover - database unavailable
        logger.warning("Failed to read message template fingerprint", error=str(exc))
        fingerprint = None
    templates: list[MessageTemplate] = []
    offset = 0
    batch_size = 200
    while True:
        rows = await template_repo.list_templates(limit=batch_size, offset=offset)
        if not rows:
            break
        templates.extend(_coerce_template(row) for row in rows)
        if len(rows) < batch_size:
            break
        offset += batch_size
    _set_cache(templates)
    with _CACHE_LOCK:
        _CACHE_FINGERPRINT = fingerprint
    await _persist_cache_to_redis(templates)


async def ensure_cache_current() -> None:
    """Reload the cache when templates changed in the database.

    Each worker process keeps its own cache, and only the worker that saved a
    change refreshes it directly. Comparing a cheap database fingerprint lets
    every other worker (and the scheduler) pick up the latest templates the
    next time they render, without a service restart.
    """

    try:
        fingerprint = await template_repo.get_templates_fingerprint()
    except Exception as exc:
        logger.warning("Failed to check message templates for changes", error=str(exc))
        return
    with _CACHE_LOCK:
        if fingerprint == _CACHE_FINGERPRINT:
            return
    try:
        await refresh_cache()
    except Exception as exc:
        logger.warning("Failed to refresh message template cache", error=str(exc))


def iter_templates() -> list[dict[str, Any]]:
    with _CACHE_LOCK:
        return [_to_dict(template) for template in _TEMPLATE_CACHE.values()]


def get_template_from_cache(slug: str) -> dict[str, Any] | None:
    key = _normalise_slug(slug)
    with _CACHE_LOCK:
        template = _TEMPLATE_CACHE.get(key)
        if not template:
            return None
        return _to_dict(template)


async def list_templates(
    *,
    search: str | None = None,
    content_type: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    rows = await template_repo.list_templates(
        search=search,
        content_type=_normalise_content_type(content_type) if content_type else None,
        limit=limit,
        offset=offset,
    )
    return [_to_dict(_coerce_template(row)) for row in rows]


async def get_template(template_id: int) -> dict[str, Any] | None:
    record = await template_repo.get_template(template_id)
    if not record:
        return None
    return _to_dict(_coerce_template(record))


async def get_template_by_slug(slug: str) -> dict[str, Any] | None:
    try:
        normalised = _normalise_slug(slug)
    except ValueError:
        return None
    record = await template_repo.get_template_by_slug(normalised)
    if not record:
        return None
    return _to_dict(_coerce_template(record))


async def create_template(
    *,
    slug: str,
    name: str,
    description: str | None,
    content_type: str,
    content: str,
) -> dict[str, Any]:
    normalised_slug = _normalise_slug(slug)
    normalised_content_type = _normalise_content_type(content_type)
    existing = await template_repo.get_template_by_slug(normalised_slug)
    if existing:
        raise ValueError("A template with this slug already exists")
    clean_description = description.strip() if isinstance(description, str) else description
    if isinstance(clean_description, str) and not clean_description:
        clean_description = None
    record = await template_repo.create_template(
        slug=normalised_slug,
        name=name.strip(),
        description=clean_description,
        content_type=normalised_content_type,
        content=content,
    )
    template = _coerce_template(record)
    await refresh_cache()
    return _to_dict(template)


async def clone_template(template_id: int) -> dict[str, Any] | None:
    source_record = await template_repo.get_template(template_id)
    if not source_record:
        return None
    source = _coerce_template(source_record)
    clone_slug = await _generate_clone_slug(source.slug)
    clone_name = f"{source.name} (Copy)"
    record = await template_repo.create_template(
        slug=clone_slug,
        name=clone_name,
        description=source.description,
        content_type=source.content_type,
        content=source.content,
    )
    template = _coerce_template(record)
    await refresh_cache()
    return _to_dict(template)


async def update_template(template_id: int, **fields: Any) -> dict[str, Any] | None:
    updates: dict[str, Any] = {}
    if "slug" in fields and fields["slug"] is not None:
        updates["slug"] = _normalise_slug(str(fields["slug"]))
        existing_with_slug = await template_repo.get_template_by_slug(updates["slug"])
        if existing_with_slug and int(existing_with_slug.get("id") or 0) != template_id:
            raise ValueError("A template with this slug already exists")
    if "name" in fields and fields["name"] is not None:
        updates["name"] = str(fields["name"]).strip()
    if "description" in fields:
        desc = fields["description"]
        if isinstance(desc, str):
            desc = desc.strip()
            updates["description"] = desc or None
        else:
            updates["description"] = desc
    if "content_type" in fields and fields["content_type"] is not None:
        updates["content_type"] = _normalise_content_type(str(fields["content_type"]))
    if "content" in fields and fields["content"] is not None:
        updates["content"] = str(fields["content"])
    record = await template_repo.update_template(template_id, **updates)
    if not record:
        return None
    await refresh_cache()
    return _to_dict(_coerce_template(record))


async def delete_template(template_id: int) -> bool:
    await template_repo.delete_template(template_id)
    await refresh_cache()
    return True
