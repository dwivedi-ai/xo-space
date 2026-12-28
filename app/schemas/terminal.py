"""What opening or renaming a terminal sends."""

from __future__ import annotations

from typing import Optional

from pydantic import Field

from app.schemas.common import ForbidExtra


class CreateTerminal(ForbidExtra):
    project: Optional[str] = Field(default=None, max_length=255)
    path: Optional[str] = Field(default=None, max_length=1024)
    name: Optional[str] = Field(default=None, max_length=200)
    rows: Optional[int] = None
    cols: Optional[int] = None


class RenameTerminal(ForbidExtra):
    name: str = Field(max_length=200)
