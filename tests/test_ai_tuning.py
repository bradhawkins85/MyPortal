"""An administrator's own instructions for the AI, and trials of another model or wording."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import ImmutableMultiDict

from app.core.database import Database
from app.features.ai_insights import tuning
from app.repositories import ai_tuning as repo
from app.services import ai_instructions, ai_trials, llm_routing, llm_usage
from app.services import modules as modules_service
from app.services.ai_prompt_security import UNTRUSTED_DATA_INSTRUCTION, UntrustedRecord, build_prompt

pytestmark = pytest.mark.anyio
ADMIN = {"id": 1, "is_super_admin": True}
FEATURE = "ticket_reply_suggestions"
SETTINGS = {"provider": "ollama", "model": "current-model", "base_url": "http://ai"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def store(monkeypatch):
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    adapt = Database()._adapt_sql_for_sqlite
    for _ in range(2):  # safe to run again
        connection.executescript(adapt(Path("migrations/669_ai_tuning.sql").read_text()))
    connection.executescript(
        "CREATE TABLE ai_outputs (id INTEGER PRIMARY KEY, feature TEXT, created_at TEXT);"
        "CREATE TABLE ai_output_feedback (response_id INTEGER, rating TEXT, is_technician INTEGER);"
    )

    async def fetch_all(query, params=()):
        return [dict(r) for r in connection.execute(query.replace("%s", "?"), params).fetchall()]

    async def fetch_one(query, params=()):
        return next(iter(await fetch_all(query, params)), None)

    async def execute(query, params=()):
        return connection.execute(query.replace("%s", "?"), params).lastrowid

    for name, function in (("fetch_all", fetch_all), ("fetch_one", fetch_one), ("execute", execute),
                           ("execute_returning_lastrowid", execute)):
        monkeypatch.setattr(repo.db, name, function)
    ai_instructions.invalidate_cache()
    ai_trials.invalidate_cache()
    yield connection
    ai_instructions.invalidate_cache()
    ai_trials.invalidate_cache()


@pytest.fixture
def provider(monkeypatch):
    """The AI server: answers every request and remembers what it was sent."""

    seen: list[tuple[dict, dict]] = []

    async def send(settings, payload, **_):
        seen.append((dict(settings), dict(payload)))
        model = payload.get("model") or settings["model"]
        return {"status": "succeeded", "model": model, "response": {"response": f"from {model}"}, "duration_ms": 900}

    monkeypatch.setattr(modules_service, "_send_ai_request", send)
    monkeypatch.setattr(modules_service.llm_costs, "background_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(llm_routing, "tier_for", AsyncMock(return_value="standard"))
    return seen


async def ask(payload=None, feature=FEATURE, **kwargs):
    token = llm_usage.set_current_feature(feature)
    try:
        result = await modules_service._invoke_ollama(SETTINGS, payload or {"prompt": "Write a reply"}, **kwargs)
    finally:
        llm_usage.reset_current_feature(token)
    await ai_trials.wait_for_running()
    return result


# --- instructions -----------------------------------------------------------------------


async def test_instructions_reach_only_their_function_and_stay_above_the_security_rule(provider):
    await ai_instructions.save(FEATURE, "Sign off as the Acme team.", note="Tone", user_id=1)
    prompt = build_prompt("Write a reply.", [UntrustedRecord("t", "ticket", "Printer broken", "facts")])
    await ask({"prompt": prompt})
    await ask({"prompt": prompt}, feature="ticket_triage")
    changed, untouched = (payload["prompt"] for _, payload in provider)
    assert untouched == prompt and changed.endswith(prompt)
    assert changed.index("Acme team") < changed.index(UNTRUSTED_DATA_INSTRUCTION)


async def test_instructions_join_the_system_message_of_a_chat_request(provider):
    await ai_instructions.save(FEATURE, "Be brief.", note="", user_id=1)
    messages = [{"role": "system", "content": "You help."}, {"role": "user", "content": "Hi"}]
    await ask({"prompt": "Hi", "messages": messages})
    sent = provider[0][1]["messages"]
    assert "Be brief." in sent[0]["content"] and sent[0]["content"].endswith("You help.") and sent[1] == messages[1]
    assert messages[0]["content"] == "You help."


async def test_every_change_is_a_version_that_can_be_restored_and_compared(store):
    assert (await ai_instructions.save(FEATURE, "One", note="", user_id=1))["version"] == 1
    assert await ai_instructions.save(FEATURE, " One ", note="", user_id=1) is None
    await ai_instructions.save(FEATURE, "Two", note="Shorter", user_id=1)
    store.execute("UPDATE ai_instruction_versions SET created_at = '2026-01-10 00:00:00' WHERE version = 1")
    store.execute("UPDATE ai_instruction_versions SET created_at = '2026-01-20 00:00:00' WHERE version = 2")
    for number, (day, rating) in enumerate([("05", "down"), ("12", "up"), ("13", "down"), ("22", "up")], 1):
        store.execute("INSERT INTO ai_outputs VALUES (?, ?, ?)", (number, FEATURE, f"2026-01-{day} 00:00:00"))
        store.execute("INSERT INTO ai_output_feedback VALUES (?, ?, 1)", (number, rating))
    history = await ai_instructions.history(FEATURE)
    assert [(row["version"], row["helpful"], row["unhelpful"]) for row in history] == [(2, 1, 0), (1, 1, 1), (0, 0, 1)]
    assert history[0]["live"] and history[-1]["body"] == ""
    restored = await ai_instructions.restore(FEATURE, 1, user_id=1)
    assert restored["version"] == 3 and await ai_instructions.current(FEATURE) == "One"
    await ai_instructions.restore(FEATURE, 0, user_id=1)
    assert await ai_instructions.current(FEATURE) == ""


async def test_what_cannot_be_given_instructions():
    for feature in ("rag_embeddings", "speech_transcription", "model_trials", "nonsense"):
        with pytest.raises(ValueError):
            await ai_instructions.save(feature, "Hello", note="", user_id=1)
    with pytest.raises(ValueError):
        await ai_instructions.save(FEATURE, "x" * (ai_instructions.MAX_CHARS + 1), note="", user_id=1)


async def test_ai_keeps_working_when_instructions_or_trials_cannot_be_read(provider, monkeypatch):
    monkeypatch.setattr(repo.db, "fetch_all", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(repo.db, "fetch_one", AsyncMock(side_effect=RuntimeError("down")))
    assert (await ask())["status"] == "succeeded"
    assert provider[0][1]["prompt"] == "Write a reply"


# --- trials -----------------------------------------------------------------------------


async def start(**changes):
    values = {"feature": FEATURE, "model": "new-model", "use_fallback": False, "instructions": None,
              "sample_percent": 100, "sample_limit": 5, "keep_requests": False, "user_id": 1} | changes
    return await ai_trials.start(**values)


async def test_a_trial_answers_the_same_request_again_without_changing_what_people_get(provider):
    await ai_instructions.save(FEATURE, "Be kind.", note="", user_id=1)
    trial = await start()
    shown = []

    async def on_delta(text):
        shown.append(text)

    result = await ask({"prompt": "Write a reply", "on_delta": on_delta})
    assert result["model"] == "current-model"
    live, second = provider[0][1], provider[1][1]
    assert second["model"] == "new-model" and second["prompt"] == live["prompt"] and "Be kind." in second["prompt"]
    assert "on_delta" not in second and second["interactive"] is False and second["monitor_redacted"] is True
    (sample,) = await repo.samples(trial)
    assert (sample["current_text"], sample["trial_text"]) == ("from current-model", "from new-model")
    assert sample["trial_ok"] == 1 and sample["request_text"] is None


async def test_other_wording_can_be_tried_on_the_same_model(provider):
    await ai_instructions.save(FEATURE, "Old wording", note="", user_id=1)
    await start(model="", instructions="New wording", keep_requests=True)
    await ask()
    second = provider[1][1]
    assert second["model"] == "current-model" and "New wording" in second["prompt"] and "Old wording" not in second["prompt"]
    assert "Write a reply" in (await repo.samples(1))[0]["request_text"]


async def test_a_trial_can_use_the_second_server(provider):
    settings = SETTINGS | {"fallback_provider": "openai", "fallback_model": "big", "fallback_base_url": "http://two"}
    await start(use_fallback=True, model="")
    token = llm_usage.set_current_feature(FEATURE)
    await modules_service._invoke_ollama(settings, {"prompt": "x"})
    llm_usage.reset_current_feature(token)
    await ai_trials.wait_for_running()
    assert provider[1][0]["base_url"] == "http://two" and provider[1][1]["model"] == "big"
    assert provider[1][1]["provider"] == "openai"


@pytest.mark.parametrize("reason", ["another function", "private", "budget", "own server", "not chosen"])
async def test_requests_a_trial_leaves_alone(provider, monkeypatch, reason):
    await start(sample_percent=10)
    monkeypatch.setattr(ai_trials.random, "random", lambda: 0.5 if reason == "not chosen" else 0.0)
    if reason == "budget":
        monkeypatch.setattr(ai_trials.llm_costs, "background_paused", AsyncMock(return_value=True))
    await ask({"prompt": "x", "interactive": True, "monitor_redacted": reason == "private"},
              feature="ticket_triage" if reason == "another function" else FEATURE,
              allow_fallback=reason != "own server")
    assert len(provider) == 1 and await repo.samples(1) == []


async def test_a_trial_stops_at_its_limit_and_only_one_runs_for_a_function(provider):
    trial = await start(sample_limit=2)
    with pytest.raises(ValueError):
        await start()
    for _ in range(4):
        await ask()
    assert len(await repo.samples(trial)) == 2 and (await repo.trial(trial))["status"] == "finished"


async def test_a_failed_or_unreadable_trial_answer_is_counted_as_such(provider, monkeypatch):
    trial = await start()
    schema = {"type": "object", "properties": {"category": {"type": "string"}}, "required": ["category"]}
    await ask({"prompt": "x", "json_schema": schema})
    monkeypatch.setattr(ai_trials, "_send", AsyncMock(return_value={"status": "failed", "last_error": "HTTP 404"}))
    await ask()
    assert [(row["trial_ok"], row["trial_text"]) for row in await repo.samples(trial)] == [(0, "from new-model"), (0, None)]
    summary = await ai_trials.summary(await repo.trial(trial))
    assert summary["samples"] == 2 and summary["usable"] == 0


async def test_answers_are_judged_without_saying_which_is_which(provider, store):
    trial = await start()
    await ask()
    await ask()
    store.execute("UPDATE ai_trial_samples SET trial_first = id - 1")
    pair = await ai_trials.next_pair(trial)
    assert [pair["first"], pair["second"]] == ["from current-model", "from new-model"]
    assert "model" not in "".join(pair)
    assert await ai_trials.judge(trial, pair["id"], "first", user_id=1)
    assert not await ai_trials.judge(trial, pair["id"], "second", user_id=1)
    pair = await ai_trials.next_pair(trial)
    assert pair["first"] == "from new-model"
    await ai_trials.judge(trial, pair["id"], "first", user_id=1)
    summary = await ai_trials.summary(await repo.trial(trial))
    assert (summary["current_better"], summary["trial_better"], summary["same"]) == (1, 1, 0)
    assert await ai_trials.next_pair(trial) is None


@pytest.mark.parametrize("changes", [
    {"model": "", "instructions": None}, {"sample_percent": 0}, {"sample_limit": 500}, {"feature": "rag_embeddings"},
    {"model": "x" * 161}, {"instructions": "x" * 5000},
])
async def test_trials_that_make_no_sense_are_refused(changes):
    with pytest.raises(ValueError):
        await start(**changes)


async def test_kept_text_is_removed_after_a_month_and_when_someone_opts_out(provider, store, monkeypatch):
    from contextlib import asynccontextmanager

    from app.services import ai_consent, ai_opt_out, ai_text_learning, scheduler

    trial = await start(keep_requests=True)
    await ask()
    old = (repo.now() - timedelta(days=ai_trials.KEEP_DAYS + 1)).isoformat(sep=" ")
    store.execute("UPDATE ai_trial_samples SET created_at = ?", (old,))
    store.execute("UPDATE ai_trials SET created_at = ?", (old,))

    @asynccontextmanager
    async def lock(*_, **__):
        yield True

    monkeypatch.setattr(scheduler.db, "acquire_lock", lock)
    monkeypatch.setattr(ai_text_learning, "refresh_lessons", AsyncMock(return_value=0))
    await scheduler.SchedulerService._run_ai_feedback_lessons(SimpleNamespace())
    (sample,) = await repo.samples(trial)
    assert sample["current_text"] is sample["trial_text"] is sample["request_text"] is None
    assert (await repo.trial(trial))["status"] == "finished"

    await start(keep_requests=True)
    await ask()
    monkeypatch.setattr(ai_opt_out.user_repo, "update_user", AsyncMock(return_value={"id": 4}))
    monkeypatch.setattr(ai_opt_out, "purge_user_from_rag_index", AsyncMock())
    monkeypatch.setattr(ai_consent, "is_opted_out_record", lambda user: False)
    await ai_opt_out.set_user_ai_opt_out({"id": 4}, True)
    assert (await repo.samples(trial + 1))[0]["trial_text"] is None


# --- pages ------------------------------------------------------------------------------


@pytest.fixture
def page(monkeypatch):
    main = SimpleNamespace(
        _require_super_admin_page=AsyncMock(return_value=(ADMIN, None)), _render_template=AsyncMock(return_value="page"))
    monkeypatch.setattr(tuning, "_main", lambda: main)
    monkeypatch.setattr(tuning.audit_service, "record", AsyncMock())
    monkeypatch.setattr(modules_service, "ollama_runtime_settings", AsyncMock(return_value=SETTINGS))
    return main


def form(**fields):
    return SimpleNamespace(form=AsyncMock(return_value=ImmutableMultiDict(fields)), query_params={}, state=SimpleNamespace())


async def test_only_super_admins_can_change_anything(page):
    page._require_super_admin_page.return_value = (None, "login")
    assert await tuning.tuning_page(form()) == "login"
    assert await tuning.save_instructions(FEATURE, form(body="x")) == "login"
    assert await tuning.start_trial(form()) == "login"
    assert await tuning.judge(1, form()) == "login"
    assert await repo.versions(FEATURE) == []
    for route in tuning.router.routes:
        if route.path.startswith("/api/"):
            assert "require_super_admin" in {item.call.__name__ for item in route.dependant.dependencies}


async def test_saving_from_the_page_is_recorded(page):
    response = await tuning.save_instructions(FEATURE, form(body="Be brief", note="Shorter"))
    assert response.status_code == 303 and await ai_instructions.current(FEATURE) == "Be brief"
    assert tuning.audit_service.record.await_args.kwargs["action"] == "ai_instructions.update"


async def test_starting_a_trial_from_the_page_and_using_its_wording(page, provider):
    await tuning.start_trial(form(feature=FEATURE, what="instructions", model="ignored", instructions="Newer",
                                  sample_percent="50", sample_limit="20"))
    trial = await repo.trial(1)
    assert trial["model"] is None and trial["instructions"] == "Newer" and not trial["keep_requests"]
    await tuning.use_trial_instructions(1, form())
    assert await ai_instructions.current(FEATURE) == "Newer" and (await repo.trial(1))["status"] == "finished"


def _render(name, context):
    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

    blocks = "".join("{% block " + block + " %}{% endblock %}" for block in ("header_actions", "content", "scripts"))
    env = Environment(loader=ChoiceLoader([DictLoader({"base.html": blocks}), FileSystemLoader("app/templates")]),
                      autoescape=select_autoescape(), extensions=["jinja2.ext.do"])
    env.globals["static_url"] = lambda path: path
    return env.get_template(name).render(csrf_token="t", **context)


async def test_the_pages_show_what_was_written_as_text(page, provider, monkeypatch):
    await ai_instructions.save(FEATURE, "<script>alert(1)</script>", note="", user_id=1)
    await start()
    monkeypatch.setattr(ai_trials, "_send", AsyncMock(return_value={
        "status": "succeeded", "model": "new-model", "response": {"response": "<img src=x>"}}))
    await ask()
    for query, expected in (({}, "Trials running"), ({"edit": FEATURE}, "Use this again"), ({"trial": FEATURE}, "Start trial")):
        request = form()
        request.query_params = query
        await tuning.tuning_page(request)
        html = _render("ai_tuning/index.html", page._render_template.await_args.kwargs["extra"])
        assert expected in html and "<script>alert" not in html
    await tuning.trial_page(1, form())
    html = _render("ai_tuning/trial.html", page._render_template.await_args.kwargs["extra"])
    assert "&lt;img src=x&gt;" in html and "First is better" in html
    # Which model wrote which answer is not in the part of the page that asks.
    assert "new-model" not in html.split("Compare answers")[1]


def test_the_new_function_is_listed_but_cannot_be_routed():
    assert "model_trials" in llm_usage.FEATURES_BY_KEY and not llm_routing.is_routable("model_trials")
    assert json.dumps(llm_routing.unrouted_note("model_trials"))
