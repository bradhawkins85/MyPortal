from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class StaffPhoneNumberInput(BaseModel):
    label: str = Field(min_length=1, max_length=100, description="What the number is for, e.g. desk, direct line or home")
    phone: str = Field(min_length=1, max_length=50)

    @field_validator("label", "phone", mode="before")
    @classmethod
    def strip_text(cls, value):
        if value is None:
            return None
        return str(value).strip()


class StaffPhoneNumberResponse(StaffPhoneNumberInput):
    id: int
    staff_id: int
