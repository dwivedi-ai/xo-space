"""What the chat and thread routes take."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field, model_validator

from app.schemas.common import EffortId, ForbidExtra
from services.cowork_agent.storm.chats import attachments
from services.project_files.address import EDIT_MAX_BYTES

PermissionSetting = Literal["auto", "skip"]


class Routing(ForbidExtra):
    mode: Literal["off", "agent", "decision"]
    decision_model: Optional[str] = None


class ChatUpdate(ForbidExtra):
    routing: Optional[Routing] = None          # null clears the chat's override
    agent: Optional[str] = Field(None, max_length=64)
    model: Optional[str] = Field(None, max_length=200)
    effort: Optional[EffortId] = None
    permission_mode: Optional[PermissionSetting] = None     # null clears it: the project runs in Auto


class NewMessage(ForbidExtra):
    text: str = Field("", max_length=100_000)
    thread_ts: Optional[str] = Field(None, max_length=64)
    client_id: str = Field(min_length=1, max_length=200)
    attachments: list[str] = Field(default_factory=list, max_length=attachments.MAX_PER_MESSAGE)

    @model_validator(mode="after")
    def _says_something(self) -> "NewMessage":
        if not self.text.strip() and not self.attachments:
            raise ValueError("A message needs text or at least one attachment.")
        return self


class ThreadIntelligence(ForbidExtra):
    agent: Optional[str] = Field(None, max_length=64)
    model: Optional[str] = Field(None, max_length=200)
    effort: Optional[EffortId] = None


class ThreadUpdate(ForbidExtra):
    resolved: Optional[bool] = None
    paused: Optional[bool] = None
    title: Optional[str] = Field(None, min_length=1, max_length=120)
    label: Optional[str] = Field(None, max_length=32)       # null clears it
    intelligence: Optional[ThreadIntelligence] = None
    permission_mode: Optional[PermissionSetting] = None     # null clears it: the thread follows the project


class ThreadDelete(ForbidExtra):
    keep_branch: bool = True                    # the branch always stays: false isn't offered
    confirm: Optional[str] = Field(None, min_length=1, max_length=64)


class Seen(ForbidExtra):
    seen_seq: Optional[int] = Field(None, ge=0)     # what the client had shown; the store's head without it


class TriedPersona(ForbidExtra):
    name: str = Field(min_length=1, max_length=200)
    level: Literal["project", "space"]


class TryBody(ForbidExtra):
    project: Optional[str] = Field(None, min_length=1, max_length=200)
    task: Optional[str] = Field(None, max_length=100_000)
    persona: Optional[TriedPersona] = None
    text: Optional[str] = Field(None, max_length=EDIT_MAX_BYTES)
    review_id: Optional[str] = Field(None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _one_source(self) -> "TryBody":
        if sum(x is not None for x in (self.persona, self.text, self.review_id)) != 1:
            raise ValueError("Try exactly one of persona, text or review_id.")
        if self.review_id is None and self.project is None:
            raise ValueError("Name the project the try runs in.")
        return self
