"""Ticket attachments that a custom LLM prompt asks the model to read.

An administrator names the files to include as a single file name or a
comma-separated list of extensions (``jpg, pdf, txt``).  Only matching
attachments on the ticket are read.  Images are passed to the model as vision
input; text, PDF and Word files are reduced to their text and passed as
untrusted records so file content can never act as instructions.
"""
from __future__ import annotations

import asyncio
import base64
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from pathlib import PurePath
from typing import Any, Mapping

from loguru import logger
from PIL import Image, UnidentifiedImageError

from app.services.ai_prompt_security import UntrustedRecord

SELECTOR_MAX_LENGTH = 500
DEFAULT_MAX_FILES = 5
MAX_FILES_LIMIT = 20
WINDOWS = ("all", "new", "today")
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_SIDE = 1536
MAX_TEXT_CHARS_PER_FILE = 12000
MAX_TEXT_CHARS_TOTAL = 30000
MAX_PDF_PAGES = 50

_ALL_TOKENS = {"*", "*.*", "all"}
_EXTENSION_PATTERN = re.compile(r"[a-z0-9]{1,10}")
_EXTENSION_ALIASES = {"jpeg": "jpg", "jpe": "jpg", "tif": "tiff", "htm": "html"}

_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_IMAGE_EXTENSIONS = {"jpg", "png", "gif", "webp"}
_TEXT_EXTENSIONS = {"txt", "csv", "tsv", "log", "md", "json"}
_TEXT_MIME_TYPES = {"text/plain", "text/csv", "application/json"}
_PDF_MIME_TYPES = {"application/pdf"}
_DOCX_MIME_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
}


def _canonical_extension(value: str) -> str:
    extension = value.strip().lstrip(".").lower()
    return _EXTENSION_ALIASES.get(extension, extension)


def _extension_of(name: str) -> str:
    return _canonical_extension(PurePath(name).suffix)


@dataclass(frozen=True)
class AttachmentSelector:
    """Which ticket attachments to include, as the administrator wrote it."""

    raw: str
    filenames: frozenset[str] = frozenset()
    extensions: frozenset[str] = frozenset()
    include_all: bool = False

    def matches(self, name: str) -> bool:
        folded = name.strip().casefold()
        if not folded:
            return False
        if self.include_all or folded == self.raw.casefold() or folded in self.filenames:
            return True
        return _extension_of(folded) in self.extensions


def parse_selector(value: Any) -> AttachmentSelector | None:
    """Parse ``include_attachments``; ``None`` means send no attachments.

    Each comma-separated entry is a file name when it has a name and an
    extension (``error.png``), otherwise an extension (``jpg``, ``.jpg`` or
    ``*.jpg``).  ``*`` or ``all`` includes every attachment.
    """

    text = " ".join(str(value or "").split())
    if not text:
        return None
    if len(text) > SELECTOR_MAX_LENGTH:
        raise ValueError(
            f"include_attachments must be {SELECTOR_MAX_LENGTH} characters or fewer"
        )
    filenames: set[str] = set()
    extensions: set[str] = set()
    include_all = False
    for token in (part.strip() for part in text.split(",")):
        if not token:
            continue
        lowered = token.casefold()
        if lowered in _ALL_TOKENS:
            include_all = True
        elif lowered.startswith("*."):
            extensions.add(_validated_extension(lowered[2:], token))
        elif "." in lowered.lstrip("."):
            filenames.add(lowered)
        else:
            extensions.add(_validated_extension(lowered, token))
    if not (filenames or extensions or include_all):
        return None
    return AttachmentSelector(
        raw=text,
        filenames=frozenset(filenames),
        extensions=frozenset(extensions),
        include_all=include_all,
    )


def _validated_extension(value: str, token: str) -> str:
    extension = _canonical_extension(value)
    if not _EXTENSION_PATTERN.fullmatch(extension):
        raise ValueError(
            f"include_attachments entry '{token}' is not a file name or file extension"
        )
    return extension


@dataclass
class LoadedAttachments:
    records: list[UntrustedRecord] = field(default_factory=list)
    images: list[dict[str, str]] = field(default_factory=list)
    included: list[str] = field(default_factory=list)
    included_ids: list[int] = field(default_factory=list)
    unreadable_ids: list[int] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def _uploaded_at_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _kind(name: str, mime_type: str) -> str | None:
    extension = _extension_of(name)
    if mime_type in _IMAGE_MIME_TYPES or extension in _IMAGE_EXTENSIONS:
        return "image"
    if mime_type in _PDF_MIME_TYPES or extension == "pdf":
        return "pdf"
    if mime_type in _DOCX_MIME_TYPES or extension == "docx":
        return "docx"
    if mime_type in _TEXT_MIME_TYPES or extension in _TEXT_EXTENSIONS:
        return "text"
    return None


def _prepare_image(contents: bytes) -> str:
    """Return the image as base64 JPEG, downscaled for the model."""

    with Image.open(BytesIO(contents)) as image:
        image.seek(0)
        frame = image.convert("RGB")
    frame.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    output = BytesIO()
    frame.save(output, format="JPEG", quality=85)
    return base64.b64encode(output.getvalue()).decode("ascii")


def _pdf_text(contents: bytes, limit: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(contents))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("the PDF is password protected")
    parts: list[str] = []
    length = 0
    for page in reader.pages[:MAX_PDF_PAGES]:
        text = page.extract_text() or ""
        parts.append(text)
        length += len(text)
        if length > limit:
            break
    return "\n\n".join(parts)


def _docx_text(contents: bytes) -> str:
    from docx import Document

    document = Document(BytesIO(contents))
    lines = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            lines.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(lines)


def _extract_text(kind: str, contents: bytes, limit: int) -> str:
    if kind == "pdf":
        text = _pdf_text(contents, limit)
    elif kind == "docx":
        text = _docx_text(contents)
    else:
        text = contents.decode("utf-8", errors="replace")
    return "\n".join(line.rstrip() for line in text.replace("\x00", "").splitlines()).strip()


async def load_ticket_attachments(
    ticket_id: int,
    selector: AttachmentSelector,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    exclude_ids: set[int] | frozenset[int] = frozenset(),
    uploaded_since: datetime | None = None,
) -> LoadedAttachments:
    """Read the ticket attachments matching ``selector`` for an LLM prompt.

    ``exclude_ids`` drops files already processed and ``uploaded_since``
    (UTC) drops files uploaded before that moment; neither is reported as
    skipped, because they are not candidates at all.
    """

    from app.repositories import ticket_attachments as attachments_repo
    from app.services import ticket_attachments as attachments_service

    loaded = LoadedAttachments()
    text_budget = MAX_TEXT_CHARS_TOTAL
    for attachment in await attachments_repo.list_attachments(ticket_id):
        name = str(attachment.get("original_filename") or attachment.get("filename") or "")
        if not selector.matches(name):
            continue
        if attachment.get("id") is not None and int(attachment["id"]) in exclude_ids:
            continue
        if uploaded_since is not None:
            uploaded_at = _uploaded_at_utc(attachment.get("uploaded_at"))
            if uploaded_at is None or uploaded_at < uploaded_since:
                continue

        def skip(reason: str, *, retry: bool = False) -> None:
            loaded.skipped.append({"filename": name, "reason": reason})
            if not retry and attachment.get("id") is not None:
                loaded.unreadable_ids.append(int(attachment["id"]))

        mime_type = str(attachment.get("mime_type") or "").lower()
        kind = _kind(name, mime_type)
        if kind is None:
            skip("the AI cannot read this type of file")
            continue
        if len(loaded.included) >= max_files:
            skip(f"only the {max_files} most recent matching files are read", retry=True)
            continue
        if kind != "image" and text_budget <= 0:
            skip("the text limit for attachments was reached", retry=True)
            continue
        path = attachments_service.attachment_path(attachment)
        try:
            size = path.stat().st_size
            if size > MAX_FILE_BYTES:
                skip("the file is too large for the AI to read")
                continue
            contents = await asyncio.to_thread(path.read_bytes)
            if kind == "image":
                data = await asyncio.to_thread(_prepare_image, contents)
            else:
                text = await asyncio.to_thread(
                    _extract_text, kind, contents, min(MAX_TEXT_CHARS_PER_FILE, text_budget)
                )
        except OSError:
            skip("the file could not be found in storage", retry=True)
            continue
        except (UnidentifiedImageError, Image.DecompressionBombError):
            skip("the image could not be read")
            continue
        except Exception as exc:  # malformed documents raise library-specific errors
            logger.warning(
                "Unable to read ticket attachment for AI prompt",
                ticket_id=ticket_id,
                attachment_id=attachment.get("id"),
                error=str(exc),
            )
            skip("the file could not be read")
            continue

        record_id = f"ticket-attachment:{attachment.get('id')}"
        if kind == "image":
            loaded.images.append({"mime_type": "image/jpeg", "data": data})
            content: dict[str, Any] = {
                "filename": name,
                "type": "image",
                "image_number": len(loaded.images),
            }
        else:
            if not text:
                skip("no readable text was found in the file")
                continue
            limit = min(MAX_TEXT_CHARS_PER_FILE, text_budget)
            content = {
                "filename": name,
                "type": kind,
                "text": text[:limit],
                "truncated": len(text) > limit,
            }
            text_budget -= min(len(text), limit)
        loaded.records.append(
            UntrustedRecord(
                record_id,
                "file attached to the helpdesk ticket",
                content,
                "Use only as an attachment the instructions refer to",
            )
        )
        loaded.included.append(name)
        if attachment.get("id") is not None:
            loaded.included_ids.append(int(attachment["id"]))
    return loaded


def image_message_parts(images: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Chat-completions content parts for images passed with a prompt."""

    return [
        {
            "type": "image_url",
            "image_url": {"url": f"data:{image['mime_type']};base64,{image['data']}"},
        }
        for image in images
    ]
