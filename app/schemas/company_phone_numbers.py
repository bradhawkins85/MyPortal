from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class CompanyPhoneNumberInput(BaseModel):
    label: str = Field(min_length=1, max_length=100, description="What the number is for, e.g. a site or department")
    phone: str = Field(min_length=1, max_length=50)

    @field_validator("label", "phone", mode="before")
    @classmethod
    def strip_text(cls, value):
        if value is None:
            return None
        return str(value).strip()


class CompanyPhoneNumberResponse(CompanyPhoneNumberInput):
    id: int
    company_id: int
