"""Routes for AI Tuning: an administrator's AI instructions, and trials of another model or wording."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.api.dependencies.auth import require_super_admin
from app.repositories import ai_tuning as repo
from app.security.flash import flash_redirect
from app.services import ai_instructions, ai_trials, llm_routing, llm_usage
from app.services import audit as audit_service
from app.services import modules as modules_service

router = APIRouter(tags=["AI Tuning"])
PAGE_PATH = "/admin/ai-tuning"
API_PATH = "/api/ai-tuning"


class InstructionsUpdate(BaseModel):
    body: str = Field(max_length=ai_instructions.MAX_CHARS, description="Your instructions; empty to use only the built-in ones")
    note: str = Field(default="", max_length=200, description="What changed, for the history")


class TrialStart(BaseModel):
    feature: str = Field(description="The AI function, from GET /api/ai-tuning/instructions")
    model: str = Field(default="", max_length=160, description="The model to try; empty to keep the current one")
    use_fallback: bool = Field(default=False, description="Send the trial to the fallback AI server")
    instructions: str | None = Field(default=None, max_length=ai_instructions.MAX_CHARS, description="Instructions to try")
    sample_percent: int = Field(default=20, ge=1, le=100)
    sample_limit: int = Field(default=30, ge=1, le=ai_trials.MAX_SAMPLES)
    keep_requests: bool = Field(default=False, description="Also store the requests, so answers can be read next to them")


class Verdict(BaseModel):
    choice: str = Field(pattern="^(first|second|same)$", description="The better answer of the pair")


def _main():
    from app import main as main_module

    return main_module


def _iso(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value.isoformat() + "Z" if isinstance(value, datetime) else value for key, value in row.items()}


async def _trial(trial_id: int) -> dict[str, Any]:
    trial = await repo.trial(trial_id)
    if not trial:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There is no such trial")
    return trial


async def _audit(request: Request, user: dict[str, Any], action: str, entity_id: int | None, details: dict[str, Any]) -> None:
    await audit_service.record(action=action, request=request, user_id=int(user["id"]), entity_type="ai_tuning",
                               entity_id=entity_id, metadata=details)


async def _functions() -> list[dict[str, Any]]:
    live = await ai_instructions.live()
    return [
        {"key": item.key, "label": item.label, "description": item.description, "instructions": live.get(item.key, ""),
         "can_try": llm_routing.is_routable(item.key)}
        for item in sorted(ai_instructions.editable_features(), key=lambda item: item.label.casefold())
    ]


@router.get(PAGE_PATH, response_class=HTMLResponse, summary="AI Tuning")
async def tuning_page(request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    functions = await _functions()
    known = {item["key"]: item for item in functions}
    editing = known.get(request.query_params.get("edit") or "")
    settings = await modules_service.ollama_runtime_settings()
    fallback = llm_routing.fallback_settings(settings)
    return await _main()._render_template(
        "ai_tuning/index.html", request, user,
        extra={
            "title": "AI Tuning", "functions": functions, "editing": editing,
            "history": await ai_instructions.history(editing["key"]) if editing else [],
            "max_chars": ai_instructions.MAX_CHARS, "max_samples": ai_trials.MAX_SAMPLES,
            "trials": [
                {**trial, "label": llm_usage.feature_label(trial["feature"]), "summary": await ai_trials.summary(trial)}
                for trial in await repo.trials()
            ],
            "new_trial": request.query_params.get("trial") if request.query_params.get("trial") in {*known, "new"} else None,
            "current_model": settings.get("model") or "", "fallback_model": fallback["model"] if fallback else None,
        },
    )


@router.post(f"{PAGE_PATH}/instructions/{{feature}}", summary="Save instructions for an AI function")
async def save_instructions(feature: str, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    version = str(form.get("version") or "")
    try:
        if version.isdigit():
            saved = await ai_instructions.restore(feature, int(version), user_id=int(user["id"]))
        else:
            saved = await ai_instructions.save(
                feature, str(form.get("body") or ""), note=str(form.get("note") or ""), user_id=int(user["id"]))
    except ValueError as exc:
        return flash_redirect(f"{PAGE_PATH}#ai-tuning-instructions", str(exc), "error")
    if not saved:
        return flash_redirect(f"{PAGE_PATH}#ai-tuning-instructions", "Nothing changed.", "info")
    await _audit(request, user, "ai_instructions.update", None, {"feature": feature, **saved})
    label = llm_usage.feature_label(feature)
    return flash_redirect(
        f"{PAGE_PATH}#ai-tuning-instructions", f"Version {saved['version']} of the {label} instructions is live.", "success")


def _whole(value: Any) -> int:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else 0


@router.post(f"{PAGE_PATH}/trials", summary="Start a trial")
async def start_trial(request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    what = str(form.get("what") or "model")
    try:
        values = {
            "feature": str(form.get("feature") or ""),
            "model": "" if what == "instructions" else str(form.get("model") or ""),
            "use_fallback": what == "fallback",
            "instructions": str(form.get("instructions") or "") if what == "instructions" else None,
            "sample_percent": _whole(form.get("sample_percent")), "sample_limit": _whole(form.get("sample_limit")),
            "keep_requests": form.get("keep_requests") == "1",
        }
        trial_id = await ai_trials.start(**values, user_id=int(user["id"]))
    except ValueError as exc:
        return flash_redirect(f"{PAGE_PATH}#ai-tuning-trials", str(exc), "error")
    await _audit(request, user, "ai_trial.start", trial_id, values)
    return flash_redirect(f"{PAGE_PATH}/trials/{trial_id}", "The trial has started. Answers appear here as the function is used.", "success")


@router.get(f"{PAGE_PATH}/trials/{{trial_id:int}}", response_class=HTMLResponse, summary="A trial and the next answers to compare")
async def trial_page(trial_id: int, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    trial = await _trial(trial_id)
    label = llm_usage.feature_label(trial["feature"])
    return await _main()._render_template(
        "ai_tuning/trial.html", request, user,
        extra={"title": f"Trial: {label}", "trial": trial, "label": label, "summary": await ai_trials.summary(trial),
               "pair": await ai_trials.next_pair(trial_id)},
    )


@router.post(f"{PAGE_PATH}/trials/{{trial_id:int}}/judge", summary="Say which answer is better")
async def judge(trial_id: int, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    form = await request.form()
    done = await ai_trials.judge(trial_id, _whole(form.get("sample_id")), str(form.get("choice") or ""), user_id=int(user["id"]))
    return flash_redirect(
        f"{PAGE_PATH}/trials/{trial_id}", "Saved." if done else "That pair was already compared.", "success" if done else "info")


@router.post(f"{PAGE_PATH}/trials/{{trial_id:int}}/stop", summary="Stop a trial")
async def stop_trial(trial_id: int, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    await _trial(trial_id)
    await ai_trials.stop(trial_id)
    await _audit(request, user, "ai_trial.stop", trial_id, {})
    return flash_redirect(f"{PAGE_PATH}/trials/{trial_id}", "The trial has stopped. You can still compare its answers.", "success")


@router.post(f"{PAGE_PATH}/trials/{{trial_id:int}}/use-instructions", summary="Make a trial's instructions live")
async def use_trial_instructions(trial_id: int, request: Request):
    user, redirect = await _main()._require_super_admin_page(request)
    if redirect:
        return redirect
    trial = await _trial(trial_id)
    if trial["instructions"] is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This trial has no instructions of its own")
    saved = await ai_instructions.save(
        trial["feature"], trial["instructions"], note=f"From trial {trial_id}", user_id=int(user["id"]))
    await ai_trials.stop(trial_id)
    if saved:
        await _audit(request, user, "ai_instructions.update", None, {"feature": trial["feature"], "trial_id": trial_id, **saved})
    return flash_redirect(f"{PAGE_PATH}/trials/{trial_id}", "These instructions are now live.", "success")


@router.get(f"{API_PATH}/instructions", summary="AI functions and your instructions for each")
async def api_instructions(_: dict = Depends(require_super_admin)):
    return await _functions()


@router.get(f"{API_PATH}/instructions/{{feature}}", summary="Every version of a function's instructions, with ratings")
async def api_history(feature: str, _: dict = Depends(require_super_admin)):
    return [_iso(row) for row in await ai_instructions.history(feature)]


@router.put(f"{API_PATH}/instructions/{{feature}}", summary="Save instructions for an AI function")
async def api_save_instructions(
    feature: str, payload: InstructionsUpdate, request: Request, user: dict = Depends(require_super_admin)
):
    try:
        ai_instructions.check(feature, payload.body)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This function does not take these instructions") from exc
    saved = await ai_instructions.save(feature, payload.body, note=payload.note, user_id=int(user["id"]))
    if saved:
        await _audit(request, user, "ai_instructions.update", None, {"feature": feature, **saved})
    return {"changed": bool(saved), "instructions": await ai_instructions.current(feature)}


@router.get(f"{API_PATH}/trials", summary="Trials and their results so far")
async def api_trials(_: dict = Depends(require_super_admin)):
    return [{**_iso(trial), "results": await ai_trials.summary(trial)} for trial in await repo.trials()]


@router.post(f"{API_PATH}/trials", status_code=status.HTTP_201_CREATED, summary="Start a trial")
async def api_start_trial(payload: TrialStart, request: Request, user: dict = Depends(require_super_admin)):
    try:
        trial_id = await ai_trials.start(**payload.model_dump(), user_id=int(user["id"]))
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Name a function that uses the shared AI module and has no trial running, and what to try",
        ) from exc
    await _audit(request, user, "ai_trial.start", trial_id, payload.model_dump())
    return {"id": trial_id}


@router.post(f"{API_PATH}/trials/{{trial_id:int}}/stop", summary="Stop a trial")
async def api_stop_trial(trial_id: int, request: Request, user: dict = Depends(require_super_admin)):
    await _trial(trial_id)
    await ai_trials.stop(trial_id)
    await _audit(request, user, "ai_trial.stop", trial_id, {})
    return {"id": trial_id, "status": "finished"}


@router.get(f"{API_PATH}/trials/{{trial_id:int}}/next", summary="The next two answers to compare")
async def api_next(trial_id: int, _: dict = Depends(require_super_admin)):
    await _trial(trial_id)
    return {"pair": await ai_trials.next_pair(trial_id)}


@router.post(f"{API_PATH}/trials/{{trial_id:int}}/samples/{{sample_id:int}}/verdict", summary="Say which answer is better")
async def api_judge(trial_id: int, sample_id: int, payload: Verdict, user: dict = Depends(require_super_admin)):
    if not await ai_trials.judge(trial_id, sample_id, payload.choice, user_id=int(user["id"])):
        raise HTTPException(status.HTTP_409_CONFLICT, "That pair was already compared")
    return {"saved": True}
