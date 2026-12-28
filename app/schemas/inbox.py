"""What adding or changing Inbox items sends."""

from __future__ import annotations

from typing import Optional

from pydantic import StrictStr

from app.schemas.common import ForbidExtra


class CreateItemBody(ForbidExtra):
    title: str
    body: str = ""
    kind: str = "note"
    source: str = "api"
    project_id: Optional[str] = None
    link: Optional[dict] = None
    url: Optional[str] = None


class UpdateItemBody(ForbidExtra):
    status: str


class UpdateManyBody(ForbidExtra):
    ids: list[StrictStr]
    status: str
