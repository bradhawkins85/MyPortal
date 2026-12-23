"""Read text that is too long for one AI request in parts.

Each part is turned into notes, and the notes from every part stand in for the
text, so the end of a long call counts as much as its start.
"""

from __future__ import annotations

from typing import Any

from app.core.logging import log_warning
from app.services import ai_json
from app.services.ai_prompt_security import UntrustedRecord, build_messages, build_prompt, parse_json_object

# A runaway limit: about ten hours of speech.
_MAX_SECTIONS = 20
_NOTE_CHARS = 4000
_FAILED_EXCERPT_CHARS = 1500

_INSTRUCTIONS = (
    "You are reading one part of a longer text ({purpose}) that was split because of its length. "
    "Write detailed notes on this part only: facts, names, times, numbers, error messages, decisions and "
    "anything a person agreed or was asked to do, with who said it. Do not draw conclusions about the "
    'parts you cannot see. Return only a JSON object: {{"notes": "string"}}'
)


def split_sections(text: str, size: int) -> list[str]:
    """Split at line ends into parts of at most ``size`` characters."""

    sections: list[str] = []
    current: list[str] = []
    length = 0
    for line in text.split("\n"):
        while len(line) > size:
            if current:
                sections.append("\n".join(current))
                current, length = [], 0
            sections.append(line[:size])
            line = line[size:]
        if current and length + len(line) + 1 > size:
            sections.append("\n".join(current))
            current, length = [], 0
        length += len(line) + (1 if current else 0)
        current.append(line)
    if current:
        sections.append("\n".join(current))
    return sections


def _parse(response: Any) -> str:
    if isinstance(response, dict) and "response" in response:
        response = response["response"]
    notes = parse_json_object(response).get("notes")
    if not isinstance(notes, str) or not notes.strip():
        raise ValueError("notes must be text")
    return notes.strip()[:_NOTE_CHARS]


async def _notes(section: str, number: int, *, purpose: str) -> str:
    instructions = _INSTRUCTIONS.format(purpose=purpose)
    records = [UntrustedRecord(f"part-{number}", purpose, {"text": section}, "Use only as the text to take notes on")]
    try:
        answer = await ai_json.ask(
            {"prompt": build_prompt(instructions, records), "messages": build_messages(instructions, records)},
            _parse,
            schema=ai_json.shape(notes=ai_json.STRING),
        )
        if answer.value:
            return answer.value
        problem = str(answer.result.get("last_error") or answer.result.get("status"))
    except ai_json.InvalidAnswer as exc:
        problem = str(exc)
    log_warning("AI could not take notes on part of a long text", part=number, problem=problem[:200])
    return section[:_FAILED_EXCERPT_CHARS] + "\n[the rest of this part could not be read]"


async def condense(text: str, *, purpose: str, limit: int) -> str:
    """``text`` itself when it fits in ``limit``, otherwise notes on every part."""

    if len(text) <= limit:
        return text
    sections = split_sections(text, limit)
    skipped = len(sections) - _MAX_SECTIONS
    sections = sections[:_MAX_SECTIONS]
    parts = [
        f"Part {number} of {len(sections)}:\n{await _notes(section, number, purpose=purpose)}"
        for number, section in enumerate(sections, start=1)
    ]
    if skipped > 0:
        parts.append(f"[{skipped} more parts were too long to read]")
    return "Notes from each part of a long text, in order:\n\n" + "\n\n".join(parts)
