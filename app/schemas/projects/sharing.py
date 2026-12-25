"""What sharing a project sends."""

from __future__ import annotations

from pydantic import BaseModel


class ShareBody(BaseModel):
    workspace_id: str = ""
