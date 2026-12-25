"""What changing the Space's settings sends."""

from __future__ import annotations

from pydantic import BaseModel


class RuntimeConfigRequest(BaseModel):
    agent_name: str
    watcher_enabled: bool
    watcher_interval_seconds: float
    watcher_source_mode: str


class RootConfigRequest(BaseModel):
    xo_projects_root: str
    quirq_state_root: str
