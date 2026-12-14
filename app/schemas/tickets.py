from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class TicketBase(BaseModel):
    subject: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    status: str = Field(default="open", max_length=32)
    priority: str = Field(default="normal", max_length=32)
    category: Optional[str] = Field(default=None, max_length=64)
    module_slug: Optional[str] = Field(default=None, max_length=64)
    company_id: Optional[int] = None
    assigned_user_id: Optional[int] = None
    external_reference: Optional[str] = Field(default=None, max_length=128)
    review_date: Optional[date] = None


class TicketCreate(TicketBase):
    requester_id: Optional[int] = None


class TacticalRMMTicketCreate(BaseModel):
    """Ticket payload accepted from a Tactical RMM alert webhook.

    ``company_id`` is deliberately a string-compatible external identifier: it
    refers to Tactical RMM's client ID, not the MyPortal company primary key.
    The two user ID fields are accepted for compatibility with existing alert
    templates, but are not used because Tactical RMM user IDs cannot safely be
    mapped to MyPortal users.
    """

    subject: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    status: str = Field(default="open", max_length=32)
    priority: str = Field(default="normal", max_length=32)
    category: Optional[str] = Field(default=None, max_length=64)
    company_id: str | int = Field(..., description="Tactical RMM client ID")
    agent_id: str | int | None = Field(
        default=None,
        validation_alias=AliasChoices("agent_id", "tactical_agent_id"),
        description="Optional Tactical RMM agent ID to link to the ticket",
    )
    requester_id: str | int | None = None
    assigned_user_id: str | int | None = None
    alert_id: str | int = Field(
        ...,
        description="Tactical RMM Alert primary key (for example {{alert.id}})",
    )


class TacticalRMMTicketResolve(BaseModel):
    """Payload sent by a Tactical RMM alert resolved webhook."""

    alert_id: str | int = Field(
        ...,
        description="Tactical RMM Alert primary key (for example {{alert.id}})",
    )


class TicketUpdate(BaseModel):
    subject: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = None
    status: Optional[str] = Field(default=None, max_length=32)
    priority: Optional[str] = Field(default=None, max_length=32)
    category: Optional[str] = Field(default=None, max_length=64)
    module_slug: Optional[str] = Field(default=None, max_length=64)
    company_id: Optional[int] = None
    assigned_user_id: Optional[int] = None
    external_reference: Optional[str] = Field(default=None, max_length=128)
    review_date: Optional[date] = None


class TicketReplyCreate(BaseModel):
    body: str = Field(..., min_length=1)
    is_internal: bool = False
    minutes_spent: Optional[int] = Field(default=None, ge=0)
    is_billable: bool = False
    labour_type_id: Optional[int] = Field(default=None, alias="labourTypeId", ge=1)

    model_config = ConfigDict(populate_by_name=True)


class TicketReplyTimeUpdate(BaseModel):
    minutes_spent: Optional[int] = Field(
        default=None,
        ge=0,
        le=1440,
        validation_alias=AliasChoices("minutes_spent", "minutesSpent"),
    )
    is_billable: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("is_billable", "isBillable"),
    )
    labour_type_id: Optional[int] = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("labour_type_id", "labourTypeId"),
    )

    model_config = ConfigDict(populate_by_name=True)


class TicketReply(BaseModel):
    id: int
    ticket_id: int
    author_id: Optional[int]
    author_email: Optional[str] = None
    author_display_name: Optional[str] = None
    body: str
    is_internal: bool
    minutes_spent: Optional[int] = Field(default=None, ge=0)
    is_billable: bool = False
    created_at: datetime
    time_summary: Optional[str] = None
    labour_type_id: Optional[int] = None
    labour_type_name: Optional[str] = None
    labour_type_code: Optional[str] = None
    is_split_hidden: bool = False
    split_to_ticket_id: Optional[int] = None
    split_to_ticket_number: Optional[str] = None

    class Config:
        from_attributes = True


class TicketWatcher(BaseModel):
    id: int
    ticket_id: int
    user_id: Optional[int] = None
    email: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class TicketResponse(TicketBase):
    id: int
    requester_id: Optional[int]
    created_at: datetime
    updated_at: datetime
    status_changed_at: Optional[datetime] = None
    closed_at: Optional[datetime]
    ai_summary: Optional[str] = None
    ai_summary_status: Optional[str] = None
    ai_summary_model: Optional[str] = None
    ai_resolution_state: Optional[str] = None
    ai_summary_updated_at: Optional[datetime] = None
    ai_tags: Optional[list[str]] = None
    ai_tags_status: Optional[str] = None
    ai_tags_model: Optional[str] = None
    ai_tags_updated_at: Optional[datetime] = None
    merged_into_ticket_id: Optional[int] = None
    split_from_ticket_id: Optional[int] = None
    parent_ticket_id: Optional[int] = None

    class Config:
        from_attributes = True


class TicketDetail(TicketResponse):
    replies: list[TicketReply] = Field(default_factory=list)
    watchers: list[TicketWatcher] = Field(default_factory=list)
    attachments: list[TicketAttachment] = Field(default_factory=list)


class TicketListResponse(BaseModel):
    items: list[TicketResponse]
    total: int
    next_cursor: Optional[str] = None


class TicketDashboardRow(BaseModel):
    id: int
    subject: str
    status: str
    priority: str
    company_id: Optional[int] = None
    company_name: Optional[str] = None
    assigned_user_id: Optional[int] = None
    assigned_user_email: Optional[str] = None
    assigned_user_display_name: Optional[str] = None
    module_slug: Optional[str] = None
    requester_id: Optional[int] = None
    requester_email: Optional[str] = None
    requester_label: Optional[str] = None
    requester_display_name: Optional[str] = None
    category: Optional[str] = None
    external_reference: Optional[str] = None
    review_date: Optional[date] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    status_changed_at: Optional[datetime] = None
    ai_resolution_state: Optional[str] = None
    ai_tags: list[str] = Field(default_factory=list)
    billable_minutes: int = 0
    non_billable_minutes: int = 0
    has_attachments: bool = False
    attachment_count: int = 0
    has_tasks: bool = False
    task_count: int = 0
    has_open_tasks: bool = False
    open_task_count: int = 0
    linked_asset_count: int = 0
    suggested_asset_count: int = 0
    labels: list[str] = Field(default_factory=list)
    age_days: Optional[int] = None
    updated_age_hours: Optional[int] = None
    in_status_age_hours: Optional[int] = None
    last_reply_age_hours: Optional[int] = None
    latest_reply_is_internal: Optional[bool] = None
    latest_reply_kind: Optional[str] = None
    latest_public_reply_email_status: Optional[str] = None
    ticket_update_actor_type: Optional[str] = None
    sla_state: Optional[str] = None
    sla_label: Optional[str] = None
    sla_name: Optional[str] = None
    sla_response_due_at: Optional[datetime] = None
    sla_resolution_due_at: Optional[datetime] = None
    custom_fields: dict[str, str] = Field(default_factory=dict, description="Custom ticket detail list columns, keyed by field key (display text).")

    class Config:
        from_attributes = True


class TicketReplyResponse(BaseModel):
    ticket: TicketResponse
    reply: TicketReply


class LabourTypeModel(BaseModel):
    id: int
    code: str
    name: str
    rate: Optional[float] = None
    is_default: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    status_changed_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class LabourTypeListResponse(BaseModel):
    labour_types: list[LabourTypeModel] = Field(default_factory=list)


class LabourTypeUpdateRequest(BaseModel):
    code: Optional[str] = Field(default=None, min_length=1, max_length=64)
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    rate: Optional[float] = Field(default=None, ge=0)


class LabourTypeCreateRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    rate: Optional[float] = Field(default=None, ge=0)


class TicketSearchFilters(BaseModel):
    status: Optional[list[str]] = None
    module_slug: Optional[str] = None
    company_id: Optional[int] = None
    assigned_user_id: Optional[int] = None
    search: Optional[str] = None
    limit: int = Field(default=100, ge=0)
    offset: int = Field(default=0, ge=0)


class TicketDashboardResponse(BaseModel):
    items: list[TicketDashboardRow]
    total: int
    next_cursor: Optional[str] = None
    status_counts: dict[str, int]
    filters: TicketSearchFilters


class TicketStatusDefinitionModel(BaseModel):
    tech_status: str = Field(alias="techStatus")
    tech_label: str = Field(alias="techLabel")
    public_status: str = Field(alias="publicStatus")
    is_default: bool = Field(default=False, alias="isDefault")
    hide_from_technicians: bool = Field(default=False, alias="hideFromTechnicians")
    hide_from_admins: bool = Field(default=False, alias="hideFromAdmins")

    model_config = ConfigDict(populate_by_name=True)


class TicketStatusUpdateInput(BaseModel):
    tech_label: str = Field(..., alias="techLabel", min_length=1, max_length=128)
    public_status: str = Field(..., alias="publicStatus", min_length=1, max_length=128)
    existing_slug: str | None = Field(default=None, alias="existingSlug", max_length=64)
    tech_status: str | None = Field(default=None, alias="techStatus", max_length=64)
    is_default: bool = Field(default=False, alias="isDefault")
    hide_from_technicians: bool = Field(default=False, alias="hideFromTechnicians")
    hide_from_admins: bool = Field(default=False, alias="hideFromAdmins")

    model_config = ConfigDict(populate_by_name=True)


class TicketStatusUpdateRequest(BaseModel):
    statuses: list[TicketStatusUpdateInput] = Field(default_factory=list)

    model_config = ConfigDict(populate_by_name=True)


class TicketStatusListResponse(BaseModel):
    statuses: list[TicketStatusDefinitionModel] = Field(default_factory=list)


class TicketWatcherUpdate(BaseModel):
    user_ids: list[int] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)


class SyncroTicketImportMode(str, Enum):
    SINGLE = "single"
    RANGE = "range"
    ALL = "all"


class SyncroTicketImportRequest(BaseModel):
    mode: SyncroTicketImportMode
    ticket_id: Optional[int] = Field(
        default=None,
        alias="ticketId",
        validation_alias=AliasChoices("ticketId", "ticket_id"),
        ge=1,
    )
    start_id: Optional[int] = Field(
        default=None,
        alias="startId",
        validation_alias=AliasChoices("startId", "start_id"),
        ge=1,
    )
    end_id: Optional[int] = Field(
        default=None,
        alias="endId",
        validation_alias=AliasChoices("endId", "end_id"),
        ge=1,
    )
    import_billable_time_as_billed: bool = Field(
        default=False,
        alias="importBillableTimeAsBilled",
        validation_alias=AliasChoices(
            "importBillableTimeAsBilled", "import_billable_time_as_billed"
        ),
    )

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def _validate_mode(self) -> "SyncroTicketImportRequest":
        if self.mode is SyncroTicketImportMode.SINGLE:
            if self.ticket_id is None:
                raise ValueError("ticketId is required when mode is 'single'")
        elif self.mode is SyncroTicketImportMode.RANGE:
            if self.start_id is None or self.end_id is None:
                raise ValueError("startId and endId are required when mode is 'range'")
            if self.end_id < self.start_id:
                raise ValueError("endId must be greater than or equal to startId")
        return self


class SyncroTicketImportSummary(BaseModel):
    mode: SyncroTicketImportMode
    fetched: int = Field(default=0, ge=0)
    created: int = Field(default=0, ge=0)
    updated: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    skipped_reasons: list[str] = Field(default_factory=list, alias="skippedReasons")

    model_config = ConfigDict(populate_by_name=True)


class TicketTaskCreate(BaseModel):
    task_name: str = Field(..., min_length=1, max_length=255, alias="taskName")
    sort_order: int = Field(default=0, alias="sortOrder")

    model_config = ConfigDict(populate_by_name=True)


class TicketTaskUpdate(BaseModel):
    task_name: Optional[str] = Field(
        default=None, min_length=1, max_length=255, alias="taskName"
    )
    is_completed: Optional[bool] = Field(default=None, alias="isCompleted")
    sort_order: Optional[int] = Field(default=None, alias="sortOrder")

    model_config = ConfigDict(populate_by_name=True)


class TicketTask(BaseModel):
    id: int
    ticket_id: int
    task_name: str
    is_completed: bool
    completed_at: Optional[datetime] = None
    completed_by: Optional[int] = None
    sort_order: int
    created_at: datetime
    updated_at: datetime
    linked_ticket_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class TicketTaskListResponse(BaseModel):
    items: list[TicketTask] = Field(default_factory=list)


class TaskLinkedTicketResponse(BaseModel):
    """Result of creating (or fetching the existing) linked ticket for a task."""

    ticket_id: int
    ticket_number: Optional[str] = None
    subject: str
    admin_url: str
    created: bool


class TicketViewFilters(BaseModel):
    """Filters that can be applied to ticket views"""

    status: Optional[list[str]] = None
    priority: Optional[list[str]] = None
    company_id: Optional[list[int]] = None
    assigned_user_id: Optional[list[int]] = None
    module_slug: Optional[str] = None
    search: Optional[str] = None
    column_filters: Optional[dict[str, dict[str, Any]]] = None
    visible_columns: Optional[list[str]] = Field(default=None, max_length=64)

    model_config = ConfigDict(populate_by_name=True)


class TicketViewCreate(BaseModel):
    """Request to create a new saved ticket view"""

    name: str = Field(..., min_length=1, max_length=128)
    description: Optional[str] = None
    filters: Optional[TicketViewFilters] = None
    grouping_field: Optional[str] = Field(default=None, max_length=64)
    grouping_fields: Optional[list[str]] = Field(default=None, max_length=8)
    sort_field: Optional[str] = Field(default=None, max_length=64)
    sort_direction: Optional[str] = Field(default=None, pattern="^(asc|desc)$")
    is_default: bool = False

    model_config = ConfigDict(populate_by_name=True)


class TicketViewUpdate(BaseModel):
    """Request to update an existing saved ticket view"""

    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = None
    filters: Optional[TicketViewFilters] = None
    grouping_field: Optional[str] = Field(default=None, max_length=64)
    grouping_fields: Optional[list[str]] = Field(default=None, max_length=8)
    sort_field: Optional[str] = Field(default=None, max_length=64)
    sort_direction: Optional[str] = Field(default=None, pattern="^(asc|desc)$")
    is_default: Optional[bool] = None

    model_config = ConfigDict(populate_by_name=True)


class TicketViewModel(BaseModel):
    """Saved ticket view model"""

    id: int
    user_id: int
    name: str
    description: Optional[str] = None
    filters: Optional[dict] = None
    grouping_field: Optional[str] = None
    grouping_fields: Optional[list[str]] = None
    sort_field: Optional[str] = None
    sort_direction: Optional[str] = None
    is_default: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class TicketViewListResponse(BaseModel):
    """Response containing list of ticket views"""

    items: list[TicketViewModel] = Field(default_factory=list)


class TicketAttachmentAccessLevel(str, Enum):
    """Access levels for ticket attachments"""

    OPEN = "open"  # Accessible via URL without login
    CLOSED = "closed"  # Requires login, accessible by requester, watchers, technicians
    RESTRICTED = "restricted"  # Only accessible by helpdesk technicians


class TicketAttachmentCreate(BaseModel):
    """Schema for creating a ticket attachment"""

    access_level: TicketAttachmentAccessLevel = Field(
        default=TicketAttachmentAccessLevel.CLOSED
    )


class TicketAttachmentUpdate(BaseModel):
    """Schema for updating a ticket attachment"""

    access_level: Optional[TicketAttachmentAccessLevel] = None


class TicketAttachment(BaseModel):
    """Schema for ticket attachment response"""

    id: int
    ticket_id: int
    filename: str
    original_filename: str
    file_size: int
    mime_type: Optional[str] = None
    access_level: str
    uploaded_by_user_id: Optional[int] = None
    uploaded_at: datetime

    model_config = ConfigDict(from_attributes=True)


class TicketAttachmentListResponse(BaseModel):
    """Response containing list of ticket attachments"""

    items: list[TicketAttachment] = Field(default_factory=list)


class TicketSplitRequest(BaseModel):
    """Request to split selected replies into a new ticket"""

    reply_ids: list[int] = Field(
        default_factory=list, description="List of reply IDs to move to new ticket"
    )
    call_recording_ids: list[int] = Field(
        default_factory=list,
        description=(
            "List of call recording IDs to move to new ticket. Each recording's "
            "AI summary note moves with it."
        ),
    )
    new_subject: str = Field(
        ..., min_length=1, max_length=255, description="Subject for the new ticket"
    )

    @model_validator(mode="after")
    def _require_selection(self) -> "TicketSplitRequest":
        if not self.reply_ids and not self.call_recording_ids:
            raise ValueError("Select at least one reply or call recording to split")
        return self


class TicketSplitResponse(BaseModel):
    """Response after splitting a ticket"""

    original_ticket: TicketResponse
    new_ticket: TicketResponse
    moved_reply_count: int


class TicketMoveEntriesRequest(BaseModel):
    """Request to move selected replies to another existing ticket"""

    target_ticket_id: int = Field(
        ..., ge=1, description="ID of the existing ticket to move the entries to"
    )
    reply_ids: list[int] = Field(
        default_factory=list, description="List of reply IDs to move"
    )
    call_recording_ids: list[int] = Field(
        default_factory=list,
        description=(
            "List of call recording IDs to move. Each recording's AI summary "
            "note moves with it."
        ),
    )

    @model_validator(mode="after")
    def _require_selection(self) -> "TicketMoveEntriesRequest":
        if not self.reply_ids and not self.call_recording_ids:
            raise ValueError("Select at least one reply or call recording to move")
        return self


class TicketMoveEntriesResponse(BaseModel):
    """Response after moving entries to an existing ticket"""

    source_ticket: TicketResponse
    target_ticket: TicketResponse
    moved_reply_count: int
    moved_call_recording_count: int


class TicketMergeRequest(BaseModel):
    """Request to merge multiple tickets into one"""

    ticket_ids: list[int] = Field(
        ..., min_length=2, description="List of ticket IDs to merge (at least 2)"
    )
    target_ticket_id: int = Field(
        ..., description="ID of the ticket to merge into (must be in ticket_ids)"
    )


class TicketMergeResponse(BaseModel):
    """Response after merging tickets"""

    merged_ticket: TicketResponse
    merged_ticket_ids: list[int] = Field(description="IDs of tickets that were merged")
    moved_reply_count: int
    moved_time_entry_count: int
