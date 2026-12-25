"""What the message routing settings send."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field

from app.schemas.common import ForbidExtra
from services.cowork_agent.storm.chats import router as storm_router


class RouterSettings(ForbidExtra):
    mode: Literal["off", "agent", "decision"]
    decision_model: Optional[str] = Field(None, max_length=64)
    abstain_below: float = Field(storm_router.DEFAULT_ABSTAIN_BELOW, ge=0.0, le=1.0)


class DecisionModel(ForbidExtra):
    provider: str = Field(min_length=1, max_length=64)
    model: Optional[str] = Field(None, max_length=200)
    api_key: str = Field(min_length=1, max_length=storm_router.API_KEY_MAX)
