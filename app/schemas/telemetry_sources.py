"""What changing a telemetry source sends."""

from __future__ import annotations

from typing import Optional

from app.schemas.common import ForbidExtra


class SourceUpdate(ForbidExtra):
    path: Optional[str] = None
    enabled: Optional[bool] = None
