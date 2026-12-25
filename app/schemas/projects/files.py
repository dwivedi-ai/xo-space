"""What saving, renaming, deleting and adding project files sends."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field

from app.schemas.common import ForbidExtra


class SaveRequest(ForbidExtra):
    relative_path: str = Field(min_length=1, max_length=4096)
    content: str
    #: The version the edit started from (``/file``'s ``version``); null to
    #: create a file that must not exist yet.
    base_version: Optional[str] = Field(default=..., max_length=80)
    confirm: Optional[Literal["runs_code"]] = None


class RenameRequest(ForbidExtra):
    relative_path: str = Field(min_length=1, max_length=4096)
    new_relative_path: str = Field(min_length=1, max_length=4096)
    confirm: Optional[Literal["runs_code"]] = None


class DeleteRequest(ForbidExtra):
    relative_path: str = Field(min_length=1, max_length=4096)
    base_version: Optional[str] = Field(default=None, max_length=80)
    confirm: Optional[Literal["runs_code"]] = None


class MkdirRequest(ForbidExtra):
    relative_path: str = Field(min_length=1, max_length=4096)
    confirm: Optional[Literal["runs_code"]] = None
