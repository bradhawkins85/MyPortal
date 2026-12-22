"""Leave template indentation out of the pages sent to browsers.

Tables repeat their row markup for every record, and nesting put twenty spaces
in front of most lines: about half of a long asset list was indentation.
Browsers treat a line break the same with or without it, so it is dropped when
a template is compiled, which costs nothing when a page is rendered.
"""

from __future__ import annotations

import re

from jinja2.ext import Extension

# Whitespace is content in these, so they are left exactly as written.
_VERBATIM = re.compile(r"(<(pre|textarea|script|style)\b.*?</\2\s*>)", re.IGNORECASE | re.DOTALL)
_INDENTATION = re.compile(r"(?<=\n)[ \t]+")


def strip_indentation(source: str) -> str:
    """Remove the spaces that start each line, keeping every line break."""
    parts = _VERBATIM.split(source)
    # Splitting on two groups yields: text, verbatim block, tag name, text, ...
    return "".join(
        _INDENTATION.sub("", part) if index % 3 == 0 else part
        for index, part in enumerate(parts)
        if index % 3 != 2
    )


class StripIndentation(Extension):
    """Apply :func:`strip_indentation` to HTML templates as they are compiled."""

    def preprocess(self, source: str, name: str | None, filename: str | None = None) -> str:
        return strip_indentation(source) if (name or "").endswith(".html") else source
