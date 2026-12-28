"""What a plain chat sends."""

from typing import Literal, Optional

from pydantic import Field

from app.schemas.common import EffortId, ForbidExtra


class PlainPrompt(ForbidExtra):
    text: str = Field(min_length=1, max_length=100_000)
    client_id: str = Field(min_length=1, max_length=200)
    session_id: Optional[str] = Field(None, min_length=1, max_length=200)
    agent: Optional[str] = Field(None, min_length=1, max_length=64)
    model: Optional[str] = Field(None, max_length=200)
    effort: Optional[EffortId] = None
    permission_mode: Optional[Literal["ask", "accept_edits", "plan", "deny_unasked", "auto", "bypass"]] = None
    comms: Optional[bool] = None
    cwd: Optional[str] = Field(None, min_length=1, max_length=4096)
    delivery: Optional[Literal["add", "now"]] = None
    confirm_stop_runs: Optional[int] = Field(None, ge=0)


class AbortSession(ForbidExtra):
    session_id: str = Field(min_length=1, max_length=200)
