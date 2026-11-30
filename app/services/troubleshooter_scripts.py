"""Point the AI troubleshooter's recommended steps at library scripts.

After the troubleshooter writes its recommended steps, the language model picks
up to :data:`MAX_SUGGESTIONS` scripts from the company's RMM script library
(Common scripts plus the company's own, filtered to the endpoint's platform)
that would carry out or check one of the steps. MyPortal posts them as an
internal note with links to each script's page, where a technician reviews its
inputs and runs it through the normal, permission-checked run flow.

Nothing runs from here: the model can only choose script IDs MyPortal listed,
and choosing one only adds a link.
"""

from __future__ import annotations

import html
import json
from typing import Any, Mapping, Sequence

from app.repositories import rmm as rmm_repo
from app.services import ai_prompt_security

MAX_SUGGESTIONS = 3
MAX_CANDIDATES = 60
_SCRIPT_PLATFORM = {"windows": "windows", "macos": "darwin"}


def candidate_scripts(scripts: Sequence[Mapping[str, Any]], platform: str) -> list[Mapping[str, Any]]:
    wanted = _SCRIPT_PLATFORM.get(platform)
    candidates = [
        script
        for script in scripts
        if script.get("id") and (wanted is None or wanted in (script.get("platforms") or []))
    ]
    return candidates[:MAX_CANDIDATES]


def build_prompt(steps: Sequence[Mapping[str, Any]], scripts: Sequence[Mapping[str, Any]]) -> str:
    records = [
        ai_prompt_security.UntrustedRecord(
            "steps",
            "recommended troubleshooting steps",
            {"steps": [str(step.get("action") or "")[:400] for step in steps]},
            "Use only to decide which scripts would carry out or check a step",
        ),
        ai_prompt_security.UntrustedRecord(
            "scripts",
            "RMM script library",
            {
                "scripts": [
                    {
                        "id": int(script["id"]),
                        "name": str(script.get("name") or "")[:120],
                        "description": str(script.get("description") or "")[:240],
                    }
                    for script in scripts
                ]
            },
            "Use only as the list of scripts to choose from",
        ),
    ]
    return ai_prompt_security.build_prompt(
        "Choose up to "
        f"{MAX_SUGGESTIONS} scripts from the script library record that would carry "
        "out or check one of the recommended steps. Only choose a script whose name "
        "or description clearly matches a step. Return an empty list when none does.",
        records,
        task=(
            'Return only a JSON object: {"scripts": [{"id": integer, "step": string}]} '
            "where step briefly names the step the script helps with."
        ),
    )


def parse_suggestions(data: Mapping[str, Any] | None, scripts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_id = {int(script["id"]): script for script in scripts}
    chosen: list[dict[str, Any]] = []
    raw = (data or {}).get("scripts")
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, Mapping):
            continue
        script_id = entry.get("id")
        if isinstance(script_id, bool) or not isinstance(script_id, int) or script_id not in by_id:
            continue
        if any(item["id"] == script_id for item in chosen):
            continue
        step = entry.get("step")
        chosen.append({
            "id": script_id,
            "name": str(by_id[script_id].get("name") or f"Script {script_id}"),
            "step": str(step).strip()[:200] if isinstance(step, str) else "",
        })
        if len(chosen) >= MAX_SUGGESTIONS:
            break
    return chosen


def note_html(header: str, suggestions: Sequence[Mapping[str, Any]]) -> str:
    items = "".join(
        f'<li><a href="/rmm/scripts?script={int(item["id"])}">{html.escape(item["name"])}</a>'
        + (f" – {html.escape(item['step'])}" if item.get("step") else "")
        + "</li>"
        for item in suggestions
    )
    return (
        header
        + "Scripts from your library that may help with these steps. Nothing has been run: "
        "open a script to check its inputs and run it on this device.</p>"
        f"<ul>{items}</ul>"
    )


async def suggest(
    *,
    steps: Sequence[Mapping[str, Any]],
    company_id: int | None,
    platform: str,
    chat,
) -> list[dict[str, Any]]:
    """Scripts for the steps; ``chat(messages)`` sends one JSON-mode request."""

    if not steps or company_id is None:
        return []
    scripts = candidate_scripts(await rmm_repo.list_scripts(company_id=int(company_id)), platform)
    if not scripts:
        return []
    text = await chat([{"role": "user", "content": build_prompt(steps, scripts)}])
    try:
        data = json.loads(str(text).strip().removeprefix("```json").removesuffix("```").strip())
    except (TypeError, ValueError):
        return []
    return parse_suggestions(data if isinstance(data, Mapping) else None, scripts)
