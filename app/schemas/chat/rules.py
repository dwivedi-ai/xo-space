"""What an approval rule holds."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field, model_validator

from app.schemas.common import ForbidExtra
from services.cowork_agent.storm.review.rules import Match


class McpTool(ForbidExtra):
    server: str = Field(min_length=1)
    tool: str = Field(min_length=1)


class RuleMatch(ForbidExtra):
    command: Optional[list[str]] = Field(None, min_length=1, max_length=100)
    prefix: Optional[list[str]] = Field(None, min_length=1, max_length=100)
    path_glob: Optional[str] = Field(None, min_length=1, max_length=1000)
    host: Optional[str] = Field(None, min_length=1, max_length=255)
    mcp: Optional[McpTool] = None

    @model_validator(mode="after")
    def exactly_one(self) -> "RuleMatch":
        if sum(v is not None for v in (self.command, self.prefix, self.path_glob, self.host, self.mcp)) != 1:
            raise ValueError("a rule matches exactly one of command, prefix, path_glob, host, mcp")
        return self

    def to_match(self) -> Match:
        return Match(command=tuple(self.command) if self.command else None,
                     prefix=tuple(self.prefix) if self.prefix else None, path_glob=self.path_glob,
                     host=self.host.lower() if self.host else None,
                     mcp=(self.mcp.server, self.mcp.tool) if self.mcp else None)


class RuleBody(ForbidExtra):
    scope: Literal["thread", "project", "workspace"]
    project: Optional[str] = Field(None, min_length=1)
    thread: Optional[str] = Field(None, min_length=1)
    kind: Literal["create_file", "edit_file", "delete_file", "read", "search", "list", "command", "web_fetch", "mcp"]
    match: RuleMatch
    effect: Literal["allow", "deny"]
    sentence: str = Field(max_length=2000)
    client_id: str = Field(min_length=1, max_length=200)
