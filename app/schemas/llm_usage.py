from __future__ import annotations

from pydantic import BaseModel, Field


class LLMFeatureTierUpdate(BaseModel):
    tier: str = Field(description="Model tier: fast, standard or reasoning", max_length=16)
