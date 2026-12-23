"""How many AI requests run at once, and who goes first."""

import asyncio

import pytest

from app.services import llm_queue


@pytest.fixture(autouse=True)
def _limit(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CONCURRENT", "2")


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def test_background_work_leaves_a_place_for_people():
    async def scenario():
        started, release = [], asyncio.Event()

        async def job(name, interactive):
            async with llm_queue.place(interactive=interactive):
                started.append(name)
                await release.wait()

        jobs = [asyncio.create_task(job(f"background-{n}", False)) for n in range(3)]
        await _settle()
        assert started == ["background-0"]
        jobs.append(asyncio.create_task(job("person", True)))
        await _settle()
        assert started == ["background-0", "person"]
        release.set()
        await asyncio.gather(*jobs)
        assert len(started) == 4

    asyncio.run(scenario())


def test_a_person_goes_before_background_work_that_was_waiting(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CONCURRENT", "1")

    async def scenario():
        order = []

        async def job(name, interactive):
            async with llm_queue.place(interactive=interactive):
                order.append(name)
                await asyncio.sleep(0)

        async with llm_queue.place(interactive=False):
            waiting = [asyncio.create_task(job("background", False)), asyncio.create_task(job("person", True))]
            await _settle()
        await asyncio.gather(*waiting)
        assert order == ["person", "background"]

    asyncio.run(scenario())


def test_giving_up_while_waiting_does_not_lose_a_place(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CONCURRENT", "1")

    async def scenario():
        async def job():
            async with llm_queue.place(interactive=True):
                return "ran"

        async with llm_queue.place(interactive=True):
            queued = asyncio.create_task(job())
            await _settle()
            queued.cancel()
            await _settle()
        # Cancelled in the same moment as the turn is handed over.
        async with llm_queue.place(interactive=True):
            late = asyncio.create_task(job())
            await _settle()
        late.cancel()
        await asyncio.gather(queued, late, return_exceptions=True)
        assert await asyncio.wait_for(job(), 1) == "ran"

    asyncio.run(scenario())


def test_a_failed_request_gives_its_place_back(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CONCURRENT", "1")

    async def scenario():
        with pytest.raises(RuntimeError):
            async with llm_queue.place(interactive=False):
                raise RuntimeError("provider down")
        async with asyncio.timeout(1):
            async with llm_queue.place(interactive=False):
                pass

    asyncio.run(scenario())


@pytest.mark.parametrize(("value", "expected"), [("", 4), ("many", 4), ("7", 7), ("0", 0), ("-3", 0)])
def test_limit_setting(monkeypatch, value, expected):
    monkeypatch.setenv("LLM_MAX_CONCURRENT", value)
    assert llm_queue.limit() == expected
