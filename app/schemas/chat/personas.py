"""What bringing in agents sends."""

from __future__ import annotations

from typing import Optional

from pydantic import Field

from app.schemas.common import ForbidExtra


class ImportBody(ForbidExtra):
    adapter: str = Field(min_length=1, max_length=64)
    id: str = Field(min_length=1, max_length=300)
    project: Optional[str] = Field(None, max_length=200)
    without_dropped: bool = False
