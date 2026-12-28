"""What changing a session sends."""

from __future__ import annotations

from typing import Literal, Optional

from app.schemas.common import EffortId, ForbidExtra


class SessionUpdate(ForbidExtra):
    model: Optional[str] = None
    effort: Optional[EffortId] = None
    permission_mode: Optional[Literal["ask", "accept_edits", "plan", "deny_unasked", "auto", "bypass"]] = None
