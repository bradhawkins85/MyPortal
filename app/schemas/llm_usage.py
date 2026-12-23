from __future__ import annotations

from pydantic import BaseModel, Field


class LLMFeatureTierUpdate(BaseModel):
    tier: str = Field(description="Model tier: fast, standard, reasoning or image", max_length=16)


class LLMModelPrice(BaseModel):
    model: str = Field(min_length=1, max_length=255)
    input_per_million: float | None = Field(default=None, description="Price per million input tokens; null for both prices removes the model")
    output_per_million: float | None = Field(default=None, description="Price per million output tokens")


class LLMCostsUpdate(BaseModel):
    monthly_limit: float | None = Field(default=None, description="Monthly budget, or null for none")
    currency: str = Field(default="USD", description="Three-letter currency code", max_length=3)
    alert_percent: int = Field(default=80, description="Percentage of the budget at which super admins are told")
    pause_background: bool = Field(default=False, description="Pause AI work nobody is waiting for once the budget is used up")
    prices: list[LLMModelPrice] = Field(default_factory=list, max_length=100)
