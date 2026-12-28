"""What choosing a chat's or thread's agent sends."""

from __future__ import annotations

from typing import Optional

from pydantic import Field

from app.schemas.common import EffortId, ForbidExtra
from app.services.engine import agent_choice as runtime_policy


class RuntimePolicy(ForbidExtra):
    allowed: Optional[list[str]] = Field(None, max_length=32)
    default: Optional[str] = Field(None, max_length=64)
    preferences: Optional[str] = Field(None, max_length=runtime_policy.PREFERENCES_MAX)
    fallback: Optional[bool] = None


class ContinueThread(ForbidExtra):
    agent: Optional[str] = Field(None, max_length=64)
    model: Optional[str] = Field(None, max_length=200)
    effort: Optional[EffortId] = None
    reason: str = Field("the owner moved it", min_length=1, max_length=200)
