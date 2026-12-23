"""Asking the model for JSON of a known shape."""

import asyncio
import json

import pytest

from app.services import ai_json


def _parse(response):
    data = json.loads(response)
    if not isinstance(data.get("mood"), str):
        raise ValueError("mood must be text")
    return data["mood"]


def _sender(*replies):
    sent = []
    queue = list(replies)

    async def send(payload):
        sent.append(payload)
        reply = queue.pop(0)
        return reply if isinstance(reply, dict) else {"status": "succeeded", "response": reply}

    return send, sent


def _ask(send):
    return asyncio.run(
        ai_json.request(
            send, {"prompt": "How do they sound?", "max_tokens": 50}, _parse, schema=ai_json.shape(mood=ai_json.STRING)
        )
    )


def test_a_good_reply_needs_one_request_and_carries_the_schema():
    send, sent = _sender('{"mood": "calm"}')
    assert _ask(send).value == "calm"
    assert len(sent) == 1
    assert sent[0]["format"] == "json"
    assert sent[0]["json_schema"]["required"] == ["mood"]


def test_an_unusable_reply_is_sent_back_once_with_the_reason():
    send, sent = _sender('{"mood": 4}', '{"mood": "calm"}')
    assert _ask(send).value == "calm"
    assert sent[1]["prompt"].startswith("How do they sound?")
    assert "mood must be text" in sent[1]["prompt"]


def test_two_unusable_replies_are_an_error_not_a_loop():
    send, sent = _sender('{"mood": 4}', '{"mood": 5}')
    with pytest.raises(ai_json.InvalidAnswer):
        _ask(send)
    assert len(sent) == 2


def test_a_failed_request_is_reported_without_asking_again():
    send, sent = _sender({"status": "failed", "last_error": "offline"})
    answer = _ask(send)
    assert answer.value is None
    assert answer.result["last_error"] == "offline"
    assert len(sent) == 1


def test_choices_are_listed_in_the_schema():
    assert ai_json.one_of(["low", "high"], optional=True) == {
        "type": ["string", "null"], "enum": ["low", "high", None]
    }
    assert ai_json.one_of([4, 7])["type"] == "integer"
