"""The AI troubleshooter links library scripts for its steps, never runs them."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from app.services import troubleshooter_scripts as ts

SCRIPTS = [
    {"id": 1, "name": "Clear print spooler", "description": "Stops spooler, clears queue", "platforms": ["windows"]},
    {"id": 2, "name": "Flush DNS", "description": "ipconfig /flushdns", "platforms": ["windows"]},
    {"id": 3, "name": "Reset Dock", "description": "killall Dock", "platforms": ["darwin"]},
]
STEPS = [{"action": "Clear the print queue and restart the spooler"}]


def test_candidates_follow_endpoint_platform():
    assert [s["id"] for s in ts.candidate_scripts(SCRIPTS, "windows")] == [1, 2]
    assert [s["id"] for s in ts.candidate_scripts(SCRIPTS, "macos")] == [3]
    assert [s["id"] for s in ts.candidate_scripts(SCRIPTS, "unknown")] == [1, 2, 3]


def test_parse_keeps_only_listed_unique_scripts():
    data = {"scripts": [{"id": 1, "step": "Clear the print queue"}, {"id": 1}, {"id": 99}, {"id": "2"},
                        {"id": True}, {"id": 2, "step": 5}]}
    assert ts.parse_suggestions(data, SCRIPTS) == [
        {"id": 1, "name": "Clear print spooler", "step": "Clear the print queue"},
        {"id": 2, "name": "Flush DNS", "step": ""},
    ]


def test_prompt_treats_steps_and_library_as_untrusted():
    prompt = ts.build_prompt(STEPS, SCRIPTS[:1])
    assert "BEGIN_UNTRUSTED_RECORDS" in prompt
    assert prompt.index("Clear print spooler") > prompt.index("BEGIN_UNTRUSTED_RECORDS")


def test_note_links_to_script_pages_and_escapes():
    note = ts.note_html("<p>Agent - ", [{"id": 1, "name": "<b>x</b>", "step": "a & b"}])
    assert '<a href="/rmm/scripts?script=1">&lt;b&gt;x&lt;/b&gt;</a> – a &amp; b' in note
    assert "Nothing has been run" in note


@pytest.mark.anyio
async def test_suggest_asks_once_and_validates(monkeypatch):
    monkeypatch.setattr(ts.rmm_repo, "list_scripts", AsyncMock(return_value=SCRIPTS))
    sent = []

    async def chat(messages):
        sent.append(messages)
        return "```json\n" + json.dumps({"scripts": [{"id": 1, "step": "Spooler"}, {"id": 3}]}) + "\n```"

    result = await ts.suggest(steps=STEPS, company_id=4, platform="windows", chat=chat)

    assert len(sent) == 1
    assert result == [{"id": 1, "name": "Clear print spooler", "step": "Spooler"}]  # 3 is macOS-only


@pytest.mark.anyio
async def test_suggest_skips_model_without_steps_or_scripts(monkeypatch):
    monkeypatch.setattr(ts.rmm_repo, "list_scripts", AsyncMock(return_value=[]))
    chat = AsyncMock()
    assert await ts.suggest(steps=STEPS, company_id=4, platform="windows", chat=chat) == []
    assert await ts.suggest(steps=[], company_id=4, platform="windows", chat=chat) == []
    assert await ts.suggest(steps=STEPS, company_id=None, platform="windows", chat=chat) == []
    chat.assert_not_called()


@pytest.mark.anyio
async def test_unparseable_answer_suggests_nothing(monkeypatch):
    monkeypatch.setattr(ts.rmm_repo, "list_scripts", AsyncMock(return_value=SCRIPTS))
    assert await ts.suggest(steps=STEPS, company_id=4, platform="windows", chat=AsyncMock(return_value="no")) == []
