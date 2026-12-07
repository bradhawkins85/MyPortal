from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import AliasChoices, BaseModel, Field, computed_field

from app.core.phone_utils import normalize_to_e164


class CallRecordingBase(BaseModel):
    file_path: str = Field(validation_alias="filePath")
    file_name: str = Field(validation_alias="fileName")
    phone_number: Optional[str] = Field(default=None, validation_alias="phoneNumber")
    call_date: datetime = Field(validation_alias="callDate")
    duration_seconds: Optional[int] = Field(default=None, validation_alias="durationSeconds")


class CallRecordingCreate(CallRecordingBase):
    transcription: Optional[str] = None
    transcription_status: str = Field(default="pending", validation_alias="transcriptionStatus")


class CallRecordingUpdate(BaseModel):
    transcription: Optional[str] = None
    transcription_status: Optional[str] = Field(default=None, validation_alias="transcriptionStatus")
    linked_ticket_id: Optional[int] = Field(default=None, validation_alias="linkedTicketId")
    minutes_spent: Optional[int] = Field(default=None, validation_alias="minutesSpent")
    is_billable: Optional[bool] = Field(default=None, validation_alias="isBillable")
    labour_type_id: Optional[int] = Field(default=None, validation_alias="labourTypeId")


class CallSummaryResponsibility(BaseModel):
    party: str = Field(description="Who took on the actions, e.g. the caller's name, Caller or Callee.")
    actions: list[str] = Field(default_factory=list)


class CallSummary(BaseModel):
    """AI summary of a call shown above its transcription."""

    overview: str = ""
    responsibilities: list[CallSummaryResponsibility] = Field(default_factory=list)


class CallParticipant(BaseModel):
    """A person named at the start of a call."""

    name: str
    role: str = Field(default="unknown", description="caller, callee or unknown.")
    organisation: str = ""


class CallRecordingResponse(BaseModel):
    id: int
    file_path: str
    file_name: str
    phone_number: Optional[str] = None
    caller_staff_id: Optional[int] = None
    callee_staff_id: Optional[int] = None
    call_date: datetime
    duration_seconds: Optional[int] = None
    transcription: Optional[str] = None
    transcription_status: str
    transcription_redacted: bool = False
    linked_ticket_id: Optional[int] = None
    minutes_spent: Optional[int] = None
    is_billable: bool = False
    labour_type_id: Optional[int] = None
    ai_match_status: Optional[str] = None
    ai_match_reason: Optional[str] = None
    ai_matched_ticket_id: Optional[int] = None
    ai_matched_ticket_number: Optional[int | str] = None
    ai_matched_at: Optional[datetime] = None
    ai_summary: Optional[CallSummary] = None
    ai_summary_status: Optional[str] = None
    ai_summary_updated_at: Optional[datetime] = None
    ai_participant_names: Optional[list[CallParticipant]] = Field(
        default=None,
        description="People named at the start of the call (first 60 seconds by default); null when not read yet.",
    )
    ai_participant_names_status: Optional[str] = None
    ai_participant_names_at: Optional[datetime] = None
    ai_should_create_ticket: Optional[bool] = Field(
        default=None,
        description="AI view of whether this unlinked call should become a ticket; null when not assessed.",
    )
    ai_should_create_ticket_reason: Optional[str] = None
    ai_should_create_ticket_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    
    # Joined fields from staff and tickets
    caller_first_name: Optional[str] = None
    caller_last_name: Optional[str] = None
    caller_email: Optional[str] = None
    callee_first_name: Optional[str] = None
    callee_last_name: Optional[str] = None
    callee_email: Optional[str] = None
    linked_ticket_number: Optional[int | str] = None
    linked_ticket_subject: Optional[str] = None
    labour_type_name: Optional[str] = None
    labour_type_code: Optional[str] = None

    model_config = {
        "from_attributes": True,
        "populate_by_name": True,
    }
    
    @computed_field
    @property
    def phone_number_e164(self) -> Optional[str]:
        """Return phone number in E.164 format if possible, otherwise return original."""
        if not self.phone_number:
            return None
        e164 = normalize_to_e164(self.phone_number)
        return e164 if e164 else self.phone_number


class LinkRecordingRequest(BaseModel):
    ticket_id: int = Field(validation_alias="ticketId")


class TranscriptionRequest(BaseModel):
    recording_id: int = Field(validation_alias="recordingId")
    force: bool = False  # Force re-transcription even if already done


class CallRecordingStatusSummary(BaseModel):
    total: int = 0
    completed: int = 0
    pending: int = 0
    processing: int = 0
    failed: int = 0
    unknown: int = 0


class CallSummaryRequest(BaseModel):
    """Options for writing the AI summary of a transcribed call."""

    force: bool = Field(default=True, description="Replace an existing summary.")


class AiTicketMatchRequest(BaseModel):
    """Options for filing a transcribed call into a related open ticket."""

    force: bool = Field(default=False, description="Re-run even if matching already ran for this recording.")


class AiTicketMatchResponse(BaseModel):
    """Outcome of AI ticket filing for a call recording."""

    recording_id: int
    status: str = Field(description="matched, no_match, no_candidates, already_linked, opted_out or failed.")
    reason: str = ""
    ticket_id: Optional[int] = None
    tasks_added: list[str] = Field(default_factory=list)


class TicketNeedRequest(BaseModel):
    """Options for checking whether a call should become a ticket."""

    force: bool = Field(default=True, description="Re-check even if the call was already assessed.")


class CreateTicketFromRecordingResponse(BaseModel):
    """The ticket created from a call recording."""

    ticket_id: int
    ticket_number: int | str = Field(description="The ticket's display number (its id when it has no separate number).")
    ai_summary_pending: bool = False


class ParticipantNamesRequest(BaseModel):
    """Options for reading the names spoken at the start of a call."""

    force: bool = Field(default=True, description="Read the call again even if names were already found.")


class TranscriptRedactionRequest(BaseModel):
    """Redact part of one transcript line, optionally teaching MyPortal."""

    line_index: int = Field(ge=0, validation_alias=AliasChoices("lineIndex", "line_index"))
    start: int = Field(ge=0)
    end: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=200, description="The exact text selected, as shown")
    category: Literal["card", "bank", "id", "password", "personal", "other"]
    label: Optional[str] = Field(default=None, max_length=60, description="Name for 'other' information")
    learn: Literal["once", "phrase", "context", "shape"] = Field(
        default="once",
        description=(
            "once: only this call; phrase: this exact text in any call; context: similar text after "
            "the keyword; shape: anything with this distinctive shape"
        ),
    )
    keyword: Optional[str] = Field(default=None, max_length=120)


class TranscriptRedactionRuleResponse(BaseModel):
    id: int
    kind: str
    category: str
    label: str
    marker: str
    description: str
    phrase_tokens: Optional[int] = None
    keyword: Optional[str] = None
    shape: Optional[str] = None
    source_recording_id: Optional[int] = None
    created_by_user_id: Optional[int] = None
    created_by_name: Optional[str] = None
    enabled: bool = True
    created_at: Optional[datetime] = None


class TranscriptRedactionResponse(BaseModel):
    recording: CallRecordingResponse
    marker: str
    rule_id: Optional[int] = None
    learned: bool = False


class TranscriptRedactionRuleDefinition(BaseModel):
    """A redaction rule as an admin describes it on the Call Recordings page."""

    kind: Literal["phrase", "context", "shape"] = Field(
        description="phrase: these exact words; context: text shaped like the example after the keyword; "
        "shape: anything shaped like the example"
    )
    category: Literal["card", "bank", "id", "password", "personal", "other"]
    label: Optional[str] = Field(default=None, max_length=60, description="Name for 'other' information")
    text: str = Field(
        min_length=1,
        max_length=200,
        description="The exact words (phrase), or an example of the information (context, shape). Never stored.",
    )
    keyword: Optional[str] = Field(default=None, max_length=120, description="Words said just before it (context)")


class TranscriptRedactionRuleCreate(TranscriptRedactionRuleDefinition):
    apply: bool = Field(default=False, description="Also apply every active rule to past transcripts")


class TranscriptRedactionRuleUpdate(BaseModel):
    enabled: bool


class TranscriptRedactionRun(BaseModel):
    id: int
    status: str
    requested_by_user_id: Optional[int] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    rows_changed: Optional[int] = None
    error: Optional[str] = None


class TranscriptRedactionSnippet(BaseModel):
    before: str
    match: str
    after: str
    marker: str


class TranscriptRedactionPreviewItem(BaseModel):
    recording_id: int
    call_date: Optional[datetime] = None
    file_name: Optional[str] = None
    phone_number: Optional[str] = None
    linked_ticket_id: Optional[int] = None
    match_count: int
    snippets: list[TranscriptRedactionSnippet]


class TranscriptRedactionPreview(BaseModel):
    marker: str
    scanned: int
    recordings: int
    matches: int
    truncated: bool
    results: list[TranscriptRedactionPreviewItem]


class TranscriptRedactionRuleCreateResponse(BaseModel):
    rule: TranscriptRedactionRuleResponse
    run: Optional[TranscriptRedactionRun] = None
