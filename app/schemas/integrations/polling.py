"""What changing a connected app's checks sends."""

from __future__ import annotations

from typing import Optional

from pydantic import StrictBool, StrictInt, StrictStr

from app.schemas.common import ForbidExtra


class ConfigureBody(ForbidExtra):
    enabled: Optional[StrictBool] = None
    interval_s: Optional[StrictInt] = None
    collectors: Optional[list[StrictStr]] = None
