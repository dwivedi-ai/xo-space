"""What installing, updating or signing in to an agent sends."""

from __future__ import annotations

from app.schemas.common import ForbidExtra


class ActionBody(ForbidExtra):
    force: bool = False
