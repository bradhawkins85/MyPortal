from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.dependencies.auth import require_helpdesk_technician, require_super_admin
from app.api.dependencies.database import require_database
from app.repositories import call_recordings as call_recordings_repo
from app.schemas.call_recordings import (
    AiTicketMatchRequest,
    AiTicketMatchResponse,
    CallRecordingCreate,
    CallRecordingResponse,
    CallRecordingStatusSummary,
    CallRecordingUpdate,
    CallSummaryRequest,
    CreateTicketFromRecordingResponse,
    LinkRecordingRequest,
    ParticipantNamesRequest,
    TicketNeedRequest,
    TranscriptionRequest,
    TranscriptRedactionPreview,
    TranscriptRedactionRequest,
    TranscriptRedactionResponse,
    TranscriptRedactionRuleCreate,
    TranscriptRedactionRuleCreateResponse,
    TranscriptRedactionRuleDefinition,
    TranscriptRedactionRuleResponse,
    TranscriptRedactionRuleUpdate,
    TranscriptRedactionRun,
)
from app.services import audit as audit_service
from app.services import call_recordings as call_recordings_service
from app.services import transcript_redaction_learning


router = APIRouter(prefix="/api/call-recordings", tags=["Call Recordings"])


@router.get("", response_model=list[CallRecordingResponse])
async def list_call_recordings(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    search: str | None = None,
    transcription_status: str | None = Query(default=None, alias="transcriptionStatus"),
    linked_ticket_id: int | None = Query(default=None, alias="linkedTicketId"),
    should_create_ticket: bool | None = Query(
        default=None,
        alias="shouldCreateTicket",
        description="true: unlinked calls the AI says should become a ticket; false: calls it says need none.",
    ),
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """List call recordings (super admin only)."""
    records = await call_recordings_repo.list_call_recordings(
        limit=limit,
        offset=offset,
        search=search,
        transcription_status=transcription_status,
        linked_ticket_id=linked_ticket_id,
        should_create_ticket=should_create_ticket,
    )
    return [CallRecordingResponse.model_validate(record) for record in records]


@router.get("/count", response_model=dict[str, int])
async def count_call_recordings(
    search: str | None = None,
    transcription_status: str | None = Query(default=None, alias="transcriptionStatus"),
    linked_ticket_id: int | None = Query(default=None, alias="linkedTicketId"),
    should_create_ticket: bool | None = Query(default=None, alias="shouldCreateTicket"),
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Count call recordings with optional filtering (super admin only)."""
    count = await call_recordings_repo.count_call_recordings(
        search=search,
        transcription_status=transcription_status,
        linked_ticket_id=linked_ticket_id,
        should_create_ticket=should_create_ticket,
    )
    return {"count": count}


@router.get("/status-summary", response_model=CallRecordingStatusSummary)
async def summarize_call_recording_statuses(
    search: str | None = None,
    linked_ticket_id: int | None = Query(default=None, alias="linkedTicketId"),
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Return a breakdown of call recordings by transcription status (super admin only)."""
    summary = await call_recordings_repo.summarize_transcription_statuses(
        search=search,
        linked_ticket_id=linked_ticket_id,
    )
    return CallRecordingStatusSummary.model_validate(summary)


@router.get("/redaction-rules", response_model=list[TranscriptRedactionRuleResponse])
async def list_transcript_redaction_rules(
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """List redaction rules technicians have taught MyPortal (super admin only).

    Exact phrases are kept only as fingerprints, so no redacted value is returned.
    """
    rules = await transcript_redaction_learning.list_rules()
    return [TranscriptRedactionRuleResponse.model_validate(rule) for rule in rules]


def _rule_error(exc: transcript_redaction_learning.RedactionError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


async def _rule_response(rule_id: int) -> TranscriptRedactionRuleResponse:
    for rule in await transcript_redaction_learning.list_rules():
        if rule["id"] == rule_id:
            return TranscriptRedactionRuleResponse.model_validate(rule)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Redaction rule not found")


def _run_response(run: dict | None) -> TranscriptRedactionRun | None:
    return TranscriptRedactionRun.model_validate(run) if run else None


@router.post(
    "/redaction-rules",
    response_model=TranscriptRedactionRuleCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_transcript_redaction_rule(
    payload: TranscriptRedactionRuleCreate,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Add a redaction rule (super admin only).

    The rule hides matching text whenever a transcript is saved or shown. With
    ``apply`` set, every active rule is also applied to stored transcripts and
    their copies in the background. Exact words are kept only as a fingerprint.
    """
    try:
        rule_id = await transcript_redaction_learning.create_rule(
            kind=payload.kind,
            category=payload.category,
            label=payload.label,
            text=payload.text,
            keyword=payload.keyword,
            user_id=current_user.get("id"),
        )
    except transcript_redaction_learning.RedactionError as exc:
        raise _rule_error(exc) from None
    run = await transcript_redaction_learning.start_apply(current_user.get("id")) if payload.apply else None
    await audit_service.log_action(
        action="call_recording.redaction_rule.create",
        user_id=current_user.get("id"),
        entity_type="transcript_redaction_rule",
        entity_id=rule_id,
        # Never log the words or example themselves.
        metadata={"kind": payload.kind, "category": payload.category, "apply": payload.apply},
        request=request,
    )
    return TranscriptRedactionRuleCreateResponse(rule=await _rule_response(rule_id), run=_run_response(run))


@router.post("/redaction-rules/preview", response_model=TranscriptRedactionPreview)
async def preview_transcript_redaction_rule(
    payload: TranscriptRedactionRuleDefinition,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Show what a new rule would remove from stored transcripts, without saving it (super admin only)."""
    try:
        rule, _definition, _marker = transcript_redaction_learning.rule_from_definition(
            kind=payload.kind,
            category=payload.category,
            label=payload.label,
            text=payload.text,
            keyword=payload.keyword,
        )
    except transcript_redaction_learning.RedactionError as exc:
        raise _rule_error(exc) from None
    return TranscriptRedactionPreview.model_validate(await transcript_redaction_learning.preview_rule(rule))


@router.post("/redaction-rules/apply", response_model=TranscriptRedactionRun, status_code=status.HTTP_202_ACCEPTED)
async def apply_transcript_redaction_rules(
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Apply every active rule to past transcripts and their copies in tickets (super admin only).

    Runs in the background; follow it with ``GET /redaction-rules/runs/latest``.
    """
    run = await transcript_redaction_learning.start_apply(current_user.get("id"))
    await audit_service.log_action(
        action="call_recording.redaction_rules.apply",
        user_id=current_user.get("id"),
        entity_type="transcript_redaction_run",
        entity_id=run.get("id") if run else None,
        request=request,
    )
    if not run:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to start applying rules")
    return _run_response(run)


@router.get("/redaction-rules/runs/latest", response_model=Optional[TranscriptRedactionRun])
async def latest_transcript_redaction_run(
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """The most recent pass applying rules to past transcripts, or null (super admin only)."""
    return _run_response(await transcript_redaction_learning.latest_run())


@router.post("/redaction-rules/{rule_id}/preview", response_model=TranscriptRedactionPreview)
async def preview_saved_transcript_redaction_rule(
    rule_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Show what a saved rule would still remove from stored transcripts (super admin only)."""
    rule = await transcript_redaction_learning.get_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Redaction rule not found")
    return TranscriptRedactionPreview.model_validate(await transcript_redaction_learning.preview_rule(rule))


@router.patch("/redaction-rules/{rule_id}", response_model=TranscriptRedactionRuleResponse)
async def update_transcript_redaction_rule(
    rule_id: int,
    payload: TranscriptRedactionRuleUpdate,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Turn a redaction rule on or off (super admin only). Text already hidden stays hidden."""
    if not await transcript_redaction_learning.set_rule_enabled(rule_id, payload.enabled):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Redaction rule not found")
    await audit_service.log_action(
        action="call_recording.redaction_rule.update",
        user_id=current_user.get("id"),
        entity_type="transcript_redaction_rule",
        entity_id=rule_id,
        new_value={"enabled": payload.enabled},
        request=request,
    )
    return await _rule_response(rule_id)


@router.delete("/redaction-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_transcript_redaction_rule(
    rule_id: int,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Stop applying a learned redaction rule (super admin only).

    Text already redacted stays redacted.
    """
    if not await transcript_redaction_learning.delete_rule(rule_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Redaction rule not found")
    await audit_service.log_action(
        action="call_recording.redaction_rule.delete",
        user_id=current_user.get("id"),
        entity_type="transcript_redaction_rule",
        entity_id=rule_id,
        request=request,
    )
    return None


@router.post("/sync", response_model=dict[str, int | str | list[str]])
async def sync_call_recordings(
    recordings_path: str | None = Query(default=None, alias="recordingsPath"),
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Sync call recordings from filesystem (super admin only)."""
    # Look up the call-recordings module once so we can fall back to the
    # configured path and read the phone system type without repeating work.
    from app.services import modules as modules_service

    module = await modules_service.get_module("call-recordings", redact=False)
    module_settings = (module or {}).get("settings") or {}
    phone_system_type = module_settings.get("phone_system_type")
    if not recordings_path:
        recordings_path = module_settings.get("recordings_path")

    if not recordings_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No recordings path configured. Please configure the call-recordings module or provide a path.",
        )
    
    try:
        result = await call_recordings_service.sync_recordings_from_filesystem(
            recordings_path,
            phone_system_type=phone_system_type,
            trusted_base=module_settings.get("recordings_path"),
        )
        return result
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Recordings path does not exist or is not accessible.",
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid recordings path configuration.",
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to sync recordings. Please check the logs for details.",
        )


@router.post("/force-sync", response_model=dict[str, int | str | list[str]])
async def force_sync_call_recordings(
    recordings_path: str | None = Query(default=None, alias="recordingsPath"),
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Force sync call recordings from filesystem, reloading all details while preserving ticket linkages and transcriptions (super admin only)."""
    from app.services import modules as modules_service

    module = await modules_service.get_module("call-recordings", redact=False)
    module_settings = (module or {}).get("settings") or {}
    phone_system_type = module_settings.get("phone_system_type")
    if not recordings_path:
        recordings_path = module_settings.get("recordings_path")

    if not recordings_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No recordings path configured. Please configure the call-recordings module or provide a path.",
        )
    
    try:
        result = await call_recordings_service.force_sync_recordings_from_filesystem(
            recordings_path,
            phone_system_type=phone_system_type,
            trusted_base=module_settings.get("recordings_path"),
        )
        return result
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Recordings path does not exist or is not accessible.",
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid recordings path configuration.",
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to force sync recordings. Please check the logs for details.",
        )


@router.post("", response_model=CallRecordingResponse, status_code=status.HTTP_201_CREATED)
async def create_call_recording(
    payload: CallRecordingCreate,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Create a new call recording (super admin only)."""
    created = await call_recordings_repo.create_call_recording(
        **payload.model_dump(by_alias=False)
    )
    return CallRecordingResponse.model_validate(created)


@router.get("/{recording_id}", response_model=CallRecordingResponse)
async def get_call_recording(
    recording_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Get a single call recording by ID (super admin only)."""
    recording = await call_recordings_repo.get_call_recording_by_id(recording_id)
    if not recording:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call recording not found"
        )
    return CallRecordingResponse.model_validate(recording)


@router.put("/{recording_id}", response_model=CallRecordingResponse)
async def update_call_recording(
    recording_id: int,
    payload: CallRecordingUpdate,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Update a call recording (super admin only)."""
    existing = await call_recordings_repo.get_call_recording_by_id(recording_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call recording not found"
        )
    
    updated = await call_recordings_repo.update_call_recording(
        recording_id,
        **payload.model_dump(exclude_unset=True, by_alias=False)
    )
    return CallRecordingResponse.model_validate(updated)


@router.delete("/{recording_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_call_recording(
    recording_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Delete a call recording (super admin only)."""
    existing = await call_recordings_repo.get_call_recording_by_id(recording_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call recording not found"
        )
    await call_recordings_repo.delete_call_recording(recording_id)
    return None


@router.post("/{recording_id}/link", response_model=CallRecordingResponse)
async def link_recording_to_ticket(
    recording_id: int,
    payload: LinkRecordingRequest,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Link a call recording to a ticket (super admin only)."""
    existing = await call_recordings_repo.get_call_recording_by_id(recording_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call recording not found"
        )
    
    # Verify ticket exists
    from app.repositories import tickets as tickets_repo
    ticket = await tickets_repo.get_ticket(payload.ticket_id)
    if not ticket:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ticket not found"
        )
    
    updated = await call_recordings_repo.link_recording_to_ticket(
        recording_id, payload.ticket_id
    )
    return CallRecordingResponse.model_validate(updated)


@router.post("/{recording_id}/unlink", response_model=CallRecordingResponse)
async def unlink_recording_from_ticket(
    recording_id: int,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Unlink a call recording from its ticket (super admin only)."""
    existing = await call_recordings_repo.get_call_recording_by_id(recording_id)
    if not existing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call recording not found"
        )
    
    updated = await call_recordings_repo.unlink_recording_from_ticket(recording_id)
    return CallRecordingResponse.model_validate(updated)


@router.post("/{recording_id}/transcribe", response_model=CallRecordingResponse)
async def transcribe_recording(
    recording_id: int,
    payload: TranscriptionRequest,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Transcribe a call recording using WhisperX or whisper.cpp (super admin only)."""
    try:
        updated = await call_recordings_service.transcribe_recording(
            recording_id, force=payload.force
        )
        return CallRecordingResponse.model_validate(updated)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )


@router.post("/{recording_id}/summarize", response_model=CallRecordingResponse)
async def summarize_recording(
    recording_id: int,
    payload: CallSummaryRequest | None = None,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Write the AI summary of a transcribed call (super admin only).

    The summary gives an overview of the call and the responsibilities each
    party took on, and is shown above the transcription. Returns 400 when the
    recording has no transcription and 503 when the AI module cannot produce a
    summary.
    """
    force = payload.force if payload is not None else True
    try:
        updated = await call_recordings_service.generate_call_summary(recording_id, force=force)
    except call_recordings_service.CallSummaryUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return CallRecordingResponse.model_validate(updated)


@router.post("/{recording_id}/match-ticket", response_model=AiTicketMatchResponse)
async def match_recording_to_ticket(
    recording_id: int,
    payload: AiTicketMatchRequest,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Use AI to file a transcribed call into a related open ticket (super admin only).

    Appends internal call notes and any agreed follow-up tasks to the open
    ticket of the caller (or their company) that the call is about, and links
    the recording to it. Nothing is written when no open ticket matches.
    """
    try:
        result = await call_recordings_service.file_recording_to_open_ticket(
            recording_id, force=payload.force
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return AiTicketMatchResponse.model_validate(result)


@router.post("/{recording_id}/assess-ticket-need", response_model=CallRecordingResponse)
async def assess_recording_ticket_need(
    recording_id: int,
    payload: TicketNeedRequest | None = None,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Ask the AI whether an unlinked call should have become a ticket (super admin only).

    Stores the answer in ``ai_should_create_ticket`` with a short reason.
    Calls already linked to a ticket are returned unchanged. Returns 400 when
    the recording has no transcription and 503 when the AI gave no usable
    answer.
    """
    force = payload.force if payload is not None else True
    try:
        updated = await call_recordings_service.assess_recording_ticket_need(recording_id, force=force)
    except call_recordings_service.TicketNeedUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return CallRecordingResponse.model_validate(updated)


@router.post("/{recording_id}/identify-participants", response_model=CallRecordingResponse)
async def identify_recording_participants(
    recording_id: int,
    payload: ParticipantNamesRequest | None = None,
    _: None = Depends(require_database),
    __: dict = Depends(require_super_admin),
):
    """Read the names people give at the start of a call (super admin only).

    Only the opening of the transcription is sent to the AI. The names are
    stored in ``ai_participant_names``. Returns 400 when the recording has no
    transcription and 503 when the AI gave no usable answer.
    """
    force = payload.force if payload is not None else True
    try:
        updated = await call_recordings_service.identify_call_participants(recording_id, force=force)
    except call_recordings_service.ParticipantNamesUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return CallRecordingResponse.model_validate(updated)


@router.post("/{recording_id}/create-ticket", response_model=CreateTicketFromRecordingResponse)
async def create_ticket_from_recording(
    recording_id: int,
    company_id: int = Query(..., alias="companyId"),
    _: None = Depends(require_database),
    current_user: dict = Depends(require_super_admin),
):
    """Create a ticket from a call recording (super admin only).

    The ticket is created straight away; its AI summary is added in the
    background (``ai_summary_pending``).
    """
    try:
        ticket = await call_recordings_service.create_ticket_from_recording(
            recording_id,
            company_id=company_id,
            user_id=current_user["id"],
        )
        # Tickets raised in MyPortal have no separate number; they are known by id.
        return CreateTicketFromRecordingResponse(
            ticket_id=int(ticket["id"]),
            ticket_number=ticket.get("ticket_number") or int(ticket["id"]),
            ai_summary_pending=bool(ticket.get("ai_summary_pending")),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )


@router.post("/{recording_id}/redactions", response_model=TranscriptRedactionResponse)
async def redact_transcript_selection(
    recording_id: int,
    payload: TranscriptRedactionRequest,
    request: Request,
    _: None = Depends(require_database),
    current_user: dict = Depends(require_helpdesk_technician),
):
    """Redact part of one transcript line, and optionally learn to redact similar text.

    Super admins can redact any recording; helpdesk technicians can redact
    recordings linked to a ticket. Offsets are measured on the line as shown
    (``transcription.split("\\n")[line_index]``) and ``text`` must match it.
    """
    existing = await call_recordings_repo.get_call_recording_by_id(recording_id)
    if not existing or (not current_user.get("is_super_admin") and not existing.get("linked_ticket_id")):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call recording not found")
    try:
        result = await transcript_redaction_learning.redact_selection(
            recording_id,
            line_index=payload.line_index,
            start=payload.start,
            end=payload.end,
            text=payload.text,
            category=payload.category,
            label=payload.label,
            learn=payload.learn,
            keyword=payload.keyword,
            user_id=current_user.get("id"),
        )
    except LookupError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Call recording not found") from None
    except transcript_redaction_learning.RedactionError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from None

    await audit_service.log_action(
        action="call_recording.transcript.redact",
        user_id=current_user.get("id"),
        entity_type="call_recording",
        entity_id=recording_id,
        # Never log the redacted text itself.
        metadata={"category": payload.category, "learn": payload.learn, "rule_id": result["rule_id"]},
        request=request,
    )
    recording = await call_recordings_repo.get_call_recording_by_id(recording_id)
    return TranscriptRedactionResponse(
        recording=CallRecordingResponse.model_validate(recording),
        marker=result["marker"],
        rule_id=result["rule_id"],
        learned=result["rule_id"] is not None,
    )
