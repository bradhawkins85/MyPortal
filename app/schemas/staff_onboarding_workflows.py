from __future__ import annotations

import re
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services import workflow_variable_functions


_WORKFLOW_KEY_PATTERN = re.compile(r"[^a-z0-9_.-]+")


_PIPED_VAR_PATTERN = re.compile(r"\$\{vars\.([a-zA-Z0-9_.-]+)(\s*\|[^{}]*)\}")


def _validate_variable_functions(value: Any) -> None:
    if isinstance(value, str):
        for match in _PIPED_VAR_PATTERN.finditer(value):
            try:
                workflow_variable_functions.parse_pipeline(match.group(1) + match.group(2))
            except workflow_variable_functions.VariableFunctionError as exc:
                raise ValueError(f"{match.group(0)}: {exc}.") from exc
    elif isinstance(value, dict):
        for item in value.values():
            _validate_variable_functions(item)
    elif isinstance(value, list):
        for item in value:
            _validate_variable_functions(item)


class WorkflowStepDefinition(BaseModel):
    key: str = Field(..., min_length=1, max_length=120)
    name: str = Field(..., min_length=1, max_length=255)
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("key", mode="before")
    @classmethod
    def validate_key(cls, value: Any) -> str:
        text = str(value or "").strip().lower()
        text = _WORKFLOW_KEY_PATTERN.sub("_", text).strip("._-")
        if not text:
            raise ValueError("Step key is required.")
        return text

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("Step name is required.")
        return text

    @model_validator(mode="after")
    def validate_vault_secret_source(self) -> "WorkflowStepDefinition":
        _validate_variable_functions(self.config)
        step_type = str(self.config.get("type") or self.key).strip().lower()
        if step_type == "create_myportal_credential":
            source = str(self.config.get("secret_source") or "").strip()
            if not re.fullmatch(r"\$\{vars\.[a-zA-Z0-9_.-]+\}", source):
                raise ValueError(
                    "Create MyPortal credential secret_source must reference a protected prior-step variable; literal passwords are not allowed."
                )
        if step_type == "share_myportal_credential":
            required = ("credential_id", "selector_type", "reason", "permissions")
            missing = [name for name in required if not self.config.get(name)]
            if missing:
                raise ValueError(
                    "Share MyPortal credential requires: " + ", ".join(missing) + "."
                )
            selector = str(self.config.get("selector_type") or "").strip().lower()
            if selector not in {"staff", "job_title", "external"}:
                raise ValueError("Credential share selector must be staff, job_title, or external.")
            if selector == "staff" and not self.config.get("staff_id"):
                raise ValueError("Staff credential shares require staff_id.")
            if selector == "job_title" and not self.config.get("job_title"):
                raise ValueError("Job-title credential shares require job_title.")
            if selector == "external":
                if not self.config.get("recipient_email") or not self.config.get("expires_at"):
                    raise ValueError("External shares require recipient_email and expires_at.")
                if not self.config.get("verification_code"):
                    raise ValueError("External shares require independent verification_code.")
        return self


class WorkflowFailurePolicy(BaseModel):
    mode: str = Field(default="fail_fast")
    create_ticket_on_failure: bool = Field(
        default=True,
        validation_alias=AliasChoices("create_ticket_on_failure", "createTicketOnFailure"),
    )
    notify_user_ids: list[int] = Field(
        default_factory=list,
        validation_alias=AliasChoices("notify_user_ids", "notifyUserIds"),
    )
    max_consecutive_failures: int = Field(
        default=1,
        ge=1,
        le=20,
        validation_alias=AliasChoices("max_consecutive_failures", "maxConsecutiveFailures"),
    )

    @field_validator("mode", mode="before")
    @classmethod
    def validate_mode(cls, value: Any) -> str:
        text = str(value or "fail_fast").strip().lower()
        allowed = {"continue", "fail_fast", "pause", "retry_then_fail"}
        if text not in allowed:
            raise ValueError(f"Failure policy mode must be one of: {', '.join(sorted(allowed))}.")
        return text


class WorkflowConfigSchema(BaseModel):
    version: int = Field(default=1, ge=1, le=10)
    steps: list[WorkflowStepDefinition] = Field(default_factory=list)
    offboarding_steps: list[WorkflowStepDefinition] = Field(default_factory=list)
    custom_field_group_mappings: dict[str, list[str]] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("custom_field_group_mappings", "customFieldGroupMappings"),
    )
    failure_policy: WorkflowFailurePolicy = Field(default_factory=WorkflowFailurePolicy)
    offboarding_failure_policy: WorkflowFailurePolicy = Field(default_factory=WorkflowFailurePolicy)


class WorkflowAdvancedSettings(BaseModel):
    """Workflow settings the engine reads that the designer has no fields for.

    They are set through the API. A setting that is not sent keeps its saved
    value; sending ``null`` clears it."""

    approver_user_ids: list[int] | None = None
    approver_permission: str | None = Field(default=None, max_length=100)
    awaiting_approval_timeout_hours: int | None = Field(default=None, ge=1, le=8760)
    waiting_external_timeout_hours: int | None = Field(default=None, ge=1, le=8760)
    offboarding_awaiting_approval_timeout_hours: int | None = Field(default=None, ge=1, le=8760)
    offboarding_waiting_external_timeout_hours: int | None = Field(default=None, ge=1, le=8760)
    required_license_sku: str | None = Field(default=None, max_length=255)
    assign_license_id: int | None = Field(default=None, ge=1)
    create_ticket_on_license_unavailable: bool | None = None
    requires_external_confirmation: bool | None = None
    requires_onprem_confirmation: bool | None = None
    external_confirmation_api_key_ids: list[int] | None = None
    offboarding_disable_sign_in: bool | None = None
    offboarding_convert_to_shared_mailbox: bool | None = None
    offboarding_remove_licenses: bool | None = None
    offboarding_remove_groups: bool | None = None
    offboarding_remove_calendar_events: bool | None = None
    offboarding_disable_mailbox_rules: bool | None = None
    offboarding_group_ids: list[str] | None = None


# Settings that name another company's users, keys, licences or groups, so a
# workflow copied to a different company starts without them.
COMPANY_SPECIFIC_WORKFLOW_SETTINGS = frozenset(
    {
        "approver_user_ids",
        "external_confirmation_api_key_ids",
        "assign_license_id",
        "offboarding_group_ids",
    }
)

# current_step, which finds a paused step again, holds 128 characters.
MAX_STEP_NAME_LENGTH = 100


def workflow_step_name_errors(steps: list[dict[str, Any]]) -> list[str]:
    """Problems with step names that would stop a workflow running correctly.

    A run tells its steps apart by name, so each needs its own."""
    errors: list[str] = []
    seen: set[str] = set()
    for step in steps:
        name = str(step.get("name") or "").strip()
        if len(name) > MAX_STEP_NAME_LENGTH:
            errors.append(
                f"Step name '{name[:40]}…' is too long; use at most {MAX_STEP_NAME_LENGTH} characters."
            )
        if name in seen:
            errors.append(f"Two steps are named '{name}'. Give each step its own name.")
        seen.add(name)
    return errors


class CompanyWorkflowPolicyUpsertSchema(BaseModel):
    workflow_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("workflow_key", "workflowKey"),
    )
    workflow_name: str | None = Field(
        default=None,
        validation_alias=AliasChoices("workflow_name", "workflowName", "name"),
    )
    delay_type: str = Field(
        default="scheduled",
        validation_alias=AliasChoices("delay_type", "delayType"),
    )
    sort_order: int = Field(
        default=0,
        ge=0,
        validation_alias=AliasChoices("sort_order", "sortOrder"),
    )
    enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("enabled", "is_enabled", "isEnabled"),
    )
    max_retries: int = Field(
        default=2,
        ge=0,
        le=20,
        validation_alias=AliasChoices("max_retries", "maxRetries"),
    )
    config: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("config", "config_json", "configJson"),
    )
    model_config = ConfigDict(populate_by_name=True)

    @field_validator("delay_type", mode="before")
    @classmethod
    def validate_delay_type(cls, value: Any) -> str:
        # Every workflow is scheduled. "immediate" is still accepted from older
        # clients but is stored as scheduled, so a leaver is never offboarded
        # ahead of the date and time that was requested.
        text = str(value or "scheduled").strip().lower()
        allowed = {"scheduled", "immediate"}
        if text not in allowed:
            raise ValueError("delay_type must be scheduled.")
        return "scheduled"

    @field_validator("workflow_key", "workflow_name", mode="before")
    @classmethod
    def clean_text(cls, value: Any) -> str | None:
        text = str(value or "").strip()
        return text or None

    @model_validator(mode="after")
    def ensure_workflow_key(self) -> "CompanyWorkflowPolicyUpsertSchema":
        base_key = self.workflow_key or self.workflow_name
        if not base_key:
            raise ValueError("Workflow key or workflow name is required.")
        normalized = _WORKFLOW_KEY_PATTERN.sub("_", base_key.strip().lower()).strip("._-")
        if not normalized:
            raise ValueError("Workflow key must include at least one letter or number.")
        self.workflow_key = normalized
        return self


class CompanyWorkflowPolicyCopySchema(CompanyWorkflowPolicyUpsertSchema):
    """Settings for a saved workflow copied into another company.

    The steps always come from the saved source workflow; any ``config`` sent
    with the request is ignored.
    """

    target_company_id: int = Field(
        ...,
        ge=1,
        validation_alias=AliasChoices("target_company_id", "targetCompanyId", "company_id"),
    )
