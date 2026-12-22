"""Try another model, or other instructions, on real requests before switching.

While a trial runs, a share of one AI function's requests is answered a second
time in the background. People still get the current answer. A super admin then
compares pairs of answers without being told which is which.

* Requests marked private, and functions with an AI server of their own, are
  left alone. Opted-out people's text is never in a request to begin with.
* A trial waits behind everything else, stops when the AI budget pauses
  background work, and sends one request at a time from each process.
* The request itself is stored only when the trial says so. All words are
  removed after :data:`KEEP_DAYS` days, or when anyone opts out of AI.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from importlib import import_module
from datetime import datetime, timedelta
from typing import Any, Mapping

from app.core.logging import log_warning
from app.repositories import ai_tuning as repo
from app.services import ai_instructions, llm_costs, llm_routing, llm_usage

KEEP_DAYS = 30
MAX_SAMPLES = 200
MAX_TEXT = 20_000
FIRST, SECOND, SAME = "first", "second", "same"
_CACHE_SECONDS = 60.0
_CACHE: dict[str, Any] = {}
_TASKS: set[asyncio.Task[None]] = set()
_LEFT_OUT = ("on_delta", "event_id", "provider", "api_key")


def invalidate_cache() -> None:
    _CACHE.clear()


async def _running() -> dict[str, dict[str, Any]]:
    if "running" in _CACHE and time.monotonic() - _CACHE["at"] < _CACHE_SECONDS:
        return _CACHE["running"]
    try:
        found = {trial["feature"]: trial for trial in await repo.running_trials()}
    except Exception as exc:  # a trial never gets in the way of an answer
        log_warning("Could not load AI trials", error=type(exc).__name__)
        found = {}
    _CACHE.update(running=found, at=time.monotonic())
    return found


async def start(
    *, feature: str, model: str, use_fallback: bool, instructions: str | None, sample_percent: int, sample_limit: int,
    keep_requests: bool, user_id: int | None,
) -> int:
    """Start a trial. Raises ``ValueError`` with what is wrong."""

    if instructions is not None:
        instructions = ai_instructions.check(feature, instructions)
    model = " ".join(str(model or "").split())
    if not llm_routing.is_routable(feature) or not any(item.key == feature for item in ai_instructions.editable_features()):
        raise ValueError("This function does not use the shared AI module, so it can't be tried here.")
    if not model and not use_fallback and instructions is None:
        raise ValueError("Enter a model to try.")
    if len(model) > 160:
        raise ValueError("That model name is too long.")
    if not 1 <= sample_percent <= 100 or not 1 <= sample_limit <= MAX_SAMPLES:
        raise ValueError(f"Choose 1 to 100 percent, and 1 to {MAX_SAMPLES} answers.")
    if any(trial["feature"] == feature for trial in await repo.running_trials()):
        raise ValueError("A trial is already running for this function. Stop it first.")
    trial_id = await repo.add_trial(
        feature=feature, use_fallback=use_fallback, model=model or None, instructions=instructions,
        sample_percent=sample_percent, sample_limit=sample_limit, keep_requests=keep_requests, user_id=user_id,
    )
    invalidate_cache()
    return trial_id


async def stop(trial_id: int) -> None:
    await repo.finish_trial(trial_id)
    invalidate_cache()


async def consider(
    feature: str, settings: Mapping[str, Any], payload: Mapping[str, Any], result: Mapping[str, Any]
) -> None:
    """Answer ``payload`` again in the background when a trial chooses this request.

    ``payload`` is the request before the administrator's instructions were added.
    """

    trial = (await _running()).get(feature)
    if not trial or _TASKS or payload.get("monitor_redacted") or random.random() * 100 >= int(trial["sample_percent"]):
        return
    task = asyncio.create_task(_run(trial, dict(settings), dict(payload), dict(result)))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def wait_for_running() -> None:
    """Wait for the trial request being sent, if there is one."""

    if _TASKS:
        await asyncio.gather(*_TASKS)


async def _send(settings: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    modules = import_module("app.services.modules")

    return await modules._send_ai_request(settings, payload, retries=0)


def _text(result: Mapping[str, Any]) -> str | None:
    answer = result.get("response")
    if isinstance(answer, Mapping) and isinstance(answer.get("response"), (str, dict, list)):
        answer = answer["response"]
    if answer in (None, ""):
        return None
    return (answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False, indent=2))[:MAX_TEXT]


def _usable(text: str | None, payload: Mapping[str, Any]) -> bool:
    """Whether an answer came back, in the format the function asked for."""

    modules = import_module("app.services.modules")

    if not text or not text.strip():
        return False
    schema = payload.get("json_schema") or payload.get("format")
    if not schema:
        return True
    try:
        answer = json.loads(modules._ai_response_object(text, set()))
    except (TypeError, ValueError):
        return False
    required = schema.get("required") if isinstance(schema, Mapping) else None
    return isinstance(answer, dict) and all(key in answer for key in required or ())


async def _run(trial: dict[str, Any], settings: dict[str, Any], payload: dict[str, Any], result: dict[str, Any]) -> None:
    token = llm_usage.set_current_feature(llm_usage.TRIAL_FEATURE)
    try:
        if await llm_costs.background_paused():
            return
        current_model = str(result.get("model") or settings.get("model") or "")
        request = {key: value for key, value in payload.items() if key not in _LEFT_OUT}
        model = trial["model"] or current_model
        if trial["use_fallback"]:
            other = llm_routing.fallback_settings(settings)
            if not other:
                return
            settings = other
            model = trial["model"] or other["model"]
            request |= {"provider": other["provider"], "api_key": other["api_key"]}
        instructions = trial["instructions"]
        if instructions is None:
            instructions = await ai_instructions.current(trial["feature"])
        request = ai_instructions.add(instructions, request)
        request |= {"model": model, "interactive": False, "monitor_redacted": True}
        answer = await _send(settings, request)
        text = _text(answer) if answer.get("status") == "succeeded" else None
        await repo.add_sample(
            int(trial["id"]),
            request_text=llm_usage.prompt_text(payload.get("prompt"), payload.get("messages"))[:MAX_TEXT] if trial["keep_requests"] else None,
            current_model=current_model, current_text=_text(result), current_ms=result.get("duration_ms"),
            trial_model=str(answer.get("model") or model), trial_text=text, trial_ms=answer.get("duration_ms"),
            trial_ok=_usable(text, payload), trial_first=random.random() < 0.5,
        )
        if await repo.sample_count(int(trial["id"])) >= int(trial["sample_limit"]):
            await stop(int(trial["id"]))
    except Exception as exc:  # nobody is waiting for this answer
        log_warning("An AI trial request failed", trial_id=trial["id"], error=type(exc).__name__)
    finally:
        llm_usage.reset_current_feature(token)


async def next_pair(trial_id: int) -> dict[str, Any] | None:
    """Two answers to compare, in an order that does not say which is which."""

    sample = await repo.next_sample(trial_id)
    if not sample:
        return None
    answers = [sample["current_text"], sample["trial_text"]]
    if sample["trial_first"]:
        answers.reverse()
    return {"id": int(sample["id"]), "request": sample["request_text"], "first": answers[0], "second": answers[1]}


async def judge(trial_id: int, sample_id: int, choice: str, *, user_id: int) -> bool:
    sample = await repo.sample(trial_id, sample_id)
    if not sample or sample["verdict"] or choice not in (FIRST, SECOND, SAME):
        return False
    verdict = SAME if choice == SAME else "trial" if (choice == FIRST) == bool(sample["trial_first"]) else "current"
    await repo.set_verdict(sample_id, verdict, user_id)
    return True


def _average(values: list[Any]) -> int | None:
    numbers = [int(value) for value in values if value is not None]
    return round(sum(numbers) / len(numbers)) if numbers else None


async def summary(trial: Mapping[str, Any]) -> dict[str, Any]:
    rows = await repo.samples(int(trial["id"]))
    verdicts = [row["verdict"] for row in rows if row["verdict"]]
    return {
        "samples": len(rows),
        "usable": sum(1 for row in rows if row["trial_ok"]),
        "waiting": sum(1 for row in rows if row["trial_ok"] and not row["verdict"] and row["trial_text"] and row["current_text"]),
        "current_ms": _average([row["current_ms"] for row in rows]),
        "trial_ms": _average([row["trial_ms"] for row in rows if row["trial_ok"]]),
        "current_model": rows[-1]["current_model"] if rows else None,
        "trial_model": rows[-1]["trial_model"] if rows else trial["model"],
        "judged": len(verdicts),
        "current_better": verdicts.count("current"),
        "trial_better": verdicts.count("trial"),
        "same": verdicts.count(SAME),
    }


async def forget_text() -> None:
    """Someone opted out of AI: samples don't say whose words they hold, so all of them go."""

    await repo.forget_text()


async def tidy_up(*, now: datetime | None = None) -> None:
    cutoff = (now or repo.now()) - timedelta(days=KEEP_DAYS)
    await repo.finish_trials_from_before(cutoff)
    await repo.forget_text(cutoff)
    invalidate_cache()
