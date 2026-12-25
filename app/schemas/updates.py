"""What installing an update sends."""

from __future__ import annotations

from pydantic import Field

from app.schemas.common import ForbidExtra

_Branch = Field(default="main", min_length=1, max_length=200)


class ApplyBody(ForbidExtra):
    space_branch: str = _Branch
    coworker_branch: str = _Branch
    reinstall: bool = False
