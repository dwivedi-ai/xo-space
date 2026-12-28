"""What changing the Space's shape sends."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import Field

from app.schemas.common import ForbidExtra


class ShapeUpdate(ForbidExtra):
    shape: Optional[dict[str, Any]]
    if_version: Optional[str] = Field(None, min_length=1, max_length=32)
