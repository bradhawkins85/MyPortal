"""Regression: the call transcript modal must not collapse its body.

The transcript modal content is auto-height (capped by ``max-height``), so a
flex body or transcript list with a zero flex-basis contributes 0px and the
``overflow: hidden`` wrapper clips the whole transcript out of view.
"""

from __future__ import annotations

import re
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[1] / "app" / "templates" / "admin" / "call_recordings.html"


def _rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match, f"{selector} rule missing"
    return match.group(1)


def test_transcript_modal_body_and_content_do_not_use_zero_flex_basis() -> None:
    css = TEMPLATE.read_text(encoding="utf-8")
    for selector in (".modal__body--transcript", ".transcript-content"):
        flex = re.search(r"flex:\s*([^;]+);", _rule(css, selector))
        assert flex, f"{selector} should declare flex"
        assert flex.group(1).split()[-1] not in {"0", "0px", "0%"}, (
            f"{selector} uses a zero flex-basis, which hides the transcript"
        )
