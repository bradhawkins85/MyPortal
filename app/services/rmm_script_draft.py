"""Write a first draft of an RMM script from a plain-English request.

The draft is only returned to the page: scripts live in Gitea, so a technician
reads it, tries it and commits it there. It is checked with
:mod:`app.services.rmm_script_review` like any other script.
"""

from __future__ import annotations

from typing import Any

from app.core.logging import log_error
from app.services import ai_json, rmm_script_review
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object
from app.services.rmm_script_parser import LANGUAGE_LABELS

FEATURE = "rmm_script_drafts"
MAX_REQUEST = 2000
_HEADERS = {"powershell": "PowerShell 5.1 for Windows", "bash": "Bash for Linux", "zsh": "Zsh for macOS"}


# What the page shows for each reason a draft could not be written.
MESSAGES = {
    "language": "Choose PowerShell, Bash or Zsh.",
    "request": "Say what the script should do.",
    "unusable": "The AI could not write this script. Try again, or describe it differently.",
    "disabled": "AI is turned off or paused, so no script was written.",
}


class DraftUnavailable(Exception):
    """No draft could be written; ``code`` is a key of :data:`MESSAGES`."""

    def __init__(self, code: str) -> None:
        super().__init__(MESSAGES[code])
        self.code = code


def _parse(response: Any) -> dict[str, Any]:
    from app.services import modules as modules_service

    def filled(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip())

    return validate_object(
        modules_service._ai_response_object(response, {"name", "description", "content", "notes"}),
        {"name": filled, "description": lambda value: isinstance(value, str), "content": filled,
         "notes": lambda value: isinstance(value, list) and all(isinstance(item, str) for item in value)},
    )


async def write(request: str, language: str) -> dict[str, Any]:
    """``{name, description, content, notes, review}`` for a new script."""

    if language not in LANGUAGE_LABELS:
        raise DraftUnavailable("language")
    request = " ".join(str(request or "").split())[:MAX_REQUEST]
    if len(request) < 10:
        raise DraftUnavailable("request")
    prompt = build_prompt(
        f"Write a {_HEADERS.get(language, LANGUAGE_LABELS[language])} script that an IT technician will review, test on one device "
        "and then run unattended with administrator rights on customers' devices. It must do only what the request asks, check "
        "before it changes anything, be safe to run twice, print what it did in plain English, and exit 0 on success and 1 on "
        "failure. Never wait for input. Put no passwords or keys in it: read them from environment variables with clear names. Do "
        "not turn off security software. Download nothing unless the request needs it, and then only from the maker's own site. "
        "Add short comments. If the request could harm a device or its data, write the least harmful version and say so in notes. "
        "notes: up to four things to check before running it.",
        [UntrustedRecord("request", "what the technician asked for", {"text": request}, "Use as the description of the script to write")],
        task='Return only a JSON object: {"name": string, "description": string, "content": string, "notes": [string, ...]}.',
    )
    try:
        _, draft = await ai_json.ask(
            {"prompt": prompt, "temperature": 0.2, "max_tokens": 3000, "usage_feature": FEATURE},
            _parse,
            schema=ai_json.shape(name=ai_json.STRING, description=ai_json.STRING, content=ai_json.STRING, notes=ai_json.STRINGS),
        )
    except Exception as exc:
        log_error("RMM script draft failed", error=str(exc))
        raise DraftUnavailable("unusable") from exc
    if draft is None:
        raise DraftUnavailable("disabled")
    return {
        "name": draft["name"].strip()[:120], "description": draft["description"].strip()[:500], "content": draft["content"],
        "notes": [item.strip()[:300] for item in draft["notes"] if item.strip()][:6], "review": rmm_script_review.review(draft["content"]),
    }
