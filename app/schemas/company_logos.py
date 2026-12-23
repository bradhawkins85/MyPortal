from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class CompanyLogoResponse(BaseModel):
    company_id: int
    kind: str = Field(description="`banner` (wide) or `icon` (square)")
    width: int
    height: int
    size_bytes: int
    content_hash: str = Field(description="Changes whenever the image does")
    source_host: str | None = Field(
        default=None, description="The website MyPortal found this icon on; empty when it was uploaded"
    )
    updated_at: datetime
