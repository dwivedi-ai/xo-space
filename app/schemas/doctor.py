"""What a health check's repair sends."""

from __future__ import annotations

from app.schemas.common import ForbidExtra


class MoveAside(ForbidExtra):
    """No fields: the body exists so the JSON requirement applies."""
