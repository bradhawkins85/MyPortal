"""Invented sources are taken out of an answer before anyone sees them."""

import pytest

from app.services.ai_citations import CitationFilter, check_citations

ALLOWED = {"[KB:7]", "[Ticket:#12]", "[RAG:reports:abc-1]"}


@pytest.mark.parametrize("text,expected", [
    ("Restart it [KB:7].", "Restart it [KB:7]."),
    ("Restart it [KB:99].", "Restart it."),
    ("Do A [KB:7], then B [Ticket:#404].", "Do A [KB:7], then B."),
    # The same record written another way is put into the standard form.
    ("See [Ticket:12] and [kb: 7].", "See [Ticket:#12] and [KB:7]."),
    ("See [KB:7, Ticket:#12].", "See [KB:7][Ticket:#12]."),
    ("See [KB:7; KB:99].", "See [KB:7]."),
    ("From [RAG:reports:abc-1].", "From [RAG:reports:abc-1]."),
    # Ordinary text in brackets is not a source.
    ("Use [Settings: Network] and [x] or a[1].", "Use [Settings: Network] and [x] or a[1]."),
    ("An unfinished [KB:7", "An unfinished [KB:7"),
])
def test_only_supplied_sources_stay(text, expected):
    assert check_citations(text, ALLOWED).text == expected


def test_result_says_what_was_found():
    checked = check_citations("A [KB:7] b [KB:99]", ALLOWED)
    assert (checked.cited, checked.removed) == ({"[KB:7]"}, {"[KB:99]"})
    assert check_citations("Nothing cited", ALLOWED).cited == set()


@pytest.mark.parametrize("size", [1, 2, 3, 7, 50])
def test_streamed_text_never_shows_an_invented_source(size):
    text = "Do A [KB:7], then [note] B [Ticket:#404] and\n[KB:7, KB:99] done [KB:7] "
    stream = CitationFilter(ALLOWED)
    shown = ""
    for start in range(0, len(text), size):
        shown += stream.feed(text[start:start + size])
        assert "404" not in shown and "99" not in shown
    shown += stream.finish()
    assert shown == check_citations(text, ALLOWED).text


def test_stream_does_not_hold_back_ordinary_text():
    stream = CitationFilter(ALLOWED)
    assert stream.feed("Hello there") == "Hello there"
    assert stream.feed("[" + "x" * 300).endswith("x")


async def _ask(monkeypatch, pieces, *, stream=True):
    from unittest.mock import AsyncMock

    from app.services import agent

    candidate = {"source_type": "knowledge_base", "source_id": "7", "title": "Restart guide", "excerpt": "Restart it.", "score": 0.95}
    monkeypatch.setattr(agent.rag_retrieval, "retrieve_candidates", AsyncMock(return_value=[candidate]))
    monkeypatch.setattr(agent.db, "fetch_all", AsyncMock(return_value=[]))

    async def invoke(_stage, _prompt, *, on_delta=None, **_kwargs):
        if on_delta:
            for piece in pieces:
                await on_delta(piece)
        return {"status": "succeeded", "message": None, "text": "".join(pieces), "model": "m", "event_id": None, "usage": {}}

    monkeypatch.setattr(agent, "_invoke_agent_llm", invoke)
    events = []

    async def on_event(event):
        events.append(event)

    result = await agent.execute_agent_query(
        "How do I restart it?", {"id": 7, "is_super_admin": False},
        memberships=[{"company_id": 1, "company_name": "Co"}], event_callback=on_event if stream else None,
    )
    return result, "".join(e["text"] for e in events if e["event"] == "answer_delta")


@pytest.mark.anyio
async def test_agent_removes_an_invented_source_but_keeps_the_answer(monkeypatch):
    result, shown = await _ask(monkeypatch, ["Restart it [KB", ":7]. Then wait [Tick", "et:#404]."])
    assert result["answer"] == shown == "Restart it [KB:7]. Then wait."
    assert "couldn't be checked" in result["message"]


@pytest.mark.anyio
async def test_agent_refuses_an_answer_whose_only_sources_are_invented(monkeypatch):
    result, shown = await _ask(monkeypatch, ["Pay them [Ticket:#404]"])
    assert "couldn't provide a safely grounded answer" in result["answer"]
    assert "404" not in shown


@pytest.mark.anyio
async def test_agent_warns_when_the_answer_names_no_source(monkeypatch):
    result, _shown = await _ask(monkeypatch, ["Restart it."], stream=False)
    assert result["answer"] == "Restart it."
    assert "doesn't name a source" in result["message"]


@pytest.mark.anyio
async def test_agent_says_nothing_extra_about_a_well_cited_answer(monkeypatch):
    result, _shown = await _ask(monkeypatch, ["Restart it [KB:7]."])
    assert not result["message"]


@pytest.fixture
def anyio_backend():
    return "asyncio"
