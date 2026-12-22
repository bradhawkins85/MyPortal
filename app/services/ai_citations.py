"""Keep only citations of records the model was given.

Answers cite records as ``[KB:7]`` or ``[Ticket:#12]``. A citation of anything
else is invented, so it is removed as the text streams, before it is shown.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TYPES = ("ticket", "kb", "product", "chat", "rag", "live")
_MAX_LENGTH = 200
_BRACKET_RE = re.compile(r"\[([^\[\]\n]{1,%d})\]" % _MAX_LENGTH)


def _normalise(reference: str) -> str:
    return re.sub(r"[\s#]+", "", reference.strip("[]")).casefold()


def _safe_length(text: str) -> int:
    """How much of ``text`` can be shown before the rest of the answer arrives.

    An unfinished bracket at the end waits, and so do the spaces before it,
    which go too when a citation is removed.
    """

    start = text.rfind("[")
    tail = text[start:] if start >= 0 else ""
    unfinished = tail and len(tail) <= _MAX_LENGTH and "]" not in tail and "\n" not in tail
    return len((text[:start] if unfinished else text).rstrip(" \t"))


def _is_reference(part: str) -> bool:
    prefix, separator, value = part.partition(":")
    return bool(separator and value.strip()) and prefix.strip().casefold() in _TYPES


@dataclass(frozen=True, slots=True)
class CheckedText:
    text: str
    cited: set[str] = field(default_factory=set)
    removed: set[str] = field(default_factory=set)


class CitationFilter:
    """Checks streamed text. Feed it pieces, show what it returns, then finish."""

    def __init__(self, authorized: set[str]) -> None:
        self._allowed = {_normalise(reference): reference for reference in authorized}
        self._pending = ""
        self.cited: set[str] = set()
        self.removed: set[str] = set()

    def _clean(self, text: str) -> str:
        output: list[str] = []
        position = 0
        for match in _BRACKET_RE.finditer(text):
            before = text[position:match.start()]
            checked = self._check(match)
            output.append(before if checked else before.rstrip(" \t"))
            output.append(checked)
            position = match.end()
        return "".join(output) + text[position:]

    def _check(self, match: re.Match[str]) -> str:
        parts = [part.strip() for part in re.split(r"[,;]", match.group(1)) if part.strip()]
        if not parts or not all(_is_reference(part) for part in parts):
            return match.group(0)
        kept = []
        for part in parts:
            reference = self._allowed.get(_normalise(part))
            if reference is None:
                self.removed.add(f"[{part}]")
            else:
                self.cited.add(reference)
                kept.append(reference)
        return "".join(kept)

    def feed(self, text: str) -> str:
        """Return the text that is safe to show; an open bracket waits for its end."""

        buffer = self._pending + text
        cut = _safe_length(buffer)
        self._pending = buffer[cut:]
        return self._clean(buffer[:cut])

    def finish(self) -> str:
        rest, self._pending = self._pending, ""
        return self._clean(rest)


def check_citations(text: str, authorized: set[str]) -> CheckedText:
    checker = CitationFilter(authorized)
    clean = checker.feed(text or "") + checker.finish()
    return CheckedText(clean, checker.cited, checker.removed)
