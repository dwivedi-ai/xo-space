"""What holding, lifting and paid mode send."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field

from app.schemas.common import ForbidExtra

Scope = Literal["space", "chat", "coordinator", "thread", "session"]


class Held(ForbidExtra):
    scope: Scope
    scope_id: str = Field(max_length=300)
    cites: Optional[str] = Field(None, max_length=300)


class Lifted(ForbidExtra):
    scope: Scope
    scope_id: str = Field(max_length=300)


class PaidMode(ForbidExtra):
    scope: Literal["space", "pool"]
    scope_id: str = Field(max_length=300)
    value: Optional[Literal["never", "ask", "always"]]
    until: Optional[str] = Field(None, max_length=40)
    cites: Optional[str] = Field(None, max_length=300)
